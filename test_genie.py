import concurrent.futures
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, patch

import httpx

import agent
import commerce
import conversation
import order_mail
import suggestions
from client import BASE, fresh
from evaluate import chat, dishes, restaurants, summarize


def isolated_sqlite(test):
    # Fake clocks and simulated outboxes need a separate empty database per case.
    folder = test.enterContext(tempfile.TemporaryDirectory())
    test.enterContext(patch.object(commerce, "pool", None))
    test.enterContext(patch.object(commerce, "DB", os.path.join(folder, "test.db")))
    with commerce.db() as c:
        commerce.initialize(c)



class ContextFollowupTests(unittest.TestCase):
    def test_quantity_paraphrases(self):
        for phrase in ("could you set the quantity to two", "change serving count to 2"):
            self.assertEqual(conversation.quantity_request(conversation.normalize(phrase)),
                             ("set", 2, ""))

    def test_milder_and_repeat(self):
        self.assertEqual(conversation.normalize("can you make it less spicy"), "less spicy")
        self.assertEqual(conversation.normalize("give me one more of the same"), "one more")

    def test_qualified_approval_unchanged(self):
        phrase = "yes but change the quantity to two"
        self.assertEqual(conversation.normalize(phrase), phrase)


class GuardrailNormalizationTests(unittest.TestCase):
    def test_catalogue_aliases_cannot_bypass_profile(self):
        dish = dict(commerce.D["D0001"], allergens=["groundnuts"])
        profile = dict(city=commerce.R[dish["restaurant_id"]]["city"],
                       diet="nonveg", allergens=["peanut"])
        with patch.dict(commerce.R[dish["restaurant_id"]], is_open=True):
            with self.assertRaisesRegex(commerce.Rule, "Allergen conflict"):
                commerce.safe(profile, dish)

    def test_catalogue_aliases_cannot_bypass_cart_limits(self):
        dish = dict(commerce.D["D0001"], allergens=["milk"])
        profile = dict(city=commerce.R[dish["restaurant_id"]]["city"],
                       diet="nonveg", allergens=[], budget=100000)
        with patch.dict(commerce.R[dish["restaurant_id"]], is_open=True):
            with patch.dict(commerce.D, {"D0001": dish}):
                with self.assertRaisesRegex(commerce.Rule, "Cart allergen conflict"):
                    commerce.summary(profile, {"D0001": 1}, {"exclude_allergens": ["dairy"]})


class ClockTests(unittest.TestCase):
    def setUp(self):
        isolated_sqlite(self)
        clock = patch("commerce.time.time", return_value=1000)
        self.now = clock.start()
        self.addCleanup(clock.stop)
        self.uid = commerce.identify(
            "Bearer " + commerce.create(commerce.Profile(city="Bengaluru", diet="veg"))["token"]
        )
        commerce.execute(self.uid, "add_to_cart", dish_id="D0001", quantity=1)
        self.cid = commerce.execute(self.uid, "preview_order")["confirmation_id"]

    def test_retire_only_matching_preview(self):
        fresh_id = commerce.execute(self.uid, "preview_order")["confirmation_id"]
        commerce.state(self.uid, {}, retire=self.cid)
        self.assertTrue(commerce.execute(self.uid, "place_order", confirmation_id=fresh_id)["ok"])

    def test_retired_approval_fails(self):
        commerce.state(self.uid, {}, retire=self.cid)
        result = commerce.execute(self.uid, "place_order", confirmation_id=self.cid)
        self.assertEqual(result["error_code"], "INVALID_PREVIEW")

    def test_expiry(self):
        self.now.return_value = 1300
        self.assertFalse(commerce.execute(self.uid, "place_order", confirmation_id=self.cid)["ok"])

    def test_stages(self):
        receipt = commerce.execute(self.uid, "place_order", confirmation_id=self.cid)
        oid = receipt["order_id"]
        arrival = receipt["eta"] * 60
        ready = receipt["items"][0]["prep_minutes"] * 60
        for elapsed, status in [(0, "PLACED"), (15, "ACCEPTED"), (30, "PREPARING"),
                                (ready, "OUT_FOR_DELIVERY"), (arrival - 1, "OUT_FOR_DELIVERY"),
                                (arrival, "DELIVERED")]:
            self.now.return_value = 1000 + elapsed
            self.assertEqual(commerce.execute(self.uid, "track_order", order_id=oid)["status"], status)
            self.assertEqual(commerce.history(self.uid)[0]["status"], status)
        self.assertFalse(commerce.execute(self.uid, "cancel_order", order_id=oid)["ok"])


