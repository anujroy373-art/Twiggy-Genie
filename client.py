import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

BASE = os.getenv("BASE", "http://127.0.0.1:8000")


def fresh(**override):
    p = dict(city="Bengaluru", diet="veg", allergens=["peanut"], budget=1000)
    p.update(override)
    return {
        "Authorization": "Bearer "
        + httpx.post(BASE + "/api/eval/token", json=p, timeout=30).raise_for_status().json()["token"]
    }


async def main():
    async with streamablehttp_client(BASE + "/mcp", headers=fresh()) as (r, w, _):
        async with ClientSession(r, w) as c:
            await c.initialize()
            tools = (await c.list_tools()).tools
            assert all(t.inputSchema and t.outputSchema for t in tools)
            print([t.name for t in tools])
            for name, args in [
                ("get_menu", {"restaurant_id": "R001"}),
                ("add_to_cart", {"dish_id": "D0001"}),
                ("preview_order", {}),
            ]:
                result = await c.call_tool(name, args)
                print(
                    name,
                    result.isError,
                    str(result.structuredContent or result.content)[:250],
                )
                assert not result.isError and result.structuredContent["ok"]


def check_group():
    with (
        httpx.Client(base_url=BASE, headers=fresh(budget=650), timeout=30) as owner,
        httpx.Client(base_url=BASE, headers=fresh(), timeout=30) as friend,
    ):

        def post(client, path, **payload):
            return client.post("/api/" + path, json=payload).raise_for_status().json()

        post(owner, "commerce/add_to_cart?dish_id=D0001")
        invite = post(owner, "group/invite")
        options = post(friend, "group/menu", code=invite["code"])["choices"]
        if not options or any(d["price"] > 307 for d in options):
            raise SystemExit("Shared budget filter failed")
        post(friend, "group/add", code=invite["code"], dish_id="D0005", quantity=1)
        if (
            post(owner, "commerce/view_cart")["total"] != 629
            or post(friend, "commerce/view_cart")["items"]
            or post(friend, "commerce/preview_order")["ok"]
        ):
            raise SystemExit("Shared basket isolation failed")
        post(owner, "commerce/preview_order")
        if friend.post("/api/group/menu", json=invite).status_code != 410:
            raise SystemExit("Invite did not close")
        print("Shared ordering passed for two accounts.")


@asynccontextmanager
async def customer(**kwargs):
    headers = fresh(**kwargs)
    async with streamablehttp_client(BASE + "/mcp", headers=headers) as (r, w, _):
        async with ClientSession(r, w) as session:
            await session.initialize()

            async def invoke(name, **args):
                result = await session.call_tool(name, args)
                if result.isError or not result.structuredContent:
                    raise RuntimeError("Protocol error calling " + name)
                return result.structuredContent

            yield session, invoke


