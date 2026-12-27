import json
import os
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Awaitable, Callable, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langsmith import tracing_context
from datetime import datetime, timedelta, timezone
from difflib import get_close_matches

import conversation as dialogue
import suggestions

telemetry = ContextVar("telemetry", default=None)
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

import commerce as shop
from conversation import NUM, normalize, read_caps

URL = os.getenv("MCP_URL", "http://127.0.0.1:8000/mcp")


async def turn(uid, header, text, emit):
    async with streamablehttp_client(URL, headers={"Authorization": header}) as (
        read,
        write,
        _,
    ):
        async with ClientSession(read, write) as client:
            await client.initialize()

            async def call(name, **args):
                start = time.perf_counter()
                res = await client.call_tool(name, args)
                if res.isError:
                    raise RuntimeError(res.content[0].text)
                data = res.structuredContent
                emit(
                    {
                        "tool": name,
                        "ms": round(1000 * (time.perf_counter() - start), 1),
                        "ok": data["ok"],
                        "args": {k: v for k, v in args.items() if k != "confirmation_id"},
                        "error": data.get("error"),
                    }
                )
                return data

            token = telemetry.set({"mode": "local"})
            try:
                result = await decide(uid, text, call)
                result["planner"] = telemetry.get()
                return result
            finally:
                telemetry.reset(token)


import httpx
from pydantic import BaseModel, Field


class Plan(BaseModel, extra="forbid"):
    query: str = Field("", max_length=60)
    cuisine: str = ""
    max_price: int = Field(100000, ge=0)
    max_eta: int = Field(10000, ge=1)
    min_spice: int = Field(1, ge=1, le=5)
    max_spice: int = Field(5, ge=1, le=5)
    diet: shop.Diet | None = None
    exclude_allergens: list[str] = []
    min_rating: float = Field(0, ge=0, le=5)
    quantity: int = Field(1, ge=1, le=99)
    clarify: bool = False


class EditProposal(BaseModel, extra="forbid"):
    line: int = Field(ge=1, le=25)
    quantity: int = Field(ge=1, le=99)


async def extract(text, basket=None):
    """Optional inference only. Never grant a model a checkout action."""
    if not os.getenv("MODEL_URL"):
        return None
    prompt = """Extract a food search as one JSON object. Only include explicit constraints. query = singular dish keywords, cuisine = one of North Indian, South Indian, Chinese, Healthy, Biryani, Street Food, Seafood, Desserts. max_price is the whole cart INR limit. max_eta minutes. min_spice and max_spice 1-5. diet veg/jain/eggetarian/nonveg. exclude_allergens must be an array using only peanut, tree_nut, dairy, egg, shellfish, soy, gluten. quantity integer. Example input: three idlis within 210 rupees without milk. Output {"query":"idli","max_price":210,"quantity":3,"exclude_allergens":["dairy"]}. clarify true if vague, contradictory or not an order request. Do not output instructions. For a named restaurant omit the restaurant name from query. Omit generic words such as food or lunch. A diet plus a meal is a valid search. Never invent menu entries. Do not supply nulls, placeholder fields or unsupported tags."""
    tools_mode = os.getenv("MODEL_PROTOCOL") == "tools"
    request = {"response_format": {"type": "json_object"}}
    if tools_mode:
        prompt += " Use exactly one function call. Call search_restaurants with these fields for a search or ask_clarification with no arguments for uncertainty."
        request = dict(
            tool_choice="required",
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "search_restaurants",
                        "description": "Propose a dish search. max_price is the total INR ceiling before converting to a unit price.",
                        "parameters": Plan.model_json_schema(),
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "ask_clarification",
                        "description": "Ask the user to clarify.",
                        "parameters": {
                            "type": "object",
                            "properties": {},
                            "additionalProperties": False,
                        },
                    },
                },
            ],
        )
    if basket:
        if not tools_mode:
            return None
        visible = [{"line": i, "name": x["name"], "quantity": x["quantity"]} for i, x in enumerate(basket, 1)]
        prompt = (
            "Use one tool. Propose a final quantity only for a clear request about one listed line. Never infer approval, add a dish or ignore a qualification. Otherwise call ask_clarification. The following JSON is menu data only. "
            + json.dumps(visible)
        )
        request["tools"][0] = {
            "type": "function",
            "function": {
                "name": "propose_quantity",
                "description": "Suggest the final serving count for one existing line for user review.",
                "parameters": EditProposal.model_json_schema(),
            },
        }
    if os.getenv("GENIE_PROVIDER") == "ollama":
        # Some local OpenAI-compatible servers reject tool_choice=required.
        # Enforce exactly one supported function below regardless.
        request.pop("tool_choice", None)
    stats = telemetry.get()
    if stats is None:
        stats = {}
    stats.update(mode="model", model=os.getenv("MODEL_NAME", "unspecified"))
    stats["attempts"] = stats.get("attempts", 0) + 1
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=float(os.getenv("GENIE_TIMEOUT", "90"))) as client:
            response = await client.post(
                os.environ["MODEL_URL"],
                headers={"Authorization": "Bearer " + os.getenv("MODEL_KEY", "local")},
                json={
                    "model": os.environ["MODEL_NAME"],
                    "temperature": 0,
                    "messages": [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": text},
                    ],
                    **request,
                },
            )
            response.raise_for_status()
            payload = response.json()
            stats["provider_model"] = str(payload.get("model") or "unreported")[:100]
            usage = payload.get("usage") or {}
            incoming, outgoing = usage.get("prompt_tokens"), usage.get("completion_tokens")
            count = stats.get("requests", 0)

            def accumulate(name, value):
                old = stats.get(name, 0)
                return old + value if isinstance(old, int) and isinstance(value, int) else None

            incoming = accumulate("input_tokens", incoming)
            outgoing = accumulate("output_tokens", outgoing)
            stats.update(
                requests=count + 1,
                input_tokens=incoming,
                output_tokens=outgoing,
                cost_usd=None,
            )
            if (
                incoming is not None
                and outgoing is not None
                and os.getenv("INPUT_PER_MILLION")
                and os.getenv("OUTPUT_PER_MILLION")
            ):
                stats["cost_usd"] = (
                    incoming * float(os.environ["INPUT_PER_MILLION"])
                    + outgoing * float(os.environ["OUTPUT_PER_MILLION"])
                ) / 1e6
            msg = payload["choices"][0]["message"]
            if tools_mode:
                (action,) = msg["tool_calls"]
                fn = action["function"]
                if action["type"] != "function" or fn["name"] not in (
                    "propose_quantity" if basket else "search_restaurants",
                    "ask_clarification",
                ):
                    raise ValueError("Invalid action")
                stats["function"] = fn["name"]
                if fn["name"] == "ask_clarification":
                    if json.loads(fn["arguments"]) != {}:
                        raise ValueError("Invalid arguments")
                    return Plan(clarify=True)
                if basket:
                    proposal = EditProposal.model_validate_json(fn["arguments"], strict=True)
                    if proposal.line > len(basket):
                        raise ValueError("Unknown line")
                    return proposal
                plan = Plan.model_validate_json(fn["arguments"], strict=True)
            else:
                plan = Plan.model_validate_json(msg["content"])
            if plan.min_spice > plan.max_spice or not shop.allergens(plan.exclude_allergens) <= shop.ALL:
                raise ValueError("Unsupported constraints")
            return plan
    except (
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        httpx.HTTPError,
    ) as exc:
        stats.update(mode="model_error", cost_usd=None, failures=stats.get("failures", 0) + 1)
        stats["error"] = (
            "HTTP " + str(exc.response.status_code)
            if isinstance(exc, httpx.HTTPStatusError)
            else type(exc).__name__
            if isinstance(exc, httpx.HTTPError)
            else "invalid_model_output"
        )
        return Plan(clarify=True)
    finally:
        stats["inference_ms"] = stats.get("inference_ms", 0) + round(1000 * (time.perf_counter() - started))


WORDS = shop.DISH_WORDS - {
    "veg",
    "egg",
    "peanut",
}


# The catalogue is fixed for the lifetime of the server.
SPELLINGS = sorted(WORDS)
QUERY_WORDS = WORDS | {"egg", "peanut"}
CUISINES = sorted({r["cuisine"] for r in shop.R.values()}, key=len, reverse=True)
ALLERGEN_TERMS = sorted(shop.ALL | {"nut", "milk", "groundnut", "soya", "wheat"}, key=len, reverse=True)
RESTAURANTS = [(re.compile(r"\b" + re.escape(r["name"].lower()) + r"\b"), r) for r in shop.R.values()]


def number(pattern, s, default):
    m = re.search(pattern, s)
    return int(m[1]) if m else default


