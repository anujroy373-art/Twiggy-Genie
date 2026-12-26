"""Read-only ranking of profile-filtered MCP results. Weather is opt-in per request."""

import asyncio
import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from statistics import median

import httpx

import commerce
from conversation import TIME, quantities

cache = {}
locks = {}
MEALS = (
    "suggest",
    "suggest a meal",
    "what should i eat",
    "kya khau",
    "for me",
    "recommend something",
    "mere liye kuch suggest karo",
    "personalized picks",
)
WEATHER = ("weather picks", "weather based suggestions", "mausam ke hisaab se", "weather picks for me")


async def forecast(city):
    if os.getenv("WEATHER_OFF") == "1":
        return None
    async with locks.setdefault(city, asyncio.Lock()):
        expiry, value = cache.get(city, (0, None))
        if time.monotonic() < expiry:
            return value
        lat, lng = commerce.CENTERS[city]
        try:
            async with httpx.AsyncClient(timeout=3) as client:
                r = await asyncio.wait_for(
                    client.get(
                        "https://api.open-meteo.com/v1/forecast",
                        params=dict(latitude=lat, longitude=lng, current="temperature_2m,precipitation"),
                    ),
                    4,
                )
                current = r.raise_for_status().json()["current"]
                temp, rain = float(current["temperature_2m"]), float(current["precipitation"])
                if not (-80 < temp < 65 and 0 <= rain < 500):
                    raise ValueError("Invalid conditions")
                value = (temp, rain)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, TimeoutError, ImportError):
            value = None
        cache[city] = (time.monotonic() + (900 if value else 60), value)
        return value


def rank(stores, history, hour, weather):
    if 5 <= hour < 11:
        period, foods = "breakfast", "idli|dosa|poha|upma|paratha|uttapam"
    elif 11 <= hour < 16:
        period, foods = "lunch", "rice|thali|biryani|dal|rajma|bowl"
    elif 16 <= hour < 19:
        period, foods = "snack time", "puri|chaat|samosa|vada|bhel|roll"
    elif 19 <= hour < 23:
        period, foods = "dinner", "curry|dal|roti|biryani|paneer|rice"
    else:
        period, foods = "late night", "idli|soup|salad|roll|dosa"
    climate = ""
    if weather:
        temp, rain = weather
        if rain > 0 or temp < 19:
            climate = "soup|samosa|vada|pakora|curry|dal|ramen"
        elif temp >= 30:
            climate = "salad|fruit|raita|curd|lassi|kulfi|yogurt"
    dishes, cuisines, prices, spice = Counter(), Counter(), [], []
    for age, order in enumerate(history):
        if order["status"] != "DELIVERED":
            continue
        for item in order["items"]:
            d = commerce.D.get(item["id"])
            if not d:
                continue
            w = 1 / (1 + age * 0.3)
            dishes[d["name"]] += w
            cuisines[commerce.R[d["restaurant_id"]]["cuisine"]] += w
            prices.append(d["price"])
            spice.append(d["spice_level"])
    typical = median(prices) if prices else None
    heat = median(spice) if spice else None
    candidates = []
    for store in stores:
        for d in store["dishes"]:
            name = d["name"]
            score = d["rating"] + 0.25 * store["rating"] - 0.01 * d["eta"]
            reasons = []
            if typical:
                score -= min(1, abs(d["price"] - typical) / typical) + 0.16 * abs(d["spice_level"] - heat)
            if dishes[name]:
                score += min(1.6, dishes[name])
                reasons.append("ordered before")
            if cuisines[store["cuisine"]]:
                score += min(1.2, cuisines[store["cuisine"]] * 0.5)
                if not reasons:
                    reasons.append("familiar cuisine")
            if re.search(foods, name.lower()):
                score += 0.9
                reasons.append(period)
            if climate and re.search(climate, name.lower()):
                score += 2
                reasons.insert(0, "cooling pick" if temp >= 30 and not rain else "warm pick")
            candidates.append(
                (
                    score,
                    dict(
                        id=d["id"],
                        name=name,
                        total=d["price"],
                        restaurant=store["name"],
                        eta=d["eta"],
                        reason=", ".join(reasons[:2]) or "rating and ETA",
                    ),
                )
            )
    choices = []
    used = set()
    for _, item in sorted(candidates, key=lambda pair: -pair[0]):
        key = item["name"].split(" (")[0].lower()
        if key not in used:
            choices.append(item)
            used.add(key)
        if len(choices) == 3:
            break
    return period, choices, bool(prices)


