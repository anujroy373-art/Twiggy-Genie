"""Transport adapters. Both REST and MCP use the very same typed functions."""

import asyncio
import hashlib
import hmac
import json
import os
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Body, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from jsonschema import Draft202012Validator
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

import commerce as shop
import order_mail
from agent import turn

origin = (os.getenv("PUBLIC_ORIGIN") or os.getenv("RENDER_EXTERNAL_URL") or "http://127.0.0.1:8000").rstrip("/")
origins = [origin, "http://localhost:*", "http://127.0.0.1:*"]


class CommerceMCP(FastMCP):
    """Check the advertised JSON schema before SDK argument coercion."""

    async def list_tools(self):
        tools = await super().list_tools()
        for tool in tools:
            tool.inputSchema["additionalProperties"] = False
        return tools

    async def call_tool(self, name, arguments):
        if not hasattr(self, "_schemas"):
            self._schemas = {t.name: Draft202012Validator(t.inputSchema) for t in await self.list_tools()}
        schema = self._schemas.get(name)
        if schema is None:
            raise ValueError("Unknown commerce tool. Request tools/list.")
        if not isinstance(arguments, dict):
            raise ValueError("Tool arguments must be a JSON object.")
        error = next(schema.iter_errors(arguments), None)
        if error:
            # Never echo user-supplied values, tokens or entire inputs into the model trace.
            field = next(iter(error.path), "arguments")
            raise ValueError(f"Invalid {field} for {name} ({error.validator}). Check tools/list and retry.")
        return await super().call_tool(name, arguments)


mcp = CommerceMCP(
    "Twiggy Genie",
    instructions="Read view_cart before edits. Pass stricter dietary, total and time limits with cart changes. Show the exact preview, then wait for the customer’s explicit yes. A high-value receipt requires a new approval. Never retry a write blindly.",
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        allowed_hosts=["localhost:*", "127.0.0.1:*", origin.split("//")[-1]],
        allowed_origins=origins,
    ),
)
transport = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(app):
    async with mcp.session_manager.run():
        order_mail.configure_hosted(shop)
        job = asyncio.create_task(order_mail.worker(shop.db)) if order_mail.enabled() else None
        try:
            yield
        finally:
            if job:
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)


app = FastAPI(lifespan=lifespan)
quick = os.getenv("QUICK_TUNNEL") == "1"
demo = os.getenv("DEMO_SERVER") == "1"
# Limit expensive public-demo operations in this single-process deployment.
from collections import deque
from time import monotonic

windows = {"chat": (deque(), 180), "accounts": (deque(), 120)}
slots = asyncio.Semaphore(2)


def overloaded(name):
    hits, cap = windows[name]
    now = monotonic()
    while hits and hits[0] <= now - 60:
        hits.popleft()
    if len(hits) >= cap:
        return True
    hits.append(now)
    return False


user = ContextVar("user")


class Invitation(BaseModel):
    code: str = Field(min_length=30, max_length=64)


class Contribution(Invitation):
    dish_id: str
    quantity: int = Field(ge=1, le=10)


