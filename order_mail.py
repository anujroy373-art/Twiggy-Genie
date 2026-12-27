"""Gmail delivery for approved demo accounts. Never accept recipients from a chat or tool."""

import asyncio
import base64
import json
import logging
import os
import re
import smtplib
import ssl
import subprocess
import sys
import time
from email.message import EmailMessage
from pathlib import Path

DAY = 86400
oauth_send = None


# Render demo: a single Google-authorized owner. No SMTP or arbitrary recipients.
_hosted = None
TOKEN_URL = "https://oauth2.googleapis.com/token"
IDENTITY = "https://openidconnect.googleapis.com/v1/userinfo"


def configure_hosted(shop):
    global _hosted
    _hosted = None
    raw = os.getenv("TWIGGY_GMAIL")
    if os.getenv("DEMO_SERVER") != "1" or not raw:
        return
    try:
        cfg = json.loads(raw)
        address = cfg["email"]
        if not re.fullmatch(r"[a-z0-9._+-]+@gmail\.com", address):
            raise ValueError
        if not re.fullmatch(r"[0-9a-f]{32}:[0-9a-f]{128}", cfg["login"]):
            raise ValueError
        if not all(isinstance(cfg[k], str) and cfg[k].strip() for k in
                   ("client_id", "client_secret", "refresh_token")):
            raise ValueError
        # Reserve the owner before accepting public registrations, including after a cold start.
        with shop.db() as c:
            row = c.execute("SELECT password FROM users WHERE email=?", (address,)).fetchone()
            if row is None:
                profile = shop.Profile(city="Bengaluru", diet="veg", allergens=["peanut"], budget=500)
                c.execute("INSERT INTO users(id,email,password,profile) VALUES(?,?,?,?)",
                          (shop.key(), address, cfg["login"], profile.model_dump_json()))
            elif row[0] != cfg["login"]:
                raise ValueError
        _hosted = cfg
        logging.getLogger("uvicorn.error").info("Hosted Gmail configured for one demo account")
    except (ValueError, KeyError, TypeError):
        logging.warning("Hosted Gmail disabled: invalid TWIGGY_GMAIL or existing account conflict")


def hosted_send(m):
    import httpx

    cfg = _hosted
    if not cfg or m.get_all("To") != [cfg["email"]] or m.get_all("From") != [cfg["email"]] or m.get_all("Cc") or m.get_all("Bcc"):
        raise ValueError("Self-delivery only")
    with httpx.Client(timeout=15, follow_redirects=False) as client:
        data = {k: cfg[k] for k in ("client_id", "client_secret", "refresh_token")}
        token = client.post(TOKEN_URL, data=dict(data, grant_type="refresh_token")).raise_for_status().json()
        headers = {"Authorization": "Bearer " + token["access_token"]}
        identity = client.get(IDENTITY, headers=headers).raise_for_status().json()
        if identity.get("email_verified") is not True or identity.get("email", "").lower() != cfg["email"]:
            raise ValueError("Google account mismatch")
        payload = {"raw": base64.urlsafe_b64encode(m.as_bytes()).decode("ascii")}
        if not client.post(ENDPOINT, headers=headers, json=payload).raise_for_status().json().get("id"):
            raise RuntimeError("Gmail did not acknowledge the message")


def setup_hosted():
    """Run on the owner's PC only. No Render API key or Google password needed."""
    import getpass
    import hashlib

    if os.getenv("RENDER") or not sys.stdin.isatty():
        raise SystemExit("Run this locally in an interactive Windows CMD.")
    address = input("Gmail address for your private Twiggy demo login: ").strip().lower()
    if not re.fullmatch(r"[a-z0-9._+-]+@gmail\.com", address):
        raise SystemExit("Enter one Gmail address.")
    password = getpass.getpass("Choose a new Twiggy-only password (10-128 characters, never your Google password): ")
    if not 10 <= len(password) <= 128 or password != getpass.getpass("Repeat your Twiggy password: "):
        raise SystemExit("Invalid or mismatched Twiggy passwords.")
    print("Authorize this Google account for email identity and sending. The Render secret grants ongoing Gmail send access.")
    try:
        creds = authorize(address, hosted=True)
        if not creds.refresh_token:
            raise ValueError
        with make_session(creds) as session:
            result = session.get(IDENTITY, timeout=15, allow_redirects=False)
            result.raise_for_status()
            identity = result.json()
        if identity.get("email_verified") is not True or identity["email"].lower() != address:
            raise ValueError
        if creds.granted_scopes and SCOPE not in creds.granted_scopes:
            raise ValueError
        salt = os.urandom(16)
        digest = hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=67108864)
        secret = dict(email=address, login=salt.hex()+":"+digest.hex(), client_id=creds.client_id,
                      client_secret=creds.client_secret, refresh_token=creds.refresh_token)
        path = Path.home() / ".twiggy" / "render-gmail.json"
        with open(path, "w", encoding="utf-8", opener=lambda name, flags: os.open(name, flags, 0o600)) as f:
            json.dump(secret, f, separators=(",", ":"))
    except Exception as exc:
        raise SystemExit("Gmail setup failed (" + type(exc).__name__ + "). Check the account and grant both scopes.") from None
    print("Paste the full private file into Render as TWIGGY_GMAIL, then delete the local generated file.")
    print("Never share it, commit it or show it on screen during a demo.", path)
    if os.name == "nt":
        subprocess.Popen(["notepad.exe", str(path)])