async def recommend(uid, p, cart, call, answer, use_weather):
    lines = cart.get("items") or []
    limits = cart.get("limits") or {}
    left = min(p["budget"], limits.get("max_total", 100000)) - cart["total"]
    if left <= 0:
        return answer("blocked", "Your basket uses the full budget. Remove a dish before adding another.")
    result = await call(
        "search_restaurants",
        limit_per_restaurant=25,
        restaurant_id=lines[0]["restaurant_id"] if lines else "",
        max_price=left,
        diet=limits.get("diet"),
        exclude_allergens=limits.get("exclude_allergens", []),
        max_eta=limits.get("max_eta", 10000),
    )
    if not result.get("ok"):
        return answer("blocked", "I couldn't check the menus. Please try again.")
    stores = result["restaurants"] or []
    for store in stores:
        store["dishes"] = [d for d in store["dishes"] if d["id"] not in {x["id"] for x in lines}]
    weather = await forecast(p["city"]) if use_weather else None
    hour = datetime.now(timezone(timedelta(hours=5, minutes=30))).hour
    period, options, known = rank(stores, commerce.history(uid), hour, weather)
    context = ""
    if use_weather:
        context = (
            f"{p['city']} · {weather[0]:.0f}°C" + (" with precipitation" if weather[1] else "") + " (Open-Meteo). "
            if weather
            else "Weather unavailable. Using meal time and preferences. "
        )
    if not options:
        return answer(
            "blocked",
            context + f"No other match within ₹{left} and your saved limits. Your basket is unchanged.",
        )
    context += f"My picks for {period}" + (" based on previous deliveries" if known else "") + ": "
    labels = " · ".join(
        f"{i}. {o['name']} at {o['restaurant']} ₹{o['total']} ({o['reason']})" for i, o in enumerate(options, 1)
    )
    return answer(
        "suggestions",
        context + labels + ". Which one would you like?",
        options=options,
        option_plan={"quantity": 1},
    )


"""Deadline questions never write to the basket. A replacement needs an explicit choice."""


def detect_deadline(text, has_cart, previous=None):
    text = re.sub(r"\bten(?=\s*(?:mins?|minutes?)\b)", "10", text)
    text = re.sub(r"(\d+)\s*[x×]\s*(?=[a-z])", r"\1 ", text)
    if previous and TIME.fullmatch(text):
        text = TIME.sub(" " + text + " ", previous, count=1).strip()
    m = TIME.search(text)
    if not m or text.startswith(("add ", "also add ", "swap ", "replace ", "remove ")):
        return None
    if not has_cart and not re.search(r"^(?:will|can|could|would|is|what|anything|i need something|show|find)\b", text):
        return None
    return text, m[0].strip()


async def respond_deadline(parsed, cart, p, call, answer, parse, limits_for):
    text, deadline = parsed
    lines = cart["items"] or []
    filters, question = await parse(text, deadline_search=True)
    if question:
        return answer("clarify", question)
    n = filters.pop("quantity")
    locked = commerce.tighten(cart.get("limits") or {}, limits_for(filters))
    budget = min(p["budget"], locked["max_total"])
    limit = locked["max_eta"]
    query = filters["query"].lower().split()
    named = next((x for x in lines if query and all(w in x["name"].lower() for w in query)), None)
    specific = bool(
        named
        or re.search(r"\b(?:it|this|that|basket|cart|my order)\b", text)
        and not re.search(r"\b(?:something|anything|another|else)\b", text)
    )
    prefix = ""
    if lines:
        label = lines[0]["name"] if len(lines) == 1 else "Your whole basket"
        eta = cart["eta"]
        if specific:
            prefix = (
                "Yes, based on the estimate. " if eta <= filters["max_eta"] else "No. "
            ) + f"{label} is estimated at {eta} min after checkout. "
            if eta <= filters["max_eta"]:
                return answer(
                    "information",
                    prefix + "Delivery times can vary. Type preview to review your basket.",
                )
        else:
            prefix = f"Your current basket is estimated at {eta} min. "
    # Search the full compatible catalogue, including slower results for an honest fallback.
    filters.update(
        max_price=budget // n,
        max_eta=(cart.get("limits") or {}).get("max_eta", 10000),
        diet=locked["diet"],
        exclude_allergens=locked["exclude_allergens"],
        limit_per_restaurant=25,
    )
    result = await call("search_restaurants", **filters)
    if not result["ok"]:
        return answer("blocked", result["error"])
    pool = sorted(
        [(d, r) for r in result["restaurants"] or [] for d in r["dishes"]],
        key=lambda pair: (pair[0]["eta"], pair[0]["price"], -pair[0]["rating"]),
    )
    unchanged = " Your basket is unchanged." if lines else " Nothing added."
    if not pool:
        return answer(
            "blocked",
            prefix + "I couldn't find a compatible dish under your other limits." + unchanged,
        )
    d, r = pool[0]
    offer = f"{n} × {d['name']} from {r['name']} for ₹{n * d['price']} ({d['eta']} min)"
    if d["eta"] > limit:
        return answer(
            "blocked",
            prefix
            + f"No matching option meets your delivery limit ({deadline}). The fastest matching option is {offer}."
            + unchanged
            + f" To check again, type “within {d['eta']} minutes”.",
            deadline_text=text,
        )
    if len(lines) == 1 and d["id"] == lines[0]["id"] and n == lines[0]["quantity"]:
        return answer(
            "information",
            prefix + "It already meets your deadline and is the fastest match. Type preview to review it.",
        )
    action = "replace the whole basket" if lines else "add this dish"
    return answer(
        "suggestions",
        prefix + f"The fastest match is {offer}." + unchanged + f" Type “use fastest” to {action} and see a preview.",
        fastest=dict(expected=quantities(lines), desired={d["id"]: n}, limits=locked),
    )