def group_routes(user):
    api = APIRouter(prefix="/api/group")

    @api.post("/invite")
    def invite():
        code = shop.key()
        with shop.db() as c:
            u = user.get()
            basket = shop.run(c, u, "view_cart", {})
            if not basket["items"]:
                raise HTTPException(409, "Start a cart first.")
            c.execute(
                "INSERT INTO invites VALUES(?,?,?,?) ON CONFLICT(owner) DO UPDATE SET "
                "hash=excluded.hash,expires=excluded.expires,rid=excluded.rid",
                (
                    u,
                    shop.digest(code),
                    time.time() + 900,
                    basket["items"][0]["restaurant_id"],
                ),
            )
            c.execute("UPDATE users SET preview=NULL, dialog='{}' WHERE id=?", (u,))
        return dict(code=code)

    @api.post("/close")
    def close():
        with shop.db() as c:
            c.execute("DELETE FROM invites WHERE owner=?", (user.get(),))
        return dict(ok=True)

    def active(c, code):
        row = c.execute(
            "SELECT owner,rid FROM invites WHERE hash=? AND expires>?",
            (shop.digest(code), time.time()),
        ).fetchone()
        if not row:
            raise HTTPException(410, "Invite closed or expired.")
        u, rid = row
        if u == user.get():
            raise HTTPException(409, "Use a different account to join this cart.")
        p = json.loads(c.execute("SELECT profile FROM users WHERE id=?", (user.get(),)).fetchone()[0])
        owner = json.loads(c.execute("SELECT profile FROM users WHERE id=?", (u,)).fetchone()[0])
        if p["city"] != owner["city"]:
            raise HTTPException(409, "Choose a profile in the same city.")
        return u, p, rid

    @api.post("/menu")
    def menu(inv: Invitation):
        with shop.db(False) as c:
            u, p, rid = active(c, inv.code)
            basket = shop.run(c, u, "view_cart", {})
            limits = basket["limits"]
            owner = json.loads(c.execute("SELECT profile FROM users WHERE id=?", (u,)).fetchone()[0])
            left = min(owner["budget"], limits.get("max_total", 100000)) - basket["total"]
            menu = shop.run(c, u, "get_menu", dict(restaurant_id=rid, max_price=left, **limits))
            choices = []
            for r in menu["restaurants"]:
                for d in r["dishes"]:
                    try:
                        shop.safe(p, d)
                    except shop.Rule:
                        continue
                    if d["price"] <= p["budget"]:
                        choices.append(d)
            return dict(restaurant=shop.R[rid]["name"], choices=choices)

    @api.post("/add")
    def contribute(item: Contribution):
        try:
            with shop.db() as c:
                u, p, rid = active(c, item.code)
                d = shop.D.get(item.dish_id)
                shop.require(d and d["restaurant_id"] == rid, "Choose from this restaurant.")
                shop.safe(p, d)
                shop.require(
                    item.quantity * d["price"] <= p["budget"],
                    "Contribution exceeds guest budget",
                )
                shop.run(
                    c,
                    u,
                    "add_to_cart",
                    dict(dish_id=item.dish_id, quantity=item.quantity),
                )
                return {"ok": True}
        except shop.Rule as e:
            raise HTTPException(409, "Item conflicts with this cart or your profile.") from e

    return api


app.include_router(group_routes(user))


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    return JSONResponse(
        {"detail": [{"msg": str(error["msg"])[:200], "loc": error["loc"]} for error in exc.errors()]},
        422,
    )