def enabled():
    if os.getenv("DEMO_SERVER") == "1":
        return _hosted is not None
    return oauth_send is not None or all(
        os.getenv(k) for k in ("TWIGGY_SENDER", "TWIGGY_APP_PASSWORD", "TWIGGY_RECIPIENTS")
    )


def permitted(address):
    if os.getenv("DEMO_SERVER") == "1":
        return bool(_hosted and address == _hosted["email"])
    return bool(
        address
        and re.fullmatch(r"[a-z0-9._+-]+@gmail\.com", address)
        and address in {x.strip().lower() for x in os.getenv("TWIGGY_RECIPIENTS", "").split(",")}
    )


def enqueue(c, uid, oid, stamp, delivery_seconds):
    if not enabled():
        return
    address = c.execute("SELECT email FROM users WHERE id=?", (uid,)).fetchone()[0]
    if permitted(address):
        c.executemany(
            "INSERT INTO mail_queue(oid,event,due) VALUES(?,?,?) ON CONFLICT(oid,event) DO NOTHING",
            [(oid, "PLACED", stamp), (oid, "DELIVERED", stamp + delivery_seconds)],
        )


def enqueue_cancellation(c, uid, oid):
    """Commit the receipt cancellation and notification changes together."""
    c.execute(
        """UPDATE mail_queue SET state='skipped'
           WHERE oid=? AND event IN ('PLACED','DELIVERED') AND state='pending'""",
        (oid,),
    )
    if enabled() and permitted(c.execute("SELECT email FROM users WHERE id=?", (uid,)).fetchone()[0]):
        c.execute(
            "INSERT INTO mail_queue(oid,event,due) VALUES(?, 'CANCELLED', ?) ON CONFLICT(oid,event) DO NOTHING",
            (oid, time.time()),
        )


def message(address, oid, event, receipt):
    ref = oid[:8]
    title, description = {
        "PLACED": ("Order placed", "was placed."),
        "DELIVERED": ("Your order has arrived", "has been delivered."),
        "CANCELLED": ("Order cancelled", "was cancelled. No delivery will be made."),
    }[event]
    items = receipt["items"]
    lines = "\n".join(f"{i['quantity']} × {i['name']} — ₹{i['subtotal']}" for i in items)
    body = f"Your simulated order from {items[0]['restaurant']} {description}"
    m = EmailMessage()
    m["From"] = _hosted["email"] if _hosted else os.environ["TWIGGY_SENDER"]
    m["To"] = address
    m["Subject"] = f"Twiggy demo | {title} | #{ref}"
    m["Message-ID"] = f"<twiggy.{oid}.{event}@{m['From'].split('@')[-1]}>"
    m.set_content(
        f"{body}\n\nOrder #{ref}\n{lines}\nTotal ₹{receipt['total']}\n\nDemo only. No real payment or delivery.\n"
    )
    return m


def send(m):
    if os.getenv("DEMO_SERVER") == "1":
        return hosted_send(m)
    if oauth_send is not None:
        return oauth_send(m)
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=12) as client:
        client.login(os.environ["TWIGGY_SENDER"], os.environ["TWIGGY_APP_PASSWORD"])
        client.send_message(m)


