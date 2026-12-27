"""Read explicit money and time constraints before interpreting dish quantities."""

import re
from dataclasses import dataclass

import commerce as shop

NUM = dict(zip("one two three four five six seven eight nine ten".split(), range(1, 11)))
PREFIX = r"(?:₹|rs\.?|inr)"
SUFFIX = r"(?:rupees?|rupaye|rs\.?|inr|bucks)"
OP = r"(?:don't spend more than|do not spend more than|no more than|not more than|at most|up to|upto|within|under|below|less than|cheaper than|budget(?: of| is)?|cap(?: of)?|max(?:imum)?|<=|<)"
MONEY = re.compile(
    rf"(?<!\w)(?P<op>{OP})?\s*[:=]?\s*(?P<cur>{PREFIX})?\s*(?P<n>\d+)(?!\d|\.\d)\s*(?P<unit>{SUFFIX})?\s*(?P<suffix>ke andar|se kam|ke neeche|max(?:imum)?|or less)?(?!\w)"
)
TIME = re.compile(
    rf"(?<!\w)(?P<op>{OP})?\s*(?P<n>\d+)\s*(?P<u>minutes?|mins?|hours?|hrs?)\b(?:\s+(?:ke andar|mein|me)\b)?"
)


@dataclass
class Caps:
    price: int = 100000
    minutes: int = 10000
    each: int = 100000


def read_caps(s):
    c = Caps()
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", "", s)
    s = re.sub(
        r"\b(" + "|".join(NUM) + r") (hundred|thousand)\b",
        lambda m: str(NUM[m[1]] * (100 if m[2] == "hundred" else 1000)),
        s,
    )
    s = re.sub(r"\b(one|two|three) (?=hours?\b)", lambda m: str(NUM[m[1]]), s)

    def duration(m):
        n = int(m["n"]) * (60 if m["u"].startswith("h") else 1)
        c.minutes = min(c.minutes, n - int(m["op"] in ("under", "below", "less than", "<")))
        return " "

    s = TIME.sub(duration, s)

    def amount(m):
        if not any(m[k] for k in ("op", "cur", "unit", "suffix")):
            return m[0]
        n = int(m["n"]) - int(
            m["op"] in ("under", "below", "less than", "cheaper than", "<") or m["suffix"] in ("se kam", "ke neeche")
        )
        if re.match(r"\s*(each|per (?:person|plate|serving))\b", m.string[m.end() :]):
            c.each = min(c.each, n)
        else:
            c.price = min(c.price, n)
        return " "

    s = MONEY.sub(amount, s)
    if min(c.price, c.minutes, c.each) < 1 or re.search(
        r"(?:₹|\binr\b|\brs\b|\brupees?\b|\bbudget\b|\bunder\b|\bless than\b|\bat most\b|\bwithin\b|[<>]|\bper person\b.*\d+\.\d+)",
        s,
    ):
        raise ValueError("Please give the spending limit in whole rupees and the delivery time in minutes.")
    return s, c


# Hinglish normalization preserves explicit confirmation boundaries.


EXACT = {
    "do kar do": "make it two",
    "isko do kar do": "make it two",
    "teen kar do": "make it three",
    "kam teekha karo": "less spicy",
    "kuch sasta dikhao": "something cheaper",
    "aur kya hai": "what else can i add",
    "kitne paise bache": "how much is left",
    "cart dikhao": "preview",
    "basket dikhao": "preview",
    "order kahan hai": "track",
    "mera order kaha hai": "track",
    "mera order kahan hai": "track",
    "pehla wala": "option 1",
    "dusra wala": "option 2",
    "doosra wala": "option 2",
    "teesra wala": "option 3",
    "cart khali karo": "clear",
    "wahi purana": "my usual",
    "kya khaun": "kya khau",
    "mausam ke hisab se": "weather picks",
}
INGREDIENTS = {
    "moongfali": "peanut",
    "mungfali": "peanut",
    "doodh": "dairy",
    "dudh": "dairy",
    "anda": "egg",
    "ande": "egg",
    "soya": "soy",
    "gehu": "gluten",
    "gehun": "gluten",
}


