"""Launch Genie or benchmark it against an actual model endpoint."""

import argparse
import asyncio
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import urlopen

import httpx
import uvicorn


async def validate_model():
    from agent import EditProposal, extract, telemetry

    if not os.getenv("MODEL_URL") or not os.getenv("MODEL_NAME"):
        raise SystemExit("Set MODEL_URL and MODEL_NAME first.")
    telemetry.set({})
    plan = await extract("I want two servings of dosa within 600 rupees. Avoid peanuts.")
    if (
        not plan
        or plan.clarify
        or plan.quantity != 2
        or "dosa" not in plan.query.lower()
        or not 0 < plan.max_price <= 600
        or not any("peanut" in a.lower() for a in plan.exclude_allergens)
    ):
        raise SystemExit(
            "The model did not return a usable plan for the sample request. Check model availability and JSON schema support."
        )
    if os.getenv("MODEL_PROTOCOL") == "tools":
        proposal = await extract(
            "I'd like a pair of idlis in total, keep the dosa unchanged.",
            [
                dict(name="Masala Dosa", quantity=1),
                dict(name="Idli Sambar", quantity=1),
            ],
        )
        if not isinstance(proposal, EditProposal) or (
            proposal.line,
            proposal.quantity,
        ) != (2, 2):
            raise SystemExit(
                "Contextual tool selection check failed. Check your model and /v1/chat/completions support."
            )
    print("Sample extraction passed. This is not a full model evaluation.")


def configure():
    os.environ.update(NO_PROXY="127.0.0.1,localhost", MODEL_PROTOCOL="tools", PYTHONUTF8="1", GENIE_TIMEOUT="120")
    if os.getenv("GENIE_PROVIDER", "ollama") == "ollama":
        for key in ("ALL_PROXY", "all_proxy"):
            os.environ.pop(key, None)
        os.environ.update(
            GENIE_PROVIDER="ollama",
            MODEL_KEY="local",
            MODEL_URL="http://127.0.0.1:11434/v1/chat/completions",
            MODEL_NAME=os.getenv("OLLAMA_MODEL", "qwen2.5:7b"),
            INPUT_PER_MILLION="0",
            OUTPUT_PER_MILLION="0",
        )
        try:
            models = httpx.get("http://127.0.0.1:11434/api/tags", timeout=6).raise_for_status().json()
            if not any(x["name"] == os.environ["MODEL_NAME"] for x in models["models"]):
                raise SystemExit("Missing model. Run ollama pull " + os.environ["MODEL_NAME"])
        except (httpx.HTTPError, KeyError, ValueError, TypeError):
            raise SystemExit("Start Ollama on this PC, then retry. No local model service responded.")
    else:
        target = urlsplit(os.getenv("MODEL_URL", ""))
        if (
            target.scheme != "https"
            or not target.hostname
            or target.username
            or target.query
            or target.fragment
            or not os.getenv("MODEL_NAME")
        ):
            raise SystemExit("Set MODEL_NAME and a trusted HTTPS MODEL_URL ending in /chat/completions.")
        if not os.getenv("MODEL_KEY"):
            from getpass import getpass

            os.environ["MODEL_KEY"] = getpass("Provider API key (hidden): ").strip()
        if not os.getenv("MODEL_KEY"):
            raise SystemExit("Missing provider key.")
    for name in list(os.environ):
        if name.startswith("TWIGGY_") and name != "TWIGGY_DB":
            os.environ.pop(name)


def benchmark():
    from verify import local_server

    with local_server(model=True) as env:
        health = httpx.get(env["BASE"] + "/health", timeout=2).raise_for_status().json()
        if health.get("planner") != "model" or health.get("model") != env["MODEL_NAME"]:
            raise SystemExit("Wrong service or rules-only mode. Aborting.")
        return subprocess.call([sys.executable, "-u", "evaluate.py", "--model"], env=env)


def serve():
    os.chdir(Path(__file__).parent)
    host = "127.0.0.1"
    with socket.socket() as s:
        for port in range(8000, 8020):
            try:
                s.bind((host, port))
                break
            except OSError:
                continue
        else:
            raise SystemExit("Free a port between 8000 and 8019.")
    base = f"http://{host}:{port}"
    os.environ.update(MCP_URL=base + "/mcp", PUBLIC_ORIGIN=base, NO_PROXY="127.0.0.1,localhost")

    def open_browser():
        for _ in range(40):
            try:
                with urlopen(base + "/health", timeout=1) as res:
                    if res.status == 200:
                        webbrowser.open(base)
                        return
            except OSError:
                time.sleep(0.25)

    print(
        "Opening",
        base,
        " • Keep this window open. Press Ctrl+C to stop.".replace("•", "-"),
    )
    threading.Thread(target=open_browser, daemon=True).start()
    uvicorn.run("app:app", host=host, port=port)


ROOT = Path(__file__).resolve().parent


