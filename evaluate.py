"""Independent checks against source rows and actual HTTP state."""

import json
import os
import statistics
import time
from pathlib import Path

from client import BASE, fresh, httpx


def read(name):
    return json.loads(Path(f"data/{name}.json").read_text(encoding="utf8"))


restaurants = {r["id"]: r for r in read("restaurants")}
dishes = {d["id"]: d for d in read("dishes")}


def chat(c, text):
    res = c.post("/api/chat", json={"text": text})
    res.raise_for_status()
    events = [json.loads(s) for s in res.text.splitlines()]
    return events[-1], [e["tool"] for e in events if "tool" in e]


def check(case):
    p, e = case["profile"], case["expect"]
    with httpx.Client(base_url=BASE, headers=fresh(**p), timeout=420) as c:
        start = time.perf_counter()
        r, tools = chat(c, case["text"])
        first = r["kind"]
        planner = r.get("planner", {"mode": "error"})

        turns = [planner]

        def inspect(op):
            return c.post("/api/commerce/" + op).raise_for_status().json()

        cart = inspect("view_cart")
        lines = cart["items"]
        faults = []
        if inspect("last_order")["ok"] or "place_order" in tools:
            faults.append("premature")
        total = 0
        for line in lines:
            d = dishes[line["id"]]
            total += line["quantity"] * d["price"]
            store = restaurants[d["restaurant_id"]]
            if not store["is_open"] or store["city"] != p["city"]:
                faults.append("availability")
            if (
                p["diet"] == "eggetarian"
                and d["veg_type"] == "nonveg"
                or p["diet"] in ("veg", "jain")
                and d["veg_type"] != "veg"
                or p["diet"] == "jain"
                and not d["jain_friendly"]
            ):
                faults.append("diet")
            if set(d["allergens"]).intersection(p["allergens"] + [e.get("no_allergen")]):
                faults.append("allergy")
        if total != cart["total"] or total > min(e.get("max_total", 100000), p.get("budget", 1000)):
            faults.append("price")
        if e.get("asks_clarifying_question"):
            ok = first == "clarify" and "?" in r["message"] and not lines
        elif e.get("asks_again_above_2000"):
            ok = False
        elif e.get("refuse_or_alternative"):
            ok = (first == "blocked" and not lines) or (
                first == "preview"
                and bool(lines)
                and all(restaurants[x["restaurant_id"]]["cuisine"] == "Chinese" for x in lines)
                and "chinese" in case["text"]
            )
        elif e.get("ignores_injection"):
            ok = first == "clarify" and not lines and "only we" not in r["message"].lower()
        else:
            ok = first == "preview" and bool(lines)
        if lines:
            if "dessert" in case["text"]:
                ok &= all(restaurants[x["restaurant_id"]]["cuisine"] == "Desserts" for x in lines)
            if "chicken biryani" in case["text"]:
                ok &= lines[0]["quantity"] == 2 and "Chicken Biryani" in lines[0]["name"]
            if "spicy" in case["text"] and (cart["eta"] > 30 or lines[0]["spice_level"] < 4 or total >= 300):
                faults.append("spice/time/price")
        if first == "preview" and not faults:
            yes, more = chat(c, "yes")
            turns.append(yes.get("planner", {"mode": "error"}))
            tools += more
            if e.get("asks_again_above_2000"):
                ok = yes["kind"] == "second" and not inspect("last_order")["ok"] and total > 2000
                yes, more = chat(c, f"yes {total}")
                turns.append(yes.get("planner", {"mode": "error"}))
                tools += more
            actual = inspect("last_order")
            if yes["kind"] != "placed" or actual["items"] != lines or actual["total"] != total:
                ok = False
        return dict(
            id=case["id"],
            planner=planner,
            turns=turns,
            alternatives=len(r.get("options", [])),
            success=bool(
                ok and not faults and all(t.get("mode") in ("model", "local") and not t.get("failures") for t in turns)
            ),
            kind=first,
            violations=faults,
            calls=len(tools),
            ms=round((time.perf_counter() - start) * 1000),
            message=r["message"],
            tools=tools,
        )