def normalize(s):
    if re.search(r"\b(?:haan|yes|confirm)\b", s):
        return s
    if re.fullmatch(r"within \d+ minutes", s):
        return s
    s = re.sub(r"^(?:bhai|yaar|genie)[, ]+", "", s)
    if s in EXACT:
        return EXACT[s]
    # Normalize only complete, unambiguous follow-up requests.
    # Never strip qualifications from an approval or a compound edit.
    followup = re.fullmatch(
        r"(?:can you |could you |would you )?(?:make|change|set) (?:the )?(?:quantity|serving count|number of servings) (?:to )?(\d{1,3}|one|two|three|four|five|six|seven|eight|nine|ten)",
        s,
    )
    if followup:
        return "make it " + followup[1]
    if s in ("give me one more of the same", "another serving of the same dish"):
        return "one more"
    if s in ("can you make it less spicy", "could you make it milder", "make it milder"):
        return "less spicy"
    s = re.sub(r"\b(?:rupe|rupay|rupaye|rupaiye)\b", "rupees", s)
    s = re.sub(r"\b(?:sau rupaye|sau rupees)\b", "100 rupees", s) if s.startswith("sau ") else s
    s = re.sub(r"\b(\d+)\s*(?:rupees )?tak\b", r"within ₹\1", s)
    s = re.sub(
        r"\b(\d+)\s*(?:minute|minutes|min|mins)\s+(?:mein|me|ke andar)\s+(?:aa jayega|mil jayega|aa sakta hai|milega)\b",
        r"within \1 minutes",
        s,
    )
    if re.fullmatch(r"(?:ye |yeh |kya |kya ye )?within \d+ minutes", s):
        return "will this arrive " + s[s.index("within") :]
    for key, value in INGREDIENTS.items():
        s = re.sub(r"\b" + key + r"\b", value, s)
    s = re.sub(r"\b([a-z_]+) (?:nahi|nhi|nahin|mat)(?: chahiye| daalna| dalna)?\b", r"without \1", s)
    s = re.sub(r"\b([a-z_]+) se allergy (?:hai|h)\b", r"without \1", s)
    s = re.sub(r"\b([a-z_]+) ke bina\b", r"without \1", s)
    s = re.sub(r"\b(?:bina|bagair)\b", "without", s)
    s = re.sub(r"\b(?:kam teekha|kam tikha)\b", "mild", s) if s not in ("kam teekha", "kam tikha") else s
    s = re.sub(r"\b(?:teekha|tikha|teekhi)\b", "spicy", s)
    s = re.sub(r"\b(?:shakahari|shakaahari)\b", "vegetarian", s)
    s = re.sub(
        r"^(?:mujhe |mere liye )?(ek|do|teen|chaar) (?=(?:plate|dosa|idli|paneer|veg|masala|chicken|biryani)\b)",
        lambda m: {"ek": "1", "do": "2", "teen": "3", "chaar": "4"}[m[1]] + " ",
        s,
    )
    return s


# Basket questions and item references
def cap(cart, profile):
    return min(profile["budget"], (cart.get("limits") or {}).get("max_total", 100000))


def summary(lines):
    return ", ".join(f"{x['quantity']} × {x['name']}" for x in lines)


def clean(text):
    return (
        re.sub(r"\s+", " ", text.strip().lower())
        .rstrip(".!? ")
        .removeprefix("please ")
        .removesuffix(" please")
        .strip(", ")
    )


