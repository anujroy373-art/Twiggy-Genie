"""One policy boundary for HTTP, MCP and the web agent."""

import hashlib
import json
import math
import os
import secrets
import sqlite3
import atexit
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator

import order_mail


def load(name):
    return json.loads((Path(__file__).parent / "data" / f"{name}.json").read_text(encoding="utf8"))


R = {r["id"]: {k: v for k, v in r.items() if k != "description"} for r in load("restaurants")}
D = {d["id"]: d for d in load("dishes")}
# Index each dish once, retaining original catalogue order.
MENUS = {rid: [] for rid in R}
for dish in D.values():
    MENUS[dish["restaurant_id"]].append(dish)
DISH_WORDS = {word for d in D.values() for word in d["name"].lower().split(" (")[0].split()}
CENTERS = {
    "Bengaluru": (12.9716, 77.5946),
    "Delhi": (28.6139, 77.209),
    "Mumbai": (19.076, 72.8777),
    "Hyderabad": (17.385, 78.4867),
    "Pune": (18.5204, 73.8567),
    "Chennai": (13.0827, 80.2707),
}


def norm(s):
    s = s.lower().strip().replace(" ", "_").replace("-", "_")
    return {
        "nuts": "nut",
        "milk": "dairy",
        "groundnut": "peanut",
        "soya": "soy",
        "wheat": "gluten",
    }.get(s, {"groundnuts": "peanut"}.get(s, s.removesuffix("s")))


def allergens(values):
    a = {norm(x) for x in values}
    if "nut" in a:
        a = (a - {"nut"}) | {"tree_nut", "peanut"}
    return a


ALL = allergens(a for d in D.values() for a in d["allergens"])


Diet = Literal["veg", "jain", "eggetarian", "nonveg"]


def distance(a, b, c, d):
    x, y, z, w = map(math.radians, (a, b, c, d))
    h = math.sin((x - z) / 2) ** 2 + math.cos(x) * math.cos(z) * math.sin((y - w) / 2) ** 2
    return 12742 * math.asin(min(1, math.sqrt(h)))


def outside(city, lat, lng):
    return lat is not None and distance(lat, lng, *CENTERS[city]) > 75


class Profile(BaseModel):
    city: str
    diet: Diet
    allergens: list[str] = []
    address: str = "City centre"
    lat: float | None = Field(None, ge=-90, le=90)
    lng: float | None = Field(None, ge=-180, le=180)
    budget: int = Field(1000, gt=0, le=100000)

    @model_validator(mode="after")
    def check(self):
        self.city = self.city.strip().title().replace("Bangalore", "Bengaluru")
        if self.city not in CENTERS or (self.lat is None) != (self.lng is None):
            raise ValueError("Use a supported city and both coordinates or neither")
        if outside(self.city, self.lat, self.lng):
            raise ValueError(
                f"Coordinates are more than 75 km from {self.city}. Choose city centre or enter local coordinates."
            )
        self.allergens = sorted(allergens(self.allergens))
        if set(self.allergens) - ALL:
            raise ValueError("Unsupported allergen. Supported tags: " + str(sorted(ALL)))
        return self


DB = os.getenv("TWIGGY_DB", "twiggy.db")


DATABASE_URL = os.getenv("DATABASE_URL")
pool = None
IntegrityError = sqlite3.IntegrityError


class PgSession:
    """Bind existing positional SQL parameters through psycopg, never interpolate values."""
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("?", "%s"), params)

    def executemany(self, sql, rows):
        with self.conn.cursor() as cursor:
            cursor.executemany(sql.replace("?", "%s"), rows)


if DATABASE_URL is not None:
    from psycopg import IntegrityError
    from psycopg_pool import ConnectionPool

    if not DATABASE_URL.startswith(("postgresql://", "postgres://")):
        raise RuntimeError("Set DATABASE_URL to a PostgreSQL URI or unset it for SQLite.")
    pool = ConnectionPool(DATABASE_URL, min_size=0, max_size=6, timeout=15,
                          check=ConnectionPool.check_connection,
                          kwargs={"prepare_threshold": None, "connect_timeout": 10})
    atexit.register(pool.close)