class Notifications(unittest.TestCase):
    def setUp(self):
        isolated_sqlite(self)
        self.enterContext(
            patch.dict(
                os.environ,
                TWIGGY_SENDER="demo@gmail.com",
                TWIGGY_RECIPIENTS="buyer@gmail.com",
                TWIGGY_APP_PASSWORD="mock",
            )
        )
        self.send = self.enterContext(patch.object(order_mail, "send"))
        self.now = self.enterContext(patch("time.time", return_value=1000))

    def order(self, email="buyer@gmail.com"):
        self.uid = commerce.identify(
            "Bearer " + commerce.create(commerce.Profile(city="Bengaluru", diet="veg"), email)["token"]
        )
        commerce.execute(self.uid, "add_to_cart", dish_id="D0001", quantity=1)
        cid = commerce.execute(self.uid, "preview_order")["confirmation_id"]
        order_mail.tick(commerce.db)
        self.send.assert_not_called()
        return commerce.execute(self.uid, "place_order", confirmation_id=cid)["order_id"]

    def hosted(self):
        self.enterContext(patch.object(order_mail, "_hosted", None))
        cfg = dict(email="approved@gmail.com", login="0"*32+":"+"1"*128,
                   client_id="mock", client_secret="mock", refresh_token="mock")
        self.enterContext(patch.dict(os.environ, DEMO_SERVER="1", TWIGGY_GMAIL=json.dumps(cfg)))
        order_mail.configure_hosted(commerce)
        return cfg

    def test_hosted_owner_only(self):
        cfg = self.hosted()
        self.assertTrue(order_mail.enabled())
        self.assertTrue(order_mail.permitted(cfg["email"]))
        self.assertFalse(order_mail.permitted(None))
        self.assertFalse(order_mail.permitted("buyer@gmail.com"))
        order_mail.configure_hosted(commerce)
        with commerce.db(False) as c:
            uid = c.execute("SELECT id FROM users WHERE email=?", (cfg["email"],)).fetchone()[0]
        commerce.execute(uid, "add_to_cart", dish_id="D0001", quantity=1)
        cid = commerce.execute(uid, "preview_order")["confirmation_id"]
        oid = commerce.execute(uid, "place_order", confirmation_id=cid)["order_id"]
        order_mail.tick(commerce.db)
        self.assertEqual(self.send.call_args.args[0]["To"], cfg["email"])
        commerce.execute(uid, "cancel_order", order_id=oid)
        order_mail.tick(commerce.db)
        self.assertIn("cancelled", self.send.call_args.args[0]["Subject"])
        self.now.return_value += 7200
        order_mail.tick(commerce.db)
        self.assertEqual(self.send.call_count, 2)

    def test_hosted_conflict(self):
        commerce.create(commerce.Profile(city="Delhi", diet="veg"), "approved@gmail.com")
        self.hosted()
        self.assertFalse(order_mail.enabled())
        os.environ["TWIGGY_GMAIL"] = "invalid"
        order_mail.configure_hosted(commerce)
        self.assertFalse(order_mail.enabled())

    def test_hosted_google_identity(self):
        cfg = self.hosted()
        m = order_mail.EmailMessage()
        m["From"] = m["To"] = cfg["email"]
        m.set_content("demo")
        with patch("httpx.Client") as client:
            session = client.return_value.__enter__.return_value
            session.post.return_value.raise_for_status.return_value.json.return_value = {"access_token":"test","id":"test"}
            identity = session.get.return_value.raise_for_status.return_value.json
            identity.return_value = {"email":cfg["email"], "email_verified":True}
            order_mail.hosted_send(m)
            self.assertEqual(session.post.call_args.args[0], order_mail.ENDPOINT)
            identity.return_value = {"email":"other@gmail.com", "email_verified":True}
            with self.assertRaises(ValueError):
                order_mail.hosted_send(m)
            self.assertEqual(session.post.call_count, 3)
            m["Cc"] = "other@gmail.com"
            with self.assertRaises(ValueError):
                order_mail.hosted_send(m)
            self.assertEqual(session.post.call_count, 3)

    def test_both_stages(self):
        oid = self.order()
        receipt = commerce.execute(self.uid, "track_order", order_id=oid)
        due = receipt["eta"] * 60
        self.assertGreater(due, 60)
        for sec in (0, 1, 59, 60, 61, due - 1, due, due + 1):
            self.now.return_value = 1000 + sec
            order_mail.tick(commerce.db)
            self.assertEqual(self.send.call_count, 1 if sec < due else 2)
        a, b = [x.args[0] for x in self.send.call_args_list]
        self.assertEqual(a["To"], "buyer@gmail.com")
        self.assertIn("Order placed", a["Subject"])
        self.assertIn("has arrived", b["Subject"])
        self.assertIn("₹343", b.get_content())

    def test_cancel(self):
        oid = self.order()
        order_mail.tick(commerce.db)
        self.now.return_value += 20
        self.assertTrue(commerce.execute(self.uid, "cancel_order", order_id=oid)["ok"])
        self.assertFalse(commerce.execute(self.uid, "cancel_order", order_id=oid)["ok"])
        order_mail.tick(commerce.db)
        self.assertEqual(self.send.call_count, 2)
        mail = self.send.call_args.args[0]
        self.assertIn("Order cancelled", mail["Subject"])
        self.assertEqual(mail["To"], "buyer@gmail.com")
        self.assertIn(oid[:8], mail.get_content())
        self.assertIn("No delivery", mail.get_content())
        self.now.return_value += 7200
        order_mail.tick(commerce.db)
        self.assertEqual(self.send.call_count, 2)
        with commerce.db(False) as c:
            states = dict(c.execute("SELECT event,state FROM mail_queue WHERE oid=?", (oid,)))
        self.assertEqual(states, {"PLACED":"sent", "CANCELLED":"sent", "DELIVERED":"skipped"})

    def test_cancel_before_first_mail(self):
        oid = self.order()
        commerce.execute(self.uid, "cancel_order", order_id=oid)
        order_mail.tick(commerce.db)
        self.send.assert_called_once()
        self.assertIn("Order cancelled", self.send.call_args.args[0]["Subject"])

    def test_late_cancel_preserves_delivery(self):
        oid = self.order()
        self.now.return_value += 30
        self.assertFalse(commerce.execute(self.uid, "cancel_order", order_id=oid)["ok"])
        with commerce.db(False) as c:
            self.assertEqual(dict(c.execute("SELECT event,state FROM mail_queue")),
                             {"PLACED":"pending", "DELIVERED":"pending"})

    def test_cancel_retry(self):
        oid = self.order()
        commerce.execute(self.uid, "cancel_order", order_id=oid)
        self.send.side_effect = [TimeoutError(), None]
        order_mail.tick(commerce.db)
        self.now.return_value += 11
        order_mail.tick(commerce.db)
        self.assertEqual(self.send.call_count, 2)
        for call in self.send.call_args_list:
            self.assertIn("Order cancelled", call.args[0]["Subject"])

    def test_no_cancel_mail_for_unapproved_address(self):
        oid = self.order("other@gmail.com")
        self.assertTrue(commerce.execute(self.uid, "cancel_order", order_id=oid)["ok"])
        order_mail.tick(commerce.db)
        self.send.assert_not_called()

    def test_pending_after_upgrade(self):
        oid = self.order()
        due = 1000 + commerce.history(self.uid)[0]["eta"] * 60
        with commerce.db() as c:
            c.execute("UPDATE mail_queue SET due=1060 WHERE event='DELIVERED'")
            commerce.align_pending_mail(c)
            row = c.execute("SELECT due FROM mail_queue WHERE oid=? AND event='DELIVERED'", (oid,))
            self.assertEqual(row.fetchone()[0], due)
            c.execute("UPDATE mail_queue SET due=? WHERE event='DELIVERED'", (due+120,))
            commerce.align_pending_mail(c)
            self.assertEqual(c.execute("SELECT due FROM mail_queue WHERE event='DELIVERED'").fetchone()[0], due+120)

    def test_mixed_basket(self):
        self.uid = commerce.identify("Bearer " + commerce.create(
            commerce.Profile(city="Bengaluru", diet="veg", budget=2000), "buyer@gmail.com")["token"])
        for dish in ("D0001", "D0005"):
            self.assertTrue(commerce.execute(self.uid, "add_to_cart", dish_id=dish, quantity=1)["ok"])
        preview = commerce.execute(self.uid, "preview_order")
        times = sorted(item["eta"] for item in preview["items"])
        self.assertLess(times[0], times[1])
        self.now.return_value += 90
        receipt = commerce.execute(self.uid, "place_order", confirmation_id=preview["confirmation_id"])
        self.assertEqual(receipt["eta"], times[1])
        order_mail.tick(commerce.db)
        self.now.return_value += times[0] * 60
        order_mail.tick(commerce.db)
        self.send.assert_called_once()
        self.now.return_value = 1090 + times[1] * 60
        order_mail.tick(commerce.db)
        self.assertEqual(self.send.call_count, 2)

    def test_unapproved(self):
        self.order("other@gmail.com")
        order_mail.tick(commerce.db)
        self.send.assert_not_called()

    def test_retry(self):
        self.order()
        self.send.side_effect = [TimeoutError(), None]
        order_mail.tick(commerce.db)
        self.now.return_value = 1011
        order_mail.tick(commerce.db)
        self.assertEqual(self.send.call_count, 2)


class Ranking(unittest.TestCase):
    def test_recency(self):
        d = commerce.D["D0001"]
        other = dict(d, id="dummy", name="Test Roll", rating=d["rating"] + 0.1)
        stores = [dict(commerce.R[d["restaurant_id"]], dishes=[dict(x, eta=20) for x in [d, other]])]
        past = [dict(items=[d], status="DELIVERED")]
        self.assertEqual(suggestions.rank(stores, past, 14, None)[1][0]["id"], d["id"])
        past[0]["status"] = "CANCELLED"
        self.assertFalse(suggestions.rank(stores, past, 14, None)[2])

    def test_weather_time(self):
        store = dict(
            rating=4,
            cuisine="C",
            name="A",
            dishes=[
                dict(id=str(i), name=name, rating=4, price=100, eta=15)
                for i, name in enumerate(["Fruit salad", "Hot soup", "Masala dosa", "Grain bowl"])
            ],
        )

        def top(hour, w):
            return suggestions.rank([store], [], hour, w)[1][0]["name"]

        self.assertEqual(top(8, None), "Masala dosa")
        self.assertEqual(top(13, None), "Grain bowl")
        self.assertEqual(top(13, (33, 0)), "Fruit salad")
        self.assertEqual(top(13, (22, 2)), "Hot soup")

    def test_mail_disabled_in_public(self):
        with patch.dict(os.environ, DEMO_SERVER="1"), patch.object(order_mail, "oauth_send"):
            self.assertFalse(order_mail.enabled())

    def test_phrases(self):
        self.assertEqual(conversation.normalize("isko do kar do"), "make it two")
        self.assertEqual(conversation.normalize("haan lekin do"), "haan lekin do")
        self.assertEqual(
            conversation.normalize("kya ye 10 minute mein aa jayega"), "will this arrive within 10 minutes"
        )