def mail_error(exc):
    """Report Google error codes without printing mail, headers or credentials."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if not isinstance(status, int):
        return type(exc).__name__
    try:
        error = response.json().get("error", {})
    except (ValueError, AttributeError, TypeError):
        error = {}
    if not isinstance(error, dict):
        error = {}
    codes = []
    for field in ("details", "errors"):
        entries = error.get(field)
        if isinstance(entries, list):
            codes.extend(row.get("reason") for row in entries if isinstance(row, dict))
    codes.append(error.get("status"))
    labels = dict.fromkeys(
        code for code in codes if isinstance(code, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,60}", code)
    )
    detail = f"Gmail HTTP {status}"
    if labels:
        detail += " / " + " / ".join(labels)
    if "SERVICE_DISABLED" in labels or "accessNotConfigured" in labels:
        hint = "Enable Gmail API in the Google Cloud project that issued client.json."
    elif "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in labels or "insufficientPermissions" in labels:
        hint = "Reauthorize the same Gmail account and grant gmail.send."
    elif status == 401:
        hint = "Restart Gmail mode and sign in again."
    elif status == 429 or any("limit" in key.lower() or "quota" in key.lower() for key in labels):
        hint = "Check Gmail sending limits and API quota before retrying."
    elif status == 403:
        hint = "Check Gmail API access, OAuth permissions and account restrictions."
    elif status >= 500:
        hint = "Try again later."
    else:
        hint = "Check the Gmail account and request configuration."
    return f"{detail}. {hint}"


def tick(db):
    now = time.time()
    with db() as c:
        row = c.execute(
            """SELECT q.oid,q.event,q.attempts,u.email,o.receipt,o.cancelled,o.created
        FROM mail_queue q JOIN orders o ON o.id=q.oid JOIN users u ON u.id=o.uid
        WHERE q.state='pending' AND q.due<=? AND
        (q.event!='DELIVERED' OR NOT EXISTS(SELECT 1 FROM mail_queue p WHERE p.oid=q.oid AND p.event='PLACED' AND p.state='pending'))
        ORDER BY (q.event='CANCELLED') DESC, q.due LIMIT 1""",
            (now,),
        ).fetchone()
        if not row:
            return
        oid, event, tries, email, raw, cancelled, created = row
        key = (oid, event)
        if bool(cancelled) != (event == "CANCELLED") or not permitted(email) or now - created > DAY:
            c.execute("UPDATE mail_queue SET state='skipped' WHERE oid=? AND event=?", key)
            return
        c.execute(
            "UPDATE mail_queue SET due=?, attempts=attempts+1 WHERE oid=? AND event=?",
            (now + 120, *key),
        )
    state = "sent"
    try:
        send(message(email, oid, event, json.loads(raw)))
        logging.getLogger("uvicorn.error").info("Gmail accepted Twiggy %s #%s", event, oid[:8])
    except Exception as exc:
        state = "failed" if tries >= 2 else "pending"
        logging.warning("Twiggy %s email %s (attempt %d/3) | %s", event, state, tries + 1, mail_error(exc))
    with db() as c:
        c.execute(
            """UPDATE mail_queue SET state=?,due=? WHERE oid=? AND event=?
               AND (state='pending' OR ?='sent')""",
            (state, time.time() + 10 * (tries + 1), *key, state),
        )


async def worker(db):
    while True:
        try:
            await asyncio.to_thread(tick, db)
        except Exception as exc:
            logging.warning("Twiggy email worker %s", type(exc).__name__)
        await asyncio.sleep(1)


SCOPE = "https://www.googleapis.com/auth/gmail.send"
ENDPOINT = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"


def authorize(address, hosted=False):
    from google_auth_oauthlib.flow import InstalledAppFlow

    path = Path.home() / ".twiggy" / "client.json"
    if not path.is_file():
        raise SystemExit(f"Save your own Google Desktop app OAuth JSON at {path}. See README.md.")
    settings = json.loads(path.read_text(encoding="utf-8"))["installed"]
    config = {
        "installed": {
            "client_id": settings["client_id"],
            "client_secret": settings["client_secret"],
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://127.0.0.1"],
        }
    }
    scopes = [SCOPE, "openid", "https://www.googleapis.com/auth/userinfo.email"] if hosted else [SCOPE]
    flow = InstalledAppFlow.from_client_config(config, scopes=scopes, autogenerate_code_verifier=True)
    return flow.run_local_server(
        host="127.0.0.1",
        port=0,
        prompt="consent",
        access_type="offline",
        authorization_prompt_message="Authorize Twiggy in your default browser.",
        login_hint=address,
        timeout_seconds=180,
    )


def make_session(credentials):
    from google.auth.transport.requests import AuthorizedSession

    return AuthorizedSession(credentials)


def deliver(credentials, message):
    target = os.environ["TWIGGY_SENDER"]
    if (
        str(message["To"]) != target
        or str(message["From"]) != target
        or message.get_all("Bcc")
        or message.get_all("Cc")
    ):
        raise ValueError("Self-delivery only")
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")
    with make_session(credentials) as session:
        result = session.post(ENDPOINT, json={"raw": raw}, timeout=18, allow_redirects=False)
        result.raise_for_status()
        if not result.json().get("id"):
            raise RuntimeError("Gmail did not acknowledge the message")


def gmail_api():
    global oauth_send
    from_email = input("Your Gmail and signed-in Twiggy email (same address): ").lower().strip()
    if not re.fullmatch(r"[a-z0-9._+-]+@gmail[.]com", from_email):
        raise SystemExit("Enter one Gmail address.")
    test = "--test" in sys.argv
    if not test:
        import launch

        if input("Use local Qwen? [Y/n] ").strip().lower() != "n":
            os.environ["GENIE_PROVIDER"] = "ollama"
            launch.configure()
            subprocess.run([sys.executable, "launch.py", "validate"], check=True)
        else:
            for key in ("MODEL_URL", "MODEL_KEY", "MODEL_NAME", "MODEL_PROTOCOL"):
                os.environ.pop(key, None)
    print("Use the same Google account in the browser. Send-only access lasts for this run.")
    try:
        creds = authorize(from_email)
    except Exception as exc:
        raise SystemExit("Desktop OAuth failed (" + type(exc).__name__ + "). Check README.md.")
    os.environ.update(TWIGGY_SENDER=from_email, TWIGGY_RECIPIENTS=from_email)
    oauth_send = lambda msg: deliver(creds, msg)
    if test:
        if input(f"Send two demo emails to {from_email}? Type SEND: ") != "SEND":
            return
        receipt = dict(items=[dict(quantity=1, name="Sample dosa", subtotal=180, restaurant="Test kitchen")], total=180)
        import secrets

        oid = secrets.token_hex(10)
        for event in ("PLACED", "DELIVERED"):
            try:
                send(message(from_email, oid, event, receipt))
            except Exception as exc:
                raise SystemExit(f"Twiggy {event} test failed | {mail_error(exc)}") from None
            print("Gmail accepted", event)
        return
    print("Local mail enabled. Sign in to Twiggy with the approved email. Stop with Ctrl+C.")
    launch.serve()


def smtp_demo():
    from getpass import getpass

    sender = input("Sender Gmail address: ").strip().lower()
    recipient = input("Approved Twiggy account Gmail (Enter for same): ").strip().lower() or sender
    os.environ["TWIGGY_RECIPIENTS"] = recipient
    if not permitted(recipient) or not re.fullmatch(r"[a-z0-9._+-]+@gmail\.com", sender):
        raise SystemExit("Enter valid Gmail addresses.")
    password = getpass("Sender Google app password (hidden): ").replace(" ", "")
    if len(password) != 16:
        raise SystemExit("Use a 16-character Google app password.")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=12) as client:
        client.login(sender, password)
    os.environ.update(TWIGGY_SENDER=sender, TWIGGY_APP_PASSWORD=password)

    if "--sample" in sys.argv:
        print(f"Two simulation messages will go to {recipient}.")
        if input("Type SEND to start: ").strip() != "SEND":
            raise SystemExit("No messages sent.")
        for event in ("Order placed", "Your order has arrived"):
            sample = EmailMessage()
            sample["From"] = sender
            sample["To"] = recipient
            sample["Subject"] = "Twiggy demo | " + event
            sample.set_content(
                "Hello,\n\n"
                + (
                    "Your simulated Twiggy order has been placed. You will get a second update on delivery."
                    if event == "Order placed"
                    else "Your simulated Twiggy order has arrived. Thank you for trying Genie!"
                )
                + "\n\nThis is a notification test. No real purchase, payment or delivery occurred."
            )
            send(sample)
            print("Gmail accepted:", event)
            if event == "Order placed":
                print("Waiting 60 seconds for simulated delivery...")
                time.sleep(60)
        raise SystemExit(0)
    print("Gmail connected. Sign in to the approved Twiggy account and place a new demo order.")
    import launch

    launch.serve()


if __name__ == "__main__":
    # Uvicorn imports the canonical module and must see the same OAuth callback.
    import order_mail

    if "--setup-render" in sys.argv:
        order_mail.setup_hosted()
    elif "--api" in sys.argv:
        order_mail.gmail_api()
    else:
        order_mail.smtp_demo()