def https_origin(value):
    value = value.strip().rstrip("/")
    parts = urlsplit(value)
    if (
        not re.fullmatch(r"https://[a-zA-Z0-9.-]+", value)
        or not parts.hostname
        or "." not in parts.hostname
        or parts.hostname.startswith("127.")
    ):
        raise SystemExit("Expected https://your-host with no path or credentials.")
    return value.lower()


def stop(proc):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(6)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def wait_url(proc):
    found = queue.Queue()

    def reader():
        for line in proc.stdout:
            match = re.search(r"https://[a-z0-9-]+[.]trycloudflare[.]com\b", line)
            if match:
                found.put(match[0])
        found.put(None)

    threading.Thread(target=reader, daemon=True).start()
    try:
        value = found.get(timeout=60)
    except queue.Empty:
        value = None
    if not value:
        raise SystemExit("No tunnel URL. Check cloudflared, internet and any .cloudflared config file.")
    return https_origin(value)


def start():
    os.environ.pop("DATABASE_URL", None)  # Public tunnel uses only demo.db.
    custom = os.getenv("TWIGGY_HTTPS_ORIGIN")
    origin = https_origin(custom) if custom else None
    binary = shutil.which("cloudflared")
    if not custom and not binary:
        raise SystemExit("Install cloudflared using winget install --id Cloudflare.cloudflared -e then reopen CMD.")
    os.environ["GENIE_PROVIDER"] = "ollama"
    os.environ["OLLAMA_MODEL"] = "qwen2.5:7b"
    configure()
    subprocess.run([sys.executable, "launch.py", "validate"], check=True)
    print("Public demo uses a separate demo.db. Use synthetic accounts only.")
    print("Anyone with the URL can create test users and run Genie on this PC.")
    if input("Type PUBLIC to expose the Twiggy demo over HTTPS, or Enter to cancel: ").strip() != "PUBLIC":
        return
    tunnel = server = None
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 8787 if custom else 0))
        port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        try:
            if not custom:
                tunnel = subprocess.Popen(
                    [binary, "tunnel", "--url", base],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    errors="replace",
                )
                origin = wait_url(tunnel)
            env = dict(
                os.environ,
                PUBLIC_ORIGIN=origin,
                MCP_URL=base + "/mcp",
                TWIGGY_DB=str(ROOT / "demo.db"),
                DEMO_SERVER="1",
                QUICK_TUNNEL="0" if custom else "1",
            )
            sock.close()
            server = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--no-access-log",
                    "--log-level",
                    "warning",
                ],
                env=env,
            )
            for _ in range(80):
                if server.poll() is not None:
                    raise SystemExit("Twiggy startup failed.")
                try:
                    if httpx.get(base + "/health", timeout=2).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.25)
            else:
                raise SystemExit("Local health check timed out.")
            print(
                "Demo URL:",
                origin,
                "\nMCP endpoint:",
                origin + "/mcp",
                "\nToken endpoint:",
                origin + "/api/eval/token",
                flush=True,
            )
            print("In another CMD run: START.cmd verify-remote", origin, flush=True)
            print("Keep this PC awake. Ctrl+C stops the demo.", flush=True)
            while server.poll() is None and (tunnel is None or tunnel.poll() is None):
                time.sleep(1)
            raise SystemExit("Demo service or tunnel stopped.")
        finally:
            stop(tunnel)
            stop(server)