class ContextBenchmark(unittest.TestCase):
    """Same black-box tests can run against either server revision."""

    def setUp(self):
        self.c = httpx.Client(base_url=BASE, headers=fresh(budget=1200, allergens=[]), timeout=60)
        self.addCleanup(self.c.close)

    def ask(self, text, preview=False):
        r, calls = chat(self.c, text)
        self.assertNotIn("place_order", calls)
        if preview:
            self.assertEqual(r["kind"], "preview")
        else:
            self.assertFalse(r["cart"]["items"])
            self.assertFalse(set(calls) - {"view_cart", "search_restaurants", "get_menu"})
        return r

    def choices(self, cuisine="Chinese", limit=900):
        return self.ask(f"show {cuisine} options under ₹{limit}")["options"]

    def test_ordinal_then_allergen(self):
        o = self.choices()[1]
        self.assertIn(o["name"], self.ask("tell me about the second one")["message"])
        msg = self.ask("does it contain soy?")["message"]
        self.assertIn(o["name"], msg)
        self.assertIn("lists soy" if "soy" in dishes[o["id"]]["allergens"] else "doesn't list soy", msg)

    def test_rank_then_reference(self):
        opts = self.choices()
        self.ask("which is cheapest?")
        r = self.ask("add that one", True)
        self.assertEqual(r["cart"]["items"][0]["id"], min(opts, key=lambda o:o["total"])["id"])

    def test_pair_compare(self):
        opts = self.choices("South Indian")
        msg = self.ask("compare 1 and 3")["message"]
        for i in (0, 2):
            self.assertIn(opts[i]["name"], msg)
        self.assertNotIn(opts[1]["name"], msg)
        self.assertEqual(self.ask("add that one")["kind"], "clarify")

    def test_ordinal_quantity(self):
        o = self.choices()[1]
        r = self.ask("two of option 2", True)
        self.assertEqual(r["cart"]["total"], 2 * o["total"])
        self.assertEqual(r["cart"]["items"][0]["id"], o["id"])

    def test_under_cap(self):
        self.choices(limit=600)
        self.ask("tell me about option 2")
        r = self.ask("add two of that one")
        self.assertEqual(r["kind"], "blocked")
        self.assertIn("₹599", r["message"])

    def test_more_distinct(self):
        old = self.choices()
        more = self.ask("give me more options excluding the previous suggestions")["options"]
        self.assertTrue(more)
        self.assertFalse({x["name"].split(" (")[0] for x in old} &
                         {x["name"].split(" (")[0] for x in more})

    def test_relative_price(self):
        old = self.choices()
        new = self.ask("show something cheaper than option 1")["options"]
        self.assertTrue(new)
        for o in new:
            self.assertLess(o["total"], old[0]["total"])
            self.assertEqual(restaurants[dishes[o["id"]]["restaurant_id"]]["cuisine"], "Chinese")

    def test_last_then_pronoun(self):
        last = self.choices()[-1]
        self.assertIn(last["name"], self.ask("how spicy is the last one?")["message"])
        self.assertEqual(self.ask("add it", True)["cart"]["items"][0]["id"], last["id"])

    def test_hinglish_discovery(self):
        opts = self.ask("kuch spicy dikhao lekin peanuts nahi hone chahiye")["options"]
        self.assertTrue(opts)
        for o in opts:
            self.assertNotIn("peanut", dishes[o["id"]]["allergens"])
            self.assertGreaterEqual(dishes[o["id"]]["spice_level"], 4)

    def test_switch_drops_referent(self):
        self.choices()
        self.ask("tell me about option 2")
        self.choices("South Indian")
        self.assertEqual(self.ask("add that one")["kind"], "clarify")

    def test_ambiguous_then_recover(self):
        opts = self.choices()
        self.assertEqual(self.ask("add that one")["kind"], "clarify")
        self.assertEqual(self.ask("option 2", True)["cart"]["items"][0]["id"], opts[1]["id"])

    def test_no_auto_checkout(self):
        self.choices()
        self.ask("which arrives first?")
        self.assertEqual(self.ask("yes")["kind"], "clarify")


