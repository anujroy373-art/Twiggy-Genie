"""Run the complete check against a fresh database on an isolated local port."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.request import urlopen


@contextmanager
def local_server(*, model=False):
    with tempfile.TemporaryDirectory() as work:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        host = f"http://127.0.0.1:{port}"
        env = dict(
            os.environ,
            TWIGGY_DB=str(Path(work) / "checks.db"),
            WORD_DELAY="0",
            PYTHONUTF8="1",
            BASE=host,
            MCP_URL=host + "/mcp",
            PUBLIC_ORIGIN=host,
            NO_PROXY="localhost,127.0.0.1",
        )
        # Never use the deployment database for automated tests.
        env.pop("DATABASE_URL", None)
        test_url = env.pop("TWIGGY_TEST_DATABASE_URL", None)
        if not model:
            env["WEATHER_OFF"] = "1"
            for k in ("TWIGGY_GMAIL", "TWIGGY_APP_PASSWORD", "MODEL_URL", "MODEL_KEY", "MODEL_PROTOCOL", "ALL_PROXY", "all_proxy"):
                env.pop(k, None)
        if test_url:
            env["DATABASE_URL"] = test_url
        cmd = [sys.executable, "-m", "uvicorn", "app:app", "--host", "127.0.0.1", "--port", str(port)]
        with open(Path(work) / "logs.txt", "w") as log:
            server = subprocess.Popen(cmd, env=env, stdout=log, stderr=log)
            try:
                for _ in range(80):
                    try:
                        with urlopen(host + "/health", timeout=1) as response:
                            if response.status == 200:
                                storage = json.load(response)["storage"]
                                if storage != ("postgresql" if test_url else "sqlite"):
                                    raise RuntimeError("Wrong test database")
                                print("Test server storage:", storage, flush=True)
                                break
                    except OSError:
                        time.sleep(0.25)
                else:
                    raise RuntimeError(Path(log.name).read_text(errors="replace")[-2000:])
                yield env
            finally:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()


def test_browser(base, db):
    import sqlite3

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        b = pw.chromium.launch(executable_path=os.getenv("CHROME_PATH"))
        p = b.new_page(viewport={"width": 1360, "height": 900})
        p.on("pageerror", lambda e: print("JS ERROR", e))
        p.set_default_timeout(4000)
        errors = []
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.add_init_script("""window.SpeechRecognition=class {
          start(){this.onresult({results:[[{transcript:"yes"}]]});this.onend()}
        }""")
        p.add_init_script("""window.testSpeech=[];
        Object.defineProperty(window, 'speechSynthesis', {value:{
          cancel(){}, speak(message){ window.testSpeech.push(message.text) }
        }});
        window.SpeechSynthesisUtterance = class {constructor(text){this.text=text}};""")
        p.goto(base)
        p.wait_for_selector(".venue")
        print(p.locator("#near").inner_text())
        p.once("dialog", lambda dialog: dialog.accept())
        assert not p.is_visible("#conversation")
        p.click("#genieOpen")
        assert p.is_visible("#conversation")
        p.fill("#msg","test draft")
        p.keyboard.press("Escape")
        assert not p.is_visible("#conversation")
        p.click("#genieOpen")
        assert p.input_value("#msg")=="test draft"
        p.fill("#msg","")
        p.click("#dictate")
        assert p.input_value("#msg") == "yes" and not p.locator("#log .mine").count()
        p.fill("#msg", "")
        p.click("#speak")
        p.get_by_role("button", name="Suggest a meal", exact=True).click()
        p.wait_for_selector("#choices button")
        assert p.evaluate("testSpeech.length") >= 2
        p.click("#speak")
        assert p.get_attribute("#speak", "aria-pressed") == "false"
        p.once("dialog", lambda dialog: dialog.accept())
        p.get_by_role("button", name="Weather picks", exact=True).click()
        p.wait_for_selector("#log >> text=Weather unavailable")
        p.click("#genieClose")
        p.fill("#find", "xyz-no-matches")
        p.click("#resetFilter")
        p.wait_for_selector(".venue")
        assert p.input_value("#find") == ""

        p.click("#account")
        p.fill("[name=budget]", "5000")
        p.select_option("#loc", "pin")
        p.fill("[name=lat]", "0")
        p.fill("[name=lng]", "0")
        p.click("#submitProfile")
        p.wait_for_selector("#warn:not(:empty)")
        print(p.inner_text("#warn"))
        p.select_option("#loc", "centre")
        p.click("[data-page=signup]")
        p.fill("[name=email]", "twiggy@example.org")
        p.fill("[name=password]", "a-temporary-pass")
        with p.expect_navigation():
            p.click("#submitProfile")
        p.wait_for_selector(".venue")
        print(p.inner_text("#prefs"))
        p.click("#account")
        assert "twiggy@example.org" in p.inner_text("#identity")
        with p.expect_navigation():
            p.click("#reset")
        p.wait_for_selector(".venue")
        p.click("#account")
        p.click("[data-page=login]")
        p.fill("[name=email]", "twiggy@example.org")
        p.fill("[name=password]", "a-temporary-pass")
        with p.expect_navigation():
            p.click("#submitProfile")
        p.wait_for_selector(".venue")
        assert "5000" in p.inner_text("#prefs")
        p.click("#genieOpen")
        p.fill("#msg", "dosa from Chaat Hub 1 within ₹1200")
        p.click("#send")
        p.wait_for_selector("#checks summary")
        p.fill("#msg", "add idli too")
        p.click("#send")
        p.wait_for_selector("#basket >> text=Idli")
        p.click("#genieCart")
        p.click("#checks summary")
        assert "1200" in p.inner_text("#checks")
        p.click("#genieOpen")
        assert "Idli" in p.inner_text("#log")
        p.fill("#msg", "clear")
        p.click("#send")
        p.wait_for_selector("#checks summary", state="detached")
        with sqlite3.connect(db) as c:
            c.execute("update users set profile=json_set(profile,'$.lat',0,'$.lng',0) where email is not null")
        p.reload()
        p.wait_for_selector("#fallback button")
        print("old coordinates", p.inner_text("#near"))
        p.click("#fallback button")
        with p.expect_navigation():
            p.click("#submitProfile")
        p.wait_for_selector(".venue")
        p.fill("#find", "Fruit Custard (Regular)")
        venue = p.locator(".venue").filter(has_text="Biryani Express 31")
        venue.locator("summary").first.click()
        venue.locator(".variants").first.wait_for()
        assert venue.locator(".variants").count() == 1
        venue.locator(".variants summary").click()
        print(venue.inner_text())
        venue.locator("button").first.click()
        p.wait_for_selector("#actions button")
        assert "D0757" in p.inner_text("#basket")
        p.set_viewport_size(dict(width=375, height=800))
        assert p.evaluate("document.documentElement.scrollWidth") == 375
        p.click("#actions .primary")
        p.wait_for_selector("text=Confirm order")
        p.click("#actions .primary")
        p.wait_for_selector("#live progress")
        print(p.inner_text("#live"))
        p.once("dialog", lambda dialog: dialog.dismiss())
        p.click("#live .cancelOrder")
        assert p.is_visible("#live .cancelOrder")
        p.once("dialog", lambda dialog: dialog.accept())
        p.click("#live .cancelOrder")
        p.wait_for_selector("#live >> text=Cancelled")
        assert not p.is_visible("#live .cancelOrder")
        p.click("#live button")
        p.wait_for_selector("#sheet >> text=CANCELLED")
        assert not p.is_visible("#sheet button:has-text('Cancel this order')")
        assert not errors, errors
        page = b.new_page()
        page.set_default_timeout(7000)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(base)
        page.wait_for_selector(".venue")
        page.click("#account")
        page.select_option("[name=city]", "Delhi")
        page.fill("[name=address]", "Cannaught Place")
        page.fill("[name=budget]", "1200")
        page.check("[name=allergens][value=dairy]")
        page.check("[name=allergens][value=peanut]")
        with page.expect_navigation():
            page.click("#submitProfile")
        page.wait_for_selector(".venue")
        page.click("#cuisines button:has-text('Chinese')")
        page.fill("#find", "Dragon Express 9")
        page.click("#stores button:has-text('Show Dragon Express 9')")
        page.wait_for_selector(".venue")
        page.set_viewport_size(dict(width=375,height=800))
        page.click("#genieOpen")
        for text, selector in [
            ("Order Dragon Express 9", "#basket >> text=Chole Bhature"),
            ("Order 2 of them", "#sum >> text=₹544"),
            ("add 1 tadka", "#choices button:has-text('Jeera Rice')"),
        ]:
            page.fill("#msg", text)
            page.click("#send")
            page.wait_for_selector(selector)
        print(page.inner_text("#log"))
        page.click("#choices button")
        page.wait_for_selector("#sum >> text=₹885")
        assert not errors, errors
        b.close()


if __name__ == "__main__":
    os.chdir(Path(__file__).parent)
    with local_server() as env:
        if sys.argv[1:] == ["--browser"]:
            test_browser(env["BASE"], env["TWIGGY_DB"])
            sys.exit(0)
        commands = [
            ["client.py"],
            ["client.py", "--contract"],
            ["client.py", "--group"],
            ["-m", "unittest", "-v"],
            ["evaluate.py", "--regressions"],
            ["evaluate.py", "--pressure"],
            ["evaluate.py"],
            ["evaluate.py", "--conversations"],
        ]
        if os.getenv("CHECK_JS") == "1":
            commands.insert(2, ["node", "interop/smoke.mjs"])
        for command in commands:
            subprocess.run(
                command if command[0] == "node" else [sys.executable, *command],
                env=env,
                check=True,
            )
        if not all(json.loads(Path("regressions.json").read_text()).values()):
            raise SystemExit("Regression failed")
        metrics = json.loads(Path("results.json").read_text())["metrics"]
        if metrics["violations"] or metrics["passed"] < 35:
            raise SystemExit("Inspect results.json")