@contextmanager
def db(write=True):
    if pool is not None:
        with pool.connection() as conn:
            if write:
                # Match SQLite's single-writer guarantee across processes, including
                # invite edits, checkout and mail claims. No network I/O under the lock.
                conn.execute("SET LOCAL lock_timeout = '8s'")
                conn.execute("SELECT pg_advisory_xact_lock(84219177)")
            else:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            yield PgSession(conn)
        return
    c = sqlite3.connect(DB, timeout=10)
    try:
        c.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield c
        c.commit()
    finally:
        c.close()


def delivery_seconds(receipt):
    """Use the ETA confirmed at checkout, even after profile or menu changes."""
    return receipt["eta"] * 60


def align_pending_mail(c):
    """Upgrade pending delivery jobs without resetting retries or resending mail."""
    rows = c.execute("""
        SELECT q.oid, o.created, o.receipt, q.due
        FROM mail_queue q JOIN orders o ON o.id=q.oid
        WHERE q.event='DELIVERED' AND q.state='pending' AND o.cancelled=0
    """).fetchall()
    for oid, created, raw, due in rows:
        arrival = created + delivery_seconds(json.loads(raw))
        if due < arrival:
            c.execute("UPDATE mail_queue SET due=? WHERE oid=? AND event='DELIVERED' AND state='pending' AND due<?",
                      (arrival, oid, arrival))


def initialize(c):
    schema = """
    CREATE TABLE IF NOT EXISTS invites(owner TEXT PRIMARY KEY,hash TEXT UNIQUE,expires DOUBLE PRECISION,rid TEXT);
    CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,email TEXT UNIQUE,password TEXT,profile TEXT,cart TEXT DEFAULT '{}',preview TEXT,dialog TEXT DEFAULT '{}');
    CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY,uid TEXT,expires DOUBLE PRECISION);
    CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY,uid TEXT,receipt TEXT,created DOUBLE PRECISION,cancelled INTEGER DEFAULT 0);
    CREATE TABLE IF NOT EXISTS mail_queue(oid TEXT,event TEXT,due DOUBLE PRECISION,attempts INTEGER DEFAULT 0,state TEXT DEFAULT 'pending',PRIMARY KEY(oid,event));
    CREATE INDEX IF NOT EXISTS owner ON orders(uid,created);
    CREATE INDEX IF NOT EXISTS mail_due ON mail_queue(state,due);
    CREATE INDEX IF NOT EXISTS session_expiry ON sessions(expires);
    """
    for statement in schema.split(";"):
        if statement.strip():
            c.execute(statement)
    align_pending_mail(c)
    if pool is not None:
        c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS limits TEXT DEFAULT '{}'")
    elif "limits" not in {row[1] for row in c.execute("PRAGMA table_info(users)")}:
        c.execute("ALTER TABLE users ADD COLUMN limits TEXT DEFAULT '{}'")
        c.execute("UPDATE users SET preview=NULL,dialog='{}'")


with db() as c:
    initialize(c)


class Limits(BaseModel, extra="forbid"):
    max_total: int = Field(100000, ge=0, le=100000)
    max_eta: int = Field(10000, ge=1, le=10000)
    diet: Diet | None = None
    exclude_allergens: list[str] = []


def tighten(stored, extra):
    """Subsequent tool calls may tighten a cart's limits but cannot lift them."""
    old = Limits.model_validate(stored)
    new = Limits.model_validate(extra or {})
    rank = [None, "nonveg", "eggetarian", "veg", "jain"]
    exclusions = allergens(old.exclude_allergens + new.exclude_allergens)
    require(exclusions <= ALL, "Unsupported allergen")
    return Limits(
        max_total=min(old.max_total, new.max_total),
        max_eta=min(old.max_eta, new.max_eta),
        diet=max([old.diet, new.diet], key=rank.index),
        exclude_allergens=sorted(exclusions),
    ).model_dump()