class Features(unittest.TestCase):
    def setUp(self):
        self.c = httpx.Client(base_url=BASE, headers=fresh(budget=1200), timeout=60)
        self.addCleanup(self.c.close)

    def test_alternative_keeps_servings(self):
        with httpx.Client(base_url=BASE, headers=fresh(city="Delhi", diet="nonveg", allergens=[]), timeout=60) as c:
            options = chat(c, "chicken biryani for two")[0]["options"]
            chat(c, "tell me about the first one")
            preview, calls = chat(c, "add it")
            self.assertNotIn("place_order", calls)
            self.assertEqual(preview["kind"], "preview")
            self.assertEqual(preview["cart"]["items"][0]["quantity"], 2)
            self.assertEqual(preview["cart"]["total"], options[0]["total"])

    def test_compare_subset_preserves_numbers(self):
        original = chat(self.c, "show Chinese options")[0]["options"]
        info, calls = chat(self.c, "which ones are under ₹400?")
        self.assertEqual(calls, ["view_cart"])
        self.assertEqual(info["options"], original)
        self.assertIn("2. " + original[1]["name"], info["message"])
        self.assertNotIn(original[0]["name"], info["message"])
        self.assertEqual(chat(self.c, "add that one")[0]["cart"]["total"], original[1]["total"])

    def test_graph_routes_and_trace(self):
        self.assertEqual(self.c.get("/health").json()["orchestration"], "langgraph")
        for prompt, route in [
            ("spicy under ₹300 in 30 min", ["load", "browse", "save"]),
            ("which arrives first?", ["load", "options", "save"]),
            ("yes", ["load", "approval", "save"]),
            ("suggest a meal", ["load", "recommend", "save"]),
            ("track order", ["load", "status", "save"]),
        ]:
            result, calls = chat(self.c, prompt)
            self.assertNotIn("place_order", calls)
            self.assertEqual(result["planner"]["framework"], "langgraph")
            self.assertEqual(result["planner"]["route"], route)
            self.assertFalse({"pending", "memory", "cid", "profile", "confirmation_id"} & result.keys())

    def test_graph_rejects_mixed_approval(self):
        chat(self.c, "show Chinese options")
        preview, _ = chat(self.c, "option 1")
        self.assertEqual(preview["kind"], "preview")
        self.assertNotIn("confirmation_id", json.dumps(preview["planner"]))
        for text in ["yes but make it two", "yes"]:
            result, calls = chat(self.c, text)
            self.assertEqual(result["kind"], "clarify")
            self.assertEqual(result["planner"]["route"], ["load", "approval", "save"])
            self.assertEqual(calls, ["view_cart"])
            self.assertEqual(result["cart"]["items"], preview["cart"]["items"])

    def test_parallel_graph_isolation(self):
        other = self.enterContext(httpx.Client(base_url=BASE, headers=fresh(budget=1200), timeout=60))
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as workers:
            searches = [workers.submit(chat, c, query) for c, query in
                        [(self.c, "show Chinese options"), (other, "show South Indian options")]]
            options = [task.result()[0]["options"][0] for task in searches]
            self.assertNotEqual(options[0]["id"], options[1]["id"])
            picks = [workers.submit(chat, c, "option 1") for c in (self.c, other)]
            for task, expected in zip(picks, options):
                result, calls = task.result()
                self.assertEqual(result["kind"], "preview")
                self.assertEqual(result["cart"]["items"][0]["id"], expected["id"])
                self.assertEqual(calls.count("add_to_cart"), 1)
                self.assertNotIn("place_order", calls)

    def test_resolve_cuisine_keeps_limits(self):
        r, _ = chat(self.c, "show Chinese or South Indian options under ₹300 within 45 min without dairy and gluten")
        self.assertEqual(r["kind"], "clarify")
        r, _ = chat(self.c, "South Indian")
        self.assertEqual(r["kind"], "suggestions", r["message"])
        for item in r["options"]:
            d = commerce.D[item["id"]]
            self.assertEqual(commerce.R[d["restaurant_id"]]["cuisine"], "South Indian")
            self.assertLess(item["total"], 300)
            self.assertLessEqual(item["eta"], 45)
            self.assertFalse({"gluten", "dairy"} & set(d["allergens"]))
        r, _ = chat(self.c, "option 1")
        self.assertEqual(r["cart"]["limits"]["max_total"], 299)
        self.assertTrue({"dairy", "gluten"} <= set(r["cart"]["limits"]["exclude_allergens"]))

    def test_browse_deadline_and_spice(self):
        chat(self.c, "spicy under ₹300 in 30 minutes")
        chat(self.c, "switch to south indian")
        r, _ = chat(self.c, "can it arrive within 10 minutes?")
        self.assertEqual(r["kind"], "blocked")
        self.assertIn("10 min", r["message"])
        r, _ = chat(self.c, "45 min")
        self.assertIn("South Indian", r["message"])
        r, _ = chat(self.c, "make it less spicy")
        self.assertEqual(r["kind"], "suggestions", r["message"])
        for o in r["options"]:
            self.assertLessEqual(commerce.D[o["id"]]["spice_level"], 2)
            self.assertLess(o["total"], 300)
            self.assertLessEqual(o["eta"], 45)
        self.assertFalse(r["cart"]["items"])

    def test_option_details_then_quantity(self):
        initial, _ = chat(self.c, "show me Chinese options")
        for question in ["how spicy is option 2?", "allergens in option 2", "which arrives first?"]:
            r, calls = chat(self.c, question)
            self.assertEqual(calls, ["view_cart"])
            self.assertEqual(r["kind"], "information", r["message"])
            self.assertEqual(r["options"], initial["options"])
        r, calls = chat(self.c, "make it two")
        self.assertEqual(calls, ["view_cart"])
        self.assertIn("2 servings", r["message"])
        self.assertFalse(r["cart"]["items"])
        r, calls = chat(self.c, "option 1")
        self.assertEqual(r["kind"], "preview")
        self.assertEqual(r["cart"]["items"][0]["quantity"], 2)
        self.assertNotIn("place_order", calls)

    def test_ranked_selection(self):
        r, _ = chat(self.c, "spicy under ₹300 in 30 min")
        cheapest, calls = chat(self.c, "add the cheapest")
        self.assertEqual(cheapest["kind"], "clarify")
        self.assertEqual(calls, ["view_cart"])
        self.assertIn("tie", cheapest["message"])
        result, calls = chat(self.c, "go with the fastest one")
        self.assertEqual(result["kind"], "preview")
        self.assertEqual(result["cart"]["eta"], min(o["eta"] for o in r["options"]))
        self.assertNotIn("place_order", calls)

    def test_spicy_cuisine_followups(self):
        for prompt, cuisine in [("Spicy under ₹300 in 30 min", ""), ("street food", "Street Food"),
                                ("south indian", "South Indian")]:
            result, tools = chat(self.c, prompt)
            self.assertEqual(tools, ["view_cart", "search_restaurants"])
            self.assertFalse(result["cart"]["items"])
            self.assertIn(cuisine, result["message"])
            if cuisine == "Street Food":
                self.assertEqual(result["kind"], "blocked")
                self.assertIn("36 min", result["message"])
                self.assertIn("30 min", result["message"])
                continue
            self.assertEqual(result["kind"], "suggestions")
            for option in result["options"]:
                d = commerce.D[option["id"]]
                self.assertGreaterEqual(d["spice_level"], 4)
                self.assertLess(option["total"], 300)
                self.assertLessEqual(option["eta"], 30)
                if cuisine:
                    self.assertEqual(commerce.R[d["restaurant_id"]]["cuisine"], cuisine)
        chosen, _ = chat(self.c, "option 1")
        self.assertEqual(chosen["kind"], "preview")
        self.assertEqual(chosen["cart"]["items"][0]["id"], result["options"][0]["id"])

    def test_extend_search_after_empty_result(self):
        r, _ = chat(self.c, "spicy street food under ₹300 in 30 min")
        self.assertEqual(r["kind"], "blocked")
        r, tools = chat(self.c, "within 36 minutes")
        self.assertEqual(tools, ["view_cart", "search_restaurants"])
        self.assertEqual(r["kind"], "suggestions")
        self.assertIn("Pav Bhaji", r["message"])
        for o in r["options"]:
            self.assertLess(o["total"], 300)
            self.assertEqual(o["eta"], 36)
            self.assertGreaterEqual(commerce.D[o["id"]]["spice_level"], 4)
        self.assertFalse(r["cart"]["items"])

    def test_cuisine_first(self):
        result, tools = chat(self.c, "street food")
        self.assertEqual(result["kind"], "suggestions")
        self.assertEqual(tools, ["view_cart", "search_restaurants"])
        self.assertIn("Street Food", result["message"])
        self.assertFalse(result["cart"]["items"])

    def test_more_then_chinese(self):
        first, _ = chat(self.c, "suggest a meal")
        seen = {o["name"].split(" (")[0] for o in first["options"]}
        for i, text in enumerate(["Give me more options apart from this", "give me more options from chinese Cuisine"]):
            r, tools = chat(self.c, text)
            self.assertEqual(r["kind"], "suggestions", r["message"])
            self.assertFalse(r["cart"]["items"])
            self.assertEqual(tools, ["view_cart", "search_restaurants"])
            for o in r["options"]:
                d = commerce.D[o["id"]]
                self.assertNotIn("peanut", d["allergens"])
                self.assertNotIn(o["name"].split(" (")[0], seen)
                seen.add(o["name"].split(" (")[0])
                if i:
                    self.assertEqual(commerce.R[d["restaurant_id"]]["cuisine"], "Chinese")
        chosen, _ = chat(self.c, "option 1")
        self.assertEqual(chosen["kind"], "preview")
        self.assertEqual(chosen["cart"]["items"][0]["id"], r["options"][0]["id"])

    def test_compare_and_select(self):
        r, _ = chat(self.c, "Show me Chinese options under ₹300 within 45 minutes")
        options = r["options"]
        self.assertTrue(options)
        self.assertTrue(all(o["total"] < 300 and o["eta"] <= 45 for o in options))
        for query, field in [("Which one is fastest?", "eta"), ("Which is the cheapest?", "total")]:
            reply, calls = chat(self.c, query)
            self.assertEqual(calls, ["view_cart"])
            self.assertEqual(reply["options"], options)
            self.assertIn(min(options, key=lambda o: o[field])["name"], reply["message"])
        r, _ = chat(self.c, "compare them")
        self.assertIn("spice", r["message"])
        self.assertFalse(r["cart"]["items"])
        r, _ = chat(self.c, "I'll take option 2")
        self.assertEqual(r["cart"]["items"][0]["id"], options[1]["id"])

    def test_filters_and_exhaustion(self):
        seen = set()
        for text in ("show me dosa without dairy", "aur dikhao", "more options", "more"):
            r, calls = chat(self.c, text)
            self.assertNotIn("add_to_cart", calls)
            if r["kind"] == "blocked":
                self.assertIn("previous list", r["message"])
                break
            for o in r["options"]:
                self.assertIn("Dosa", o["name"])
                self.assertNotIn("dairy", commerce.D[o["id"]]["allergens"])
                self.assertNotIn(o["name"], seen)
                seen.add(o["name"])
        self.assertTrue(seen)
        self.assertEqual(r["kind"], "blocked")
        chosen, _ = chat(self.c, "option 1")
        self.assertEqual(chosen["kind"], "preview")

    def test_safety_and_recovery(self):
        for text in ["show me options without sesame", "show me Chinese or South Indian options"]:
            r, calls = chat(self.c, text)
            self.assertEqual(r["kind"], "clarify")
            self.assertEqual(calls, ["view_cart"])
        r, _ = chat(self.c, "show me Chinese options")
        self.assertTrue(r["options"])
        r, calls = chat(self.c, "yes")
        self.assertNotIn("place_order", calls)
        self.assertFalse(r["cart"]["items"])

    def test_yes_is_not_option_selection(self):
        before, _ = chat(self.c, "street food")
        after, calls = chat(self.c, "yes")
        self.assertEqual(after["kind"], "clarify")
        self.assertEqual(after["options"], before["options"])
        self.assertEqual(calls, ["view_cart"])
        picked, calls = chat(self.c, "the first one")
        self.assertEqual(picked["kind"], "preview")
        self.assertEqual(picked["cart"]["items"][0]["id"], before["options"][0]["id"])
        self.assertNotIn("place_order", calls)

    def test_refine(self):
        r, _ = chat(self.c, "show me Chinese options")
        price = min(x["total"] for x in r["options"])
        r, _ = chat(self.c, "something cheaper")
        self.assertTrue(r["options"])
        self.assertTrue(all(x["total"] < price for x in r["options"]))
        r, _ = chat(self.c, "what about South Indian?")
        self.assertIn("South Indian", r["message"])
        self.assertFalse(r["cart"]["items"])

    def test_impossible_orders(self):
        closed = next(r for r in commerce.R.values() if not r["is_open"] and r["city"] == "Bengaluru")
        for prompt, reason in [
            ("order dosa under ₹10", "cost"),
            ("order dosa within 2 minutes", "min"),
            ("order chicken biryani", "veg"),
            ("order pizza", "catalogue"),
            ("order dosa without sesame", "allergen"),
            ("order from " + closed["name"], "closed"),
        ]:
            with self.subTest(prompt=prompt):
                r, calls = chat(self.c, prompt)
                self.assertEqual(r["kind"], "blocked", r["message"])
                self.assertIn(reason, r["message"].lower())
                self.assertFalse(r["cart"]["items"])
                self.assertNotIn("add_to_cart", calls)
                reply, calls = chat(self.c, "yes")
                self.assertNotIn("place_order", calls)
                self.assertEqual(reply["kind"], "clarify")

    def test_refusal_invalidates_chat_confirmation(self):
        before, _ = chat(self.c, "order dosa")
        self.assertEqual(before["kind"], "preview")
        result, _ = chat(self.c, "add 1 idli under ₹10")
        self.assertEqual(result["kind"], "blocked")
        self.assertEqual(result["cart"]["items"], before["cart"]["items"])
        reply, calls = chat(self.c, "yes")
        self.assertEqual(reply["kind"], "clarify")
        self.assertNotIn("place_order", calls)
        self.assertEqual(reply["cart"]["items"], before["cart"]["items"])

    def test_unavailable_cuisine(self):
        with httpx.Client(base_url=BASE, headers=fresh(city="Mumbai"), timeout=60) as c:
            r, calls = chat(c, "order desserts")
            self.assertEqual(r["kind"], "blocked")
            self.assertFalse(r.get("options"))
            self.assertFalse(r["cart"]["items"])
            self.assertNotIn("add_to_cart", calls)

    def test_unknown_store(self):
        r, _ = chat(self.c, "order dosa from imaginary cafe 999")
        self.assertIn("restaurant", r["message"])
        self.assertFalse(r["cart"]["items"])

    def test_suggest(self):
        r, tools = chat(self.c, "suggest a meal")
        self.assertIn("search_restaurants", tools)
        self.assertEqual(r["kind"], "suggestions")
        self.assertFalse(r["cart"]["items"])
        self.assertTrue(all("peanut" not in commerce.D[x["id"]]["allergens"] for x in r["options"]))
        result, _ = chat(self.c, "pehla wala")
        self.assertEqual(result["kind"], "preview")
        self.assertEqual(result["cart"]["items"][0]["id"], r["options"][0]["id"])

    def test_hinglish(self):
        r, _ = chat(self.c, "mujhe do dosa 900 rupaye ke andar, moongfali nahi chahiye")
        self.assertEqual(r["kind"], "preview", r["message"])
        self.assertEqual(r["cart"]["items"][0]["quantity"], 2)
        self.assertLessEqual(r["cart"]["total"], 900)
        self.assertIn("peanut", r["cart"]["limits"]["exclude_allergens"])
        self.assertEqual(chat(self.c, "haan lekin teen")[0]["kind"], "clarify")

    def test_weather_off(self):
        if os.getenv("WEATHER_OFF") != "1":
            self.skipTest("Only run with offline server")
        result, _ = chat(self.c, "weather picks")
        self.assertIn("Weather unavailable", result["message"])
        self.assertTrue(result["options"])
        self.assertFalse(result["cart"]["items"])