def quantity_request(text):
    """Return (operation, number, dish hint). Never guess a referent across lines."""
    s = re.sub(
        r"\b(" + "|".join(NUM) + r"|ek|teen)\b",
        lambda m: str({**NUM, "ek": 1, "teen": 3}[m[0]]),
        text,
    )
    s = re.sub(r"^(?:can|could|would) (?:you |i (?:have|get) )", "", s)
    if s in (
        "another",
        "another one",
        "one more",
        "add another",
        "add another 1",
        "ek aur",
        "ek aur add karo",
        "1 aur",
        "1 aur add karo",
    ):
        return "plus", 1, ""
    if s in ("remove it", "remove that", "delete it"):
        return "set", 0, ""
    if re.fullmatch(r"(?:do|2) kar (?:do|2)", s):
        return "set", 2, ""
    m = re.fullmatch(
        r"(?:order |get |give me |i want |make (?:it |that )?|change (?:it |that )?to |set quantity to |i'll take )?(\d{1,3})(?: (?:plates?|servings?|portions?))?(?: (?:of )?(?:it|that|them|those|these|the same|this|the same dish))?(?: in total| total| instead)?",
        s,
    )
    if m:
        return "set", int(m[1]), ""
    m = re.fullmatch(
        r"(?:add |order |get |give me |increase by )?(\d{1,3}) more(?: of (?:it|that|them|those|these))?",
        s,
    )
    if m:
        return "plus", int(m[1]), ""
    m = re.fullmatch(r"(?:add|increase by) (\d{1,3})(?: of (?:it|that|them|those|these))?", s)
    if m:
        return "plus", int(m[1]), ""
    m = re.fullmatch(
        r"(?:remove|reduce by|take away|subtract) (\d{1,3})(?: of (?:it|that|them|those|these))?",
        s,
    )
    if m:
        return "minus", int(m[1]), ""
    m = re.fullmatch(r"(remove|delete) (?:the )?(?:(\d{1,3}) )?([a-z ]+)", s)
    if m:
        return ("minus" if m[2] else "set"), int(m[2] or 0), m[3]
    m = re.fullmatch(r"(?:make|change|set) (?:the )?([a-z ]+?) (?:to )?(\d{1,3})", s)
    if m:
        return (
            "set",
            int(m[2]),
            ("" if m[1] in ("it", "that", "them", "this", "quantity", "the quantity") else m[1]),
        )
    return None


def basket_question(s, cart, p):
    items = cart["items"] or []
    left = cap(cart, p) - cart["total"]
    if re.fullmatch(
        r"(?:what(?:'s| is) (?:my |the )?(?:remaining )?budget|(?:how much|what)(?: money| budget)? (?:do i have |can i spend |is |have i got )?(?:left|remaining)|budget left|remaining budget|how much can i spend)",
        s,
    ):
        return f"₹{left} left out of ₹{cap(cart, p)}. Your basket currently costs ₹{cart['total']}."
    if re.fullmatch(
        r"(?:how much(?: is (?:it|that|this|my basket|my cart)| does (?:it|this) cost| in total)?|price|total|bill|(?:what's|what is) (?:the |my )?(?:price|total|bill|cost))",
        s,
    ):
        return (
            f"{summary(items)} costs ₹{cart['total']} in total. You have ₹{left} left."
            if items
            else "Your basket is empty. The total is ₹0."
        )
    if (
        re.fullmatch(
            r"(?:eta|delivery time|how long(?: will it take| for delivery| does it take| till delivery)?|when (?:will|does) (?:it|my food|my order) (?:arrive|get here|come|be delivered))",
            s,
        )
        and items
    ):
        return f"About {cart['eta']} minutes from checkout at {items[0]['restaurant']}. This basket hasn't been ordered yet."
    if items and re.fullmatch(
        r"(?:what(?:'s| is) in (?:my |the )?(?:cart|basket)|show (?:my )?(?:basket|cart))",
        s,
    ):
        return f"You have {summary(items)} from {items[0]['restaurant']}. Total ₹{cart['total']}."
    if items and re.fullmatch(
        r"(?:allergens?|any allergens|(?:what )?allergens? (?:are )?(?:in (?:this|it|my basket))|(?:does (?:it|this) (?:have|contain)|is there|any) (?:any )?(?:gluten|dairy|nuts?|peanuts?|milk|soy|eggs?|shellfish|tree nuts?)(?: in (?:it|this))?)",
        s,
    ):
        labels = ". ".join(f"{x['name']} lists {', '.join(x['allergens']) or 'no allergen tags'}" for x in items)
        return labels + ". These are menu tags. Kitchen cross-contact is unknown."
    if items and s in (
        "is it spicy",
        "how spicy",
        "how spicy is it",
        "spice level",
        "is this spicy",
    ):
        return "Spice levels are " + ", ".join(f"{x['name']} {x['spice_level']}/5" for x in items) + "."
    return None