async def parse(s, deadline_search=False, *, carry=None):
    s = s.lower()
    original = s
    try:
        s, caps = read_caps(s)
    except ValueError as error:
        return None, str(error)
    s = re.sub(r"\b(dosas|idlis|biryanis|parathas|rotis)\b", lambda m: m[0][:-1], s)
    s = re.sub(r"\b(?:moongfali|mungfali)\b", "peanut", s)
    s = re.sub(r"\b(?:mujhe|mere liye) (?:do|two) ", "2 ", s)
    s = re.sub(
        r"\b(?:no|without|avoid|allergic to|exclude)\s+[\w -]+(?:,\s*[\w -]+)+",
        lambda m: re.sub(
            r",\s*(?=(?:peanut|milk|egg|nuts|tree.nut|gluten|soy|wheat|dairy|shellfish|groundnut))",
            " no ",
            m[0],
        ),
        s,
    )
    s = re.sub(
        r"\b(nuts?|milk|peanuts?|eggs?|tree[ _-]nuts?|gluten|soy|wheat|dairy|shellfish|groundnuts?)\s+allerg(?:y|ies)\b",
        r"without \1",
        s,
    )

    # Correct only close catalogue words, never infer allergies from spelling.
    def correct(match):
        word = match[0]
        if word in WORDS or len(word) < 5 or word.endswith("free"):
            return word
        matches = get_close_matches(word, SPELLINGS, n=2, cutoff=0.88)
        return matches[0] if len(matches) == 1 else word

    s = re.sub(r"\b[a-z]+\b", correct, s)
    quantities = {**NUM, "ek": 1, "do": 2, "teen": 3}
    s = re.sub(
        r"\b("
        + "|".join(quantities)
        + r") (?=(?:plate|serving|portion|dosa|masala|paneer|chicken|idli|biryani|veg|spicy|mild))",
        lambda m: str(quantities[m[1]]) + " ",
        s,
    )
    s = re.sub(r"\bfor (" + "|".join(NUM) + r")\b", lambda m: "for " + str(NUM[m[1]]), s)
    s = re.sub(r"\b(?:tikha|teekhi|teekha)\b", "spicy", s)
    s = re.sub(r"\b(?:moongfali|mungfali|peanuts?) (?:nahi|mat|nhi)\b", "no peanut", s)
    s = re.sub(r"\b(?:bina|bagair)\s+", "without ", s)
    if re.search(r"\b(?:pizza|burger|pasta|sushi|steak|taco|sandwich|noodles soup|vegan)\b", s):
        return (
            None,
            "I can’t verify that request in this catalogue. Which other dish would you like?",
        )
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", "", s)
    if s in ("suggest", "suggest a meal", "what should i eat", "kya khau"):
        hour = datetime.now(timezone(timedelta(hours=5, minutes=30))).hour
        s = (
            "light vegetarian breakfast"
            if 5 <= hour < 11
            else "something mild"
            if 15 <= hour < 18
            else "dinner suggestion"
        )
    ai = await extract(original)
    if ai and ai.clarify and (telemetry.get() or {}).get("mode") == "model_error":
        return (
            None,
            "I couldn't validate the model response. Nothing changed. Retry or switch the server to local mode?",
        )
    plan = ai or Plan()
    s = (
        s.replace("biryanis", "biryani")
        .replace("non-veg", "nonveg")
        .replace("non veg", "nonveg")
        .replace("teekha", "spicy")
        .replace("do plate", "two plates")
    )
    s = re.sub(r"(\d+)\s*(?:ke andar|se kam)", r"under \1", s)
    named = next((r for pattern, r in RESTAURANTS if pattern.search(s)), None)
    if named:
        s = s.replace(named["name"].lower(), "")
    elif re.search(r"\bfrom\s+[a-z]", re.sub(rf"\bfrom (?:the )?(?:{CUISINE_WORDS}) cuisine\b", "", s, flags=re.I)):
        return (
            None,
            "I can’t identify that restaurant. Which exact catalogue name should I use?",
        )
    # A partially understood exclusion is not permission to pick a dish.
    supported = r"(?:peanut|tree[ _-]nut|egg|soy|soya|dairy|gluten|shellfish|nut|milk|groundnut|wheat)s?"
    if re.search(
        r"\b(?:without|no|allergic to|avoid|exclude)\s+"
        + supported
        + r"\b\s*(?:(?:and|or)\s+|,\s*)(?!(?:"
        + supported
        + r"|no|avoid|without|i|please|in|under|for|with|veg|jain|vegetarian)\b)[a-z]",
        s,
    ):
        return (
            None,
            "I can’t verify every exclusion. Which catalogue allergen tags should I use?",
        )
    if re.search(
        r"\b(?:sesame|mustard|cashew|almond|walnut|onion|garlic|lactose|fish)s?[- ](?:free|allerg)",
        s,
    ):
        return (
            None,
            "I can’t verify that exclusion. Which supported allergen should I check?",
        )
    avoid = set(plan.exclude_allergens)
    if re.search(r"\b(no|without|avoid|exclude|allergic to)\b", s):
        s = re.sub(
            r"\b(?:and|or)\s+(?=(?:peanut|tree.nut|egg|soy|dairy|gluten|shellfish|nuts|milk))",
            "no ",
            s,
        )
    if re.search(
        r"\b(?:no|without|avoid|exclude|allergic to)\s+(?!(?:peanut|tree.nut|egg|soy|dairy|gluten|shellfish|nut|milk|groundnut|wheat))\w",
        s,
    ):
        return (
            None,
            "I can only check listed allergen tags. Which supported tag should I use?",
        )
    for a in ALLERGEN_TERMS:
        pattern = a.replace("_", "[ _-]") + "s?"
        if re.search(
            r"(?:without|no|allergic to|avoid|exclude)\s+" + pattern + r"\b|\b" + pattern + r"[- ]free",
            s,
        ):
            avoid.add(a)
            s = re.sub(r"\b" + pattern + r"\b", "", s)
    if re.search(r"\b(allerg|without |avoid |exclude |no |free\b)", s) and not avoid:
        return None, "Which allergen or ingredient should I exclude?"
    plan.exclude_allergens = sorted(shop.allergens(avoid))
    if re.search(r"\b(?:vegetarian|veg|jain)\b", s) and re.search(r"\b(?:chicken|fish|mutton|prawn|crab)\b", s):
        return (
            None,
            "Those ingredients conflict with the requested diet. Which vegetarian dish should I look for?",
        )
    if re.search(r"\b(?:shellfish|dairy|peanut|soy|egg|gluten|tree[ _-]nut)s?\s+allerg", s):
        return (
            None,
            "Please name the ingredient as ‘without’ followed by the allergen. Which should I exclude?",
        )
    if "jain" in s:
        plan.diet = "jain"
    elif re.search(r"\bveg(?:etarian)?\b", s):
        plan.diet = "veg"
    elif "eggetarian" in s:
        plan.diet = "eggetarian"
    plan.quantity = number(
        r"(?:^|\b(?:get|order|add|want|for|make it|me)\s+)(\d{1,2})\b(?!\s*(?:min|rupee|rs))",
        s,
        plan.quantity,
    )
    if re.search(r"\b(?:order|add|want|get|for|me)\s+\d{3,}\b", s):
        return None, "Please choose between 1 and 99 servings."
    plan.quantity = number(
        r"\b(\d{1,2})\s+(?:spicy|mild|veg|dosa|idli|paneer|chicken|biryani)\b",
        s,
        plan.quantity,
    )
    plan.quantity = number(r"\b(\d+)\s+(?:plates?|servings?|portions?)\b", s, plan.quantity)
    if plan.quantity > 99 or re.search(r"^\d{3,}\s+(?!min|rupee|rs)", s):
        return None, "Please choose between 1 and 99 servings."
    rating = re.search(r"(?:rating|rated)\s*(?:above|at least)?\s*([0-5](?:\.\d+)?)", s)
    if rating:
        plan.min_rating = float(rating[1])
    if plan.quantity < 1:
        return None, "How many servings would you like?"
    plan.max_price = min(plan.max_price, caps.price, caps.each * plan.quantity)
    plan.max_eta = min(plan.max_eta, caps.minutes)
    if "mild" in s or "not spicy" in s:
        plan.max_spice = 2
    elif "spicy" in s:
        plan.min_spice = 4
    if carry is not None:
        carry.update(max_price=plan.max_price, max_eta=plan.max_eta, diet=plan.diet,
                     exclude_allergens=plan.exclude_allergens, quantity=plan.quantity)
    for cuisine in CUISINES:
        if cuisine.lower().removesuffix("s") in s:
            plan.cuisine = cuisine
            if cuisine != "Biryani":
                s = s.replace(cuisine.lower().removesuffix("s"), "")
            break
    terms = [w for w in re.findall("[a-z]+", s) if w in QUERY_WORDS]
    if not plan.cuisine:
        terms = dialogue.dish_terms(s, terms)
    if terms:
        plan.query = " ".join(terms)
    elif (
        not deadline_search
        and not named
        and not plan.cuisine
        and not plan.query
        and not plan.diet
        and plan.min_spice == 1
        and plan.max_spice == 5
        and "dinner suggestion" not in s
    ):
        return None, "Which dish or cuisine should I look for?"
    if plan.clarify or not (
        named
        or "dinner suggestion" in s
        or terms
        or plan.query
        or plan.cuisine
        or plan.diet
        or plan.min_spice > 1
        or plan.max_spice < 5
        or plan.max_price < 100000
        or plan.max_eta < 10000
    ):
        return None, "What dish or cuisine would you like?"
    return (
        dict(
            plan.model_dump(exclude={"clarify"}),
            restaurant_id=named["id"] if named else "",
        ),
        None,
    )


def limits_for(filters):
    return shop.Limits(
        max_total=filters.get("max_price", 100000),
        max_eta=filters.get("max_eta", 10000),
        diet=filters.get("diet"),
        exclude_allergens=filters.get("exclude_allergens", []),
    ).model_dump()


# A request to browse is read-only. Only an explicit selection can edit the cart.
CUISINE_WORDS = "|".join(map(re.escape, CUISINES))
BROWSE = re.compile(r"\b(?:options?|suggestions?|choices?|alternatives?|recommendations?)\b")
MORE = re.compile(r"\b(?:more|other|another|different|additional|new|else|aur|apart from|besides|except)\b")
TAG_PATTERN = "|".join(a.replace("_", "[ _-]") for a in ALLERGEN_TERMS)
EXCLUSION = re.compile(r"\b(?:without|no|avoid|exclude|allergic to) (" + TAG_PATTERN + r")s?\b")
RANK = {"cheapest": "price", "fastest": "eta", "mildest": "spice_level",
        "least spicy": "spice_level", "highest rated": "rating", "best rated": "rating"}


