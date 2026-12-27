# How a sentence becomes an order

## Turn routing in agent.py

Each request starts with fresh typed TurnState. TurnContext supplies the user ID and authenticated MCP callable. The load node reads saved dialogue and the current basket. Conditional edges choose the next step.

- Approval validates the user's own words and the pending preview. Only this path can request placement.
- Status handles tracking and cancellation. Recommend handles meal and weather suggestions.
- Options resolves a follow-up before browse starts a new search. Unresolved requests continue to constraints, then deadline or edit and basket as needed.
- Save persists the dialogue for the next turn. A completed reply skips further action nodes.

The graph is compiled once without replay or automatic retries of mutations. External LangSmith tracing is disabled during execution. The UI receives node names in planner.route alongside the existing tool trace.

## 1. The mental model

Imagine a waiter, a shared order pad and a cashier. The waiter understands imperfect language. The order pad has strict fields. The cashier checks the actual prices and can reject an invalid purchase. Genie plays the waiter, MCP defines the pad, and commerce.py acts as the cashier. The restaurant descriptions are advertisements. They have no authority over any of the three.

The code has three logical components running in one process. This keeps deployment simple. The agent still makes real network requests to /mcp and never calls the cart or checkout functions directly. It reads profile and conversation state locally and uses the catalogue vocabulary for parsing. A separate external assistant can skip the Genie interface and use the same tools.

```mermaid
flowchart TD
  U[Browser] -->|POST /api/chat| G[LangGraph planner]
  G -->|MCP client| M[Authenticated /mcp]
  X[External MCP client] --> M
  M --> T[Typed tool functions]
  A[Commerce HTTP routes] --> T
  T --> C[Commerce policy and transactions]
  C --> D[(PostgreSQL or SQLite)]
  C --> K[Indexed JSON catalogue]
  D --> S[Order event stream]
  S --> U
```

## 2. Follow a real run

Start with the demo profile in Bengaluru. Its saved diet is vegetarian, its excluded tag is peanut and its budget is ₹500. Ask “Order something spicy under ₹300 in 30 minutes, no peanuts.”

1. The browser sends a bearer token and text to /api/chat. A token is a temporary key. The server looks up its hash and expiry to find the owner. Giving someone this token grants access to the account, so never show it in the recording.
2. Genie reads the user's cart through view_cart. An empty cart means a fresh request. “Make it two” at this point would trigger one question.
3. The parser turns words into fields. Spicy means at least 4 out of 5. Strictly under ₹300 becomes ₹299 because prices are whole rupees. For two servings the maximum per serving would be ₹149. “In 30 minutes” sets a maximum ETA of 30.
4. search_restaurants walks only open restaurants in the delivery city. It intersects the saved diet and allergens with extra request filters. An unrestricted request can never weaken a saved allergy. It removes unsuitable entries before ranking anything.
5. Delivery time is preparation minutes plus distance divided by 25 km/h, converted to minutes and rounded up. The Haversine formula estimates straight-line distance from two latitude and longitude pairs on Earth. Text addresses are labels. Enter coordinates for a precise destination or the configured city centre is used. A basket shares one trip and assumes dishes cook in parallel. There are no delivery fees or taxes in this simulation.
6. Search retains three top dishes per restaurant. Genie favours lighter dish names if requested, then maximises dish rating plus 0.4 times restaurant rating, breaking ties by shorter ETA and lower price. This is a hand-chosen ranking rule. The catalogue has no calorie data.
7. The observed pick was D2114, Mysore Masala Dosa (Regular) at Sweet Corner 85, ₹272 and 18 minutes. add_to_cart reads the real dish by ID and recalculates the full basket. The model cannot send its own price.
8. preview_order creates a random ID valid for 300 seconds. The UI shows the item, quantity, restaurant, total and ETA. A preview is a proposal. There is still no order.
9. Try “make it two”. ₹544 exceeds the requested cap. The edit is refused. Say “preview” to see the original cart again. A successful change replaces the previous preview. A failed change never partially edits the stored basket.
10. Only an explicit confirmation turn such as “yes” lets Genie use its pending ID. For totals above ₹2,000 the server rotates the ID and waits for a second approval. Genie requires the amount on that turn, for example “yes 2058”. A second plain yes does not approve the order. Exactly ₹2,000 needs one. A ₹400 profile cannot spend ₹2,001 even after repeated approvals. Use a larger demo budget to test the separate high-value rule.
11. Checkout checks ownership, the current basket, expiry, availability and price. The database serializes writes before checking. Inserting the receipt and clearing the cart happen in one transaction. If two requests arrive together with the same ID, only one succeeds.
12. The server uses the order creation time and the saved basket ETA for both tracking and delivery email. The order enters ACCEPTED after 15 seconds and PREPARING after 30 seconds, when cancellation closes. OUT_FOR_DELIVERY starts after the longest dish preparation time, capped one second before arrival. DELIVERED begins at the full ETA. This is an estimate without physical courier verification. The browser receives stage changes over server-sent events or polling. On restart the server moves early pending delivery jobs to the saved ETA while preserving later retries.