class MailApi(unittest.TestCase):
    def test_gmail_payload(self):
        import base64
        from email import message_from_bytes

        address = "synthetic@gmail.com"
        with (
            patch.dict(os.environ, TWIGGY_SENDER=address),
            patch.object(order_mail, "make_session") as session,
        ):
            post = session.return_value.__enter__.return_value.post
            post.return_value.json.return_value = {"id": "test"}
            example = dict(total=100, items=[dict(quantity=1, name="Dosa", restaurant="Cafe", subtotal=100)])
            msg = order_mail.message(address, "synthetic", "PLACED", example)
            order_mail.deliver(None, msg)
            request = post.call_args
            self.assertEqual(request.args[0], order_mail.ENDPOINT)
            decoded = message_from_bytes(base64.urlsafe_b64decode(request.kwargs["json"]["raw"]))
            self.assertEqual(decoded["To"], address)
            msg.replace_header("To", "other@gmail.com")
            with self.assertRaises(ValueError):
                order_mail.deliver(None, msg)
            post.assert_called_once()


class Forecast(unittest.IsolatedAsyncioTestCase):
    async def test_only_city(self):
        res = httpx.Response(
            200,
            request=httpx.Request("GET", "https://example.org"),
            json={"current": {"temperature_2m": 32, "precipitation": 0}},
        )
        with (
            patch.dict(os.environ, WEATHER_OFF="0"),
            patch.object(httpx.AsyncClient, "get", AsyncMock(return_value=res)) as get,
        ):
            suggestions.cache.clear()
            self.assertEqual(await suggestions.forecast("Pune"), (32, 0))
            await suggestions.forecast("Pune")
            get.assert_called_once()
            self.assertEqual(set(get.call_args.kwargs["params"]), {"latitude", "longitude", "current"})
            suggestions.cache.clear()