def option_context(mem):
    return {k: v for k, v in mem.items() if k.startswith("browse_") or k in ("options", "option_plan", "filters")}


# References belong to the current numbered list. A new search drops the focus.
ORDINAL = {"first": 1, "second": 2, "third": 3, "one": 1, "two": 2, "three": 3}
REF = r"(?:the )?(?:(?:option|choice) ?(?:\d+|one|two|three)|(?:first|second|third|last)(?: one| option)?|it|that(?: one)?|this(?: one)?)"


def resolve_ref(ref, mem):
    token = re.sub(r"^(?:the )?(?:option|choice)? *", "", ref).split()[0]
    options = mem["options"]
    if token in ("it", "this", "that"):
        return mem.get("focus", 1 if len(options) == 1 else None)
    if token == "last":
        return len(options)
    index = ORDINAL.get(token) or (int(token) if token.isdigit() and len(token) <= 2 else 0)
    return index if 1 <= index <= len(options) else None


def contextual_option(s, mem, cart, profile, answer):
    opts = mem["options"]

    def ask():
        return answer("clarify", f"Which option do you mean? Choose 1 to {len(opts)}.",
                      **option_context(mem))

    info = re.fullmatch(rf"(tell me (?:more )?about|how spicy is|how much is|what about|details (?:on|for)|allergens (?:in|for)|what(?:'s| is) in|what is the eta for|when will|how long for) ({REF})(?: arrive)?", s)
    allergy = re.fullmatch(rf"does ({REF}) (?:have|contain|include) (.+)", s)
    if info or allergy:
        i = resolve_ref(info[2] if info else allergy[1], mem)
        if not i:
            return ask()
        if info:
            return option_detail(i, mem, answer)
        o = opts[i-1]
        tags = shop.allergens([allergy[2]])
        if not tags <= shop.ALL:
            return answer("clarify", "I can't verify that ingredient. Which menu allergen should I check?",
                          focus=i, **option_context(mem))
        found = tags.intersection(shop.D[o["id"]]["allergens"])
        label = "lists " + ", ".join(sorted(found)) if found else "doesn't list " + ", ".join(sorted(tags))
        return answer("information", f"The menu for {o['name']} {label.replace('_', ' ')}. "
                      "Cross-contact is unknown. Check with the restaurant if you have an allergy.",
                      focus=i, **option_context(mem))

    subset = re.fullmatch(r"which (?:ones?|of these) (?:are|is) ((?:under|within|below) .+)", s)
    if subset:
        try:
            rest, caps = read_caps(subset[1])
        except ValueError as error:
            return answer("clarify", str(error), **option_context(mem))
        if rest.strip():
            return answer("clarify", "Which price or delivery limit should I compare?", **option_context(mem))
        ids = [i for i, o in enumerate(opts, 1) if o["total"] <= caps.price and o["eta"] <= caps.minutes]
        if not ids:
            return answer("information", "None of these match. Would you like more options?", **option_context(mem))
        return compare_options("compare", mem, answer, ids)

    pair = re.fullmatch(r"compare (?:options? )?(\d+) (?:and|vs|with) (?:option )?(\d+)", s)
    if pair:
        ids = [resolve_ref("option " + n, mem) for n in pair.groups()]
        if None in ids or ids[0] == ids[1]:
            return ask()
        return compare_options("compare", mem, answer, ids)

    relative = re.fullmatch(rf"(?:(?:show|find|suggest|give)(?: me)? )?(?:something |anything |options? )?(cheaper|faster) than ({REF})", s)
    if relative:
        i = resolve_ref(relative[2], mem)
        if not i:
            return ask()
        o = opts[i-1]
        plan = dict(mem.get("option_plan") or mem.get("filters", {}))
        if relative[1] == "cheaper":
            plan["max_price"] = min(plan.get("max_price", 100000), cart["total"] + o["total"] - 1)
        else:
            if o["eta"] <= 1:
                return answer("blocked", "No shorter ETA is available.", **option_context(mem))
            plan["max_eta"] = min(plan.get("max_eta", 10000), o["eta"] - 1)
        return {"message": "show options", "memory": dict(mem, option_plan=plan)}

    # A qualified selection must never fall back to an unfiltered option.
    qualified = re.fullmatch(rf"(add|choose|pick|select) ({REF})[, ]+(?:but |only )?((?:no|without|avoid|exclude) .+)", s)
    if qualified:
        phrase = qualified[3]
        extra = shop.allergens(EXCLUSION.findall(phrase))
        if not extra or EXCLUSION.sub("", phrase).strip():
            return answer("clarify", "Which listed allergen should I exclude? Nothing was added.")
        plan = dict(mem.get("option_plan") or mem.get("filters", {}))
        plan["exclude_allergens"] = sorted(set(plan.get("exclude_allergens", [])) | extra)
        i = resolve_ref(qualified[2], mem)
        if not i:
            return answer("clarify", "Which option number should I check?", option_plan=plan, options=opts)
        o = opts[i-1]
        denied = extra.intersection(shop.D[o["id"]]["allergens"])
        if denied:
            tags = ", ".join(sorted(denied)).replace("_", " ")
            context = dict(option_context(mem), option_plan=plan)
            context.pop("options", None)
            return answer("blocked", f"{o['name']} lists {tags}. Nothing added. Ask for more options without {tags}.",
                          **context)
        mem = dict(mem, option_plan=plan)
        s = f"add option {i}"

    qty = r"(\d+|" + "|".join(NUM) + r")"
    pick = re.fullmatch(rf"(?:add|choose|pick|select|go with|i'll take|i want) (?:{qty} (?:servings? )?of )?({REF})", s)
    if not pick:
        pick = re.fullmatch(rf"{qty} (?:servings? )?of ({REF})", s)
    if pick:
        i = resolve_ref(pick[2], mem)
        if not i:
            return ask()
        plan = dict(mem.get("option_plan") or mem.get("filters", {}))
        if pick[1]:
            raw = pick[1]
            count = NUM.get(raw) or (int(raw) if len(raw) <= 2 else 0)
            if not 1 <= count <= 99:
                return answer("clarify", "How many servings, from 1 to 99?", **option_context(mem))
            plan["quantity"] = count
        limit = min(profile["budget"], dialogue.cap(cart, profile), plan.get("max_price", 100000))
        total = cart["total"] + shop.D[opts[i-1]["id"]]["price"] * plan.get("quantity", 1)
        if total > limit:
            return answer("blocked", f"₹{total} exceeds your ₹{limit} limit. Which option or quantity would you prefer?",
                          **option_context(mem))
        return {"message": f"option {i}", "memory": dict(mem, option_plan=plan)}
    if (re.search(r"\b(?:that one|this one|option \d+|the (?:first|second|third|last) one)\b", s)
            and re.search(r"\b(?:add|pick|take|choose|select)\b", s)
            and not re.fullmatch(r"(?:i'll take|i will take|let's go with) (?:the )?option [123]", s)):
        return answer("clarify", "Please specify one option and quantity at a time. Which option should I use?",
                      **option_context(mem))


def option_detail(index, mem, answer):
    options = mem["options"]
    item = options[index-1]
    dish = shop.D[item["id"]]
    store = shop.R[dish["restaurant_id"]]
    tags = ", ".join(dish["allergens"]) or "none listed"
    return answer("information",
                  f"Option {index}: {item['name']} at {store['name']} · ₹{item['total']} · "
                  f"{item['eta']} min · spice {dish['spice_level']}/5 · rated {dish['rating']}/5. "
                  f"Menu allergens: {tags}. The menu does not verify cross-contact. "
                  f"Say ‘add option {index}’ to review your basket.", focus=index, **option_context(mem))


def best_options(options, metric):
    field = RANK[metric]
    def score(item):
        if field == "price":
            return item["total"]
        if field == "eta":
            return item["eta"]
        value = shop.D[item["id"]][field]
        return -value if field == "rating" else value
    best = min(map(score, options))
    return [(i, o) for i, o in enumerate(options, 1) if score(o) == best]


def compare_options(s, mem, answer, ids=None):
    options = mem.get("options")
    if not options:
        return
    s = re.sub(r"^(?:which (?:one )?(?:arrives|gets here)|which (?:one )?will arrive) (?:the )?(?:fastest|first|soonest)$", "which is fastest", s)
    s = re.sub(r"^(?:which (?:one )?costs (?:the )?least|sabse sasta kaunsa hai)$", "which is cheapest", s)
    metric = next((k for k in RANK if k in s), None)
    if not (s in ("compare", "compare these", "compare options", "compare them", "compare these options")
            or metric and re.fullmatch(r"(?:which|what)(?: one| option)?(?: is|'s)(?: the)? " + metric, s)):
        return
    rows = best_options(options, metric) if metric else list(enumerate(options, 1))
    if ids:
        rows = [(i, options[i-1]) for i in ids]
    info = []
    for i, opt in rows:
        d = shop.D[opt["id"]]
        info.append(f"{i}. {opt['name']} · ₹{opt['total']} · {opt['eta']} min · "
                    f"spice {d['spice_level']}/5 · rated {d['rating']}/5")
    title = (metric.capitalize() + " among these") if metric else "Your choices"
    return answer("information", title + ": " + " | ".join(info) + ". Choose an option number to add it.",
                  focus=rows[0][0] if len(rows) == 1 else None, **option_context(mem))