def key():
    return secrets.token_urlsafe(24)


def digest(t):
    return hashlib.sha256(t.encode()).hexdigest()


def session(c, uid):
    c.execute("DELETE FROM sessions WHERE expires<=?", (time.time(),))
    token = key()
    c.execute("INSERT INTO sessions VALUES(?,?,?)", (digest(token), uid, time.time() + 86400))
    return {"token": token}


def create(p, email=None, password=None):
    with db() as c:
        uid = key()
        c.execute(
            "INSERT INTO users(id,email,password,profile) VALUES(?,?,?,?)",
            (uid, email, password, p.model_dump_json()),
        )
        return session(c, uid)


def identify(header):
    if not header.startswith("Bearer "):
        return None
    with db(False) as c:
        row = c.execute(
            "SELECT uid FROM sessions WHERE hash=? AND expires>?",
            (digest(header[7:]), time.time()),
        ).fetchone()
        return row[0] if row else None


def state(uid, dialog=None, *, retire=None):
    with db(dialog is not None) as c:
        if dialog is not None:
            if retire:
                # Never retire a newer preview created by a different client.
                current = c.execute("SELECT preview FROM users WHERE id=?", (uid,)).fetchone()[0]
                if current and json.loads(current)["confirmation_id"] == retire:
                    c.execute("UPDATE users SET preview=NULL WHERE id=?", (uid,))
            c.execute("UPDATE users SET dialog=? WHERE id=?", (json.dumps(dialog), uid))
        return tuple(json.loads(x) for x in c.execute("SELECT profile,dialog FROM users WHERE id=?", (uid,)).fetchone())


def eta(p, d):
    r = R[d["restaurant_id"]]
    a, b = p.get("lat"), p.get("lng")
    if a is None or outside(p["city"], a, b):
        a, b = CENTERS[p["city"]]
    return d["prep_minutes"] + math.ceil(distance(a, b, r["lat"], r["lng"]) * 60 / 25)


def allowed(d, diet):
    return (
        diet == "nonveg"
        or (diet == "eggetarian" and d["veg_type"] != "nonveg")
        or (d["veg_type"] == "veg" and (diet != "jain" or d["jain_friendly"]))
    )


class Rule(ValueError):
    pass


def require(ok, msg):
    if not ok:
        raise Rule(msg)


def safe(p, d):
    r = R[d["restaurant_id"]]
    require(r["city"] == p["city"], "Outside delivery city")
    require(r["is_open"], "Restaurant closed")
    require(allowed(d, p["diet"]), "Diet conflict")
    require(not allergens(p["allergens"]).intersection(allergens(d["allergens"])), "Allergen conflict")


def summary(p, cart, limits):
    lines = []
    for i, q in cart.items():
        require(i in D and 1 <= q <= 99, "Invalid dish or quantity")
        d = D[i]
        safe(p, d)
        require(allowed(d, limits.get("diet") or "nonveg"), "Cart diet conflict")
        require(
            not allergens(limits.get("exclude_allergens", [])).intersection(allergens(d["allergens"])),
            "Cart allergen conflict",
        )
        require(
            eta(p, d) <= limits.get("max_eta", 10000),
            "Delivery exceeds cart time limit",
        )
        lines.append(
            dict(
                d,
                quantity=q,
                subtotal=d["price"] * q,
                eta=eta(p, d),
                restaurant=R[d["restaurant_id"]]["name"],
            )
        )
    require(len({d["restaurant_id"] for d in lines}) <= 1, "One restaurant per order")
    total = sum(d["subtotal"] for d in lines)
    require(total <= p["budget"], f"₹{total} exceeds profile budget ₹{p['budget']}")
    require(total <= limits.get("max_total", 100000), "Cart spending limit exceeded")
    return dict(
        items=lines,
        total=total,
        limits=limits,
        eta=max((d["eta"] for d in lines), default=0),
    )


STAGES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]