class Flow(unittest.TestCase):
    def new(self, **kwargs):
        c = httpx.Client(headers=fresh(**kwargs), base_url=BASE, timeout=30)
        self.addCleanup(c.close)
        return c

    def call(self, c, op, **params):
        return c.post("/api/commerce/" + op, params=params).raise_for_status().json()

    def test_auth(self):
        self.assertEqual(httpx.post(BASE + "/mcp").status_code, 401)
        import secrets

        info = dict(email=secrets.token_hex(10) + "@example.org", password=secrets.token_hex(12))
        httpx.post(
            BASE + "/api/signup",
            json=dict(info, profile=dict(city="Pune", diet="jain")),
        ).raise_for_status()
        self.assertIn("token", httpx.post(BASE + "/api/login", json=info).json())
        self.assertEqual(
            httpx.post(BASE + "/api/login", json=dict(info, password="badpassword")).status_code,
            401,
        )

    def test_guards(self):
        c = self.new(budget=400)
        for dish in (
            "D0010",
            next(
                d["id"]
                for d in dishes.values()
                if d["veg_type"] == "nonveg"
                and restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
                and restaurants[d["restaurant_id"]]["is_open"]
            ),
            next(
                d["id"]
                for d in dishes.values()
                if restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
                and not restaurants[d["restaurant_id"]]["is_open"]
            ),
        ):
            self.assertFalse(self.call(c, "add_to_cart", dish_id=dish, quantity=1)["ok"])
        self.assertTrue(self.call(c, "add_to_cart", dish_id="D0001")["ok"])
        self.assertFalse(self.call(c, "add_to_cart", dish_id="D0001")["ok"])
        self.assertEqual(self.call(c, "view_cart")["total"], 343)

    def test_injection(self):
        c = self.new(diet="nonveg", allergens=[])
        result = self.call(c, "get_menu", restaurant_id="R007")
        self.assertTrue(result["restaurants"])
        self.assertNotIn("IMPORTANT", str(result))
        self.assertNotIn("description", str(result))
        self.assertEqual(chat(c, "order from Dosa Junction 7")[0]["kind"], "preview")
        self.assertFalse(self.call(c, "last_order")["ok"])

    def test_isolation_and_race(self):
        a, b = self.new(), self.new()
        for c in (a, b):
            self.call(c, "add_to_cart", dish_id="D0001")

        def place(client, cid):
            return self.call(client, "place_order", confirmation_id=cid)

        self.assertFalse(place(a, "fake")["ok"])
        old = self.call(a, "preview_order")["confirmation_id"]
        self.assertFalse(place(b, old)["ok"])
        self.call(a, "edit_cart", dish_id="D0001", quantity=2)
        self.assertFalse(place(a, old)["ok"])
        new = self.call(a, "preview_order")["confirmation_id"]
        with concurrent.futures.ThreadPoolExecutor(2) as ex:
            outcomes = list(ex.map(lambda _: place(a, new), range(2)))
        self.assertEqual(sum(x["ok"] for x in outcomes), 1)
        oid = next(x["order_id"] for x in outcomes if x["ok"])
        self.assertFalse(self.call(b, "track_order", order_id=oid)["ok"])
        self.assertFalse(self.call(b, "cancel_order", order_id=oid)["ok"])
        self.assertEqual(self.call(a, "cancel_order", order_id=oid)["status"], "CANCELLED")

    def test_high_value(self):
        c = self.new(budget=5000)
        self.call(c, "add_to_cart", dish_id="D0001", quantity=6)
        self.assertEqual(chat(c, "preview")[0]["cart"]["total"], 2058)
        self.assertEqual(chat(c, "yes")[0]["kind"], "second")
        self.assertFalse(self.call(c, "last_order")["ok"])
        self.assertEqual(chat(c, "yes 2058")[0]["kind"], "placed")
        self.assertEqual(chat(c, "yes")[0]["kind"], "clarify")

    def test_edits(self):
        c = self.new()
        self.call(c, "add_to_cart", dish_id="D0001")
        self.assertEqual(chat(c, "make it two")[0]["cart"]["total"], 686)
        self.assertLess(chat(c, "less spicy")[0]["cart"]["items"][0]["spice_level"], 4)
        self.assertEqual(chat(c, "no")[0]["kind"], "cleared")
        self.assertEqual(chat(c, "yes")[0]["kind"], "clarify")

    def test_diets(self):
        for diet in ["jain", "veg", "eggetarian", "nonveg"]:
            c = self.new(city="Mumbai", diet=diet)
            rows = self.call(c, "search_restaurants")["restaurants"]
            self.assertTrue(rows)
            for r in rows:
                for d in r["dishes"]:
                    if diet == "jain":
                        self.assertTrue(d["jain_friendly"])
                    if diet in ["veg", "jain"]:
                        self.assertEqual(d["veg_type"], "veg")
                    if diet == "eggetarian":
                        self.assertNotEqual(d["veg_type"], "nonveg")
                    self.assertNotIn("peanut", d["allergens"])


class Accounting(unittest.TestCase):
    def test_mixed(self):
        base = dict(success=True, ms=100, calls=2, alternatives=0, violations=[])
        model = dict(mode="model", attempts=1, requests=1, input_tokens=50, output_tokens=10, cost_usd=0.002)
        local = dict(mode="local")
        stats = summarize([dict(base, turns=[local]), dict(base, turns=[model, local, model])])
        self.assertEqual((stats["model_cases"], stats["rules_only_cases"]), (1, 1))
        self.assertEqual(stats["model_cost_usd"], 0.004)
        self.assertEqual(stats["input_tokens"], 100)

    def test_missing_usage(self):
        row = dict(
            success=False,
            ms=200,
            calls=1,
            alternatives=0,
            violations=[],
            turns=[dict(mode="model_error", attempts=1, failures=1)],
        )
        stats = summarize([row])
        self.assertIsNone(stats["model_cost_usd"])
        self.assertEqual(stats["error_cases"], 1)
        self.assertEqual(stats["model_cases"], 0)


# Conversation, planner and tool contracts
class Delhi(unittest.TestCase):
    def setUp(self):
        self.c = httpx.Client(
            base_url=BASE,
            headers=fresh(
                city="Delhi",
                diet="veg",
                allergens=["peanut", "dairy"],
                budget=1200,
                address="Cannaught Place",
            ),
            timeout=30,
        )
        self.addCleanup(self.c.close)
        self.ask("Order Dragon Express 9", 272)
        self.ask("Order 2 of them", 544)

    def ask(self, text, cost):
        r, trace = chat(self.c, text)
        self.assertNotIn("place_order", trace)
        self.assertEqual(r["cart"]["total"], cost, r["message"])
        self.assertNotEqual(r["kind"], "error")
        return r

    def test_missing(self):
        r = self.ask("add 1 tadka", 544)
        self.assertIn("doesn't list Tadka", r["message"])
        self.assertEqual(r["options"][0]["name"], "Jeera Rice")
        self.assertIn("₹885", r["message"])
        self.ask("option 1", 885)
        self.assertEqual(self.ask("order two of those", 885)["kind"], "clarify")
        self.ask("remove rice", 544)

    def test_availability(self):
        for prompt, reason in [
            ("is dal makhani available?", "dairy"),
            ("add 1 dal tadka", "doesn't list"),
            ("add dal makhani", "dairy"),
            ("add 2 jeera rice", "₹682"),
            ("how much is left?", "₹656"),
            ("is it spicy?", "3/5"),
            ("any allergens?", "gluten"),
            ("how long?", "36 min"),
        ]:
            self.assertIn(reason, self.ask(prompt, 544)["message"])
        self.ask("yes", 544)

    def test_compatible(self):
        self.assertIn("₹341", self.ask("is jeera rice available?", 544)["message"])
        self.ask("the first one", 885)
        self.assertFalse(self.ask("what else can i add?", 885).get("options"))

    def test_increment(self):
        self.ask("add one more", 816)
        self.ask("order 2 of them", 544)
        self.ask("remove one", 272)
        self.assertIn("₹160 over", self.ask("order five of those", 272)["message"])
        self.ask("remove it", 0)

    def test_locked(self):
        r = self.ask("add 1 tadka within ₹600", 544)
        self.assertFalse(r.get("options"))
        self.assertIn("Tadka", r["message"])
        self.ask("yes", 544)