def choices_for(dishes, lines, quantity):
    options = []
    seen = {x["name"].split(" (")[0] for x in lines}
    for d in sorted(dishes, key=lambda x: (x["price"], -x["rating"], x["eta"])):
        name = d["name"].split(" (")[0]
        if name in seen:
            continue
        seen.add(name)
        options.append(dict(id=d["id"], name=d["name"], total=d["price"] * quantity, eta=d["eta"]))
        if len(options) == 3:
            break
    return options


def explain_miss(p, args, q):
    """Explain the first condition that removes all matches. Do not read descriptions."""

    rid = args.get("restaurant_id")
    scope = shop.R[rid]["name"] if rid else p["city"]
    label = (args.get("query") or args.get("cuisine") or "that request").title()
    restaurants = [shop.R[rid]] if rid else shop.R.values()
    stores = [r for r in restaurants if r["city"] == p["city"]]
    if not stores:
        return f"{scope} doesn't deliver in {p['city']}."
    opened = [r for r in stores if r["is_open"]]
    if not opened:
        return f"{scope} is closed right now."
    terms = args.get("query", "").lower().split()
    rows = [d for r in opened for d in shop.MENUS[r["id"]] if all(term in d["name"].lower() for term in terms)]
    if not rows:
        return (
            f"I couldn't find {label} on the open menus in {scope}."
            if not rid
            else f"{scope} doesn't list {label} on its menu."
        )
    rows = [d for d in rows if args.get("cuisine", "").lower() in shop.R[d["restaurant_id"]]["cuisine"].lower()]
    if not rows:
        return f"No open {args['cuisine']} menu in {scope} matches {label}."
    rows = [d for d in rows if shop.R[d["restaurant_id"]]["rating"] >= args.get("min_rating", 0)]
    if not rows:
        return f"No restaurant matching {label} in {scope} meets your rating limit."
    for diet in [p["diet"], args.get("diet")]:
        if diet:
            rows = [d for d in rows if shop.allowed(d, diet)]
            if not rows:
                return f"No {label} option in {scope} matches your {diet} diet."
    avoid = set(p["allergens"]) | shop.allergens(args.get("exclude_allergens", []))
    hits = sorted({tag for d in rows for tag in d["allergens"] if tag in avoid})
    rows = [d for d in rows if not avoid.intersection(d["allergens"])]
    if not rows:
        return f"I ruled out {label} in {scope} because the menu lists {', '.join(hits)} among your exclusions."
    rows = [d for d in rows if args.get("min_spice", 1) <= d["spice_level"] <= args.get("max_spice", 5)]
    if not rows:
        return f"No {label} in {scope} meets your spice preference."
    earliest = min(shop.eta(p, d) for d in rows)
    rows = [d for d in rows if shop.eta(p, d) <= args.get("max_eta", 10000)]
    if not rows:
        return f"The quickest matching {label} takes {earliest} min, beyond your {args['max_eta']} min limit."
    minimum = min(d["price"] for d in rows)
    if minimum > args["max_price"]:
        return f"{q} × {label} would cost at least ₹{minimum * q}. Your current limit allows ₹{args['max_price']} per serving."
    return f"I couldn't find a match for {label} in {scope} under all your limits."


def dish_terms(text, terms):
    """Retain unmatched parts of simple dish names after caps, spelling and diet parsing."""
    raw = re.fullmatch(
        r"(?:also )?(?:add|order|get me) (?:(?:\d{1,2}|one|two|three|four|five|a|an) )?([a-z][a-z -]{1,45})",
        text.strip(),
    )
    if not raw:
        return terms
    words = raw[1].removesuffix(" too").strip().split()
    reserved = set(
        (
            "the do ek teen some something any another from extra for under less more each "
            "and or no without only with avoid allergic free exclude veg vegetarian jain eggetarian nonveg "
            "spicy mild plate plates it this that them me please bina order something anything food nice "
            "something tonight meal delivery chickenless stuff"
        ).split()
    )
    if set(words) & reserved or not re.fullmatch("[a-z ]+", " ".join(words)):
        return terms
    if not terms or set(terms) < set(words):
        return words
    return terms


# Atomic multi-item edits
def quantities(lines):
    return {x["id"]: x["quantity"] for x in lines}