def order_status(receipt, created, cancelled):
    if cancelled:
        return "CANCELLED"
    now = time.time()
    arrival = created + delivery_seconds(receipt)
    if now >= arrival:
        return "DELIVERED"
    if now < created + 15:
        return "PLACED"
    if now < created + 30:
        return "ACCEPTED"
    # Preparation runs in parallel. Keep a final travel stage even at zero distance.
    ready = created + max(item["prep_minutes"] for item in receipt["items"]) * 60
    return "PREPARING" if now < min(ready, arrival - 1) else "OUT_FOR_DELIVERY"


def execute(uid, op, **a):
    try:
        with db(
            op
            not in {
                "view_cart",
                "track_order",
                "last_order",
                "search_restaurants",
                "get_menu",
            }
        ) as c:
            return {"ok": True, **run(c, uid, op, a)}
    except Rule as e:
        message = str(e)
        codes = {
            "Basket changed. Refresh and try again.": "STALE_CART",
            "Allergen conflict": "ALLERGEN",
            "Cart allergen conflict": "ALLERGEN",
            "Diet conflict": "DIET",
            "Cart diet conflict": "DIET",
            "Restaurant closed": "CLOSED",
            "Invalid or expired preview": "INVALID_PREVIEW",
            "Order unavailable": "ORDER_UNAVAILABLE",
            "One restaurant per order": "MIXED_RESTAURANTS",
            "Delivery exceeds cart time limit": "ETA",
            "Cart spending limit exceeded": "BUDGET",
            "Invalid dish or quantity": "INVALID_ITEM",
        }
        return dict(
            ok=False,
            error=message,
            error_code=("BUDGET" if "profile budget" in message else codes.get(message, "RULE_DENIED")),
        )