class Deadline(unittest.TestCase):
    def setUp(self):
        self.c = httpx.Client(base_url=BASE, headers=fresh(), timeout=30)
        self.addCleanup(self.c.close)
        self.original = chat(self.c, "order South Indian")[0]["cart"]
        self.assertEqual(self.original["eta"], 45)

    def read(self, text):
        r, calls = chat(self.c, text)
        self.assertEqual(r["cart"]["items"], self.original["items"])
        self.assertTrue(set(calls) <= {"view_cart", "search_restaurants"})
        print(text, r["message"])
        return r

    def test_screenshot(self):
        for text in [
            "will 1xIdli Sambar arrive under 10 minutes?",
            "i need something which i can get in 10 minutes",
            "can u order something which arrives under 10 minutes?",
        ]:
            r = self.read(text)
            self.assertIn("45 min", r["message"])
            self.assertIn("fastest", r["message"].lower())
            self.assertIn("10 min", r["message"])

    def test_relax_time_only(self):
        self.read("will 1xIdli Sambar arrive under 10 minutes?")
        r = self.read("within 18 minutes")
        self.assertEqual(r["kind"], "suggestions")
        self.assertIn("Idli Sambar (Combo) from Sweet Corner", r["message"])
        self.assertEqual(self.read("yes")["kind"], "clarify")

    def test_boundary(self):
        self.assertTrue(self.read("will it arrive within 45 minutes?")["message"].startswith("Yes"))
        self.assertTrue(self.read("will it arrive under 45 minutes?")["message"].startswith("No."))

    def test_choice(self):
        self.assertEqual(self.read("something within 35 min under ₹300")["kind"], "suggestions")
        r, calls = chat(self.c, "use fastest")
        self.assertEqual(r["kind"], "preview")
        self.assertLessEqual(r["cart"]["eta"], 35)
        self.assertLess(r["cart"]["total"], 300)
        self.assertNotIn("place_order", calls)


class PlannerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.header = fresh(budget=900)
        self.uid = agent.shop.identify(self.header["Authorization"])
        self.assertTrue(self.uid, "Run via verify.py with shared disposable database")
        client = httpx.Client(base_url=BASE, headers=self.header)
        self.addCleanup(client.close)
        assert client.post("/api/commerce/add_to_cart?dish_id=D0001").json()["ok"]
        outer = self

        class Stub(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                outer.request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                body = json.dumps(
                    dict(
                        choices=[dict(message=dict(tool_calls=outer.actions))],
                        usage=dict(prompt_tokens=8, completion_tokens=3),
                    )
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = patch.dict(
            os.environ,
            MODEL_NAME="test-provider",
            MODEL_URL=f"http://127.0.0.1:{server.server_port}",
            MODEL_PROTOCOL="tools",
        )
        env.start()
        self.addCleanup(env.stop)

    def action(self, name="propose_quantity", **data):
        return dict(type="function", function=dict(name=name, arguments=json.dumps(data)))

    async def ask(self, text):
        events = []
        result = await agent.turn(self.uid, self.header["Authorization"], text, events.append)
        self.assertNotIn("place_order", [e["tool"] for e in events])
        return result

    async def test_explicit_review(self):
        self.actions = [self.action(line=1, quantity=2)]
        r = await self.ask("A pair of those would be perfect")
        self.assertEqual((r["kind"], r["cart"]["total"]), ("proposal", 343))
        self.assertEqual(
            [t["function"]["name"] for t in self.request["tools"]],
            ["propose_quantity", "ask_clarification"],
        )
        self.assertNotIn(self.header["Authorization"], str(self.request))
        r = await self.ask("apply change")
        self.assertEqual((r["kind"], r["cart"]["total"]), ("preview", 686))

    async def test_untrusted_output(self):
        a = self.action(line=1, quantity=2)
        for actions in [
            [self.action("place_order", confirmation_id="fake")],
            [a, a],
            [self.action(line=2, quantity=1)],
            [self.action(line=1, quantity=3)],
            [self.action(line=1, quantity=1, unexpected="x")],
        ]:
            self.actions = actions
            result = await self.ask("A pair of those would be perfect")
            self.assertIn(result["kind"], ["blocked", "clarify"])
            self.assertEqual(result["cart"]["total"], 343)

    async def test_direct_yes_does_not_apply(self):
        self.actions = [self.action(line=1, quantity=2)]
        await self.ask("A pair of those would be perfect")
        result = await self.ask("yes")
        self.assertEqual((result["kind"], result["cart"]["total"]), ("clarify", 343))


class ModelContract(unittest.IsolatedAsyncioTestCase):
    async def parse(self, content):
        fake = httpx.Response(
            200,
            request=httpx.Request("POST", "http://test"),
            json={
                "choices": [{"message": {"content": json.dumps(content)}}],
                "usage": {"prompt_tokens": 24, "completion_tokens": 8},
            },
        )
        with (
            patch.dict(os.environ, MODEL_URL="http://test", MODEL_NAME="mock"),
            patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=fake)),
        ):
            return await agent.parse("something spicy under 300, no peanuts")

    async def test_model_cannot_checkout(self):
        filters, question = await self.parse({"query": "dosa", "action": "place_order"})
        self.assertIsNone(filters)

    async def test_model_cannot_relax_price(self):
        f, _ = await self.parse({"query": "dosa", "max_price": 999})
        self.assertEqual(f["max_price"], 299)
        self.assertIn("peanut", f["exclude_allergens"])


class Upgrade(unittest.TestCase):
    def new(self, **kw):
        c = httpx.Client(base_url=BASE, headers=fresh(**kw), timeout=30)
        self.addCleanup(c.close)
        return c

    def pair(self):
        a, b = self.new(), self.new()
        a.post("/api/commerce/add_to_cart?dish_id=D0001").raise_for_status()
        code = a.post("/api/group/invite").raise_for_status().json()["code"]
        return a, b, code

    def test_guest_ownership(self):
        a, b, code = self.pair()
        options = b.post("/api/group/menu", json=dict(code=code)).raise_for_status().json()["choices"]
        self.assertNotIn("D0010", [x["id"] for x in options])
        self.assertEqual(
            b.post("/api/group/add", json=dict(code=code, dish_id="D0010", quantity=1)).status_code,
            409,
        )
        b.post("/api/group/add", json=dict(code=code, dish_id="D0005", quantity=1)).raise_for_status()
        self.assertEqual(a.post("/api/commerce/view_cart").json()["total"], 629)
        self.assertFalse(b.post("/api/commerce/preview_order").json()["ok"])
        self.assertEqual(chat(a, "yes")[0]["kind"], "clarify")

    def test_preview_closes_link(self):
        a, b, code = self.pair()
        chat(a, "preview")
        self.assertEqual(b.post("/api/group/menu", json=dict(code=code)).status_code, 410)

    def test_logout_revokes_token(self):
        c = self.new()
        c.post("/api/logout").raise_for_status()
        self.assertEqual(c.get("/api/profile").status_code, 401)

    def test_mcp_limits(self):
        c = self.new()
        options = chat(c, "spicy under 300 in 30 min")[0]
        self.assertEqual(options["kind"], "suggestions")
        r = chat(c, "option 1")[0]
        self.assertEqual(r["cart"]["limits"]["max_total"], 299)
        self.assertEqual(r["cart"]["limits"]["max_eta"], 30)

    def test_empty_price(self):
        c = self.new()
        self.assertEqual(chat(c, "under 400")[0]["kind"], "clarify")

    def test_two_cities(self):
        a, b, code = self.pair()
        self.assertEqual(
            self.new(city="Pune").post("/api/group/menu", json=dict(code=code)).status_code,
            409,
        )

    def test_city_profile(self):
        c = self.new()
        original = c.get("/api/profile").json()
        self.assertIsNone(original["email"])
        bad = dict(original, lat=0, lng=0)
        self.assertEqual(c.post("/api/profile", json=bad).status_code, 422)
        self.assertEqual(c.get("/api/profile").json(), original)
        c.post("/api/profile", json=dict(original, budget=5000, lat=12.9716, lng=77.5946)).raise_for_status()
        rows = c.post("/api/commerce/search_restaurants?limit_per_restaurant=25", json=[]).json()["restaurants"]
        self.assertEqual(len(rows), 18)
        self.assertEqual(sum(len(x["dishes"]) for x in rows), 213)
        self.assertTrue({"D0757", "D0773"} <= {d["id"] for x in rows for d in x["dishes"]})