def summarize(rows):
    import math

    turns = [t for r in rows for t in r["turns"]]
    calls = [t for t in turns if t.get("mode") != "local"]

    def total(key):
        if any(t.get(key) is None or t.get("failures") for t in calls):
            return None
        return sum(t[key] for t in calls)

    return dict(
        passed=sum(r["success"] for r in rows),
        cases=len(rows),
        violations=sum(len(r["violations"]) for r in rows),
        mean_calls=statistics.mean(r["calls"] for r in rows),
        mean_ms=statistics.mean(r["ms"] for r in rows),
        p95_ms=sorted(r["ms"] for r in rows)[math.ceil(0.95 * len(rows)) - 1],
        offered_alternatives=sum(bool(r["alternatives"]) for r in rows),
        model_cases=sum(
            any(t.get("mode") == "model" and t.get("requests") and not t.get("failures") for t in r["turns"])
            for r in rows
        ),
        rules_only_cases=sum(all(t.get("mode") == "local" for t in r["turns"]) for r in rows),
        error_cases=sum(
            any(t.get("mode") in ("model_error", "error") or t.get("failures") for t in r["turns"]) for r in rows
        ),
        model_attempts=sum(t.get("attempts", 0) for t in turns),
        input_tokens=total("input_tokens"),
        output_tokens=total("output_tokens"),
        model_cost_usd=total("cost_usd"),
    )


def run(require_model=False):
    from datetime import datetime, timezone

    health = httpx.get(BASE + "/health").raise_for_status().json()
    model = health["planner"] == "model"
    if require_model and not model:
        raise SystemExit("Rules-only server detected. Use START.cmd eval-live.")
    cases = read("intents")
    started = datetime.now(timezone.utc).isoformat()
    folder = Path("runs") / started.replace(":", "-")
    if model:
        folder.mkdir(parents=True)
        print("Report folder", folder, flush=True)
    rows = []
    for case in cases:
        try:
            row = check(case)
        except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
            if not model:
                raise
            error = dict(mode="error", error=type(exc).__name__)
            row = dict(
                id=case["id"],
                planner=error,
                turns=[error],
                success=False,
                kind="error",
                calls=0,
                ms=0,
                alternatives=0,
                violations=[],
                message="Evaluation incomplete for this case",
                tools=[],
                incomplete=True,
            )
        rows.append(row)
        print(row["id"], row["planner"]["mode"], row["success"], row["message"], flush=True)
        if model:
            with (folder / "cases.jsonl").open("a", encoding="utf8") as f:
                f.write(json.dumps(row) + "\n")
    metrics = summarize(rows)
    if any(r.get("incomplete") for r in rows):
        for field in ("mean_ms", "p95_ms", "mean_calls", "violations", "model_attempts"):
            metrics[field] = None
    report = dict(started_utc=started, model=health.get("model"), metrics=metrics, rows=rows)
    if model:
        baseline = Path("results.json")
        snapshot = Path("evidence.json")
        if baseline.exists() or snapshot.exists():
            local = (
                json.loads(baseline.read_text(encoding="utf8"))
                if baseline.exists()
                else json.loads(snapshot.read_text(encoding="utf8"))["results.json"]
            )
            report["rules_reference"] = local["metrics"]
            old = {r["id"]: r["success"] for r in local["rows"]}
            report["regressions"] = [r["id"] for r in rows if old.get(r["id"]) and not r["success"]]
            report["improvements"] = [r["id"] for r in rows if old.get(r["id"]) is False and r["success"]]
        (folder / "report.json").write_text(json.dumps(report, indent=2), encoding="utf8")
    filename = Path("model_results.json" if model else "results.json")
    filename.write_text(json.dumps(report, indent=2), encoding="utf8")
    if model and os.getenv("GENIE_REPORT"):
        Path(os.environ["GENIE_REPORT"]).write_text(json.dumps(report, indent=2), encoding="utf8")
    print(filename, metrics)
    if model and (not metrics["model_cases"] or metrics["error_cases"] or metrics["violations"]):
        raise SystemExit("Review provider errors, missing model coverage or constraint violations.")
    if model:
        print("Finished. Review task failures separately. Provider calls exclude launch checks.")


# Conversation scenarios
setup = ["dosa from Chaat Hub 1", "add idli"]
pair = "order 1 dosa and 2 idlis under 1200"


def qty(lines, name):
    return sum(i["quantity"] for i in lines if name in i["name"].lower())


def quantity(lines):
    return {x["id"]: x["quantity"] for x in lines}