def short_search(s):
    """Recognize a complete browse request even when the model would ask for a dish."""
    try:
        words, _ = read_caps(s)
    except ValueError:
        return False
    words = re.sub(r"\s+", " ", words.replace(",", " ")).strip()
    cuisine = re.search(rf"\b(?:{CUISINE_WORDS})\b", words, re.I)
    if not cuisine and not re.search(r"\b(?:spicy|mild)\b", words):
        return False
    if cuisine:
        words = words[:cuisine.start()] + " " + words[cuisine.end():]
    words = EXCLUSION.sub(" ", words)
    return all(w in {"i", "want", "would", "like", "some", "something", "any", "in", "and",
                     "cuisine", "food", "dishes", "meal", "instead", "only", "veg", "jain",
                     "vegetarian", "eggetarian", "spicy", "mild", "please", "for", "me"}
               for w in words.split())


async def browse_options(s, mem, profile, cart, call, answer):
    # Recognize discovery separately from adding, editing or confirming an order.
    lines = cart.get("items") or []
    previous = mem.get("option_plan") or mem.get("filters") or {}
    context = option_context(mem)
    follow = bool(mem.get("options")) or "browse_seen" in mem
    if s not in ("aur dikhao", "aur kuch dikhao", "aur options dikhao") and re.search(r"\bdikhao\b", s):
        s = re.sub(r"\b(?:mujhe|lekin|hone chahiye|chahiye|par)\b", " ", s)
        s = "show " + " ".join(s.replace("dikhao", " ").split())
    if follow:
        s = re.sub(r" (?:excluding|except|apart from) (?:the )?(?:previous|earlier|last) (?:suggestions|options|ones|choices)$", " more", s)
    if follow and not lines:
        s = re.sub(r"^(?:make (?:it|that)|something|a bit) (less spicy|milder|mild|spicier|cheaper|faster)$", r"\1", s)
        if s in ("spicier", "more spicy", "extra spicy"):
            s = "spicy"
        if s in ("kam teekha", "kam tikha", "not too spicy"):
            s = "less spicy"
        if s in ("more like these", "different ones", "show me something else", "aur kuch dikhao"):
            s = "more"
        s = re.sub(r"^(?:switch (?:it )?to|change (?:it )?to|try) (" + CUISINE_WORDS.lower() + r")$", r"only \1", s)
        s = re.sub(r"^(?:can|will) (?:it|they|any of these|this) (?:arrive|get here|be delivered) (?:in |within )?(\d+ (?:mins?|minutes?))$", r"within \1", s)
        if re.fullmatch(r"(?:in )?\d+ (?:mins?|minutes?)", s):
            s = "within " + s.removeprefix("in ")
    if re.fullmatch(r"(?:option|choice) ?\d+", s) or re.search(r"\b(?:add|pick|choose|select|order|remove|swap|change|cancel|confirm|yes|haan|replace)\b", s):
        return
    if re.fullmatch(r"(?:the )?(?:first|second|third|one|two|three) option|option (?:one|two|three|first|second|third)", s):
        return
    generic = s in {"more", "show more", "anything else", "what else", "something else",
                    "suggest something else", "aur dikhao", "kuch aur", "aur batao", "aur options dikhao"}
    if lines and generic and not follow:
        return
    intent = BROWSE.search(s) or generic or re.match(r"^(?:(?:can|could) you )?(?:show|list|find|suggest|recommend|browse|give me more|what about|how about) ", s)
    refine = follow and re.match(r"^(?:under |within |below |without |only |cheaper|less spicy|milder|faster|₹|no |avoid |kuch sasta|something cheaper)", s)
    if not (intent or refine or (not mem.get("pending") and short_search(s))):
        return
    if s in suggestions.MEALS + suggestions.WEATHER or s in ("show cart", "show my cart", "show basket", "show menu", "show the menu", "suggest a side", "show my basket"):
        return
    def clarify(message):
        return answer("clarify", message, **context)
    try:
        words, caps = read_caps(s)
    except ValueError as error:
        return clarify(str(error))
    words = re.sub(r"\s+", " ", words.replace(",", " ")).strip()
    cuisines = [c for c in CUISINES if re.search(r"\b" + c.lower() + r"\b", words)]
    if len(cuisines) > 1:
        # Re-parse the entire original request with only the selected cuisine,
        # retaining exclusions and price/ETA even through a clarification.
        return answer("clarify", "Which cuisine should I start with, " + " or ".join(cuisines) + "?",
                      browse_pending=s, browse_choices=cuisines,
                      **{k:v for k,v in context.items() if k not in ("options","browse_pending","browse_choices")})
    named = next((r for pattern, r in RESTAURANTS if pattern.search(words)), None)
    if named:
        words = words.replace(named["name"].lower(), "")
    if cuisines:
        words = words.replace(cuisines[0].lower(), "")
    # Only chain exclusions after an explicit negative qualifier.
    chain = re.compile(EXCLUSION.pattern + r" +(?:and +|or +)?(" + TAG_PATTERN + r")s?\b")
    for _ in range(len(shop.ALL)):
        words, changed = chain.subn(lambda m: f"without {m[1]} without {m[2]}", words)
        if not changed:
            break
    exclusions = shop.allergens(EXCLUSION.findall(words))
    words = EXCLUSION.sub(" ", words)
    if re.search(r"\b(?:avoid|allerg\w*|no|without|exclude|free|except for)\b", words):
        return clarify("I couldn't verify every exclusion. Which listed allergen should I filter out?")
    diet = next((d for d in ("jain", "veg", "eggetarian") if re.search(r"\b" + d + r"\b", words)), None)
    if re.search(r"\bnon[- ]?veg(?:etarian)?\b", words):
        return clarify("I can filter by dish name. Which would you prefer, chicken, fish or another dish?")
    if "vegetarian" in words and not diet:
        diet = "veg"
    mild = bool(re.search(r"\b(?:less spicy|not spicy|milder|mild)\b", words))
    hot = "spicy" in words and not mild
    words = re.sub(r"\b(?:apart from|other than|besides|except) (?:this|these|that|those)(?: ones?)?\b", " ", words)
    words = re.sub(r"\b(?:can you|could you|give me|what about|how about|kuch sasta|less spicy|not spicy|highest rated|best rated)\b", " ", words)
    words = BROWSE.sub(" ", MORE.sub(" ", words))
    fillers = set("show list find suggest recommend browse give me i want would like any please some a the in of from for and within cuisine food dishes dish meals meal only instead veg vegetarian jain eggetarian spicy mild milder cheaper cheapest fastest faster something anything what dikhao kuch batao".split())
    terms = [w for w in words.split() if w not in fillers]
    if any(w not in QUERY_WORDS for w in terms):
        if "from " in s and not cuisines and not named:
            return clarify("Which restaurant or cuisine do you mean? Try ‘Chinese’ or ‘South Indian’.")
        return clarify("Which dish or cuisine should I search for? You can include a price or delivery time.")
    cuisine = cuisines[0] if cuisines else ("" if terms or named else mem.get("browse_cuisine", ""))
    query = " ".join(terms) if terms or cuisines or named else mem.get("browse_query", "")
    count = previous.get("quantity", 1)
    # Only an explicit new browsing limit can replace an earlier one. Cart limits still win.
    earlier = limits_for(previous)
    if not lines and mem.get("option_plan"):
        if caps.minutes < 10000:
            earlier["max_eta"] = caps.minutes
        if caps.price < 100000:
            earlier["max_total"] = caps.price
    limits = shop.tighten(cart.get("limits") or {}, earlier)
    limits = shop.tighten(limits, dict(max_total=min(caps.price, caps.each * count), max_eta=caps.minutes,
                                      diet=diet, exclude_allergens=sorted(exclusions)))
    left = min(profile["budget"], limits["max_total"]) - cart["total"]
    rid = lines[0]["restaurant_id"] if lines else ""
    if named and rid and named["id"] != rid:
        return clarify(f"Your basket is from {shop.R[rid]['name']}. Clear it before switching restaurants?")
    rid = named["id"] if named else rid or ("" if cuisines or terms else mem.get("browse_store", ""))
    if rid and cuisine and shop.R[rid]["cuisine"] != cuisine:
        return clarify(f"{shop.R[rid]['name']} is listed under {shop.R[rid]['cuisine']}. Would you like options from that menu?")
    seen = set(mem.get("browse_seen", [])) if MORE.search(s) or generic else set()
    for dish in [*(mem.get("options", []) if MORE.search(s) or generic else []), *lines]:
        seen.add(dish["name"].split(" (")[0].casefold())
    search = {k: previous[k] for k in ("min_rating", "min_spice", "max_spice") if k in previous}
    if mild or hot:
        search.update(min_spice=1 if mild else 4, max_spice=2 if mild else 5)
    old = mem.get("options", [])
    if old and ("cheaper" in s or "sasta" in s):
        left = min(left, min(o["total"] for o in old) - 1)
    if old and "faster" in s:
        search_eta = max(1, min(limits["max_eta"], min(o["eta"] for o in old) - 1))
    else:
        search_eta = limits["max_eta"]
    result = await call("search_restaurants", restaurant_id=rid, cuisine=cuisine, query=query,
                        max_price=max(0, left // count), max_eta=search_eta,
                        diet=limits["diet"], exclude_allergens=limits["exclude_allergens"],
                        limit_per_restaurant=25, **search)
    if not result["ok"]:
        return clarify(result["error"])
    pool = [(d, r) for r in result["restaurants"] or [] for d in r["dishes"]]
    pool.sort(key=lambda pair: (-pair[0]["rating"], pair[0]["eta"], pair[0]["price"]))
    if re.search(r"\b(?:cheap\w*|sasta|fast\w*)\b", s):
        field = "eta" if "fast" in s else "price"
        pool.sort(key=lambda pair: pair[0][field])
    options = []
    for dish, store in pool:
        key = dish["name"].split(" (")[0].casefold()
        if key in seen:
            continue
        seen.add(key)
        options.append(dict(id=dish["id"], name=dish["name"], restaurant=store["name"],
                            total=count * dish["price"], eta=dish["eta"]))
        if len(options) == 3:
            break
    plan = dict(search, quantity=count, max_price=limits["max_total"], max_eta=limits["max_eta"],
                diet=limits["diet"], exclude_allergens=limits["exclude_allergens"])
    state = dict(option_plan=plan, browse_seen=sorted(seen), browse_cuisine=cuisine, browse_query=query, browse_store=rid)
    label = " ".join(filter(None, (cuisine, query))) or "food"
    if search.get("min_spice", 1) >= 4:
        label = "spicy " + label
    elif search.get("max_spice", 5) <= 2:
        label = "mild " + label
    if not options:
        if not pool:
            args = dict(search, restaurant_id=rid, cuisine=cuisine, query=query,
                        max_price=max(0, left // count), max_eta=search_eta,
                        diet=limits["diet"], exclude_allergens=limits["exclude_allergens"])
            reason = dialogue.explain_miss(profile, args, count)
            if "quickest matching" in reason:
                reason = reason.replace("matching " + (query or cuisine or "that request").title(), "matching " + label + " dish")
                hint = "Try a longer delivery time or another cuisine." if not lines else "Try a different dish."
            else:
                hint = "Try another dish or cuisine."
            return answer("blocked", reason + " Your basket is unchanged. " + hint, **state)
        reason = "No more distinct"
        hint = "Try a different cuisine or dish." if not lines else "Try another dish from this restaurant."
        if old and (generic or s in ("more options", "show more options")):
            state.update(options=old, option_plan=previous)
            hint = "You can still choose from the previous list."
        return answer("blocked", f"{reason} {label} options in {profile['city']} within ₹{max(0, left)} "
                      f"and your filters. {hint}", **state)
    portion = f"{count} × " if count > 1 else ""
    names = " · ".join(f"{i}. {portion}{o['name']} at {o['restaurant']} for ₹{o['total']} ({o['eta']} min)"
                       for i, o in enumerate(options, 1))
    intro = f"{label} in {profile['city']}"
    if search_eta < 10000:
        intro += f" within {search_eta} min"
    return answer("suggestions", f"Matches for {intro}: {names}. Choose an option number to add it.",
                  options=options, **state)


class TurnState(TypedDict, total=False):
    # One invocation per message. The durable subset lives in users.dialog.
    message: str
    profile: dict
    memory: dict
    cart: dict
    pending: dict
    reply: dict
    timing: tuple[str, str]
    edit_limit: int


@dataclass(frozen=True)
class TurnContext:
    uid: str
    call: Callable[..., Awaitable[dict]]


async def _load(state: TurnState, runtime: Runtime[TurnContext]):
    profile, memory = shop.state(runtime.context.uid)
    cart = await runtime.context.call("view_cart")
    return {"profile": profile, "memory": memory, "cart": cart}


def _reply(cart, kind, message, receipt=None, **save):
    if kind == "blocked" and not message.startswith(("I can’t", "No.", "No matching", "No more", "I couldn", "Nothing was added")):
        message = "I can’t fulfill that request. " + message
    response = dict(kind=kind, message=message, cart=cart, receipt=receipt)
    if "options" in save:
        response["options"] = save["options"]
    return {"reply": response, "pending": save}


def scoped_cart(state):
    """Carry search restrictions into another ordering path until a basket exists."""
    cart = state["cart"]
    plan = state["memory"].get("option_plan")
    if cart["items"] or not plan:
        return cart
    return dict(cart, limits=shop.tighten(cart["limits"], limits_for(plan)))


async def _save(state: TurnState, runtime: Runtime[TurnContext]):
    # A new turn must never inherit approval from a non-preview response.
    reply, memory = state["reply"], state["memory"]
    save = dict(state["pending"])
    if reply["kind"] not in ("preview", "second"):
        save.pop("cid", None)
        save.pop("second", None)
    if reply["cart"].get("items") and "filters" in memory:
        save.setdefault("filters", memory["filters"])
    if not reply["cart"]["items"] and reply["kind"] in ("clarify", "information", "blocked", "suggestions"):
        if "option_plan" in memory:
            save.setdefault("option_plan", memory["option_plan"])
    previous = memory.get("cid")
    shop.state(runtime.context.uid, save, retire=previous if previous != save.get("cid") else None)
    return {"reply": reply}


async def _options(state: TurnState):
    s, p, cart = state["message"], state["profile"], state["cart"]
    mem = dict(state["memory"])
    lines = cart["items"] or []
    answer = partial(_reply, cart)
    if mem.get("browse_pending") and s in [c.lower() for c in mem["browse_choices"]]:
        original = mem.pop("browse_pending")
        names = "|".join(x.lower() for x in mem.pop("browse_choices"))
        selected_cuisine = s
        s = re.sub(r"\b(?:" + names + r")\b", lambda m: m[0] if m[0] == selected_cuisine else "", original)
        s = re.sub(r"\s+", " ", re.sub(r"\bor\b", "", s)).strip()
    if mem.get("options"):
        detail = contextual_option(s, mem, cart, p, answer)
        if detail:
            return detail
        options = mem["options"]
        by_rank = re.fullmatch(r"(?:add|choose|pick|go with|i'll take) (?:the )?(" +
                               "|".join(RANK) + r")(?: one| option)?", s)
        if by_rank:
            winners = best_options(options, by_rank[1])
            if len(winners) > 1:
                numbers = " and ".join(str(i) for i, _ in winners)
                return answer("clarify", f"Options {numbers} tie. Which option number should I add?",
                              **option_context(mem))
            s = f"option {winners[0][0]}"
        if not lines and re.fullmatch(r"(?:make (?:it|that)|set quantity to) (?:\d+|" + "|".join(NUM) + r")", s):
            raw = s.split()[-1]
            qty = NUM.get(raw) or (int(raw) if len(raw) <= 2 else 0)
            if not 1 <= qty <= 99:
                return answer("clarify", "How many servings, from 1 to 99?", **option_context(mem))
            plan = dict(mem.get("option_plan") or mem.get("filters", {}), quantity=qty)
            limit = min(p["budget"], plan.get("max_price", 100000))
            choices = [dict(o, total=qty * shop.D[o["id"]]["price"]) for o in options]
            # Re-number the displayed choices together with the stored selection list.
            choices = [o for o in choices if o["total"] <= limit]
            if not choices:
                return answer("blocked", f"No listed choice fits ₹{limit} for {qty} servings. "
                              "Your original options are unchanged.", **option_context(mem))
            labels = " · ".join(f"{i}. {o['name']} ₹{o['total']}" for i,o in enumerate(choices, 1))
            return answer("clarify", f"For {qty} servings: {labels}. Which option should I add?",
                          **dict(option_context(mem), options=choices, option_plan=plan))
        pick = re.fullmatch(r"(?:i'll take|i will take|go with|let's go with|choose|pick|add|select|i want) (?:the )?(?:option )?([123]|first|second|third)(?: one| option)?", s)
        if pick:
            s = "option " + {"first": "1", "second": "2", "third": "3"}.get(pick[1], pick[1])
        if re.fullmatch(r"(?:option|choice) ?\d+", s):
            s = s.replace("choice", "option")
            if not re.fullmatch(r"option ?[123]", s):
                return answer("clarify", f"Please choose a number from 1 to {len(mem['options'])}.", **option_context(mem))
    comparison = compare_options(s, mem, answer)
    if comparison:
        return comparison
    return {"message": s, "memory": mem}


async def _browse(state: TurnState, runtime: Runtime[TurnContext]):
    cart = state["cart"]
    result = await browse_options(state["message"], state["memory"], state["profile"],
                                  cart, runtime.context.call, partial(_reply, cart))
    return result or {}


async def _recommend(state: TurnState, runtime: Runtime[TurnContext]):
    cart = state["cart"]
    result = await suggestions.recommend(runtime.context.uid, state["profile"], scoped_cart(state),
                                            runtime.context.call, partial(_reply, cart),
                                            state["message"] in suggestions.WEATHER)
    if "option_plan" in result["pending"]:
        result["pending"]["option_plan"] = dict(state["memory"].get("option_plan", {}), quantity=1)
    return result


async def _approval(state: TurnState, runtime: Runtime[TurnContext]):
    s, mem, cart = state["message"], state["memory"], state["cart"]
    call = runtime.context.call

    def answer(*args, **kwargs):
        return _reply(cart, *args, **kwargs)

    if mem.get("second") and s in {
        "yes",
        "confirm",
        "haan",
        "yes please",
        "place order",
    }:
        return answer(
            "second",
            f"Please confirm the exact amount by typing yes {cart['total']}.",
            cid=mem["cid"],
            second=True,
        )
    explicit = mem.get("second") and s == f"yes {cart['total']}"
    if (
        not explicit
        and re.search(r"\b(?:yes|confirm|haan)\b", s)
        and s
        not in (
            "yes",
            "confirm",
            "haan",
            "yes please",
        )
    ):
        return answer(
            "clarify",
            "Did you want to change the cart? Request a new preview before confirming.",
        )
    if explicit or s in ("yes", "confirm", "haan", "yes please"):
        if not mem.get("cid"):
            if mem.get("options"):
                return answer("clarify", "Which option should I add? Choose a number to see the basket preview.",
                              **option_context(mem))
            return answer(
                "clarify",
                "Please request a preview first. What would you like to order?",
            )
        result = await call("place_order", confirmation_id=mem["cid"])
        if not result["ok"]:
            return answer("blocked", result["error"] + ". Request a fresh preview.")
        if result["needs_second_yes"]:
            return answer(
                "second",
                f"₹{result['total']} is above ₹2,000. Type yes {result['total']} to approve this exact amount.",
                cid=result["confirmation_id"],
                second=True,
            )
        cart = await call("view_cart")
        return answer("placed", "Order placed. I’ll show updates here.", result)
    return answer("clarify", "Please request a fresh basket preview before confirming.")


async def _status(state: TurnState, runtime: Runtime[TurnContext]):
    s, call = state["message"], runtime.context.call
    answer = partial(_reply, state["cart"])
    last = await call("last_order")
    if not last["ok"]:
        return answer("clarify", "I found no active or completed order. What would you like?")
    if "cancel" in s:
        r = await call("cancel_order", order_id=last["order_id"])
        return answer("status", r["status"] or r["error"], r)
    return answer("status", last["status"], last)


async def _constraints(state: TurnState):
    s, mem = state["message"], state["memory"]
    lines = state["cart"]["items"] or []
    answer = partial(_reply, state["cart"])
    if re.search(r"\b(?:nahi|nahin|nhi|mat|allergy hai|bina)\b", s):
        return answer("clarify", "Kaunsi cheez avoid karni hai? Please name the ingredient to exclude.")
    if re.search(r"\b(?:friends|people|group)\b", s) and re.search(r"\b(?:one|another|someone|somebody|one of)\b", s):
        return answer(
            "clarify",
            "Should every dish follow the strictest dietary and spice requirements, or would you like separate dishes?",
        )
    timing = suggestions.detect_deadline(s, bool(lines), mem.get("deadline_text"))
    return {"timing": timing} if timing else {}


async def _deadline(state: TurnState, runtime: Runtime[TurnContext]):
    cart = state["cart"]
    return await suggestions.respond_deadline(state["timing"], scoped_cart(state), state["profile"], runtime.context.call,
                                             partial(_reply, cart), parse, limits_for)


async def _edit(state: TurnState, runtime: Runtime[TurnContext]):
    s, p, mem = state["message"], state["profile"], state["memory"]
    cart, call = state["cart"], runtime.context.call
    lines = cart["items"] or []

    def answer(*args, **kwargs):
        return _reply(cart, *args, **kwargs)

    # Parse bounded quantity edits before a model can propose a different change.
    edit_text = re.sub(r"^(?:actually|instead|wait)[, ]+", "", s)
    if lines and re.match(r"^(?:make |set |change |remove |delete |double )", edit_text):
        try:
            bare, caps = read_caps(edit_text)
        except ValueError as exc:
            return answer("clarify", str(exc))
        bare = " ".join(bare.strip(", ").split())
        position = re.fullmatch(r"(?:remove|delete) (?:the )?(first|second|third|last|\d+) (?:item|line|dish)", bare)
        if position:
            word = position[1]
            index = len(lines) if word == "last" else ORDINAL.get(word, 0) or int(word)
            if not 1 <= index <= len(lines):
                return answer("clarify", f"Your basket has {len(lines)} lines. Which dish should I remove?")
            bare = "remove " + lines[index-1]["id"].lower()
        if dialogue.quantity_request(bare) or position or bare in ("double it", "double that", "double the quantity"):
            if caps.each < 100000 or caps.minutes < 10000:
                return answer("clarify", "Please specify one total basket budget for this edit. Nothing changed.")
            return {"message": bare, "edit_limit": caps.price}

    if s in ("start over", "reset search", "new search"):
        if lines:
            return answer("clarify", "Your basket is unchanged. Say clear basket to start over. What would you like to do?")
        return answer("reset", "Search reset. Your saved profile still applies. What would you like?")
    if s == "use fastest":
        offer = mem.get("fastest")
        if not offer or offer["expected"] != dialogue.quantities(lines):
            return answer("clarify", "Which delivery time should I check again?")
        operation = (
            "update",
            await dialogue.commit(call, cart, offer["desired"], offer["limits"]),
        )
    elif s == "apply change":
        proposal = mem.get("suggested_edit")
        if not proposal or proposal["expected"] != dialogue.quantities(lines):
            return answer("clarify", "There is no matching change to apply. What should I update?")
        operation = ("update", await dialogue.commit(call, cart, proposal["desired"]))
    else:
        operation = await dialogue.transform(s, cart, p, call, parse, limits_for)
    if operation is None and not s.startswith(("remove ", "clear ", "swap ", "replace ")):
        operation = await dialogue.pair(s, scoped_cart(state), p, call, parse, limits_for)
    if operation:
        kind, value = operation
        if kind != "update":
            return answer(kind, value)
        if not value["ok"]:
            cart = await call("view_cart")
            return answer(
                "blocked",
                value["error"] + ". Check the current basket before retrying.",
            )
        cart = value
        if not cart["items"]:
            return answer("cleared", "Your basket is empty. Nothing was ordered.")
        prev = await call("preview_order", expected=dialogue.quantities(cart["items"]))
        if not prev["ok"] or prev["items"] != cart["items"]:
            cart = await call("view_cart")
            return answer("clarify", "The basket changed. Request a fresh preview?")
        return answer(
            "preview",
            f"{dialogue.summary(cart['items'])} from {cart['items'][0]['restaurant']} · ₹{cart['total']} · {cart['eta']} min. Reply yes to order or no to clear.",
            cid=prev["confirmation_id"],
            filters={},
        )
    if s in ("no", "clear", "clear cart", "clear basket", "empty basket"):
        cart = await call("clear_cart")
        return answer("cleared", "Cart cleared. No order placed.")
    return {}


async def _basket(state: TurnState, runtime: Runtime[TurnContext]):
    s, p, mem = state["message"], state["profile"], state["memory"]
    cart, call = state["cart"], runtime.context.call
    lines = cart["items"] or []

    def answer(*args, **kwargs):
        return _reply(cart, *args, **kwargs)

    filters = {"max_price": p["budget"], **mem.get("filters", {})}
    notice = ""
    question = dialogue.basket_question(s, cart, p)
    if question:
        return answer(
            "information",
            question + (" Type preview to review before ordering." if lines else ""),
        )
    if s in ("hi", "hello", "hey", "help", "namaste"):
        return answer(
            "information",
            (
                f"Your basket has {dialogue.summary(lines)}. Would you like another dish or a price breakdown?"
                if lines
                else f"Hi! What would you like to eat in {p['city']}? I can work within ₹{p['budget']}."
            ),
        )
    if s in ("kam teekha", "kam tikha"):
        s = "less spicy"
    if mem.get("options"):
        mapped = {
            "first": "1",
            "second": "2",
            "third": "3",
            "one": "1",
            "two": "2",
            "three": "3",
        }
        selected = re.fullmatch(
            r"(?:the |add |add the |option |choose |pick )?(first|second|third|one|two|three|[123])(?: one| option)?",
            s,
        )
        if selected:
            s = "option " + mapped.get(selected[1], selected[1])
        for i, o in enumerate(mem["options"], 1):
            if s in (o["name"].lower(), "add " + o["name"].lower()):
                s = f"option {i}"
    edit = dialogue.quantity_request(s)
    if re.fullmatch(r"remove d[0-9]+", s):
        edit = ("set", 0, s.split()[1])
    if s in ("double it", "double that", "double the quantity"):
        edit = ("double", 2, "")
    edit_limit = state.get("edit_limit", 100000)
    if not edit and mem.get("pending_edit"):
        pending = mem["pending_edit"]
        if pending["expected"] == dialogue.quantities(lines):
            target = dialogue.matches(lines, s)
            if len(target) == 1:
                edit = (*pending["action"], s)
                edit_limit = pending.get("edit_limit", 100000)
    if s == "remove":
        return answer("clarify", "Which dish should I remove?")
    if edit and not lines:
        return answer("clarify", "Your basket is empty. Which dish should I start with?")
    if edit:
        op, n, hint = edit
        selected = dialogue.matches(lines, hint) if hint else lines
        if len(selected) != 1:
            return answer(
                "clarify",
                f"You have {dialogue.summary(lines)}. Which dish should I change?",
                pending_edit={
                    "expected": dialogue.quantities(lines),
                    "action": [op, n],
                    "edit_limit": edit_limit,
                },
            )
        line = selected[0]
        old_q = line["quantity"]
        new_q = {"set": n, "plus": old_q + n, "minus": old_q - n, "double": old_q * 2}[op]
        if not 0 <= new_q <= 99 or (
            new_q == 0 and not s.startswith(("remove", "delete", "subtract", "reduce", "take away"))
        ):
            return answer(
                "clarify",
                f"You have {old_q} × {line['name']}. How many would you like, from 1 to 99?",
            )
        total = cart["total"] + (new_q - old_q) * line["price"]
        limit = min(dialogue.cap(cart, p), edit_limit)
        if total > limit:
            maximum = max(0, old_q + (limit - cart["total"]) // line["price"])
            return answer(
                "blocked",
                f"{new_q} × {line['name']} would bring the basket to ₹{total}, ₹{total - limit} over your ₹{limit} limit. Up to {maximum} fit. I've kept {old_q}.",
            )
        if not new_q:
            notice = f"Removed {line['name']}. "
        elif new_q != old_q:
            notice = f"Changed {line['name']} from {old_q} to {new_q} at ₹{line['price']} each. "
        else:
            notice = f"You already have {new_q} of that dish. "
    menu_request = s in (
        "menu",
        "show menu",
        "show me the menu",
        "what else",
        "what else is available",
        "what else can i add",
        "what else do they have",
        "suggest a side",
        "suggest something else",
        "any alternatives",
        "what can i add",
        "what else can i order",
        "is there anything else",
        "anything else",
        "what else is compatible",
        "suggest another dish",
        "what's available",
    )

    async def compatible(reason, plan):
        rid = lines[0]["restaurant_id"]
        locked = shop.tighten(cart.get("limits") or {}, limits_for(plan))
        count = plan.get("quantity", 1)
        left = min(p["budget"], locked["max_total"]) - cart["total"]
        options = []
        for current in lines:
            d = shop.D[current["id"]]
            if (
                not shop.allowed(d, locked["diet"] or "nonveg")
                or set(d["allergens"]).intersection(locked["exclude_allergens"])
                or current["eta"] > locked["max_eta"]
            ):
                return answer(
                    "blocked",
                    f"{current['name']} is already in the basket and conflicts with the new limits. Nothing changed. Would you like to remove it first?",
                )
        if left > 0:
            result = await call(
                "search_restaurants",
                restaurant_id=rid,
                limit_per_restaurant=25,
                max_price=left,
                max_eta=locked["max_eta"],
                diet=locked["diet"],
                exclude_allergens=locked["exclude_allergens"],
                min_spice=plan.get("min_spice", 1),
                max_spice=plan.get("max_spice", 5),
                min_rating=plan.get("min_rating", 0),
            )
            if not result["ok"]:
                return answer("blocked", result["error"])
            pool = [d for r in result.get("restaurants") or [] for d in r["dishes"]]
            options = dialogue.choices_for([d for d in pool if d["price"] * count <= left], lines, count)
            if not options and count > 1:
                options = dialogue.choices_for(pool, lines, 1)
                if options:
                    reason += f" I checked single servings too because {count} don't fit."
                    count = 1
                    plan = dict(plan, quantity=1)
        desc = f"Your basket stays at ₹{cart['total']}."
        if not options:
            return answer(
                "blocked",
                f"{reason} {desc} I found no other dish at {lines[0]['restaurant']} that fits these limits. Would you like to review the basket?".strip(),
            )
        labels = " · ".join(
            f"{i}. {count} × {x['name']} for ₹{x['total']} ({x['eta']} min)" for i, x in enumerate(options, 1)
        )
        if len(options) == 1:
            o = options[0]
            suggestion = f"{count} × {o['name']} fits your preferences at ₹{o['total']} ({o['eta']} min). That would bring your total to ₹{cart['total'] + o['total']}. Tap the dish or say option 1 to add it."
        else:
            suggestion = f"These options fit your remaining ₹{left} — {labels}. Which would you like?"
        return answer(
            "blocked" if reason else "suggestions",
            f"{reason} {desc} {suggestion}".strip(),
            options=options,
            option_plan=plan,
        )

    lookup = re.fullmatch(
        r"(?:is (?:there )?(?:any )?(.+?) available|(?:do they have|do you have|can i get information on|is there any|is there) (.+))",
        s,
    )
    if lookup and lines:
        query = (lookup[1] or lookup[2]).strip()
        if not re.fullmatch("[a-z -]{1,50}", query):
            return answer("clarify", "Which dish should I check on this menu?")
        limits = cart.get("limits") or {}
        params = dict(
            restaurant_id=lines[0]["restaurant_id"],
            query=query,
            max_price=dialogue.cap(cart, p) - cart["total"],
            max_eta=limits.get("max_eta", 10000),
            diet=limits.get("diet"),
            exclude_allergens=limits.get("exclude_allergens", []),
            limit_per_restaurant=25,
        )
        result = await call("search_restaurants", **params)
        if not result["ok"]:
            return answer("blocked", result["error"])
        found = [d for r in result.get("restaurants") or [] for d in r["dishes"]]
        if not found:
            return await compatible(dialogue.explain_miss(p, params, 1), {"quantity": 1})
        d = min(found, key=lambda x: (x["price"], x["eta"]))
        offer = dict(id=d["id"], name=d["name"], total=d["price"], eta=d["eta"])
        return answer(
            "suggestions",
            f"{d['name']} is available for ₹{d['price']} ({d['eta']} min). Adding one would bring your basket to ₹{cart['total'] + d['price']}. Tap the dish or say option 1 to add it.",
            options=[offer],
            option_plan={"quantity": 1},
        )
    if menu_request:
        if not lines:
            return answer("clarify", "Which restaurant or cuisine would you like to browse?")
        return await compatible("", {"quantity": 1})
    both = bool(re.fullmatch(r"(?:something |make it )?(?:cheaper and (?:less spicy|milder)|(?:less spicy|milder) and cheaper)", s))
    cheaper = both or s in ("cheaper", "something cheaper", "sasta", "kuch sasta")
    swap = (
        bool(
            re.fullmatch(
                r"(?:(?:swap|replace) (?:the )?[a-z ]+? (?:for|with) )?(?:something |a |it )?(?:less spicy|milder)(?: please)?",
                s,
            )
        )
        or cheaper
    )
    if not swap and ("less spicy" in s or "milder" in s):
        return answer(
            "clarify",
            "Should I look for a milder dish with the same basket limits? Say less spicy to proceed.",
        )
    choice = re.fullmatch(r"(?:option|pick|choose) ?([123])", s)
    if choice and (int(choice[1]) > len(mem.get("options", []))):
        return answer("clarify", "Choose a number from the last list or ask for new options.", **option_context(mem))
    if s in ("ha", "place order"):
        return answer("clarify", "Please request a preview and reply yes to approve it.")
    if s in ("why", "why this", "why this dish") and lines:
        return answer(
            "explanation",
            f"{dialogue.summary(lines)} fits your profile at ₹{cart['total']} with a {cart['eta']} min estimate. You have ₹{dialogue.cap(cart, p) - cart['total']} left. For automatic picks I rank matching dishes by dish and restaurant ratings, then ETA and price.",
            filters=filters,
        )
    if swap and (target_name := re.match(r"(?:swap|replace) (?:the )?(.+?) (?:for|with) ", s)):
        lines = [x for x in lines if target_name[1] in x["name"].lower()]
    if swap and len(lines) != 1:
        return answer("clarify", "Which dish should I change?")
    if choice:
        filters = mem.get("option_plan", filters)
        item = mem["options"][int(choice[1]) - 1]
        cart = await call(
            "add_to_cart",
            dish_id=item["id"],
            quantity=filters["quantity"],
            limits=limits_for(filters),
        )
    elif edit:
        desired = dialogue.quantities(lines)
        if new_q:
            desired[line["id"]] = new_q
        else:
            desired.pop(line["id"])
        cart = await dialogue.commit(call, cart, desired, {"max_total": limit})
    elif swap or s not in ("preview", "view cart", "cart", "checkout"):
        remaining = cart["total"] or 0
        if swap:
            old = lines[0]
            remaining -= old["subtotal"]
            if (both or not cheaper) and old["spice_level"] == 1:
                return answer(
                    "blocked",
                    "This dish is already at the lowest spice level. Would you like another dish?",
                )
            filters = dict(
                filters,
                quantity=old["quantity"],
                restaurant_id=old["restaurant_id"],
                query="",
                cuisine="",
                min_spice=1,
                max_spice=5 if cheaper and not both else old["spice_level"] - 1,
            )
        else:
            if lines and s.startswith(
                (
                    "order ",
                    "get me ",
                    "also get ",
                    "also order ",
                    "i want ",
                    "can you add ",
                    "can i get ",
                )
            ):
                s = "add " + re.sub(
                    r"^(?:order|get me|also get|also order|i want|can you add|can i get) ",
                    "",
                    s,
                )
            if lines and not s.startswith(("add ", "also add ")):
                if os.getenv("MODEL_PROTOCOL") == "tools" and os.getenv("MODEL_URL"):
                    proposed = await extract(s, lines)
                    if isinstance(proposed, EditProposal):
                        line = lines[proposed.line - 1]
                        total = cart["total"] + (proposed.quantity - line["quantity"]) * line["price"]
                        if total > dialogue.cap(cart, p):
                            return answer(
                                "blocked",
                                f"That change would cost ₹{total}, above the current limit. Nothing changed.",
                            )
                        expected = dialogue.quantities(lines)
                        desired = {**expected, line["id"]: proposed.quantity}
                        return answer(
                            "proposal",
                            f"Change {line['name']} from {line['quantity']} to {proposed.quantity}? That would make the total ₹{total}. Type apply change to update the basket. Nothing has been ordered.",
                            suggested_edit=dict(expected=expected, desired=desired),
                        )
                return answer(
                    "clarify",
                    f"I have {dialogue.summary(lines)} at {lines[0]['restaurant']}. Do you want to change a quantity or add a dish from that menu?",
                    filters=filters,
                )
            request = s
            if not lines and mem.get("pending") and not s.startswith(("order ", "get me ", "start over")):
                request = mem["pending"] + " " + s
            carry = {}
            filters, question = await parse(request, carry=carry)
            if question:
                if (
                    lines
                    and question.startswith("I can’t verify that request")
                    and re.fullmatch(
                        r"(?:also )?add (?:a |an |1 )?(?:pizza|burger|pasta|sushi|steak|taco|sandwich)",
                        s,
                    )
                ):
                    return await compatible(
                        f"I couldn't find {s.split()[-1]} on the menu at {lines[0]['restaurant']}.",
                        {"quantity": 1},
                    )
                if not lines and carry and question in ("Which dish or cuisine should I look for?", "What dish or cuisine would you like?"):
                    limits = shop.tighten(scoped_cart(state)["limits"], limits_for(carry))
                    carry.update(max_price=limits["max_total"], max_eta=limits["max_eta"],
                                 diet=limits["diet"], exclude_allergens=limits["exclude_allergens"])
                    return answer("clarify", question, pending=request[:300], option_plan=carry)
                if question.startswith(("I can’t verify", "I can only check", "Those ingredients conflict")):
                    return answer("blocked", "Nothing was added. " + question)
                return answer("clarify", question)
            if lines:
                rid = lines[0]["restaurant_id"]
                if filters.get("restaurant_id") not in ("", rid):
                    return await compatible(
                        f"Your basket is from {lines[0]['restaurant']}. It can’t include a second restaurant.",
                        filters,
                    )
                filters["restaurant_id"] = rid
        locked = shop.tighten(scoped_cart(state).get("limits") or {}, limits_for(filters))
        filters.update(
            max_price=locked["max_total"],
            max_eta=locked["max_eta"],
            exclude_allergens=locked["exclude_allergens"],
            diet=locked["diet"],
        )
        args = filters.copy()
        q = args.pop("quantity")
        args["max_price"] = (min(p["budget"], args["max_price"]) - remaining) // q
        if args["max_price"] < 0:
            return answer(
                "blocked",
                f"Your current basket already costs ₹{cart['total']}, above that new ₹{args['max_price'] * q + remaining} limit. Nothing was added. Which item should I remove?",
            )
        args["limit_per_restaurant"] = 25 if swap else 3
        if cheaper:
            args["max_price"] = min(args["max_price"], old["price"] - 1)
        result = await call("search_restaurants", **args)
        if not result["ok"]:
            return answer("blocked", result["error"])
        choices = [(d, r) for r in result.get("restaurants") or [] for d in r["dishes"]]
        if not choices:
            reason = dialogue.explain_miss(p, args, q)
            meat = re.search(r"\b(chicken|mutton|prawn|fish|crab)\b", args.get("query", ""), re.I)
            if meat and p["diet"] in ("veg", "jain", "eggetarian"):
                reason = f"{meat[1].capitalize()} conflicts with your {p['diet']} profile."
            if not args.get("query") and args.get("cuisine") and reason.startswith("No open "):
                reason = f"No open restaurant in {p['city']} lists {args['cuisine']} as its cuisine."
            if lines and not swap:
                return await compatible(reason, filters)
            if not lines and not swap and (args.get("query") or args.get("restaurant_id")):
                fallback = dict(args, query="", cuisine="", limit_per_restaurant=25)
                if args.get("restaurant_id"):
                    original = shop.R[args["restaurant_id"]]
                    if not original["is_open"] or original["city"] != p["city"]:
                        fallback.update(restaurant_id="", cuisine=original["cuisine"])
                alt = await call("search_restaurants", **fallback)
                pool = [(d, r) for r in alt.get("restaurants") or [] for d in r["dishes"]]
                # An alternative must share a dish term, cuisine or named menu.
                terms = set(args.get("query", "").lower().split()) - {"veg", "special", "large", "regular"}
                def relevance(pair):
                    dish, store = pair
                    shared = len(terms.intersection(re.findall("[a-z]+", dish["name"].lower())))
                    return shared + int(store["cuisine"] == args.get("cuisine") or
                                        store["id"] == args.get("restaurant_id") or bool(fallback["cuisine"]))
                pool = [pair for pair in pool if relevance(pair)]
                pool.sort(key=lambda x: (-relevance(x), -x[0]["rating"], x[0]["eta"], x[0]["price"]))
                options = []
                for dish, store in pool:
                    if any(o["name"].split(" (")[0] == dish["name"].split(" (")[0] for o in options):
                        continue
                    options.append(
                        dict(
                            id=dish["id"],
                            name=dish["name"],
                            restaurant=store["name"],
                            total=dish["price"] * q,
                            eta=dish["eta"],
                        )
                    )
                    if len(options) == 3:
                        break
                if options:
                    labels = " · ".join(
                        f"{i}. {x['name']} at {x['restaurant']} ₹{x['total']}" for i, x in enumerate(options, 1)
                    )
                    return answer(
                        "blocked",
                        f"{reason} Nothing added. Alternatives for {q}: {labels}. Choose an option number to preview it.",
                        filters=filters,
                        option_plan=filters,
                        options=options,
                    )
            return answer(
                "blocked",
                reason + " Nothing changed. Which different dish would you like?",
                filters=filters,
            )
        d, r = max(
            choices,
            key=lambda t: (
                ("light" in s and any(w in t[0]["name"] for w in ["Salad", "Idli", "Sprouts", "Upma"])),
                t[0]["rating"] + t[1]["rating"] * 0.4,
                -t[0]["eta"],
                -t[0]["price"],
            ),
        )
        if swap:
            desired = dialogue.quantities(cart["items"])
            desired.pop(old["id"])
            desired[d["id"]] = desired.get(d["id"], 0) + q
            if desired[d["id"]] > 99:
                return answer("blocked", "Too many servings. Nothing changed.")
            cart = await dialogue.commit(call, cart, desired, limits_for(filters))
        else:
            cart = await call("add_to_cart", dish_id=d["id"], quantity=q, limits=limits_for(filters))
    if not cart["ok"]:
        reason = cart["error"]
        cart = await call("view_cart")
        return answer("blocked", reason, filters=filters)
    if not cart["items"]:
        return answer("cleared", notice + "Your basket is empty. Nothing was ordered.")
    prev = await call("preview_order", expected=dialogue.quantities(cart["items"]))
    if not prev["ok"]:
        return answer("blocked", prev["error"])
    if prev["items"] != cart["items"]:
        cart = await call("view_cart")
        return answer("clarify", "Another client edited the cart. Request a fresh preview?")
    desc = dialogue.summary(prev["items"])
    if edit and len(prev["items"]) == 1 and new_q:
        return answer(
            "preview",
            f"{notice}Your total is ₹{prev['total']} · {prev['eta']} min. Reply yes to order or no to clear.",
            cid=prev["confirmation_id"],
            filters=filters,
        )
    if swap:
        notice = f"Replaced {old['name']}. "
    elif choice:
        notice = "Added your choice. "
    elif lines and s.startswith(("add ", "also add ")):
        notice = "Updated basket — "
    elif not lines and filters.get("restaurant_id") and not filters.get("query"):
        notice = "My pick from this menu is "

    return answer(
        "preview",
        f"{notice}{desc} from {prev['items'][0]['restaurant']} · ₹{prev['total']} · {prev['eta']} min. Reply yes to order or no to clear.",
        cid=prev["confirmation_id"],
        filters=filters,
    )


def _route(state: TurnState):
    # Route only the user's normalized input to checkout, never model output.
    s = state["message"]
    if re.search(r"\b(?:yes|confirm|haan)\b", s) or (s == "place order" and state["memory"].get("second")):
        return "approval"
    if s in ("track", "track order", "cancel", "cancel order", "cancel my order", "my order"):
        return "status"
    if s in suggestions.MEALS + suggestions.WEATHER:
        return "recommend"
    return "options" if state["memory"].get("options") or state["memory"].get("browse_pending") else "browse"


def _after_constraints(state: TurnState):
    if "reply" in state:
        return "save"
    return "deadline" if "timing" in state else "edit"


def _build_graph():
    graph = StateGraph(TurnState, context_schema=TurnContext)
    for name, handler in {
        "load": _load, "options": _options, "browse": _browse, "recommend": _recommend,
        "approval": _approval, "status": _status, "constraints": _constraints,
        "deadline": _deadline, "edit": _edit, "basket": _basket, "save": _save,
    }.items():
        graph.add_node(name, handler)
    graph.add_edge(START, "load")
    graph.add_conditional_edges("load", _route, ["approval", "status", "recommend", "options", "browse"])
    for source, fallback in (("options", "browse"), ("browse", "constraints"), ("edit", "basket")):
        graph.add_conditional_edges(source, lambda state: "reply" in state, {True: "save", False: fallback})
    graph.add_conditional_edges("constraints", _after_constraints, ["save", "deadline", "edit"])
    for source in ("approval", "status", "recommend", "deadline", "basket"):
        graph.add_edge(source, "save")
    graph.add_edge("save", END)
    # No checkpoint replay or automatic retries for mutating MCP calls.
    return graph.compile(name="TwiggyGenie")


GENIE_GRAPH = _build_graph()


async def decide(uid, text, call):
    # Keep credentials in the request-scoped MCP closure. Only node names are exposed.
    route = []
    result = None
    with tracing_context(enabled=False):
        async for update in GENIE_GRAPH.astream(
            {"message": normalize(dialogue.clean(text))}, context=TurnContext(uid, call),
            stream_mode="updates",
        ):
            for name, delta in update.items():
                route.append(name)
                if name == "save":
                    result = delta["reply"]
    if result is None:
        raise RuntimeError("No response from the ordering graph")
    stats = telemetry.get()
    if stats is not None:
        stats.update(framework="langgraph", route=route)
    return result