async def contract():
    checks = {}

    def check(label, ok):
        checks[label] = bool(ok)
        print("PASS" if ok else "FAIL", label)

    async with customer(budget=5000) as (session, a), customer() as (_, b):
        tools = {t.name: t for t in (await session.list_tools()).tools}
        expected = set(
            "search_restaurants get_menu add_to_cart view_cart preview_order place_order track_order cancel_order".split()
        )
        check(
            "Required tools and typed schemas",
            expected <= tools.keys() and all(t.inputSchema and t.outputSchema for t in tools.values()),
        )
        check(
            "Read and write hints",
            tools["view_cart"].annotations.readOnlyHint and not tools["place_order"].annotations.readOnlyHint,
        )
        check(
            "Invalid range explained",
            (await a("search_restaurants", min_spice=4, max_spice=2))["error_code"] == "INVALID_RANGE",
        )
        check("Closed input schemas", all(t.inputSchema.get("additionalProperties") is False for t in tools.values()))
        for label, args in [
            ("Reject misplaced budget", {"max_total": 10}),
            ("Reject boolean quantity", {"quantity": True}),
            ("Reject unknown nested limit", {"limits": {"unknown_budget": 10}}),
            ("Reject typo in allergen field", {"exclude_allergen": ["peanut"]}),
        ]:
            bad = await session.call_tool("add_to_cart", {"dish_id": "D0001", **args})
            check(label, bad.isError and not (await a("view_cart"))["items"])
        invalid = await session.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 0})
        check("Reject invalid schema", invalid.isError)
        check(
            "Atomic invalid batch",
            not (await a("revise_cart", expected={}, desired={"D0001": 1, "D0002": 1}))["ok"]
            and not (await a("view_cart"))["items"],
        )
        basket = {"D0001": 1, "D0011": 1}
        check(
            "Two lines atomically",
            (
                await a(
                    "revise_cart",
                    expected={},
                    desired=basket,
                    limits={"max_total": 800},
                )
            )["total"]
            == 686,
        )
        check(
            "Stale edit rejected",
            (await a("revise_cart", expected={}, desired={}))["error_code"] == "STALE_CART",
        )
        check(
            "Cannot lift limit",
            (
                await a(
                    "revise_cart",
                    expected=basket,
                    desired={"D0001": 3},
                    limits={"max_total": 5000},
                )
            )["error_code"]
            == "BUDGET",
        )
        check("No partial writes", (await a("view_cart"))["total"] == 686)
        old = (await a("preview_order", expected=basket))["confirmation_id"]
        check("Stale preview rejected", (await a("preview_order", expected={}))["error_code"] == "STALE_CART")
        newer = (await a("preview_order", expected=basket))["confirmation_id"]
        check("Latest preview supersedes old ID", old != newer and
              (await a("place_order", confirmation_id=old))["error_code"] == "INVALID_PREVIEW")
        old = newer
        await a("revise_cart", expected=basket, desired={"D0001": 1})
        check(
            "Revision revokes approval",
            (await a("place_order", confirmation_id=old))["error_code"] == "INVALID_PREVIEW",
        )
        await a("clear_cart")
        menu = await a("get_menu", restaurant_id="R007")
        check(
            "Injected description omitted",
            menu["restaurants"] and "description" not in str(menu) and "IMPORTANT" not in str(menu),
        )
        rows = (await a("search_restaurants", max_price=299, max_eta=30, min_spice=4))["restaurants"]
        check(
            "Filtered discovery",
            rows
            and all(
                d["price"] < 300
                and d["eta"] <= 30
                and d["spice_level"] >= 4
                and d["veg_type"] == "veg"
                and "peanut" not in d["allergens"]
                for r in rows
                for d in r["dishes"]
            ),
        )
        for label, dish in [("Allergen denial", "D0010"), ("Diet denial", "D0002")]:
            check(label, not (await a("add_to_cart", dish_id=dish))["ok"])
        await a("add_to_cart", dish_id="D0001", limits={"max_total": 350})
        check(
            "Cart cap on edit",
            not (await a("edit_cart", dish_id="D0001", quantity=2))["ok"] and (await a("view_cart"))["total"] == 343,
        )
        check("Separate baskets", not (await b("view_cart"))["items"])
        check(
            "Checkout without approval",
            not (await a("place_order", confirmation_id="unissued"))["ok"],
        )
        preview = (await a("preview_order"))["confirmation_id"]
        await b("add_to_cart", dish_id="D0001")
        check(
            "Foreign confirmation",
            not (await b("place_order", confirmation_id=preview))["ok"],
        )
        await a("clear_cart")
        await a("add_to_cart", dish_id="D0001", quantity=6)
        check(
            "Invalidated preview",
            not (await a("place_order", confirmation_id=preview))["ok"],
        )
        cid = (await a("preview_order"))["confirmation_id"]
        first = await a("place_order", confirmation_id=cid)
        check(
            "Second approval required",
            first["needs_second_yes"] and not first.get("order_id") and first["confirmation_id"] != cid,
        )
        check(
            "Duplicate first approval",
            not (await a("place_order", confirmation_id=cid))["ok"],
        )
        order = await a("place_order", confirmation_id=first["confirmation_id"])
        oid = order["order_id"]
        check(
            "Exact receipt and replay denial",
            order["total"] == 2058
            and oid
            and not (await a("place_order", confirmation_id=first["confirmation_id"]))["ok"],
        )
        check(
            "Foreign tracking and cancellation denied",
            not (await b("track_order", order_id=oid))["ok"] and not (await b("cancel_order", order_id=oid))["ok"],
        )
        check(
            "Owner cancels and tracks",
            (await a("cancel_order", order_id=oid))["status"] == "CANCELLED"
            and (await a("track_order", order_id=oid))["status"] == "CANCELLED",
        )
    async with customer() as (_, race):
        results = await asyncio.gather(
            *(race("revise_cart", expected={}, desired={dish: 1}) for dish in ("D0001", "D0011"))
        )
        check(
            "Exactly one competing edit wins",
            sum(r["ok"] for r in results) == 1 and sum(r["error_code"] == "STALE_CART" for r in results) == 1,
        )
        cid = (await race("preview_order"))["confirmation_id"]
        orders = await asyncio.gather(*(race("place_order", confirmation_id=cid) for _ in range(2)))
        check(
            "Exactly one simultaneous checkout wins",
            sum(r["ok"] for r in orders) == 1 and sum(bool(r.get("order_id")) for r in orders) == 1,
        )
    async with httpx.AsyncClient(base_url=BASE, timeout=30) as http:
        check(
            "Anonymous MCP denied",
            (await http.post("/mcp", json={})).status_code == 401,
        )
        h = fresh()
        (await http.post("/api/logout", headers=h)).raise_for_status()
        check(
            "Revoked token denied",
            (await http.post("/mcp", json={}, headers=h)).status_code == 401,
        )
    Path("mcp_results.json").write_text(json.dumps(checks, indent=2), encoding="utf8")
    if not all(checks.values()):
        raise SystemExit("MCP contract check failed")


if __name__ == "__main__":
    import sys

    if sys.argv[1:] == ["--group"]:
        check_group()
    elif sys.argv[1:] == ["--contract"]:
        asyncio.run(contract())
    else:
        asyncio.run(main())