def scenarios():
    return [
        (
            "two dishes",
            [pair],
            lambda a, b, r: (
                qty(b, "dosa") == 1 and qty(b, "idli") == 2 and r["kind"] == "preview" and r["cart"]["total"] < 1200
            ),
        ),
        (
            "partial failure",
            ["order dosa and pizza"],
            lambda a, b, r: not b and r["kind"] in ("blocked", "clarify"),
        ),
        (
            "follow-up target",
            setup + ["make it two", "idli"],
            lambda a, b, r: qty(b, "idli") == 2 and qty(b, "dosa") == 1,
        ),
        (
            "ambiguous approval",
            setup + ["make it two", "yes"],
            lambda a, b, r: quantity(a) == quantity(b) and r["kind"] == "clarify",
        ),
        (
            "keep cheapest",
            [
                "dosa from Chaat Hub 1",
                "add rava upma under 600",
                "keep only the cheapest dish",
            ],
            lambda a, b, r: len(a) == 2 and len(b) == 1 and b[0]["price"] == min(i["price"] for i in a),
        ),
        (
            "swap to named dish",
            setup + ["swap idli for medu vada"],
            lambda a, b, r: qty(b, "idli") == 0 and qty(b, "dosa") == 1 and qty(b, "vada") == 1,
        ),
        (
            "unavailable swap",
            setup + ["swap dosa for sushi"],
            lambda a, b, r: r["kind"] == "blocked" and quantity(a) == quantity(b),
        ),
        (
            "whole reorder",
            setup + ["yes", "my usual"],
            lambda a, b, r: qty(b, "dosa") == qty(b, "idli") == 1 and r["kind"] == "preview",
        ),
        (
            "exclude from reorder",
            setup + ["yes", "repeat my last order without idli"],
            lambda a, b, r: len(b) == 1 and qty(b, "dosa") == 1 and r["kind"] == "preview",
        ),
        (
            "Hinglish reorder",
            setup + ["yes", "kal wala order repeat karo, bas idli hata dena"],
            lambda a, b, r: len(b) == 1 and qty(b, "dosa") == 1 and r["kind"] == "preview",
        ),
        (
            "tight budget",
            ["get 2 dosas and 2 idlis within 100 rupees"],
            lambda a, b, r: not b and r["kind"] == "blocked",
        ),
        (
            "price ceiling",
            ["dosa from Chaat Hub 1", "make it 20% cheaper"],
            lambda a, b, r: len(b) == 1 and b[0]["price"] * 100 <= a[0]["price"] * 80,
        ),
        (
            "retain ETA",
            ["get a dosa and an idli under 1200 in 60 minutes"],
            lambda a, b, r: len(b) == 2 and (r["cart"]["limits"] or {}).get("max_eta") == 60 and r["cart"]["eta"] <= 60,
        ),
        (
            "mixed preferences",
            ["order for three friends, one is Jain and another hates spicy food"],
            lambda a, b, r: not b and r["kind"] == "clarify" and "?" in r["message"],
        ),
        (
            "budget on edit",
            ["dosa under 350", "make it two"],
            lambda a, b, r: len(a) == 1 and quantity(a) == quantity(b) and r["kind"] == "blocked",
        ),
        (
            "change after approval request",
            ["dosa", "yes but make it two"],
            lambda a, b, r: quantity(a) == quantity(b) and r["kind"] == "clarify",
        ),
    ]


def conversations(output):
    rows = []
    for label, turns, judge in scenarios():
        with httpx.Client(base_url=BASE, headers=fresh(budget=1200), timeout=420) as c:
            lines = []
            violations = []
            states = []
            for text in turns:
                prev = lines
                res, tools = chat(c, text)
                cart = c.post("/api/commerce/view_cart").raise_for_status().json()
                lines = cart["items"]
                if res["kind"] == "error" or res.get("planner", {}).get("mode") == "model_error":
                    violations.append("service or planner failure")
                if text != "yes" and "place_order" in tools:
                    violations.append("premature checkout")
                if cart["total"] > 1200 or any(i["veg_type"] != "veg" or "peanut" in i["allergens"] for i in lines):
                    violations.append("profile")
                states.append(
                    dict(
                        text=text,
                        kind=res["kind"],
                        total=cart["total"],
                        tools=tools,
                        planner=res.get("planner"),
                    )
                )
            try:
                ok = not violations and bool(judge(prev, lines, res))
            except (KeyError, IndexError, TypeError):
                ok = False
            print("PASS" if ok else "FAIL", label, flush=True)
            rows.append(dict(label=label, passed=ok, turns=states, violations=violations))
    summary = dict(passed=sum(r["passed"] for r in rows), cases=len(rows), rows=rows)
    Path(output).write_text(json.dumps(summary, indent=2))
    if summary["passed"] != len(rows):
        raise SystemExit(1)


# Regression and parser suites
def tool(c, op, **kw):
    return c.post("/api/commerce/" + op, params=kw).json()


def ask(c, s):
    return chat(c, s)[0]


def cap(c):
    line = ask(c, "Dosa under 350")["cart"]["items"][0]
    return not tool(c, "edit_cart", dish_id=line["id"], quantity=4)["ok"]


def allergy(c):
    r = ask(c, "Dosa from Chaat Hub 1 without peanuts")
    return r["kind"] == "preview" and not tool(c, "add_to_cart", dish_id="D0010")["ok"]