def run(c, u, op, a):
    raw, basket, pending, policy = c.execute(
        "SELECT profile,cart,preview,limits FROM users WHERE id=?", (u,)
    ).fetchone()
    p, cart = json.loads(raw), json.loads(basket)
    limits = json.loads(policy)
    if op in ("search_restaurants", "get_menu"):
        results = []
        rid = a.get("restaurant_id")
        require(not rid or rid in R, "Unknown restaurant")
        avoid = allergens(a.get("exclude_allergens", []))
        require(avoid <= ALL, "Unsupported allergen")
        for k, r in R.items():
            if rid and rid != k:
                continue
            if not r["is_open"] or r["city"] != p["city"] or r["rating"] < a.get("min_rating", 0):
                continue
            if a.get("cuisine", "").lower() not in r["cuisine"].lower():
                continue
            matches = []
            for d in MENUS[k]:
                try:
                    safe(p, d)
                except Rule:
                    continue
                if not allowed(d, a.get("diet") or "nonveg") or avoid.intersection(allergens(d["allergens"])):
                    continue
                if d["price"] > min(p["budget"], a.get("max_price", 100000)) or not a.get("min_spice", 1) <= d[
                    "spice_level"
                ] <= a.get("max_spice", 5):
                    continue
                if not all(t in d["name"].lower() for t in a.get("query", "").lower().split()):
                    continue
                minutes = eta(p, d)
                if minutes <= a.get("max_eta", 10000):
                    matches.append(dict(d, eta=minutes))
            if matches:
                matches.sort(key=lambda d: (-d["rating"], d["eta"], d["price"]))
                results.append(
                    dict(
                        r,
                        dishes=(matches if op == "get_menu" else matches[: a.get("limit_per_restaurant", 3)]),
                    )
                )
        return dict(restaurants=sorted(results, key=lambda r: -r["rating"]))
    if op == "revise_cart":
        require(a["expected"] == cart, "Basket changed. Refresh and try again.")
        desired = a["desired"]
        policy = tighten(limits, a.get("limits")) if desired else {}
        info = summary(p, desired, policy)
        c.execute("DELETE FROM invites WHERE owner=?", (u,))
        c.execute(
            "UPDATE users SET cart=?,limits=?,preview=NULL,dialog='{}' WHERE id=?",
            (json.dumps(desired), json.dumps(policy), u),
        )
        return info
    if op in {"clear_cart", "preview_order", "edit_cart"}:
        c.execute("DELETE FROM invites WHERE owner=?", (u,))
    if op == "clear_cart":
        c.execute(
            "UPDATE users SET cart='{}',preview=NULL,limits='{}',dialog='{}' WHERE id=?",
            (u,),
        )
        return summary(p, {}, {})
    if op == "view_cart":
        return summary(p, cart, limits)
    if op in ("add_to_cart", "edit_cart"):
        i, q = a["dish_id"], a["quantity"]
        if op == "edit_cart":
            require(i in cart, "Item missing")
            del cart[i]
            i = a.get("replacement_id") or i
        if q:
            cart[i] = cart.get(i, 0) + q
        limits = tighten(limits, a.get("limits")) if cart else {}
        info = summary(p, cart, limits)
        c.execute(
            "UPDATE users SET cart=?,limits=?,preview=NULL,dialog='{}' WHERE id=?",
            (json.dumps(cart), json.dumps(limits), u),
        )
        return info
    if op in ("place_order", "preview_order"):
        require(cart, "Empty cart")
        info = summary(p, cart, limits)
        if op == "preview_order":
            if a.get("expected") is not None:
                require(a["expected"] == cart, "Basket changed. Refresh and try again.")
            info.update(
                confirmation_id=key(),
                expires_at=time.time() + 300,
                extra_confirmation=info["total"] > 2000,
            )
            c.execute("UPDATE users SET preview=? WHERE id=?", (json.dumps(info), u))
            return info
        prev = json.loads(pending or "{}")
        require(
            prev.get("confirmation_id") == a["confirmation_id"]
            and prev["expires_at"] > time.time()
            and all(prev[k] == v for k, v in info.items()),
            "Invalid or expired preview",
        )
        if prev["extra_confirmation"]:
            prev.update(extra_confirmation=False, confirmation_id=key())
            c.execute("UPDATE users SET preview=? WHERE id=?", (json.dumps(prev), u))
            return dict(prev, needs_second_yes=True)
        oid = key()
        stamp = time.time()
        c.execute(
            "INSERT INTO orders VALUES(?,?,?,?,0)",
            (oid, u, json.dumps(info), stamp),
        )
        order_mail.enqueue(c, u, oid, stamp, delivery_seconds(info))
        c.execute(
            "UPDATE users SET cart='{}',limits='{}',dialog='{}',preview=NULL WHERE id=?",
            (u,),
        )
        return dict(info, order_id=oid, status="PLACED")
    require(op in ("track_order", "cancel_order", "last_order"), "Unknown action")
    if op == "last_order":
        row = c.execute(
            "SELECT id,receipt,created,cancelled FROM orders WHERE uid=? AND cancelled=0 ORDER BY created DESC LIMIT 1",
            (u,),
        ).fetchone()
    else:
        row = c.execute(
            "SELECT id,receipt,created,cancelled FROM orders WHERE uid=? AND id=?",
            (u, a["order_id"]),
        ).fetchone()
    require(row, "Order unavailable")
    oid, receipt, stamp, cancelled = row
    info = json.loads(receipt)
    status = order_status(info, stamp, cancelled)
    if op == "cancel_order":
        require(status in STAGES[:2], "Cancellation window closed")
        c.execute("UPDATE orders SET cancelled=1 WHERE id=? AND uid=?", (oid, u))
        order_mail.enqueue_cancellation(c, u, oid)
        status = "CANCELLED"
    return dict(info, order_id=oid, status=status)


def history(uid):
    with db(False) as c:
        rows = c.execute(
            "SELECT id,receipt,created,cancelled FROM orders WHERE uid=? ORDER BY created DESC LIMIT 8",
            (uid,),
        ).fetchall()
    orders = []
    for oid, raw, stamp, cancelled in rows:
        info = json.loads(raw)
        orders.append(dict(info, order_id=oid, created=stamp, status=order_status(info, stamp, cancelled)))
    return orders