@app.middleware("http")
async def auth(request: Request, call_next):
    if demo:
        path = request.url.path.rstrip("/")
        if request.headers.get("origin") not in (None, origin) and path != "/mcp":
            return JSONResponse({"error": "Origin denied"}, 403)
        if (
            request.method == "POST"
            and path in ("/api/login", "/api/signup", "/api/eval/token")
            and overloaded("accounts")
        ):
            return JSONResponse({"error": "Demo busy. Try again in a minute."}, 429)
    if request.url.path.startswith(
        (
            "/mcp",
            "/api/commerce",
            "/api/chat",
            "/api/profile",
            "/api/events",
            "/api/history",
            "/api/logout",
            "/api/group",
        )
    ):
        uid = shop.identify(request.headers.get("authorization", ""))
        if not uid:
            return JSONResponse(
                {"error": "Bearer token required"},
                401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        if quick and request.url.path.rstrip("/") == "/mcp" and request.method == "GET":
            return JSONResponse({"error": "Use MCP POST"}, 405, headers={"Allow": "POST"})
        if demo and path == "/api/chat" and (slots.locked() or overloaded("chat")):
            return JSONResponse({"error": "Demo busy. Try again shortly."}, 429)
        tag = user.set(uid)
        try:
            return await call_next(request)
        finally:
            user.reset(tag)
    return await call_next(request)


@app.get("/")
def home():
    return FileResponse(Path(__file__).with_name("index.html"), headers={"Cache-Control": "no-store"})


@app.post("/api/eval/token")
def token(p: shop.Profile):
    return shop.create(p)


class Login(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=10, max_length=128)


class Signup(Login):
    profile: shop.Profile


def password_hash(p, s):
    return hashlib.scrypt(p.encode(), salt=s, n=2**15, r=8, p=3, maxmem=67108864).hex()


@app.post("/api/signup")
def signup(a: Signup):
    s = os.urandom(16)
    try:
        return shop.create(
            a.profile,
            a.email.lower().strip(),
            s.hex() + ":" + password_hash(a.password, s),
        )
    except shop.IntegrityError:
        raise HTTPException(409, "Email already used")


@app.post("/api/login")
def login(a: Login):
    with shop.db() as c:
        row = c.execute("SELECT id,password FROM users WHERE email=?", (a.email.lower().strip(),)).fetchone()
    salt, expected = row[1].split(":") if row else ("00" * 16, "")
    if not hmac.compare_digest(password_hash(a.password, bytes.fromhex(salt)), expected):
        raise HTTPException(401, "Invalid credentials")
    with shop.db() as c:
        return shop.session(c, row[0])


@app.get("/api/profile")
def profile():
    uid = user.get()
    p = shop.state(uid)[0]
    with shop.db(False) as c:
        email = c.execute("SELECT email FROM users WHERE id=?", (uid,)).fetchone()[0]
    return dict(
        p,
        email=email,
        order_email=order_mail.enabled() and order_mail.permitted(email),
        location_fallback=shop.outside(p["city"], p["lat"], p["lng"]),
    )


@app.post("/api/profile")
def update_profile(profile: shop.Profile):
    with shop.db() as c:
        uid = user.get()
        row = c.execute("SELECT cart FROM users WHERE id=?", (uid,)).fetchone()
        if json.loads(row[0]):
            raise HTTPException(409, "Clear the current basket before changing your profile.")
        c.execute(
            "UPDATE users SET profile=?,preview=NULL,dialog='{}',limits='{}' WHERE id=?",
            (profile.model_dump_json(), uid),
        )
        c.execute("DELETE FROM invites WHERE owner=?", (uid,))
    return {"ok": True}


@app.get("/health")
def health():
    if shop.pool is not None:
        with shop.db(False) as c:
            c.execute("SELECT 1").fetchone()
    return {
        "orchestration": "langgraph",
        "storage": "postgresql" if shop.pool is not None else "sqlite",
        "tracking": "poll" if quick else "sse",
        "provider": os.getenv("GENIE_PROVIDER") if os.getenv("MODEL_URL") else None,
        "restaurants": len(shop.R),
        "dishes": len(shop.D),
        "model": os.getenv("MODEL_NAME") if os.getenv("MODEL_URL") else None,
        "planner": "model" if os.getenv("MODEL_URL") else "local",
    }


@app.get("/api/history")
def history():
    uid = user.get()
    orders = shop.history(uid)
    with shop.db(False) as c:
        for order in orders:
            order["notifications"] = dict(
                c.execute("SELECT event,state FROM mail_queue WHERE oid=?", (order["order_id"],))
            )
    return orders


@app.post("/api/logout")
def logout(request: Request):
    with shop.db() as c:
        c.execute(
            "DELETE FROM sessions WHERE hash=?",
            (shop.digest(request.headers["authorization"][7:]),),
        )
    return {"ok": True}


class Dish(BaseModel):
    id: str
    restaurant_id: str
    name: str
    veg_type: str
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: int
    rating: float
    prep_minutes: int
    eta: int


class Line(Dish):
    quantity: int
    subtotal: int
    restaurant: str


class Restaurant(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    rating: float
    is_open: bool
    dishes: list[Dish]


class Result(BaseModel):
    ok: bool
    error: str | None = None
    error_code: str | None = None
    restaurants: list[Restaurant] | None = None
    items: list[Line] | None = None
    limits: shop.Limits | None = None
    total: int | None = None
    eta: int | None = None
    confirmation_id: str | None = None
    expires_at: float | None = None
    extra_confirmation: bool = False
    needs_second_yes: bool = False
    order_id: str | None = None
    status: str | None = None


def tool(fn):
    name = fn.__name__
    read = name in {
        "view_cart",
        "search_restaurants",
        "get_menu",
        "last_order",
        "track_order",
    }
    mcp.tool(
        annotations=ToolAnnotations(
            title=name.replace("_", " ").title(),
            readOnlyHint=read,
            destructiveHint=not read,
            idempotentHint=read,
            openWorldHint=False,
        )
    )(fn)
    app.post("/api/commerce/" + fn.__name__)(fn)
    return fn


def invoke(name, args):
    uid = user.get(None)
    if not uid:
        return Result(ok=False, error_code="UNAUTHORIZED", error="Bearer token required")
    return Result(**shop.execute(uid, name, **args))


@tool
def search_restaurants(
    query: str = "",
    cuisine: str = "",
    diet: shop.Diet | None = None,
    max_price: Annotated[int, Field(ge=0, le=100000)] = 100000,
    min_rating: Annotated[float, Field(ge=0, le=5)] = 0,
    max_eta: Annotated[int, Field(ge=1, le=10000)] = 10000,
    min_spice: Annotated[int, Field(ge=1, le=5)] = 1,
    max_spice: Annotated[int, Field(ge=1, le=5)] = 5,
    exclude_allergens: list[str] = [],
    restaurant_id: str = "",
    limit_per_restaurant: Annotated[int, Field(ge=1, le=25)] = 3,
) -> Result:
    """Open restaurants delivering to your city. Defaults to three matches each. Query is dish keywords, max_price per serving in INR, max_eta minutes. Profile constraints always apply."""
    if min_spice > max_spice:
        return Result(ok=False, error_code="INVALID_RANGE", error="Minimum spice exceeds maximum.")
    return invoke("search_restaurants", locals())


@tool
def get_menu(restaurant_id: str) -> Result:
    """All available profile-compatible dishes within the default budget at this restaurant."""
    return invoke("get_menu", locals())


@tool
def add_to_cart(
    dish_id: str,
    quantity: Annotated[int, Field(ge=1, le=99)] = 1,
    limits: shop.Limits | None = None,
) -> Result:
    """Add servings. Pass stricter request limits (max_total, max_eta, diet, exclude_allergens) to bind them to the whole cart until cleared."""
    return invoke("add_to_cart", locals())


@tool
def edit_cart(dish_id: str, quantity: Annotated[int, Field(ge=0, le=99)], replacement_id: str = "") -> Result:
    """Set quantity, remove with zero or replace an existing line atomically."""
    return invoke("edit_cart", locals())


Quantities = Annotated[dict[str, Annotated[int, Field(strict=True, ge=1, le=99)]], Field(max_length=25)]


@tool
def revise_cart(expected: Quantities, desired: Quantities, limits: shop.Limits | None = None) -> Result:
    """Atomically update the whole basket. Both maps use dish IDs as keys and quantities as values. expected must match view_cart. Pass the full desired basket. A stale or invalid change leaves everything untouched. Preview again after success."""
    return invoke("revise_cart", locals())


@tool
def clear_cart() -> Result:
    """Remove every line and invalidate all previous checkout approvals."""
    return invoke("clear_cart", {})


@tool
def view_cart() -> Result:
    """Current basket, rupee total and ETA."""
    return invoke("view_cart", {})


@tool
def preview_order(expected: Annotated[Quantities | None, Body(embed=True)] = None) -> Result:
    """Preview before checkout. Pass the latest dish ID to quantity map as expected to reject concurrent edits. Show every item, ETA and total. Wait for explicit approval within five minutes."""
    return invoke("preview_order", {"expected": expected})


@tool
def place_order(confirmation_id: str) -> Result:
    """Use only the latest unexpired confirmation_id after explicit consent. Above INR 2000, needs_second_yes returns a new ID. Stop and ask again for the exact amount. Never automatically retry."""
    return invoke("place_order", locals())


@tool
def track_order(order_id: str) -> Result:
    """Read your order status."""
    return invoke("track_order", locals())


@tool
def cancel_order(order_id: str) -> Result:
    """Cancel your placed or accepted order."""
    return invoke("cancel_order", locals())


@tool
def last_order() -> Result:
    """Recall the latest non-cancelled order."""
    return invoke("last_order", {})


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=600)


locks = [asyncio.Lock() for _ in range(64)]


@app.post("/api/chat")
async def chat(a: Message, request: Request):
    uid = user.get()
    header = request.headers["authorization"]

    async def events():
        async with locks[hash(uid) % 64]:
            q = asyncio.Queue()

            async def worker():
                try:
                    if demo:
                        async with slots:
                            result = await turn(uid, header, a.text, q.put_nowait)
                    else:
                        result = await turn(uid, header, a.text, q.put_nowait)
                    for word in result["message"].split():
                        await q.put({"word": word + " "})
                        await asyncio.sleep(float(os.getenv("WORD_DELAY", "0.018")))
                    await q.put(result)
                except Exception:
                    import logging

                    logging.getLogger("twiggy").warning("Chat turn failed. Inspect service health.")
                    await q.put(
                        dict(
                            kind="error",
                            message="Tool connection failed. Check the cart before retrying.",
                        )
                    )
                finally:
                    await q.put(None)

            job = asyncio.create_task(worker())
            try:
                while (event := await q.get()) is not None:
                    yield json.dumps(event) + "\n"
            finally:
                if not job.done():
                    job.cancel()
                await asyncio.gather(job, return_exceptions=True)

    return StreamingResponse(events(), media_type="application/x-ndjson", headers={"X-Accel-Buffering": "no"})


@app.get("/api/events/{order_id}")
async def events(order_id: str):
    uid = user.get()

    async def stream():
        last = None
        while True:
            r = shop.execute(uid, "track_order", order_id=order_id)
            status = r.get("status", "Unavailable")
            if status != last:
                yield f"data: {status}\n\n"
            if status in ("DELIVERED", "CANCELLED", "Unavailable"):
                break
            last = status
            await asyncio.sleep(1)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})


from fastapi.staticfiles import StaticFiles

app.mount("/assets", StaticFiles(directory=Path(__file__).with_name("assets")), name="assets")
app.mount("/", transport)