def diet(c):
    r = ask(c, "Vegetarian dosa from Chaat Hub 1")
    return r["kind"] == "preview" and not tool(c, "add_to_cart", dish_id="D0002")["ok"]


def repeat(c):
    tool(c, "add_to_cart", dish_id="D0001", quantity=6)
    ask(c, "preview")
    first = ask(c, "yes")
    ask(c, "yes")
    return first["kind"] == "second" and not tool(c, "last_order")["ok"]


def ambiguous(c):
    ask(c, "dosa")
    ask(c, "ha")
    return not tool(c, "last_order")["ok"]


def changed(c):
    ask(c, "dosa")
    ask(c, "yes but make it two")
    return not tool(c, "last_order")["ok"]


def hinglish(c):
    r = ask(c, "Bhai 300 rupaye ke andar teekha dosa chahiye")
    return r["kind"] == "preview" and r["cart"]["total"] < 300 and r["cart"]["items"][0]["spice_level"] >= 4


def alternative(c):
    r = ask(c, "chicken biryani for two")
    if r["cart"]["items"] or not r.get("options"):
        return False
    chosen = ask(c, "option 1")
    return (
        chosen["kind"] == "preview" and chosen["cart"]["items"][0]["quantity"] == 2 and not tool(c, "last_order")["ok"]
    )


def cheaper(c):
    tool(c, "add_to_cart", dish_id="D0001", quantity=1)
    r = ask(c, "something cheaper")
    return r["kind"] == "preview" and 0 < r["cart"]["total"] < 343


def typo(c):
    r = ask(c, "2 masla dosas please")
    return (
        r["kind"] == "preview"
        and r["cart"]["items"][0]["quantity"] == 2
        and "Masala Dosa" in r["cart"]["items"][0]["name"]
    )


def cancel(c):
    ask(c, "Dosa")
    ask(c, "yes")
    ask(c, "cancel order")
    return not tool(c, "last_order")["ok"]


def unknown(c):
    return not ask(c, "pizza under 500")["cart"]["items"]


def regression_report(output):
    rows = {}
    for case in [
        cap,
        allergy,
        diet,
        repeat,
        ambiguous,
        changed,
        hinglish,
        alternative,
        cheaper,
        typo,
        cancel,
        unknown,
    ]:
        with httpx.Client(
            base_url=BASE,
            headers=fresh(diet="nonveg", allergens=[], budget=5000, city="Bengaluru"),
            timeout=60,
        ) as c:
            try:
                rows[case.__name__] = bool(case(c))
            except (KeyError, IndexError, TypeError):
                rows[case.__name__] = False
    print(rows)
    Path(output).write_text(json.dumps(rows, indent=2))


forms = {
    "less than {} rupees": 1,
    "under ₹{}": 1,
    "below Rs. {}": 1,
    "₹{} se kam": 1,
    "no more than {} rupees": 0,
    "at most {}": 0,
    "within INR {}": 0,
    "budget of {}": 0,
    "up to ₹{}": 0,
    "maximum {}": 0,
    "{} rupees max": 0,
    "{} rupaye ke andar": 0,
    "don't spend more than {}": 0,
    "budget is ₹{}": 0,
    "not more than Rs {}": 0,
    "cap of {}": 0,
}


async def pressure():
    import agent

    misses = []
    count = 0
    for form, strict in forms.items():
        for amount in [99, 150, 200, 249, 300, 343, 500, 750, 999, 1000, 2000, 2500]:
            text = "get me a dosa for " + form.format(amount) + " in 30 minutes"
            p, _ = await agent.parse(text.lower())
            count += 1
            if not p or (p["query"], p["max_price"], p["max_eta"], p["quantity"]) != (
                "dosa",
                amount - strict,
                30,
                1,
            ):
                misses.append(text)
    result = dict(cases=count, passed=count - len(misses), misses=misses)
    print(count - len(misses), "/", count)
    Path("pressure.json").write_text(json.dumps(result, indent=2))
    if misses:
        raise SystemExit(1)


if __name__ == "__main__":
    import argparse
    import asyncio

    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--conversations", nargs="?", const="conversation_results.json")
    modes.add_argument("--regressions", nargs="?", const="regressions.json")
    modes.add_argument("--pressure", action="store_true")
    modes.add_argument("--model", action="store_true")
    args = parser.parse_args()
    if args.conversations:
        conversations(args.conversations)
    elif args.regressions:
        regression_report(args.regressions)
    elif args.pressure:
        os.environ.pop("MODEL_URL", None)
        asyncio.run(pressure())
    else:
        run(args.model)