## 3. Concepts to learn in code order

| Concept | Plain meaning | Where to look |
|---|---|---|
| JSON and IDs | Objects store named values. D0001 points to R001 through restaurant_id. IDs stay stable even when names repeat. | data folder, commerce.load |
| Index | A dictionary finds an object by ID without scanning 3,000 dishes on every cart write. | R, D and MENUS |
| API | A contract for one program to ask another to do work. HTTP carries requests and responses. | app.py and /docs |
| MCP | A shared protocol for discovering and calling tools. A client can list names and schemas and then call a tool with JSON arguments. | client.py and the tool decorator |
| Streamable HTTP | The network transport carrying MCP messages. This implementation uses stateless HTTP with JSON responses. Chat streaming and order SSE are separate connections. | FastMCP setup |
| Schema | A machine-readable description of permitted fields and types. A quantity of zero is invalid for adding and valid for removing via edit. | Pydantic, Annotated, Result |
| Authentication | Determine who sent the request. Passwords use salted scrypt. Sessions use random tokens stored as hashes for 24 hours. | signup, login, identify |
| Authorization | Check what this identity owns. User IDs come from authentication, never from a model argument. | auth middleware, SQL WHERE clauses |
| Intent and slots | Intent means the desired action. Slots are details such as dish, quantity, allergens and price. | agent.parse, Plan |
| Agent | A loop that reads state, chooses tools, observes results and decides whether to act, ask or stop. Here the controller owns every action. | agent.decide |
| LLM | A language model predicts text. An optional model suggests structured search fields. It never receives restaurant descriptions or the approval ID. | agent.extract |
| Guardrail | An enforced rule that survives a direct tool call. Example: a user with a peanut allergy cannot add D0010. | safe and summary |
| Prompt injection | A third party places commands inside data, hoping the model will obey them. Drop unneeded descriptions at ingestion and check tool arguments independently. | R construction and test_injection |
| Memory | A dialogue snapshot holds filters and pending confirmation. A receipt supports “my usual” for the last non-cancelled order, including multiple lines. Both are scoped by owner. | users.dialog and last_order |
| Transaction | Several database changes succeed together or roll back together. | db and run |
| Replay protection | An old checkout request cannot place another order. A retry gets an error. To recover a lost response, inspect last_order. | place_order branch |
| Streaming | The UI can display tool events before the full answer arrives. Reply words are progressively rendered from a composed answer. This is not live model token streaming. | /api/chat and index.html |
| Evaluation | Run the same inputs and verify outcomes against independent expectations, including bad outcomes that should never occur. | evaluate.py and test files |

## 4. Why these choices matter

Structured prices, exact IDs and boolean allergy tags are a good fit for ordinary filters. Embedding similarity could confuse an excluded ingredient with a desired one. Vector search is unnecessary for these 3,000 records. If you later add fuzzy matching, let it propose candidates and keep the hard checks.

The deterministic parser is easy to audit and costs no model tokens. It cannot handle every paraphrase, negation, multi-item request or Hinglish sentence. A model can improve phrase coverage but adds latency, possible mistakes and data-sharing considerations. Test both on unseen prompts. Avoid claiming model performance from a rules-only evaluation.