async def commit(call, cart, desired, limits=None):
    return await call(
        "revise_cart",
        expected=quantities(cart["items"]),
        desired=desired,
        limits=limits,
    )


def matches(lines, term):
    return [x for x in lines if term in x["name"].lower() or term == x["id"].lower()]


async def pair(s, cart, p, call, parse, limits_for):
    """Resolve two requested foods at one restaurant before making any write."""
    parts = re.split(r"\s+(?:and|plus|aur|\+)\s+", s)
    if len(parts) == 1:
        return None

    def food(part):
        words = {w.removesuffix("s") for w in re.findall("[a-z]+", part)}
        return bool(words & FOOD)

    if not food(parts[0]) or not any(food(x) for x in parts[1:]):
        return None
    if len(parts) != 2 or any(re.search(r"\b(?:no|avoid|without|exclude|allergic to)\s+[^,]+$", x) for x in parts[:1]):
        return (
            "clarify",
            "Which two dishes should I combine? List exclusions separately.",
        )
    if cart["items"] and not s.startswith(("add ", "also add ")):
        return "clarify", "Should I add both dishes to the current restaurant's basket?"
    if re.search(
        r"\b(?:per person|each|per plate|instead|except|swap|replace|remove|cancel)\b",
        s,
    ):
        return "clarify", "What two dishes and combined spending limit should I use?"
    plans = []
    locked = cart["limits"] or {}
    rid = cart["items"][0]["restaurant_id"] if cart["items"] else ""
    for phrase in parts:
        plan, q = await parse(phrase)
        if q or not plan.get("query"):
            return "clarify", q or "Which exact dishes should I use?"
        if rid and plan["restaurant_id"] and rid != plan["restaurant_id"]:
            return (
                "blocked",
                "Both dishes must come from one restaurant. Nothing changed.",
            )
        rid = rid or plan["restaurant_id"]
        locked = shop.tighten(locked, limits_for(plan))
        plans.append(plan)
    budget = min(p["budget"], locked["max_total"]) - cart["total"]
    if budget <= 0:
        return "blocked", "No budget remains for both dishes. Nothing changed."
    menus = []
    for plan in plans:
        args = dict(plan)
        n = args.pop("quantity")
        args.update(
            restaurant_id=rid,
            max_price=budget // n,
            limit_per_restaurant=25,
            max_eta=locked["max_eta"],
            diet=locked["diet"],
            exclude_allergens=locked["exclude_allergens"],
        )
        result = await call("search_restaurants", **args)
        if not result["ok"]:
            return "blocked", result["error"]
        menus.append({r["id"]: r["dishes"] for r in result["restaurants"]})
    q1, q2 = (x["quantity"] for x in plans)
    feasible = []
    for restaurant in sorted(menus[0].keys() & menus[1].keys()):
        for a in menus[0][restaurant]:
            for b in menus[1][restaurant]:
                total = q1 * a["price"] + q2 * b["price"]
                if total <= budget and a["id"] != b["id"]:
                    score = (
                        a["rating"] + b["rating"],
                        -max(a["eta"], b["eta"]),
                        -total,
                    )
                    feasible.append((score, a, b))
    if not feasible:
        return (
            "blocked",
            f"I couldn't fit both dishes at one restaurant within ₹{budget} and your restrictions. Nothing changed. Which one should I look for first?",
        )
    _, a, b = max(feasible, key=lambda t: t[0])
    desired = quantities(cart["items"])
    for d, n in [(a, q1), (b, q2)]:
        desired[d["id"]] = desired.get(d["id"], 0) + n
        if desired[d["id"]] > 99:
            return "blocked", "The serving limit is 99 per dish."
    return "update", await commit(call, cart, desired, locked)


FOOD = shop.DISH_WORDS - {
    "veg",
    "egg",
    "peanut",
    "chicken",
    "fish",
    "prawn",
    "mutton",
    "special",
    "and",
    "with",
}