def public_demo():
    os.chdir(ROOT)
    try:
        start()
    except KeyboardInterrupt:
        print("Stopped.")
    except (OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit("Demo startup failed. Check port availability and the model probe. " + type(exc).__name__)


def audit(base):
    u = urlsplit(base)
    if (
        not u.hostname
        or u.username
        or u.password
        or u.path
        or u.query
        or u.fragment
        or (u.scheme != "https" and not (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1")))
    ):
        raise SystemExit("Pass the HTTPS origin of your own Twiggy demo, without /mcp.")
    with httpx.Client(base_url=base, timeout=60) as c:
        health = c.get("/health").raise_for_status().json()
        if (health.get("restaurants"), health.get("dishes")) != (120, 3000):
            raise SystemExit("Catalogue counts do not match.")
        if c.post("/mcp", json={}).status_code != 401:
            raise SystemExit("Anonymous MCP request was not rejected with 401.")
        print("Catalogue and authentication checked.", flush=True)
    root = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(
            [sys.executable, str(root / "client.py"), "--contract"],
            env=dict(os.environ, BASE=base, PYTHONUTF8="1"),
            cwd=tmp,
            check=True,
        )
        (root / "audit_results.json").write_bytes((Path(tmp) / "mcp_results.json").read_bytes())
    if os.getenv("CHECK_JS") == "1":
        subprocess.run(
            ["node", str(root / "interop" / "smoke.mjs")],
            env=dict(os.environ, BASE=base),
            check=True,
        )
    print("MCP checks passed on", base)


def verify(base, simulation=False):
    os.chdir(ROOT)
    started = datetime.now(timezone.utc).isoformat()
    out = ROOT / "runs" / ("competition-" + started.replace(":", "-"))
    out.mkdir(parents=True)
    env = dict(os.environ, BASE=base, PYTHONUTF8="1", PYTHONUNBUFFERED="1")
    summary = {"origin": base, "utc": started, "local_test": simulation, "completed": False}
    print("New report folder:", out, flush=True)

    def save():
        (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf8")

    def run(*args):
        return subprocess.run([sys.executable, *args], env=env).returncode

    save()
    health = httpx.get(base + "/health", timeout=30).raise_for_status().json()
    if health.get("restaurants") != 120 or health.get("dishes") != 3000:
        raise SystemExit("Wrong catalogue.")
    summary["tracking"] = health.get("tracking")
    if run("launch.py", "audit", base):
        raise SystemExit("Remote MCP audit failed. Check HTTPS routing and PUBLIC_ORIGIN.")
    checks = json.loads(Path("audit_results.json").read_text())
    summary["mcp"] = checks
    summary["group_check"] = run("client.py", "--group") == 0
    save()
    if not checks or not all(checks.values()):
        raise SystemExit("One or more MCP checks failed.")
    if (health.get("provider"), health.get("model"), health.get("planner")) != (
        "ollama",
        "qwen2.5:7b",
        "model",
    ):
        raise SystemExit("MCP checked. This deployment is not configured for Ollama Qwen 2.5 7B.")
    target = out / "official.json"
    env["GENIE_REPORT"] = str(target)
    code = run("evaluate.py", "--model")
    if not target.exists():
        raise SystemExit("Evaluation stopped before creating a fresh report.")
    result = json.loads(target.read_text(encoding="utf8"))
    stats = result["metrics"]
    summary["official"] = stats
    summary["regressions"] = result.get("regressions")
    summary["improvements"] = result.get("improvements")
    calls = [t for row in result["rows"] for t in row["turns"] if t.get("mode") == "model"]
    identity = bool(calls) and all(t.get("provider_model") == "qwen2.5:7b" for t in calls)
    summary["reported_qwen"] = identity
    save()
    multi = out / "conversations.json"
    chat_code = run("evaluate.py", "--conversations", str(multi))
    if not multi.exists():
        raise SystemExit("Conversation benchmark interrupted. See official.json.")
    chat = json.loads(multi.read_text(encoding="utf8"))
    summary["conversations"] = {
        "passed": chat["passed"],
        "cases": chat["cases"],
        "failed": [r["label"] for r in chat["rows"] if not r["passed"]],
    }
    summary["completed"] = stats["cases"] == 40 and chat["cases"] == 16
    save()
    print(
        "MCP checks:",
        len(checks),
        "Official tasks:",
        stats["passed"],
        "/",
        stats["cases"],
        "Multi-turn:",
        chat["passed"],
        "/",
        chat["cases"],
        "Reported Qwen:",
        identity,
    )
    print("Review", out / "summary.json")
    if not summary["group_check"] or code or chat_code or not identity or not summary["completed"] or simulation:
        raise SystemExit("Review failures or unverified model identity. No readiness claim.")
    print("Checks completed. Inspect official task misses and model coverage before submitting.")


def main():
    os.chdir(ROOT)
    parser = argparse.ArgumentParser(description="Twiggy local, model and public demo modes")
    parser.add_argument(
        "action",
        nargs="?",
        default="local",
        choices=["neon", "local", "start", "eval", "check", "validate", "public", "verify-remote", "audit"],
    )
    parser.add_argument("origin", nargs="?")
    args = parser.parse_args()
    if args.action == "neon":
        from getpass import getpass
        from urllib.parse import parse_qs, urlsplit

        url = getpass("Paste the Neon PostgreSQL connection string (hidden): ").strip()
        try:
            target = urlsplit(url)
            params = parse_qs(target.query)
            if (target.scheme not in ("postgres", "postgresql")
                    or not (target.hostname or "").endswith(".neon.tech")
                    or params.get("sslmode") not in (["require"], ["verify-full"])):
                raise ValueError
        except ValueError:
            raise SystemExit("Use the complete TLS connection string from Neon Connect.") from None
        os.environ["DATABASE_URL"] = url
        return serve()
    if args.action == "local":
        return serve()
    if args.action == "public":
        return public_demo()
    if args.action == "audit":
        return audit((args.origin or "").rstrip("/"))
    if args.action == "verify-remote":
        base = https_origin(args.origin or input("Your Twiggy HTTPS origin: "))
        try:
            return verify(base)
        except httpx.HTTPError as exc:
            raise SystemExit("HTTPS check failed. Confirm tunnel and URL. " + type(exc).__name__)
    if args.action != "validate":
        configure()
    if args.action == "eval":
        sys.exit(benchmark())
    print("Testing model tool calls with synthetic data:", os.getenv("MODEL_NAME"), flush=True)
    asyncio.run(validate_model())
    if args.action == "start":
        sys.exit(subprocess.call([sys.executable, "launch.py"]))


if __name__ == "__main__":
    main()