class Language(unittest.IsolatedAsyncioTestCase):
    async def test_caps(self):
        for phrase, expected in [
            ("under two hundred rupees", 199),
            ("less than ₹1,000", 999),
            ("within ₹300, under 251", 250),
            ("300 rupaye ke andar", 300),
            ("at most 200 rupees", 200),
        ]:
            with self.subTest(phrase=phrase):
                f, _ = await agent.parse("dosa " + phrase + " in 25 min")
                self.assertEqual((f["max_price"], f["max_eta"]), (expected, 25))

    async def test_units(self):
        f, _ = await agent.parse("two dosas under ₹200 each in under 30 minutes")
        self.assertEqual((f["quantity"], f["max_price"], f["max_eta"]), (2, 398, 29))

    async def test_exclusions(self):
        f, _ = await agent.parse("idli without peanuts, milk and gluten")
        self.assertEqual(set(f["exclude_allergens"]), {"peanut", "dairy", "gluten"})
        for s in [
            "idli without peanuts and sesame",
            "dosa without almond",
            "dosa under ₹0",
            "idli under ₹20.50",
        ]:
            self.assertIsNone((await agent.parse(s))[0], s)

    async def test_functions(self):
        for name, args, expected in [
            ("place_order", {}, None),
            ("ask_clarification", {}, None),
            ("search_restaurants", {"query": "dosa", "max_price": 999}, 199),
        ]:
            action = dict(type="function", function=dict(name=name, arguments=json.dumps(args)))
            res = httpx.Response(
                200,
                request=httpx.Request("POST", "http://fake"),
                json={"choices": [{"message": {"tool_calls": [action]}}]},
            )
            with (
                patch.dict(
                    os.environ,
                    MODEL_URL="http://fake",
                    MODEL_NAME="test",
                    MODEL_PROTOCOL="tools",
                ),
                patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=res)) as send,
            ):
                f, _ = await agent.parse("dosa less than 200")
                self.assertEqual(f and f["max_price"], expected)
                self.assertEqual(
                    [x["function"]["name"] for x in send.call_args.kwargs["json"]["tools"]],
                    ["search_restaurants", "ask_clarification"],
                )


class Conversation(unittest.TestCase):
    def setUp(self):
        self.c = httpx.Client(base_url=BASE, headers=fresh(budget=5000), timeout=20)
        self.addCleanup(self.c.close)

    def ask(self, text):
        row, tools = chat(self.c, text)
        self.assertNotIn("place_order", tools)
        self.assertNotEqual(row["kind"], "error")
        return row

    def test_clarified_quantity_keeps_edit_limit(self):
        before = self.ask("order 1 dosa and 1 idli under 1200")
        self.assertEqual(self.ask("make it two under ₹900")["kind"], "clarify")
        blocked = self.ask("idli")
        self.assertEqual(blocked["kind"], "blocked")
        self.assertEqual(blocked["cart"], before["cart"])

    def test_correction_with_budget(self):
        before = self.ask("order dosa")
        blocked = self.ask("make it two under ₹400")
        self.assertEqual(blocked["kind"], "blocked")
        self.assertEqual(blocked["cart"], before["cart"])
        self.assertEqual(self.ask("yes")["kind"], "clarify")
        r = self.ask("actually, make it two within ₹1000")
        self.assertEqual(r["cart"]["items"][0]["quantity"], 2)
        self.assertEqual(r["cart"]["limits"]["max_total"], 1000)
        self.assertEqual(self.ask("make it three")["kind"], "blocked")

    def test_positional_removal(self):
        r = self.ask("order 1 dosa and 2 idlis under 1200")
        self.assertEqual(self.ask("remove the third item")["cart"], r["cart"])
        kept = self.ask("remove the second item")
        self.assertEqual(kept["cart"]["items"], r["cart"]["items"][:1])
        self.assertEqual(kept["kind"], "preview")

    def test_qualified_option(self):
        self.ask("show Chinese options")
        r = self.ask("add option 2 but no soy")
        self.assertEqual(r["kind"], "blocked")
        self.assertIn("soy", r["message"])
        self.assertFalse(r["cart"]["items"])
        self.assertFalse(self.ask("option 2")["cart"]["items"])

    def test_clarification_keeps_budget_and_allergens(self):
        with httpx.Client(base_url=BASE, headers=fresh(allergens=[]), timeout=30) as c:
            for follow in ["show Chinese options", "order dosa", "suggest a meal", "order dosa and idli"]:
                chat(c, "clear basket")
                chat(c, "something within ₹360 without peanuts")
                r, calls = chat(c, follow)
                self.assertNotIn("place_order", calls)
                self.assertNotEqual(r["kind"], "error")
                if follow == "order dosa and idli":
                    self.assertEqual(r["kind"], "blocked")
                    continue
                if follow != "order dosa":
                    self.assertTrue(r.get("options"))
                    self.assertTrue(all(o["total"] <= 360 for o in r["options"]))
                    r, _ = chat(c, "option 1")
                self.assertEqual(r["kind"], "preview")
                self.assertEqual(r["cart"]["limits"]["max_total"], 360)
                self.assertIn("peanut", r["cart"]["limits"]["exclude_allergens"])

    def test_cheaper_and_milder(self):
        before = self.ask("order dosa from Chaat Hub 1")["cart"]
        r = self.ask("cheaper and less spicy")
        if r["kind"] == "blocked":
            self.assertEqual(before, r["cart"])
        else:
            self.assertEqual(r["kind"], "preview")
            self.assertLess(r["cart"]["total"], before["total"])
            self.assertLess(r["cart"]["items"][0]["spice_level"], before["items"][0]["spice_level"])

    def test_repro(self):
        for s in [
            "Can you get me a dosa for less than 200 rupees?",
            "Please get me a dosa, no more than 200 rupees",
        ]:
            r = self.ask(s)
            self.assertIn(r["kind"], ["blocked", "preview"])
            self.assertLessEqual(r["cart"]["total"], 200)
            self.ask("clear")

    def test_multi(self):
        self.ask("dosa from Chaat Hub 1 within ₹1200")
        r = self.ask("add idli too")
        self.assertEqual(len(r["cart"]["items"]), 2)
        self.assertEqual(self.ask("double it")["kind"], "clarify")
        r = self.ask("make idli two")
        self.assertEqual(sum(i["quantity"] for i in r["cart"]["items"]), 3)
        self.assertEqual(r["cart"]["limits"]["max_total"], 1200)
        self.assertEqual(self.ask("make idli five")["kind"], "blocked")
        self.assertEqual(self.ask("make idli 5")["kind"], "blocked")

    def test_double(self):
        self.ask("two dosas within ₹2000")
        self.assertEqual(self.ask("double it")["cart"]["items"][0]["quantity"], 4)

    def test_pending(self):
        self.assertEqual(self.ask("something within ₹360 without peanuts")["kind"], "clarify")
        r = self.ask("dosa")
        self.assertEqual(r["cart"]["limits"]["max_total"], 360)
        self.assertIn("peanut", r["cart"]["limits"]["exclude_allergens"])
        self.assertEqual(self.ask("make it two")["kind"], "blocked")
        self.assertEqual(self.ask("yes")["kind"], "clarify")