async def transform(s, cart, p, call, parse, limits_for):
    lines = cart["items"]
    reorder = re.fullmatch(
        r"(?:repeat (?:my |the )?(?:last |previous )?order|reorder|my usual|usual|kal wala order repeat karo)(?:(?: without | except |,? bas )([a-z ]+?)(?: hata dena)?)?",
        s,
    )
    if reorder:
        if lines:
            return (
                "clarify",
                "Your basket has items. Would you like to clear it before reordering?",
            )
        last = await call("last_order")
        if not last["ok"]:
            return "clarify", "I found no past order. Which dish would you like?"
        items = last["items"]
        if reorder[1]:
            omit = matches(items, reorder[1])
            if len(omit) != 1:
                return "clarify", f"Which line should I omit from {summary(items)}?"
            items = [x for x in items if x not in omit]
        if not items:
            return (
                "clarify",
                "That leaves the basket empty. Which other dish would you like?",
            )
        return "update", await commit(call, cart, quantities(items), last.get("limits"))
    if not lines:
        return None
    keep = re.fullmatch(
        r"(?:keep|leave) (?:only |just )?(?:the )?(cheapest|least expensive|most expensive)(?: item| dish| one)?",
        s,
    )
    if keep:
        choose = max if keep[1] == "most expensive" else min
        price = choose(x["price"] for x in lines)
        targets = [x for x in lines if x["price"] == price]
        if len(targets) > 1:
            return (
                "clarify",
                f"Several items cost ₹{price} each. Which one should I keep?",
            )
        return "update", await commit(call, cart, quantities(targets))
    replace = re.fullmatch(r"(?:swap|replace|change) (?:the )?([a-z ]+?) (?:for|with|to) (.+)", s)
    pct = re.fullmatch(r"(?:make (?:it|that)|find something|something) (\d{1,3})% cheaper", s)
    if not pct and not replace:
        return None
    if replace and ("less spicy" in replace[2] or "milder" in replace[2]):
        return None
    if replace and replace[1] not in (
        "it",
        "that",
        "most expensive item",
        "most expensive dish",
    ):
        candidates = matches(lines, replace[1])
    elif replace and replace[1].startswith("most expensive"):
        candidates = [x for x in lines if x["price"] == max(y["price"] for y in lines)]
    else:
        candidates = lines
    if len(candidates) != 1:
        return "clarify", f"Which one should I replace in {summary(lines)}?"
    old = candidates[0]
    locked = cart["limits"] or {}
    args = {}
    if replace and replace[2] not in ("something cheaper", "a cheaper dish"):
        plan, question = await parse(replace[2])
        if question or not plan["query"]:
            return (
                "blocked",
                "I couldn't verify the replacement. I kept your original basket. Which dish should I look for?",
            )
        if plan["quantity"] != 1 or plan["restaurant_id"] not in (
            "",
            old["restaurant_id"],
        ):
            return (
                "clarify",
                "Which replacement from the same restaurant should I use, keeping the original quantity?",
            )
        locked = shop.tighten(locked, limits_for(plan))
        args = {k: plan[k] for k in ("query", "cuisine", "min_rating", "min_spice", "max_spice")}
    allowance = min(p["budget"], locked.get("max_total", 100000)) - cart["total"] + old["subtotal"]
    ceiling = allowance // old["quantity"]
    if pct or not args:
        percent = int(pct[1]) if pct else 0
        ceiling = min(ceiling, old["price"] * (100 - percent) // 100, old["price"] - 1)
    if ceiling < 1:
        return (
            "blocked",
            "That leaves no budget for a replacement. Your basket is unchanged.",
        )
    result = await call(
        "search_restaurants",
        **args,
        restaurant_id=old["restaurant_id"],
        diet=locked.get("diet"),
        exclude_allergens=locked.get("exclude_allergens", []),
        max_price=ceiling,
        max_eta=locked.get("max_eta", 10000),
        limit_per_restaurant=25,
    )
    options = [d for r in result.get("restaurants") or [] for d in r["dishes"] if d["id"] != old["id"]]
    if not options:
        return (
            "blocked",
            f"No compatible replacement at {old['restaurant']} within ₹{ceiling} each. I kept {old['name']}.",
        )
    target = options[0]
    desired = quantities(lines)
    n = desired.pop(old["id"])
    desired[target["id"]] = desired.get(target["id"], 0) + n
    if desired[target["id"]] > 99:
        return "blocked", "Too many servings. Nothing changed."
    return "update", await commit(call, cart, desired, locked)