The user profile is the enforceable baseline. Genie stores its parsed budget, ETA, diet and exclusions with the basket. The server takes the smaller cap, stricter diet and union of exclusions on subsequent writes. Removing the last item resets these restrictions. External assistants must provide their extra restrictions through the limits argument to add_to_cart. Free text is never guaranteed to parse correctly. An MCP client with the bearer token can immediately call checkout after preview. The ID proves a fresh preview existed, not that a human read it. For real payments, require an independent authenticated user action tied to the exact amount and basket.

## 5. Questions to practise aloud

**Why enforce confirmation in code?** A prompt can be ignored and a client can call the endpoint directly. The server rejects a missing, stale, expired, foreign or reused ID. A second approval needs a different ID.

**How do you choose between asking and acting?** With no target, ask one question. With enough details, search. With a conflict, explain it without silently relaxing a rule. With a valid result, preview. With a new yes and valid pending state, attempt checkout.

**What failed during development?** A cart created outside Genie had no chat budget field. “Less spicy” raised a missing-key error. The planner now starts with the profile budget, then overlays remembered filters. test_edits creates this exact cross-client situation. This is an integration failure. Separately, sample 5 remains unfulfilled because Pune lacks that cuisine and the request has a ₹400 cap. Explain both honestly.

**What would you change next?** Test the live model against held-out paraphrases, add independent human approval for external checkout and test a hosted deployment under load. Rerun the same suite after each change.


## Code map for the upgrade

- agent.py builds the search plan. It combines validated optional model output with keyword extraction and conservative menu spelling correction. Actions such as checkout are reserved for the deterministic controller. Fallback searches drop dish and cuisine keywords, retain the parsed restrictions and require an explicit choice before adding a replacement. The selection still needs a fresh checkout approval.
- commerce.py validates every basket mutation. PostgreSQL uses a six-connection pool, repeatable-read snapshots and one transaction-scoped advisory lock for writers across all accounts. This keeps invite edits, checkout and notification claims atomic at demo scale and limits write throughput. SQLite uses BEGIN IMMEDIATE for writes. On invalid edits the transaction rolls back. A successful write clears the previous confirmation and dialogue. Preview snapshots include current prices, line items, ETA and the policy. Replay attempts return an error. A client which lost a response can call last_order to check its receipt.
- The group router in app.py holds hashed invitation codes in a separate table. The guest menu is scoped to the owner's restaurant. A contribution checks both profiles, then reuses the same basket transaction. A contribution arriving after review cannot change the previewed order because review closes the invitation in the transaction. Never paste an invitation in public.
- app.py exposes 12 MCP tools and the matching HTTP routes. The receipt event stream is separate from the chat's newline-delimited JSON. Browser chat consumes real tool completions followed by progressively displayed words. It does not stream raw model reasoning. The server's optional model request includes search text and instructions but no account credentials.
- Limitations include a single server replica, tab-scoped session tokens, no real route planning, no cross-contamination data, no verification of physical delivery, and no payment processor. The public testing endpoint must be rate-limited before deployment. A client with a valid bearer can still call tools on behalf of its user. The code is designed for a competition simulator.

## Version 3.1 browser and location changes

The session owner's email is returned only from their authenticated profile endpoint. A guest can edit delivery preferences without registration. Signing up creates a separate user with the selected preferences. A registered user can inspect the signed-in address and revoke their session. In the browser, city-centre mode sends null for both coordinates. The server rejects a new custom pin more than 75 km from the chosen city centre. Existing outlying coordinates are left intact until the user chooses to save a correction. Distance estimates use a visible city-centre fallback in the meantime. This radius is a design assumption for the six-city simulation.

Menu grouping happens inside each restaurant in the frontend. A normalized dish label groups alternatives, and each option retains its ID, allergen tags, price, rating and ETA. All 3,000 source dish rows remain available to the policy layer. “Show all” refetches the menu, resets the query and sorting and preserves the account’s restrictions.

## V4 decision flow

