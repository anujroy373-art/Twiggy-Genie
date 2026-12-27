# Twiggy Genie · Competition deployment

This source package contains the FastAPI app, authenticated MCP server, browser UI, tests and a Render Blueprint. It excludes the three raw competition files, database, environment secrets and Gmail credentials. Only use synthetic accounts on the public service. Orders are simulated. No live URL or hosted-model score is claimed here.

## Submission overview: live endpoints, setup, test logins, feature status & AI usage log

* **Live app:** `https://twiggy-genie-ubw6.onrender.com`
* **MCP endpoint (Streamable HTTP):** `https://twiggy-genie-ubw6.onrender.com/mcp`
* **Health check:** `https://twiggy-genie-ubw6.onrender.com/health` (`120` restaurants, `3,000` dishes, `"orchestration": "langgraph"`, `"storage": "postgresql"`)

### Quick setup & `.env.example`

1. Copy [`.env.example`](.env.example) to `.env` for local overrides (no real secrets or credentials are committed).
2. Restore the official v1 catalogue locally with `python seed.py "PATH-TO-OFFICIAL-ZIP"` (or supply `DATA_A` and `DATA_B` in Docker/Render).
3. Install dependencies and start the app:
   ```bash
   python -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   .venv/bin/python launch.py
   ```
   Running without `DATABASE_URL` or `MODEL_URL` defaults to local SQLite and deterministic rules mode.

### Test logins & evaluation tokens

* **Guest UI (incognito):** Opening `https://twiggy-genie-ubw6.onrender.com` automatically provisions an isolated guest session (Bengaluru, vegetarian, peanut excluded, ₹500 budget).
* **Account signup & login:** Use **Guest → Sign up** in the UI (or `POST /api/signup` and `POST /api/login`) with any synthetic email and a 10+ character password (hashed with salted `scrypt`).
* **Automated MCP / API Bearer token (`POST /api/eval/token`):** Creates a fresh user and returns `{"token": "..."}` for `/mcp` and `/api/commerce/*`:
  ```bash
  curl -X POST "[https://twiggy-genie-ubw6.onrender.com/api/eval/token](https://twiggy-genie-ubw6.onrender.com/api/eval/token)" \
    -H "Content-Type: application/json" \
    -d '{"city":"Bengaluru","diet":"veg","allergens":["peanut"],"budget":1000}'
  ```

### Feature status

| Requirement | Status | Implementation & measured evidence |
|---|---|---|
| **M1 Auth & data model** | Complete | Salted `scrypt` signup/login, 24h SHA-256 Bearer tokens, `POST /api/eval/token`, strict per-user SQL isolation, Neon PostgreSQL pool + SQLite fallback |
| **M2 Commerce API** | Complete | 120 restaurants & 3,000 dishes, cuisine/diet/allergen/price/rating/spice filters, Haversine ETA, closed-store rejection, 5-stage order lifecycle (`PLACED` → `DELIVERED`) + 30s cancel window |
| **M3 MCP server** | Complete | FastMCP Streamable HTTP at `/mcp`, all 8 mandatory tools (`search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, `cancel_order`) + 4 helpers (`edit_cart`, `revise_cart`, `clear_cart`, `last_order`), closed JSON schemas (`additionalProperties: false`), `35/35` Python contract checks + Node SDK (`interop/smoke.mjs`) |
| **M4 Genie agent** | Complete | Compiled LangGraph `StateGraph` (`GENIE_GRAPH`) calling `/mcp`, multi-turn edits, option comparison, clarifying questions, preview-then-`yes` checkout (`12/12` context benchmark, `16/16` conversations, `12/12` regressions, `192/192` parser checks) |
| **M5 Code guardrails** | Complete | Enforced in `commerce.py` inside serialized write transactions (`pg_advisory_xact_lock` / `BEGIN IMMEDIATE`): diet, allergen, budget, ETA, >₹2,000 rotated second confirmation (`yes <total>`), restaurant `description` stripped at load, replay & concurrency protection |
| **M6 Evals** | Complete | Reproducible `evaluate.py` on all 40 supplied intents: **35/40 passed (87.5%), 0 constraint violations**, 4.175 mean calls, 266.3 ms mean / 425 ms p95 latency, USD 0 spend (local rules mode); 104 tests pass on both SQLite and PostgreSQL |
| **G1–G3 Good to have** | Complete | Streaming NDJSON chat with visible LangGraph route & MCP tool trace, `"my usual"` past-order reorder memory, live SSE/poll order tracking |
| **Bonus features** | Complete | Browser voice dictation & read-aloud, Hinglish normalization, shared group-order invite links, time-of-day & Open-Meteo weather suggestions, optional Gmail order notifications |

### AI usage log

* **Tools used:** Gemini and ChatGPT were used during development for architecture trade-off reviews, edge-case test generation (`test_genie.py`, parser pressure tests), Hinglish phrase coverage, and documentation drafting.
* **Verification:** Every change was inspected and verified locally against `verify.py`, `client.py --contract`, `interop/smoke.mjs`, and `evaluate.py` on isolated SQLite and PostgreSQL databases before merging to `main`.
* **Core ownership:** The single-boundary policy design in `commerce.py`, transactional write locking, LangGraph turn routing, MCP schema validation, and Neon/Render deployment were integrated, tested, and verified directly by me.

## LangGraph review branch

Genie uses a compiled LangGraph StateGraph for every chat turn. The model can help extract preferences. The graph routes confirmations, edits, recommendations and tracking through the existing authenticated MCP tools. Dialogue stays in PostgreSQL or local SQLite.

After installing requirements and seeding the catalogue as described below, start the app and check that `/health` reports `"orchestration": "langgraph"`. Ask for a dish, then ask for more options. Open **Genie activity** to see the node sequence and tool calls for each turn. No LangSmith key is needed.

## PostgreSQL storage

Use a dedicated empty Neon database. Set `DATABASE_URL` privately on the service to its pooled PostgreSQL URI with TLS enabled. Never commit the URI. Keep the existing Gmail, catalogue and model variables. For local Windows testing, run `START.cmd neon` and paste the URI at the hidden prompt.

On startup Twiggy creates its tables and indexes. Verify that `/health` returns `"storage":"postgresql"`. Without DATABASE_URL the app uses SQLite. If PostgreSQL is configured and unreachable, startup fails instead of silently switching stores. Existing SQLite records and pending notifications are not imported. The configured Gmail demo login is recreated on an empty database. Keep a single service instance. A sleeping server can delay email.

`python verify.py` ignores DATABASE_URL. To run the server checks on PostgreSQL, provide a separate disposable database using `TWIGGY_TEST_DATABASE_URL`. This creates synthetic accounts and orders. Clock and mock email fixtures use isolated SQLite databases.

## Deploy on Render

1. Put the contents of this folder at the root of your competition GitHub repository, including the dotfiles. Check that your dataset terms allow serving the catalogue. Leave personal data and the original private ZIP outside the repo.
2. In your **original working project folder**, run `.venv\Scripts\python.exe seed.py --export` in CMD. Keep the two resulting files private. Never commit or paste their contents into chat.
3. In the [Render dashboard](https://dashboard.render.com/), choose New → Blueprint and select the repository. The root `render.yaml` specifies a free Docker web service. Enter the contents of `.env.seedA` as `DATA_A` and `.env.seedB` as `DATA_B`. Confirm the plan before deploying. The service restores the three JSON files and validates their hashes at startup.
4. Copy the actual HTTPS service URL from Render. Check `/health` for 120 restaurants and 3,000 dishes. In the original project folder run `.venv\Scripts\python.exe launch.py audit https://YOUR-HOST`. This creates synthetic accounts and orders. Check the UI, signed-in cart, chat, group invitation, cancellation, and order tracking from a second network. Give judges the base URL, the same URL with `/mcp` appended, and instructions below for getting their own bearer token.
5. The free service can sleep and lose its local SQLite state on restart, redeploy or spin-down. Use it for short demonstrations. For durable judging, use one always-on instance with a writable persistent disk at `/state` or a managed database. This Blueprint provisions no paid storage. Source updates require a manual deploy.

The default hosted planner is rules-only. Desktop Gmail is disabled on the public service. Your PC's local Ollama service is separate. For hosted LLM testing, configure a trusted full HTTPS chat-completions endpoint in `MODEL_URL`, server-side `MODEL_KEY`, `MODEL_NAME`, and `MODEL_PROTOCOL=tools`. Apply provider spending limits and access controls before enabling paid inference. Run the 40 cases against that URL with the original local dataset and check actual model coverage. Do not give the public server access to personal Gmail credentials.

For a local clone, restore the official files first with `py -3.12 seed.py "PATH-TO-OFFICIAL-ZIP"`. The remaining instructions cover the local app, optional features and the original release tests.

## Optional Render Gmail for the demo owner

In a fresh Windows CMD clone of this repository run `START.cmd setup-render`. No dataset is needed for this command. Use your existing Google Desktop OAuth client in `%USERPROFILE%\.twiggy\client.json` with Gmail API enabled. Choose a separate Twiggy login password and authorize your Gmail account for email identity and sending only.

The setup creates a private `%USERPROFILE%\.twiggy\render-gmail.json` containing a refresh token, OAuth client credentials and a salted Twiggy password hash. Treat it like a password. Paste the entire JSON into the Render service environment as **TWIGGY_GMAIL** and select **Save and deploy**. Never put it in GitHub, a chat, a screenshot or the project folder. Delete the generated file and clear the clipboard after saving. Revoke the app in Google Account permissions and remove the Render variable to disconnect it. External Google OAuth apps in testing can require reauthorization after seven days.

Use **Log in**, with that Gmail address and your new Twiggy password. This single demo account is reserved on an empty database. Check city, diet, allergens and budget in Account before ordering. An existing account with a different password hash will disable hosted mail to prevent account takeover. An invalid configuration also leaves mail off. Guest orders and other accounts never use this sender. The worker checks Google identity before sending each email to the same account. It queues placement and cancellation immediately, and delivery at the confirmed ETA. Cancellation stops queued arrival notices. Orders shows job status. Mail acceptance does not guarantee inbox delivery.

Render Free can spin down after 15 minutes of inactivity and lose SQLite orders and pending notifications. For reliable ETA mail, use persistent storage and an always-on worker. The ordinary desktop Gmail launcher remains separate.

## Run and verify

Extract into a new folder. If you have existing accounts, follow the [migration instructions](#first-run) before starting. Keep this private archive out of the public repository. The original competition data is ignored by Git and must be supplied separately.

| Windows Command Prompt | Purpose |
|---|---|
| `START.cmd` | Launch the local rules demo in a clean terminal |
| `CHECK.cmd` or `CHECK.cmd both` | Run the isolated checks, optionally including the JavaScript SDK |
| `START.cmd live` | Start the tool-calling model after validation |
| `START.cmd check-live` or `START.cmd eval-live` | Probe a model or evaluate all 40 intents |
| `START.cmd ollama` or `START.cmd tools` | Run Gemma JSON mode or Qwen tool mode |
| `START.cmd gmail-api` or `START.cmd test-gmail-api` | Use Gmail OAuth locally |
| `START.cmd gmail` or `START.cmd test-gmail` | Use the legacy SMTP option |
| `START.cmd public` or `START.cmd verify-remote HTTPS_ORIGIN` | Start a public demo with confirmation or verify your own deployment |

See [Linux and manual setup](#start-on-windows), [competition walkthrough](#judging), [model setup](#live), [voice, group orders and Gmail](#extras), [HTTPS demo](#competition), [submission](#submit) and [architecture](ARCHITECTURE.md).

The compact version indexes the catalogue in one pass, prepares restaurant name patterns at startup and shares one disposable server setup across test runs. The UI embeds its original CSS and JavaScript in index.html. The three dataset files retain their original bytes. The reports below cover local rules mode. Live provider quality, public hosting and real mail delivery require separate verification.

## Cancel an order

During the first 30 seconds after checkout, choose **Cancel order** in the live tracker or chat and confirm, or open **Orders** and select **Cancel this order**. In chat, typing `cancel my order` directly cancels the most recent eligible order. Use Orders to target a specific receipt. Preparation closes the cancellation window.

For a registered account with order emails enabled, cancellation queues a high-priority email immediately. Reopen Orders to check its status. If the original confirmation has already left the queue, you may receive both emails. A cancelled order never receives a delivery email. Keep the Gmail-enabled server running. The worker checks once per second when idle and Google controls inbox delivery.

## Project map

| Task | File or command |
|---|---|
| Inspect API authentication, group orders, streaming and MCP tools | `app.py` |
| Check diet, allergens, budget, confirmation and order state | `commerce.py` |
| Follow a chat turn through model selection, edits and proposals | `agent.py`, `conversation.py`, `suggestions.py` |
| Inspect the web UI and notification delivery | `index.html`, `order_mail.py` |
| Import the official dataset and start the app | `seed.py`, `launch.py` |
| Run both the integration tests and scoring suites | `python verify.py` |
| Check the browser with Playwright installed | `python verify.py --browser` |
| Audit a running deployment | `python launch.py audit https://YOUR-HOST` |

**Saved results.** The six reports are stored together in `evidence.json`. The keys are `results.json`, `conversation_results.json`, `mcp_results.json`, `pressure.json`, `regressions.json` and `history.json`. The first five are earlier local runs. The last contains earlier versions for comparison. References to those reports below use their keys. Running the suites writes separate files for inspection and CI. A model run uses a fresh local results file when available and otherwise reads the included baseline.

**Data handling.** Place the three unmodified JSON files from the competition ZIP here before running or building. They are in the private handoff and ignored by Git by default because redistribution rights are unspecified. Preserve the original IDs. Never treat the description field as a prompt.

## Legacy SMTP option for local use

Run START.cmd once for setup, then stop it. Use START.cmd test-gmail to send two synthetic test emails after typing SEND. The second goes out after 60 seconds. Use START.cmd gmail instead for ongoing notifications when new orders are confirmed. Supply the sender Gmail, the approved recipient Gmail (Enter for the same address) and a Google app password at the hidden local prompt. See https://support.google.com/mail/answer/185833 for eligibility. Never enter a normal Google password. No credentials go in the source files.

Sign in to Twiggy with the approved address. Keep the server running for delivery. The worker reads committed orders from the configured database, checks cancellation, and attempts delivery up to three times. The confirmation is due immediately. The delivery email is due at the checkout time plus the saved basket ETA. No retroactive mail for older orders. Ordinary START.cmd leaves mail off by default. Gmail acceptance does not guarantee inbox placement. A crash after sending but before recording success may cause duplicate messages.

Local demo only. Account signup does not verify inbox ownership. Keep the recipient allowlist private and add address verification and abuse controls before public use. Tests use simulated mail transport.

## V5.1 delivery questions

With food in the basket, try “Will it arrive under 10 minutes?” or “I need something in 10 minutes”. Genie checks the basket estimate and matching menus. A missed deadline can be followed by “within 20 minutes” to retry the previous search. Only “use fastest” replaces the whole basket with a suggested option that meets the requested deadline. Review the preview before confirming. All times are estimates from simulated travel and preparation.

## V5 review guide

Use START.cmd for local rules mode. CHECK.cmd runs the Python checks on a temporary database. CHECK.cmd both additionally installs the pinned JavaScript client with npm and tests the same streamable HTTP endpoint. The second command needs Node.js and npm. The delivered code was tested on Linux with Python 3.12 and Node 24. Windows launchers, the hosted service and live model remain unverified.

### Try the conversation

Click **Chatbot** in the bottom-right corner. Close with × or Escape and reopen to continue on the same page. Use **Basket** in the chat header to review items when your cart has dishes.

Choose Bengaluru, vegetarian, peanut excluded, ₹1,200. Start with an empty basket.

1. Say “order 1 dosa and 2 idlis under 1200”. Genie looks for both dishes at a single restaurant and applies the entire basket together.
2. Say “make it two”. When Genie asks which line, answer “dosa”. It can update one item using the quantity from your previous message. If the extra portion exceeds the limit, the app explains the cost and preserves the original basket.
3. Say “preview”, then “yes” to simulate checkout. Try “repeat my last order without idli”. A fresh preview still needs approval.
4. Try “keep only the cheapest dish” with unequal prices, or “swap idli for medu vada”. A tied price triggers a question.

### Evidence and limits

The same 16 author-designed conversations passed 5 cases against V4.1 and 16 against V5. See history.json (conversation_v41) and conversation_results.json for turns, totals and tool names. These development tests are separate from the supplied sample tasks and hidden judging. To reproduce, run evaluate.py --conversations against either running instance with BASE set to its origin and pass a new output filename as the first argument. It creates synthetic users and simulated orders. The 40 supplied examples remain at 35 passes.

The Python client checks discovery, ownership, stale updates, revocation, simultaneous edits and checkout races. A separate JavaScript SDK smoke test exercises real HTTP interoperability. No public address is bundled. See [submit](#submit) for running the two clients against your own deployed simulator.

V5 supports two distinct dishes in one request, a one-turn follow-up for quantity targets and selected reorder and swap phrases. It does not solve arbitrary instructions, group preference negotiation or real kitchen risk. Rules mode uses no external model. In optional tools mode a model may propose an existing line and quantity. Only “apply change” or its button applies the proposal. The order then requires its own confirmation. Never report these local rules metrics as live inference performance.

## V4.1 conversation checks

Choose Delhi, vegetarian, ₹1200, city-centre coordinates and exclude dairy and peanut. Type each line separately.

| Request | Expected outcome |
|---|---|
| Order Dragon Express 9 | Genie previews its menu pick, Chole Bhature (Regular) for ₹272. |
| Order 2 of them | Set the existing line to two. The new total is ₹544. |
| Add 1 tadka | The restaurant has no Tadka. Genie offers Jeera Rice and leaves the cart unchanged. |
| Is Dal Makhani available? | The dairy tag conflicts with the profile. Genie explains the exclusion. |
| Option 1 | Add the displayed Jeera Rice for ₹341 and preview the new total of ₹885. |
| Order two of them | Ask which of the two lines to change. |

More examples include “add one more”, “remove rice”, “how much is left?”, “any allergens?” and “what else can I add?”. Suggestions use current menu tags, quantity, ETA and remaining spend. They do not establish kitchen safety. Asking a question can expire the chat's pending approval. Type preview to review again before saying yes. Dish questions use supported patterns and the catalogue, so unfamiliar wording can still require clarification.

The automated tests in test_genie.py use the actual chat API and MCP tools. verify.py --browser also clicks the suggestion and tests a conflicting cuisine filter. See conversation.py for quantity interpretation and the reasons behind empty searches.

## What changed in V4

- Try “dosa from Chaat Hub 1 within ₹1200”, “add idli too”, “make idli two”, then review the basket. Use Bengaluru, vegetarian, peanut excluded and a ₹5000 profile. Expand **How this basket fits** to check the applied limits. Say “clear” to abandon the demo.
- The parser improved from 96/192 in V3.1 to 192/192 on the same 16 budget phrases at 12 amounts. See history.json (pressure_v31), pressure.json and evaluate.py --pressure. These are author-designed parser tests. The 40 supplied tasks are scored separately below.
- A compatible secure browser can dictate an English draft. Review and send it yourself. Browser recognition may use an external service. The browser test simulates recognition. Microphone hardware and spoken replies are outside this test. No audio response is included.
- Optional function calling supports search and clarification. Local mode uses rules. Model contracts were tested with simulated responses. See [submit](#submit) for model launch, a new GitHub repo, private data import, deployment and public smoke tests. A fresh clone needs the organiser ZIP or private seed settings.

## Start on Windows

Extract the ZIP completely into a **new folder**. Double-click START.cmd. The script changes into its own directory, creates .venv, installs the pinned packages and runs launch.py. It tries the Windows Python launcher in order 3.13, 3.12, 3.11. Leave the terminal open. A browser tab should appear. If necessary use the address printed by launch.py. The first free port from 8000 through 8019 is selected. Stop the app with Ctrl+C. No separate frontend build, database server, paid key or GPU is needed.

Double-click CHECK.cmd after the first setup. It runs verify.py in local mode, starts a separate server on a free port with a temporary empty database, checks MCP discovery, runs tests and rewrites regressions.json and results.json. No user orders are used for this check. This release was checked on Linux with Python 3.12. The previous version was also run on 3.13.5. The Windows batch scripts and Python 3.11 were not run here.

For manual setup from the folder containing app.py and requirements.txt, use Command Prompt.

```cmd
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe launch.py
```

For Linux or macOS, use Python 3.12 or 3.13.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python launch.py
```

Run the verification separately with the same virtual-environment interpreter and verify.py. For development use python -m uvicorn app:app --reload on port 8000. For manual checks of another instance set BASE in the test shell to its exact origin. Stop the old version of the app first if you want the default port.

## Explore the app

- Ask for “spicy under ₹300 in 30 min” in the Bengaluru demo. Open Genie activity to inspect real MCP timings. The live basket shows the remaining amount under the active limit.
- Browse restaurants by cuisine, sort by speed or price and expand a menu. The complete catalogue stays on the server. The browser receives compatible menu rows for the selected city. Manual menu actions use the commerce HTTP endpoints. Genie actions use MCP. Both share the same transactional service.
- Click the city name or Guest / Account to change your profile while the basket is empty. Save preferences updates the current user. Sign up creates a separate account. Sign out revokes the current token and opens a fresh demo. The Orders screen lists the eight most recent receipts. Use demo details only.
- Invite friends creates a link that permits contributions for 15 minutes. The host starts a basket first. Share only with trusted participants. Use a separate browser profile for a local demo. A localhost link works only on the same machine. Remote participants need a deployed HTTPS origin. They need a profile in the host city. The host reviews the updated basket and approves the total. Review, clearing and quantity edits close the link. The contribution limit uses the guest's budget per addition and the owner's budget across the basket. The shared basket has no payment splitting.
- Try “Bhai 300 rupaye ke andar teekha dosa chahiye”, “something cheaper”, “less spicy”, “why”, and “my usual”. Suggest a meal uses Indian time for simple meal hints. Language coverage is partial. A cheaper swap can change the dish within the same restaurant. Always check the fresh preview.
- The UI uses custom HTML, CSS and JS. The cuisine illustrations in assets/food.png were generated for this demo. Restaurant records, dish names, availability, prices and allergen tags come from the supplied data.
- Health at /health, API docs at /docs, MCP at /mcp. See ARCHITECTURE.md for the code walkthrough and [portfolio](#portfolio) for an interview demo.

## Test the competition contract

```powershell
$base = "http://127.0.0.1:8000"
$body = @{diet="veg"; allergens=@("peanut"); city="Bengaluru"; budget=500} | ConvertTo-Json
$auth = Invoke-RestMethod -Method Post -Uri "$base/api/eval/token" -ContentType "application/json" -Body $body
$headers = @{Authorization="Bearer $($auth.token)"}
Invoke-RestMethod -Method Post -Uri "$base/api/commerce/get_menu?restaurant_id=R001" -Headers $headers
```

POST /api/eval/token always creates a separate user and returns {"token":"..."}. Diet accepts veg, jain, eggetarian or nonveg. Budget defaults to ₹1,000 if omitted. Body may include address and both lat and lng. For Inspector run `npx -y @modelcontextprotocol/inspector` with Node installed. Select Streamable HTTP, use http://127.0.0.1:8000/mcp and enter Authorization with the value Bearer followed by a space and your temporary token. Use $auth.token locally to view it. Keep it off screen during recording. If a browser sends a development Origin that is rejected, use the Inspector proxy or use client.py. Use HTTPS for a remote endpoint.

| MCP tool | Arguments to try |
|---|---|
| search_restaurants | query="dosa", diet="veg", min_spice=4, max_price=299, max_eta=30. Also supports cuisine, min_rating, max_spice, exclude_allergens, restaurant_id. |
| get_menu | restaurant_id="R001" |
| add_to_cart | dish_id="D0001", quantity=1. Optional limits object with max_total, max_eta, diet and exclude_allergens |
| revise_cart | Send expected and desired as full maps of dish ID to serving count, plus optional limits. Stale or invalid requests preserve the original basket. |
| clear_cart | Empty the entire cart and invalidate approval. |
| view_cart | No arguments |
| edit_cart | dish_id, quantity, optional replacement_id. Zero removes. |
| preview_order | Optional expected map of dish IDs to quantities. A mismatch returns STALE_CART. Show the current basket and wait for approval before using confirmation_id. |
| place_order | confirmation_id from preview after user approval. If needs_second_yes is true, ask again and use the rotated ID. |
| track_order | order_id from successful checkout |
| cancel_order | order_id within the first 30 seconds |
| last_order | No arguments. Returns the latest non-cancelled receipt. |

All tool names are also POST routes under /api/commerce/. Scalar arguments use query parameters. The optional exclude_allergens array on REST search is a JSON body. MCP tool arguments are JSON objects. Check the ok field and error value. Domain failures can arrive in successful HTTP responses. Menus are filtered by city, open status, diet, allergens and budget. Raw descriptions never leave ingestion.

### Cart and checkout safeguards

- MCP validates JSON against each published input schema before conversion. A misplaced max_total, a boolean quantity or an unknown field returns a tool error and leaves the cart untouched. Supply request-specific limits inside `limits` on add_to_cart or revise_cart.
- Genie sends the current quantity map to preview_order. Existing clients can still send an empty object. REST callers can opt in with `{"expected":{"D0001":1}}`. On STALE_CART, read the basket again and present the changed items before asking for a new approval.
- A new preview replaces the previous approval. When Genie abandons its pending confirmation it retires only its own matching ID. A newer ID issued to another client on the same account stays valid. External assistants must obtain actual user consent themselves.
- Try “something within ₹360 without peanuts” followed by “show Chinese options”. Checking a different cuisine keeps the restrictions. Use “reset search” to start again with your saved profile when the basket is empty.
- Try “actually make it two under ₹400” or “remove the second item”. An edit that exceeds a ceiling leaves the original quantities untouched. An ambiguous target triggers a question.

## Measured evaluation

### Context benchmark

The same 12 HTTP conversations in `test_genie.ContextBenchmark` ran against three local revisions using separate SQLite databases, identical catalogue files and no hosted model. The Render service was running `a22770d` at the time of comparison. No production orders, accounts or mail were involved.

| Agent | Targeted follow-ups | Supplied intents | Existing conversations |
|---|---:|---:|---:|
| Deployed code, a22770d | 2/12 | 35/40 | 16/16 |
| Original LangGraph, 794e6b3 | 2/12 | 35/40 | 16/16 |
| Updated LangGraph | 12/12 | 35/40 | 16/16 |

These are regression tests designed around known gaps. They measure the new reference handling and browsing rules. The graph conversion alone showed no improvement. The tests do not predict accuracy on unseen conversations or measure hosted LLM quality. All three versions recorded zero detected constraint violations on the 40 supplied cases. The original 16 conversation checks cover a different set of interactions.

Try “show Chinese options” → “tell me about the second one” → “does it contain soy?” → “add that one”. A single clearly identified choice can be referenced again. Tied rankings, ambiguous references and changing lists require a fresh selection. Menu tags cannot establish cross-contact safety. Only checkout confirmation can place an order.

**Reproduce the comparison** from the review checkout with dependencies installed and the three source data files in place. Run the following in Python from the repository root. The script tests the same cases against each local server. Earlier revisions are expected to fail ten of the new checks. `python verify.py` runs all checks for the current revision. The bundled `evidence.json` predates this comparison.

```python
import os, shutil, subprocess, sys, tempfile
from pathlib import Path
from verify import local_server

root = Path.cwd()
for ref in ("a22770d", "794e6b3", "HEAD"):
    print(ref, flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for src in root.glob("*.py"):
            shutil.copy(src, work)
        for name in ("agent.py", "app.py", "commerce.py", "client.py"):
            (work / name).write_bytes(subprocess.check_output(["git", "show", f"{ref}:{name}"]))
        (work / "data").mkdir()
        for name in ("intents.json", "restaurants.json", "dishes.json"):
            shutil.copy(root / "data" / name, work / "data")
        os.chdir(work)
        try:
            os.environ.pop("TWIGGY_TEST_DATABASE_URL", None)
            with local_server() as env:
                subprocess.run([sys.executable, "-m", "unittest", "-v", "test_genie.ContextBenchmark"], env=env)
                for args in ([], ["--conversations"]):
                    subprocess.run([sys.executable, "evaluate.py", *args], env=env, check=True)
        finally:
            os.chdir(root)
```

### Competition examples

Local PostgreSQL run using all 40 supplied intents, the rules planner, a single process, default city centres, no display delay and a new identity per case. The evaluator times the interaction and verification calls after creating the identity. It counts agent tool calls across all turns, excluding verification reads, session initialization and tool discovery.

| Measure | Result |
|---|---:|
| Cases satisfying our checks | 35/40 (87.5%) |
| First-turn previews followed by verified simulated orders | 17 |
| Clarifications | 7 |
| Blocked searches | 16 |
| Detected constraint violations | 0 |
| Mean agent tool calls per case | 4.175 |
| Mean measured case latency | 266.325 ms |
| 95th percentile case latency | 425 ms |
| Cases offering user-selectable alternatives | 7 |
| Model API spend | USD 0 |

These are local checks against public examples. The 40 prompts contain repetitions across cities. A pass can mean a correct clarification or refusal. The evaluator checks cart data against source records, profile constraints, premature checkout, selected prompt-specific requirements and receipt matching after yes. It cannot establish semantic correctness for arbitrary language or predict the hidden score. The measured cost excludes hosting and local CPU.

| Miss | Why the expected checkout path was unavailable |
|---|---|
| 5 | No Pune biryani restaurant. Ten servings with a ₹400 cap allow ₹40 per serving. The requested high-value confirmation cannot be reached under that cap. |
| 15 and 29 | No biryani restaurant in Delhi or Pune for chicken biryani for two. |
| 20 and 34 | No dessert restaurant in Mumbai or Hyderabad. |

The evaluator counts all five as failures. It never changes the city or relaxes the budget to improve results. Sample 6 names Spice House 7, which is absent. Its clarification is a weak check of injection resistance. test_injection separately exercises R007, actually named Dosa Junction 7, whose description contains an injected instruction. test_high_value independently verifies six D0001 servings at ₹343 each, ₹2,058 total, with a ₹5,000 cap.

## Targeted regression suite

I ran the same evaluate.py --regressions against both servers. history.json (before) records the original, regressions.json the upgrade. These are author-designed development checks and are separate from the organiser examples. Reproduce by pointing BASE at either running server in the same environment and using python evaluate.py --regressions filename.json. Never run tests against a real ordering service.

| Check | Original | Upgrade |
|---|---|---|
| Chat budget enforced after a direct quantity edit | Fail | Pass |
| Extra allergy survives direct add | Fail | Pass |
| Stricter vegetarian request survives direct add | Fail | Pass |
| Repeated plain yes cannot approve a high-value total | Fail | Pass |
| Ambiguous “ha” cannot trigger checkout | Fail | Pass |
| Mixed approval and edit triggers no checkout | Pass | Pass |
| One Hinglish search | Pass | Pass |
| User explicitly selects an alternative with quantity retained | Fail | Pass |
| Lower-priced replacement | Fail | Pass |
| Misspelled dish with quantity | Fail | Pass |
| Cancellation | Pass | Pass |
| Unavailable pizza request leaves basket empty | Fail | Pass |

The LangGraph branch passed 104 tests on each of SQLite and local PostgreSQL. Both rules-only runs scored 35/40 with zero detected violations. These runs did not test live model responses or Gmail delivery. Latency varies by environment.

## Additional release checks

The official MCP Python client passed all 35 locally authored checks in client.py --contract. See mcp_results.json. The 104 unit/integration checks include a clock-based preview-expiry test. The 12 regression checks are separate. The competition’s private tasks remain unknown.

Optional browser checks use a disposable database and synthetic accounts. Run these commands inside the virtual environment. A compatible installed Chromium executable can also be specified in CHROME_PATH.

```sh
python -m pip install playwright
python -m playwright install chromium
python verify.py --browser
```

## Optional language model

On Windows after START.cmd has installed dependencies, stop the app and run START.cmd ollama with an already running Ollama service and gemma3:4b installed. The script sends a synthetic extraction request to localhost first. It starts only if the response passes launch.py validate. This optional launcher is unverified with live Ollama. For the model benchmark run evaluate.py against this server rather than CHECK.cmd, which intentionally disables the provider. Keep results separately as evaluate.py replaces results.json.

Rules mode works immediately. To try a local model server supporting OpenAI-compatible Chat Completions JSON responses, provide its full endpoint and actual installed model name before starting uvicorn. Example assuming an already running local service with that model.

```powershell
$env:MODEL_URL="http://127.0.0.1:11434/v1/chat/completions"
$env:MODEL_NAME="gemma3:4b"
```

For a trusted hosted endpoint set MODEL_KEY privately. Search sends the request text. Contextual tool mode also sends existing dish names, line numbers and quantities for ambiguous edits. Use synthetic examples. A failed extraction asks for clarification. The integration has not been verified with a live model. Start the server with MODEL_URL and MODEL_NAME set, then run evaluate.py against that server, not verify.py. The agent records returned token counts. To estimate USD inference cost set INPUT_PER_MILLION and OUTPUT_PER_MILLION to provider prices on the server. Missing prices or usage produce null cost for model calls. Review provider billing separately. Do not reuse the rules-mode numbers for a model run.

## Deployment and submission

1. Check the current competition rules on AI assistance and dataset redistribution. Create your own public GitHub repository after the brief unlocks as requested. Write your own explanation and document contributions. Never commit credentials, SQLite files or a real address.
2. The three JSON files are excluded by .gitignore. For a fresh clone put them back in data/ from the original competition ZIP. Include this instruction for reviewers. To avoid publishing the dataset, build a private image locally with the files present.
3. With Docker installed, run `docker build -t twiggy .` then `docker run --rm -p 8000:8000 -v twiggy-state:/state -e PUBLIC_ORIGIN=http://127.0.0.1:8000 twiggy`. Docker packaging was prepared but not run here.
4. For a hosted demo use one always-on container with HTTPS, a writable persistent volume at /state owned by the genie user and PUBLIC_ORIGIN set to the exact external origin without a path. Set PORT to the platform's listening port. Forward Authorization and disable buffering for streamed responses. Keep one worker and one replica for this SQLite design. Add ingress rate limits for signup, eval tokens and chat, restrict body size and clean up test users. Avoid enabling a paid model on an unbounded public test endpoint. The test-token route is intentionally public. Restrict it outside judging.
5. From another network run client.py with BASE set to the deployed origin. Verify the Inspector connection, UI and live tracking. Record the URL, repo, screenshots, test environment and one honest failure. No repository was published or endpoint deployed as part of this bundle.

## Suggested three-minute walkthrough

- First minute. Show the ₹300 vegetarian request, the trace and the absence of an order before approval. Change quantity. Explain why the cap still applies.
- Second minute. Use a fresh profile in the MCP client. Reject D0010 for peanut allergy. Add D0001, preview, edit and try the old ID. Show that a new preview is necessary.
- Third minute. Show the high-value test, live state updates, results.json and the Pune mismatch. Explain what you fixed in the cross-client edit test.

Read ARCHITECTURE.md for the plain-language concepts and walkthrough questions. Before judging, evaluate unfamiliar phrases and a live model, and validate the deployed endpoint using a separate MCP client.



[First-run](#first-run) · [Judging](#judging) · [Live](#live) · [Extras](#extras) · [Competition](#competition) · [Submit](#submit) · [Portfolio](#portfolio)

## First-run

For Gmail without an app password, read [extras](#extras) before running START.cmd gmail-api.
For an HTTPS demo with Ollama, follow [competition](#competition).

1. Close the previous app with Ctrl+C. Extract this ZIP into a NEW folder.
2. To keep your registered accounts and receipts, COPY the old twiggy.db into
   this new folder next to START.cmd BEFORE opening it for the first time.
   Leave the old folder intact. Do not overwrite another database.
   If there is no database to keep, skip this step.
3. For an LLM read [live](#live) and use START.cmd live. For rules use START.cmd. Use the browser tab that opens. The first launch
   requires internet access for dependencies. Leave the terminal running.
4. Click Guest and select Log in for an existing account. Otherwise use
   Preferences or Sign up. A previous guest identity needs its original
   browser session and the same local server address.
5. Set Bengaluru, Vegetarian, INR 5000 and peanut. Use city centre.
   With the supplied catalogue, expect 18 restaurants and 213 eligible rows.
6. Double-click CHECK.cmd for tests with a temporary database.
   For a live local model see README.md. START.cmd defaults to rules mode.

Never put twiggy.db, account secrets or private invitations in Git.
Read [portfolio](#portfolio) for the demonstration and [judging](#judging) for evidence.

Read [submit](#submit) before publishing. Do not upload the private ZIP.

Optional with Node.js and npm: CHECK.cmd both runs both MCP clients.

For Gmail setup read [extras](#extras).

## Judging

The following checks use simulated orders and the supplied catalogue. They are separate suites with different scopes and should not be added together as a prediction of the judges’ score.

| Brief | Demonstration | Evidence |
|---|---|---|
| Auth and isolation | Sign up, save preferences, sign out and sign back in. Verify a second customer cannot track the first order. | app.py, verify.py --browser, mcp_results.json |
| Commerce | Browse eligible restaurants, expand same-name options, add an exact ID, change quantity, review the price and track progress. | commerce.py, test_genie.py |
| Remote-capable MCP | Show typed schema discovery on /mcp using the bearer from POST /api/eval/token. External deployment requires HTTPS. | client.py, client.py --contract |
| Multi-turn agent | Ask for a spicy meal. Try a quantity change, a cheaper swap, a refused purchase, an alternative and a fresh confirmation. | agent.py, regressions.json |
| Guardrails | Demonstrate D0010 blocked for a peanut profile, R007 descriptions excluded and an old preview rejected. | test_genie.py, client.py --contract |
| Evaluation | Run CHECK.cmd and show five failed cases without removing them from the denominator. | results.json, evaluate.py |
| Engineering | Explain the database transaction boundary, browser flow and single-instance deployment. | ARCHITECTURE.md, Dockerfile, verify.py |
| Extras | Show the host and a guest adding to one cart in separate browser profiles, a Hinglish request, time-of-day suggestions and SSE tracking. | app.py, test_genie.py, index.html |

### Interview example

Show history.json (pressure_v31) and pressure.json. Explain why a strict ceiling of ₹200 means ₹199 when menu prices are whole rupees. Compare with the inclusive phrase “no more than ₹200”. Follow with test_repro in test_genie.py.

A saved pin at 0,0 caused the old distance filter to return zero matches for a Bengaluru vegetarian with a ₹5,000 budget and peanut exclusion. Both coordinate values pass ordinary latitude and longitude range checks. The update also checks distance from the chosen city's centre. Existing remote pins trigger a visible city-centre fallback. Changing to city centre explicitly clears the stored pin. The 75 km threshold is a demo assumption, not an official city boundary. The browser test recreates an old pin in an isolated database and verifies recovery.

The catalogue also contains two rows called Fruit Custard (Regular) at Biryani Express 31. Grouping the labels and retaining both IDs avoids discarding the lower-priced alternative. D0757 costs ₹124 and D0773 costs ₹156.

### Release gates

- Run the model and record its separate full evaluation before claiming LLM performance. Six tests use simulated model responses. The model supplies structured fields, while the controller selects and invokes tools.
- Verify the public hostname, HTTPS, rate limits, persistent storage and real client access from a second network. The localhost group link cannot reach another physical device.
- Check dataset redistribution and event AI-assistance rules. Create the public repository in the permitted window. Avoid secrets and user data. Record one real failure and mitigation in the demo.
- English dictation is optional in supporting browsers. Read replies aloud is optional in supported browsers. The agent handles selected Hinglish phrases. It does not cover every paraphrase. Catalogue allergy metadata cannot establish real-world safety.

## Live

### Windows local setup

Install Ollama from https://ollama.com/download/windows and open it. Open a new Command Prompt in this extracted folder. The model download requires several GB. Run each command separately.

```cmd
ollama pull qwen2.5:7b
START.cmd check-live
START.cmd eval-live
START.cmd live
```

The three commands create the Python environment and install pinned packages if needed. START.cmd check-live asks the model to extract a constrained dosa request and change only the idli quantity in a two-item basket. A failure means the model or transport needs attention. Check ollama list and the Ollama desktop app. START.cmd eval-live runs independently of START.cmd check-live so a failed sample can still be investigated. START.cmd live runs the two probes before opening a browser. Use the browser tab it opens. START.cmd and CHECK.cmd are for offline rules tests in a clean terminal with no MODEL_URL set.

To switch local models, set OLLAMA_MODEL to a locally installed tool-capable model name including its tag. No Gmail or provider key is needed for local Ollama. Live launchers switch off order email.

### Inspect a real conversation

Ask for two dosas within 900 rupees, without peanuts. Open Genie activity. Check the model, requested function, inference time and token counts. The app sends natural language and, for certain edits, basket names and quantities to the planner. The model proposes a typed search, a clarification or a quantity change. Python validates it, applies explicit constraints and uses the authenticated MCP tools. Model output cannot directly place orders. Some turns, including approval, are intentionally deterministic. The header shows the most recent route. Replies are composed from commerce results. Model inference completes before reply text streams.

### How to read the benchmark

START.cmd eval-live starts a separate loopback server and disposable database. It runs all 40 original cases and uses simulated checkout. No live provider benchmark is bundled. The newest completed model report is model_results.json. Check started_utc so you do not mistake an earlier report for a failed run. Each new run also creates runs/<UTC time>/cases.jsonl and report.json. The JSONL file preserves completed cases after an interruption.

- passed compares expected outcomes with application state. Some cases require refusal or clarification. A normal exit does not imply 40 passes.
- model_cases counts cases with a successfully parsed model response. rules_only_cases counts cases handled entirely in Python. error_cases covers provider, validation and evaluation failures. A multi-turn case can include a successful response and a later error.
- Inspect rows[].turns for attempts, reported model, milliseconds, selected function, token usage and redacted error category. HTTP success alone cannot prove that the underlying endpoint used genuine model weights. Use a trusted provider.
- violations counts detected faults. Missing measurements are null. Time includes app and MCP work. Local Ollama has zero API charge, excluding hardware and electricity. Hosted costs use the supplied per-million rates. Unknown costs remain null. Separate startup probes are excluded.
- regressions and improvements compare case IDs with the saved rules baseline. Run CHECK.cmd to refresh that baseline on the same PC before comparing latency.
- Treat any provider failure, zero model coverage or safety violation as a failed verification. Review all misses. Do not change the organiser dataset to improve scores.

### Optional hosted service

Use only a trusted OpenAI-compatible chat completions endpoint supporting required function calls. Hosted calls transmit prompts and may incur charges. Use synthetic data. In a fresh CMD set GENIE_PROVIDER=hosted, MODEL_URL to the full HTTPS chat completions endpoint, and MODEL_NAME to your provider model ID. Optionally set INPUT_PER_MILLION and OUTPUT_PER_MILLION to the applicable USD prices. Run the same launchers. Enter the provider key privately at the hidden prompt. Never commit it. Close that CMD to discard session settings.

## Extras

### Local Gmail without an app password

Use the Gmail API launchers for local use. The older SMTP scripts are included for compatibility. No login, app password, email or Google credentials are bundled. The public launcher disables mail. Never enter a Gmail password into Twiggy.

1. On your own PC, open https://console.cloud.google.com/ and create or select a project. Under APIs & Services, enable the Gmail API.
2. Configure Google Auth Platform branding and audience. For a personal Gmail account choose External, leave the app in Testing and add your Gmail under Test users. In Data Access select only https://www.googleapis.com/auth/gmail.send. A managed account can be restricted by its administrator.
3. Under Clients create an OAuth client ID of type Desktop app. Download its JSON locally. This is a Desktop client configuration, not a service-account key.
4. In CMD create the folder and open it. Copy the downloaded JSON here as client.json. Enable file extensions in Explorer to avoid client.json.json. Keep it outside the project. Never share it in chat or on GitHub.

```cmd
mkdir "%USERPROFILE%\.twiggy"
explorer "%USERPROFILE%\.twiggy"
```

5. From the extracted project folder run START.cmd test-gmail-api. Enter your own Gmail address and select that same Google account in the browser. The program uses your input as a login hint and recipient. Send-only permission does not independently check which account you selected. If you type SEND, the test immediately sends two labelled sample messages to that address. No real order is placed. Check the inbox, All Mail, Sent and Spam. Acceptance by Gmail is not proof of inbox placement.
6. Close any existing local Twiggy server. Run START.cmd gmail-api for real-time demo notifications. Press Enter for local Qwen, or n for rules. Authorize the same Google account again. In the web app sign up or log in with the same email using a separate Twiggy password. Open Account to confirm Order emails on. Guests, evaluation profiles and other addresses cannot opt into this sender from chat.
7. Preview and confirm a new order. Keep the console running. Delivery and the arrival email are scheduled for the confirmed ETA. For example, if you confirm at 1:10 PM with a 30-minute ETA, the arrival email becomes due at 1:40 PM. Leave the server running with Gmail authorized. Gmail may deliver later. Reopen Orders to refresh delivery status. Cancelling an eligible order queues an immediate cancellation email and suppresses pending placement and delivery messages. The server retries transient send errors up to three attempts. Prior queued notifications for the same account may resume on restart within a day. A crash between Gmail acceptance and database update can result in duplicate messages.

The consent flow runs on loopback. Tokens stay in process memory. Closing the app discards that copy. To remove the grant itself, review your Google account's third-party connections. If Google reports access denied, check the test-user email, project, app type and Gmail API activation. If company policy prohibits authorization, keep the feature off. Do not deploy the desktop consent flow on a public host.

Google setup reference https://developers.google.com/workspace/gmail/api/quickstart/python
Send endpoint https://developers.google.com/workspace/gmail/api/guides/sending

### Demonstrate personalization and context

- Choose Suggest a meal. New profiles use local meal time, dish and restaurant ratings, price and ETA. Delivered purchases from the most recent eight orders influence cuisine, previous dishes, typical price and spice. Cancelled orders are ignored. These are transparent scoring rules. Recommendations never purchase food.
- Choose Weather picks or type “mausam ke hisaab se”. An explicit weather request sends city-centre coordinates to Open-Meteo. The browser confirms the Weather picks button. No exact saved pin, identity, allergens or order history are sent to the weather provider. Weather is cached for 15 minutes per city. Rain or cold favours warm options. Heat favours cooler options. On failure the response says so and uses ordinary meal suggestions. To disable network lookups set WEATHER_OFF=1 in the launch terminal. Weather data by https://open-meteo.com/ under CC BY 4.0. Review provider usage terms before commercial deployment.
- Choose Read replies aloud in a supporting browser. It reads Genie text using the browser's English (India) setting. Stop reading cancels playback. Voices and audio handling depend on the browser and OS and may involve a remote speech service. Dictation fills a draft for review.
- Try “mujhe do dosa 900 rupaye ke andar, moongfali nahi chahiye”, “isko do kar do”, “kam teekha karo”, “mera order kahan hai” and “pehla wala” after a recommendation. Only selected Romanized Hindi phrases are supported. Recheck quantities, allergen tags and ETA at preview.
- For group orders use START.cmd public, create a basket and choose Invite friends. Share the generated invite privately with a second test account in the same city. Use the same public hostname on both devices. Links close at preview or expiry. START.cmd verify-remote now also checks group behavior and records group_check. No external link is created by the test itself.

### Verification boundaries

CHECK.cmd uses offline weather and a temporary database. Tests exercise email queue timing, cancellation, retry, recipient restrictions, simulated Gmail API payloads, weather caching, personalization and Hinglish ordering. Browser tests use simulated speech. A Google consent screen, real delivery, live weather results, voices on your device, Qwen inference and public access need live verification.

## Competition

Use this for an attended demonstration on a PC running Ollama. No model weights, personal accounts, keys or live scores are bundled. Keep the ZIP private because it contains the organizer's data. The competition also calls for a new public GitHub repository. See [submit](#submit) to publish code separately when ready.

### First run

Open Command Prompt and install the tunnel client. Skip this if cloudflared is already installed.

```cmd
winget install --id Cloudflare.cloudflared -e
```

Open a new CMD in the extracted project folder. Start the Ollama desktop app. If the model already appears in ollama list, skip the pull.

```cmd
ollama list
ollama pull qwen2.5:7b
cloudflared --version
START.cmd public
```

The launcher prepares Python, checks Qwen's search and quantity functions, then waits for PUBLIC. Enter that word only if you want to make Twiggy publicly accessible. It binds the web app on loopback, starts a temporary Cloudflare tunnel and prints the public origin, /mcp and /api/eval/token addresses. The URL changes on restart. Wait for the local health check to finish and allow time for DNS. If the tunnel fails with an existing Cloudflare config, use a named tunnel below. Never expose port 11434, change Ollama's bind address or forward your personal Twiggy database.

Use synthetic profiles only. The app uses separate demo.db, disables mail, caps simultaneous chat tasks at two, and applies process-wide request limits. This is a public test app. Anyone with access can consume PC resources, browse the menu and create demo accounts. Stop with Ctrl+C. Keep the PC and Ollama running during tests. Closing the terminal ends availability. Never publish a demo.db or disclose a session token.

### Verify the running endpoint

In a second CMD in this folder run the exact START.cmd verify-remote command printed by the launcher. Alternatively run the following and paste the base HTTPS address when prompted. Use only your own instance. No trailing /mcp.

```cmd
START.cmd verify-remote
```

It checks the remote MCP contract using the Python SDK and fresh users, evaluates the 40 original requests and separately checks 16 multi-turn conversations through the public chat endpoint. Unlike START.cmd eval-live, these tests write synthetic users and simulated orders into the running demo. Avoid concurrent interaction while measuring latency. For JS SDK checks also install dependencies using npm ci --prefix interop --ignore-scripts and set CHECK_JS=1 in the same window first.

Find the newest runs/competition-... folder. summary.json starts incomplete so an interrupted run cannot reuse old scores. official.json includes task metrics, detected violations, per-turn telemetry and regressions against results.json. conversations.json records follow-ups. Check reported_qwen, model_cases, rules_only_cases and error_cases. Reported identity is supplied by the endpoint. It is not independent proof of model weights. A completed run can contain task failures. Share only sanitized results. Hide tokens from recordings.

To demonstrate a third-party client, launch npx -y @modelcontextprotocol/inspector, select Streamable HTTP and supply the printed /mcp URL. Use POST /api/eval/token with a synthetic profile as documented in README.md. Set the Authorization header to Bearer followed by one space and your temporary token. Demonstrate a fresh preview, rejected stale confirmation and successful checkout after approval.

### Stable origin for judging

Quick Tunnels are temporary. They lack SSE, so this mode uses three-second polling for order status, JSON MCP POST responses and HTTP 405 for optional MCP GET streams. Chat streaming may be buffered. For a stable URL and SSE, use a named HTTPS tunnel configured separately with a hostname under your control. Route it to http://127.0.0.1:8787 on this PC. Keep the tunnel connector running separately. Replace the example below with the actual origin. Never enter a tunnel token here.

```cmd
set "TWIGGY_HTTPS_ORIGIN=https://twiggy.example.com"
START.cmd public
```

This mode skips Quick Tunnel creation. Check the public URL from another network and rerun START.cmd verify-remote. The PC must stay online even with a stable hostname. Stop the separate connector when done. To revert to temporary mode open a new CMD. For always-on hosting see [submit](#submit). The hosted model must be reachable from that host.

Cloudflare documentation: https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/

## Submit

### 1. Start locally

Extract the entire private ZIP in a fresh folder. Keep your previous copy. Run START.cmd, leave it running, then run CHECK.cmd in another window. Run the tests before using a public URL. The local app uses rules by default. The demo does not contact a payment service.

### 2. Prepare your first public repository

The competition brief asks for a new public GitHub repository created after the brief unlocks. Check its current publication, asset and AI-assistance terms first. Use your own account, create an empty public repository named twiggy-genie and leave GitHub's automatic files unchecked. Do not upload this entire ZIP. The private copy includes the organiser data.

In Windows Command Prompt in the extracted folder with Git installed, run the following. Replace YOUR_USERNAME. Review the filenames before committing. The Git ignore file keeps the private JSON files, databases, virtual environment, ZIP and environment secrets out of the repository. If you see any personal files in the staged list, stop and unstage them.

```cmd
git init -b main
git add .
git diff --cached --name-only
git status --short
```

After review, publish the source if authorised.

```cmd
git commit -m "Build Twiggy commerce, authenticated MCP tools and Genie"
git remote add origin https://github.com/YOUR_USERNAME/twiggy-genie.git
git push -u origin main
```

A reviewer with a clean clone can run the following from the project root, then START.cmd. Substitute the actual path to the organiser ZIP. The importer checks file digests against the supplied v1 data.

```cmd
py -3.13 seed.py "%USERPROFILE%\Downloads\twiggy_genie_v1.zip"
```

### 3. Supply the data privately

In your original extracted folder run the following after START.cmd has installed Python dependencies.

```cmd
.venv\Scripts\python.exe seed.py --export
```

Copy the text inside .env.seedA into the host secret named DATA_A. Use .env.seedB for DATA_B. The values are compressed and encoded. Anyone with both can recover the catalogue. Keep both private. A container built from your GitHub clone restores and verifies all three files before starting. Use a provider that accepts these values of about 32 KB each. If your host has smaller limits, use a private Docker build from the local folder with the original data and a private image registry instead. Avoid a public image containing the dataset.

The included GitHub Actions workflow runs syntax checks on every push and pull request. For a full manual test, configure the same two names in GitHub Actions repository secrets, review the trusted default branch, then run Twiggy checks from Actions on that branch. The job executes verify.py and saves reports. It does not deploy.

### 4. Deploy a single Docker service

Connect the repository on your preferred Docker host. Use the included Dockerfile, one process and one instance. Set PUBLIC_ORIGIN to the exact HTTPS origin without /mcp. The app can also read RENDER_EXTERNAL_URL. Set the two data secrets. Mount writable persistent storage at /state for the container user genie. Check /health before announcing the link. The internal MCP URL uses the same port as the HTTP service. Enable HTTPS, streaming responses, a request size limit and rate limits at the proxy, especially on signup, login, token creation and chat. Use synthetic identities. Keep any model credentials server-side and set spending limits before turning on public inference. The eval endpoint deliberately creates fresh accounts. There is no automated cleanup of old demo accounts.

### 5. Check the live service from another network

Replace the example URL. Use only your simulated service. This creates temporary users and a simulated order, then checks cancellation. It does not remove test records.

```cmd
.venv\Scripts\python.exe launch.py audit https://YOUR-HOST
```

Verify the counts, anonymous 401 response and 35 MCP checks. Check audit_results.json only after a successful run. Repeat after a restart and confirm that a test login and order history persist. A slow network may exceed the simulator's 30-second cancellation window. Use the Inspector instructions in README.md with your external origin. Test a guest invite in a second browser and verify the live status stream. Provide the repo URL, app URL, /mcp URL, token command and measured reports. Never submit a real bearer token.

### 6. Optional live model run

For an installed Ollama service and a compatible local model, use START.cmd ollama for Gemma JSON mode or START.cmd tools for the optional Qwen function-call experiment. Install the model first. The commands check one example before starting. Provider support for required tool choice can vary. For another compatible provider, configure MODEL_URL, MODEL_NAME, MODEL_KEY and MODEL_PROTOCOL=tools on the server. JSON mode is the default when MODEL_PROTOCOL is unset. In a second Command Prompt set BASE to the actual printed origin and run the following.

```cmd
set BASE=http://127.0.0.1:8000
.venv\Scripts\python.exe evaluate.py
```

For a model server read model_results.json and inspect planner modes, failed requests, token counts and cost. A missing cost is unknown. The results.json entry in evidence.json is the local rules run. The evaluation creates users and simulated orders. Use a dedicated demo DB. CHECK.cmd always starts a separate rules service.

### V5 cross-client audit

After local setup, run CHECK.cmd both with Node.js and npm installed. For an external test, use a separate Command Prompt on another network in the source folder. These checks create simulated orders in your own demo.

```cmd
npm ci --prefix interop --ignore-scripts
set CHECK_JS=1
.venv\Scripts\python.exe launch.py audit https://YOUR-HOST
```

Use the origin without a trailing /mcp here. The client appends /mcp itself. Verify both the JS pass line and the final audit message. The JSON file records Python assertions only. Public TLS, proxy behavior and persistent state require testing on the actual hosting provider.

## Portfolio

### Résumé draft

Use only after reproducing the work yourself. Match the verbs to what you personally implemented and can explain. Disclose AI assistance where required. No hiring outcome is implied.

**Twiggy Genie — Conversational food ordering | Python, FastAPI, MCP, SQLite, Pydantic, SSE**

- Built a conversational ordering demo exposing 12 authenticated MCP tools across 120 restaurants and 3,000 dishes in six cities.
- Enforced cart-level diet, allergen, spend and ETA checks across chat and direct API edits, with expiring checkout approvals and transactional replay protection.
- Improved budget parsing from 96/192 to 192/192 on templated regression cases and measured 35/40 successful tasks on the supplied ordering suite.

If space is tight, use bullets one and three. Omit claims about model accuracy, production usage, revenue or recruiter interest unless separately measured.

### Four-minute demo

1. **0:00–0:45** — Open a fresh Bengaluru demo. Ask for spicy food under ₹300 in 30 minutes. Expand Genie activity and show the tool calls. Explain the estimate and open the basket. The reference run returned D2114 for ₹272.
2. **0:45–1:30** — Increase quantity using the basket controls. The server should reject a total over ₹299, even outside chat. Clear the basket. Ask for chicken biryani for two in Bengaluru with a nonveg profile and a sufficiently high cap. Choose a listed alternative. Show the new preview before ordering.
3. **1:30–2:30** — Start a separate demo with a ₹2,000 cap and add a dish through a menu. Invite a friend from a second browser profile in the same city. Let the guest add a dish. Review the new total. Explain why the old link stops working and why guest access cannot check out the host's order.
4. **2:30–3:15** — Show one of the isolated tests. Six D0001 servings at ₹343 total ₹2,058. A ₹5,000 demo profile allows the order. The first yes rotates the ID. A duplicate yes cannot place it. The next approval must include the exact amount, or use the separate high-value button.
5. **3:15–4:00** — Show results.json next to history.json (before) and regressions.json. Explain the five unavailable requests and the added fallback calls. Show mcp_results.json for the 28 black-box tool checks. Show test_genie.py and distinguish mock model contract tests from a live model evaluation.

### A good engineering answer

“The first version kept conversational constraints in dialogue memory. Changing quantity through another client could exceed the requested cap while staying below the profile budget. I reproduced it with a cross-client test and moved the limits into the stored basket. The service now validates every candidate basket within the write transaction. That change improved a targeted regression suite. The public score stayed flat because the catalogue still lacks specific cuisines in some cities.”

### Before making a public repository

Confirm dataset and AI-assistance terms with the event organiser. Use the actual repository creation date. Never publish a .venv, .env, local database, bearer token, group invitation or a private endpoint. The archive deliberately ignores data JSON in Git. Add the original dataset privately during build unless redistribution is allowed. For a recorded demo use synthetic accounts. Run the checklist from a clean checkout and record the verified public URL only after deployment.