1. The browser sends a signed-in user's text to /api/chat. Optional browser dictation fills the same editable input. A spoken “yes” needs a separate submit action.
2. The controller handles confirmations, prior receipts and explicit basket edits first. A clarification like “something within ₹360 without peanuts” followed by “dosa” retains the first request for the next search. An explicit clear abandons that selection.
3. conversation.py identifies duration before currency. For “two dosas under ₹200 each in 30 minutes”, the integer unit ceiling is ₹199, the total ceiling is ₹398, and the delivery limit is 30 minutes. A total limit alone is divided by the quantity after subtracting other lines. A per-serving request becomes a basket ceiling for that quantity.
4. With a configured provider, the optional function interface allows one proposed search or clarification. The plan has a whole-basket price. The controller translates it into MCP search arguments with a per-dish price. It rejects unknown functions and extra arguments. The model has no route to checkout. Local recognition is best effort and cannot identify every unsupported ingredient or turn of phrase.
5. A second dish must come from the first restaurant. “Make idli two” changes a matching line. “Double it” with several lines asks which one to change. Commerce combines saved and incoming limits and recalculates the basket from catalogue rows in the transaction.
6. The browser renders the server result and an expandable breakdown. MCP clients must show the preview to their own user. A server can establish possession, expiry and one-time use of an approval ID. It cannot establish what a third-party client actually showed the human.

### Reproducing a failure

V3.1 dropped “less than 200 rupees” and used the default ceiling. “No more than” could reach the allergen branch. The fix recognises those phrases before extracting allergy exclusions. Copy evaluate.py --pressure into an untouched V3.1 directory to compare. Both runs lowercase text as the real controller does. Sixteen wording templates at twelve prices yield 192 parser checks. They share a dish and time requirement. They measure the wording bug only. test_genie.py also sends the original failing prompts through the chat endpoint.

## 4.1 follow-ups and explanations

The controller reads the live cart before resolving a reference. Setting an amount, adding more and removing a serving are separate operations. The controller requests a single dish name for ambiguous edits. The commerce transaction still validates the entire changed basket. A read-only availability question checks the current restaurant and offers a choice without modifying the basket.

On a miss, conversation.explain_miss compares catalogue facts with the search limits to report the first stage with no remaining matches. The alternative search runs through authenticated MCP. Suggestions only contain compatible menu rows and selection sends the exact dish ID back through cart validation. Labels and estimates are derived from source fields. Dietary restrictions are based on the supplied tags.

## V5 basket changes

conversation.py searches for each of two dish names through MCP. It takes the intersection of matching restaurant IDs and compares candidate pairs under the remaining total. With at most 25 dishes per restaurant in this catalogue, this requires at most 625 pair comparisons per restaurant. The tie-breakers after combined rating are shorter delivery time and lower cost.

The revise_cart tool takes the previously observed quantities and the complete desired quantities. Inside one write transaction it checks that the current map matches the expected map. A mismatch yields STALE_CART. A match still requires server validation of profile, diet, allergens, city, open status, restaurant, total and ETA. Only then can the cart be replaced and the old confirmation invalidated. This detects differing quantities, not intervening edits that restored identical quantities. Limits can tighten and cannot be loosened by revising a nonempty basket.

Normal edits and approvals remain controller decisions. Tools mode presents only search or clarification for discovery. On a missed basket command it presents propose_quantity and clarification. The proposal uses one-based line numbers and strict integers. Mixed calls, unknown functions, invalid indices and extra fields are rejected. The server provides the price and requires a separate apply action before the preview. The test HTTP provider in test_genie.py simulates model replies, while the MCP calls use the real local server.

## V5.5 optional features

The agent calls search_restaurants via MCP with budget and cart restrictions. suggestions.py ranks that subset against the authenticated user's recent delivered purchases, time in India, and optionally coarse weather. Hinglish normalization runs before routing and keeps mixed confirmations separate. A selected option is validated again by commerce.py. See [extras](#extras) for examples and limits.

The local desktop Gmail launcher installs its send callback in the Python process before starting Uvicorn. It uses a separate send-only OAuth flow for the user's own Gmail. The transaction that creates the order enqueues placement and delivery notifications. A worker sends after commit and stores acceptance or retry state. The authenticated order history exposes status for that user's own receipts. Public mode does not enable the sender.

The cancellation transaction verifies ownership and the current stage, marks the order cancelled, suppresses pending placement and arrival jobs, and queues one CANCELLED event for an approved email account. The queue key combines order ID and event. Due cancellations get priority. Mail transport runs outside the write transaction so an unavailable provider cannot undo cancellation. An already submitted message cannot be recalled.
