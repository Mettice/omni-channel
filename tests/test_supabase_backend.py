"""
Tools on Supabase (design 8).

The real supabase client runs against a fake network, so these tests see the request it
really sends. The SQL itself was run on a real Postgres when it was written.

Run: python -m unittest discover -s tests
"""
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import threading
import unittest
from unittest import mock

import httpx
from supabase import ClientOptions, create_client

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY"):
    os.environ[_k] = ""

from retell import server  # noqa: E402
from retell.handoff import Handoff, open_ticket  # noqa: E402
from retell.tools.actions import ActionRunner, MemoryActionStore  # noqa: E402
from retell.tools.backends import DemoBackend, SupabaseBackend, _ref  # noqa: E402
from retell.tools.registry import tools_for  # noqa: E402

LATE = {"mode": "sea", "route": "Rotterdam to Lagos", "status": "at sea",
        "last_event": "Departed Rotterdam on 2026-12-02", "eta": "2026-12-28"}


def read(*path):
    with open(os.path.join(ROOT, *path), encoding="utf-8") as fh:
        return fh.read()


class SupabaseBackendTest(unittest.IsolatedAsyncioTestCase):
    def backend(self, reply):
        """reply: an httpx.Response, or an exception to raise."""
        self.requests = []

        def handler(request):
            self.requests.append(request)
            if isinstance(reply, Exception):
                raise reply
            return reply

        network = httpx.Client(transport=httpx.MockTransport(handler))
        return SupabaseBackend(client=create_client(
            "https://project.supabase.co", "sb_secret_test", ClientOptions(httpx_client=network)))

    async def track(self, reply, reference="SHP-48213"):
        return await self.backend(reply).run("track_shipment", {"reference": reference}, "c_ana", "key-1")

    async def test_a_shipment_is_looked_up_by_its_reference(self):
        result = await self.track(httpx.Response(200, json=[LATE]))
        self.assertEqual(result, {"reference": "SHP-48213", **LATE})
        [request] = self.requests
        self.assertEqual((request.method, request.url.path), ("GET", "/rest/v1/shipments"))
        self.assertEqual(request.url.params["reference"], "eq.SHP-48213")

    async def test_only_the_columns_a_customer_may_see_are_read(self):
        """Anyone who knows a reference can ask, so a column added later must not leak."""
        await self.track(httpx.Response(200, json=[LATE]))
        self.assertEqual(self.requests[0].url.params["select"], "mode,route,status,last_event,eta")

    async def test_the_answer_is_the_same_as_in_the_demo(self):
        demo = DemoBackend()
        for reference, row in demo.shipments.items():
            self.assertEqual(await self.track(httpx.Response(200, json=[row]), reference),
                             await demo.run("track_shipment", {"reference": reference}, "c_ana", "k"))
        self.assertEqual(await self.track(httpx.Response(200, json=[]), "SHP-00000"),
                         await demo.run("track_shipment", {"reference": "SHP-00000"}, "c_ana", "k"))

    async def test_a_database_problem_is_not_no_such_shipment(self):
        denied = {"code": "42501", "message": "permission denied for table shipments", "details": None, "hint": None}
        for reply in (httpx.Response(403, json=denied), httpx.ReadTimeout("slow"), httpx.ConnectError("down")):
            with self.subTest(reply=reply), self.assertLogs("omni", "ERROR") as logs:
                result = await self.track(reply)
                self.assertIn("not available right now", result["error"])
                self.assertNotIn("SHP-48213", "".join(logs.output))
        with self.assertLogs("omni", "ERROR") as logs:
            await self.track(httpx.Response(403, json=denied))
        self.assertIn("42501", logs.output[0])  # says which setup step is missing

    async def test_without_keys_the_tool_says_it_is_not_available(self):
        with self.assertLogs("omni", "ERROR"):
            result = await SupabaseBackend("", "").run("track_shipment", {"reference": "SHP-48213"}, "c", "k")
        self.assertIn("not available right now", result["error"])

    async def test_a_slow_database_is_not_waited_for(self):
        """supabase-py waits 120 seconds by default. A caller doesn't."""
        with mock.patch("supabase.create_client") as create:
            create.return_value.table.side_effect = RuntimeError
            with self.assertLogs("omni", "ERROR"):
                await SupabaseBackend("https://project.supabase.co", "sb_secret_test").run(
                    "track_shipment", {"reference": "SHP-48213"}, "c", "k")
        self.assertLessEqual(create.call_args.args[2].postgrest_client_timeout, 5)

    def test_it_is_chosen_by_the_setting(self):
        with mock.patch.object(server, "TOOL_BACKEND", "supabase"), mock.patch.object(server, "_tool_backend", None):
            self.assertIsInstance(server._get_tool_backend(), SupabaseBackend)

    def test_invented_data_is_the_default_and_a_wrong_name_stops_the_server(self):
        def start(name):
            return subprocess.run([sys.executable, "-c", "import retell.config as c; print(c.TOOL_BACKEND)"], cwd=ROOT,
                                  env={**os.environ, "TOOL_BACKEND": name}, capture_output=True, text=True, timeout=60)

        self.assertEqual(start("").stdout.strip(), "demo")
        self.assertIn("must be demo or supabase", start("n8n").stderr)


QUOTE = {"items": [{"product_code": "OIL-SF-5L", "quantity": 200}], "destination_country": "Nigeria",
         "incoterm": "CIF", "contact": "ana@example.com"}
TICKET = {"reason": "complaint", "summary": "Pallet arrived wet", "contact": "ana@example.com"}


class FakeProject:
    """The two tables a save touches, with the unique rules of migration 005, behind the real client."""

    def __init__(self):
        self.saved, self.inserts = [], 0
        self.plan = []  # what happens to the next inserts: "lost" = saved but no answer, or an exception/response
        self.lookup_fails = self.products_fail = False

    def __call__(self, request):
        table = request.url.path.rsplit("/", 1)[1]
        if table == "products":
            if self.products_fail:
                raise httpx.ReadTimeout("slow")
            self.product_query = dict(request.url.params)
            wanted = request.url.params["code"].removeprefix("in.(").removesuffix(")").split(",")
            return httpx.Response(200, json=[{"code": c} for c in wanted if c == "OIL-SF-5L"])
        if request.method == "GET":
            if self.lookup_fails:
                raise httpx.ReadTimeout("slow")
            wanted = [(c, request.url.params[c]) for c in ("idempotency_key", "reference") if c in request.url.params]
            return httpx.Response(200, json=[{c: r.get(c) for c in request.url.params["select"].split(",")}
                                             for r in self.saved if all(f"eq.{r[c]}" == v for c, v in wanted)])
        if request.method == "PATCH":
            [row] = [r for r in self.saved if f"eq.{r['reference']}" == request.url.params["reference"]]
            row.update(json.loads(request.content))
            return httpx.Response(200, json=[row])
        self.inserts += 1
        step = self.plan.pop(0) if self.plan else None
        if step not in (None, "lost"):
            if isinstance(step, Exception):
                raise step
            return step
        row = json.loads(request.content)
        for column in ("reference", "idempotency_key"):
            if any(r[column] == row[column] for r in self.saved):
                return httpx.Response(409, json={"code": "23505", "message": "duplicate key value",
                                                 "details": f"Key ({column})=({row[column]}) exists", "hint": None})
        self.saved.append(row)
        if step == "lost":
            raise httpx.ReadTimeout("the answer got lost")
        return httpx.Response(201, json=[row])


class SavingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.project = FakeProject()
        network = httpx.Client(transport=httpx.MockTransport(self.project))
        self.backend = SupabaseBackend(client=create_client(
            "https://project.supabase.co", "sb_secret_test", ClientOptions(httpx_client=network)))

    async def ticket(self, key="key-1"):
        return await self.backend.run("escalate_to_human", TICKET, "c_ana", key)

    async def test_a_quote_is_saved_for_the_team(self):
        result = await self.backend.run("request_quote", QUOTE, "c_ana", "key-1")
        self.assertEqual(result, {"status": "submitted", "quote_ref": _ref("Q", "key-1")})
        self.assertEqual(self.project.saved, [{
            "reference": result["quote_ref"], "idempotency_key": "key-1", "kind": "quote", "domain": "fmcg",
            "customer_id": "c_ana", "contact": "ana@example.com",
            "details": {k: v for k, v in QUOTE.items() if k != "contact"}}])

    async def test_a_ticket_is_saved_with_the_contact_in_its_own_column(self):
        result = await self.ticket()
        self.assertEqual(result, {"status": "escalated", "ticket_ref": _ref("T", "key-1")})
        [row] = self.project.saved
        self.assertEqual((row["kind"], row["contact"]), ("ticket", "ana@example.com"))
        self.assertEqual(row["details"], {"reason": "complaint", "summary": "Pallet arrived wet"})

    async def test_an_unknown_or_retired_product_is_not_saved(self):
        items = [*QUOTE["items"], {"product_code": "OIL-XX-9L", "quantity": 5}]
        result = await self.backend.run("request_quote", {**QUOTE, "items": items}, "c_ana", "key-1")
        self.assertEqual(result, {"error": "Unknown product code(s): OIL-XX-9L"})
        self.assertEqual(self.project.product_query["active"].lower(), "eq.true")
        self.assertEqual(self.project.saved, [])

    async def test_the_same_request_twice_is_one_row(self):
        self.assertEqual(await self.ticket(), await self.ticket())
        self.assertEqual(len(self.project.saved), 1)

    async def test_a_lost_answer_is_found_again(self):
        """Saved, but the answer never came. Asking again with the same key settles it."""
        self.project.plan = ["lost"]
        self.assertEqual(await self.ticket(), {"status": "escalated", "ticket_ref": _ref("T", "key-1")})
        self.assertEqual(len(self.project.saved), 1)

    async def test_a_save_that_never_arrived_is_sent_again(self):
        for lost in (httpx.ReadTimeout("slow"), httpx.Response(502, text="Bad gateway")):
            with self.subTest(lost=lost):
                self.setUp()
                self.project.plan = [lost]
                self.assertEqual((await self.ticket())["status"], "escalated")
                self.assertEqual(len(self.project.saved), 1)

    async def test_a_repeated_reference_gets_a_new_one(self):
        taken = {"reference": _ref("T", "key-1"), "idempotency_key": "somebody else"}
        self.project.saved.append(taken)
        result = await self.ticket()
        self.assertEqual(result["status"], "escalated")
        self.assertRegex(result["ticket_ref"], r"^T-[0-9A-F]{6}$")
        self.assertNotEqual(result["ticket_ref"], taken["reference"])
        self.assertEqual(await self.ticket(), result)  # and the same request still finds its own row
        self.assertEqual(len(self.project.saved), 2)

    async def test_when_nobody_knows_the_customer_hears_that(self):
        slow = httpx.ReadTimeout("slow")
        for plan, lookup_fails in (([slow, slow], False), (["lost", slow], False), (["lost"], True),
                                   ([slow, httpx.ConnectError("down")], False)):
            with self.subTest(plan=plan, lookup_fails=lookup_fails), self.assertLogs("omni", "ERROR") as logs:
                self.setUp()
                self.project.plan, self.project.lookup_fails = list(plan), lookup_fails
                result = await self.ticket()
                self.assertIn("not known whether", result["error"])
                self.assertEqual(result["reference"], _ref("T", "key-1"))
                self.assertLessEqual(self.project.inserts, 2)  # a caller is waiting
            self.assertNotIn("ana@example.com", "".join(logs.output))
            self.assertNotIn("Pallet", "".join(logs.output))

    async def test_when_it_was_surely_not_saved_the_customer_hears_that(self):
        denied = httpx.Response(403, json={"code": "42501", "message": "permission denied", "details": None,
                                           "hint": None})
        for refused in (denied, httpx.ConnectError("down"), httpx.ConnectTimeout("down")):
            with self.subTest(refused=refused), self.assertLogs("omni", "ERROR"):
                self.setUp()
                self.project.plan = [refused]
                result = await self.ticket()
                self.assertIn("Nothing was sent", result["error"])
                self.assertNotIn("reference", result)
                self.assertEqual(self.project.inserts, 1)

    async def test_products_that_cannot_be_checked_mean_nothing_was_sent(self):
        self.project.products_fail = True
        with self.assertLogs("omni", "ERROR"):
            result = await self.backend.run("request_quote", QUOTE, "c_ana", "key-1")
        self.assertIn("Nothing was sent", result["error"])
        self.assertEqual(self.project.inserts, 0)

    async def test_through_the_agent_path_a_quote_is_confirmed_and_saved_once(self):
        store = MemoryActionStore()
        ask = ActionRunner(self.backend, store, tools_for("fmcg"), turn_id="t1")
        self.assertEqual((await ask.run("request_quote", QUOTE, "c_ana", ""))["status"], "needs_confirmation")
        self.assertEqual(self.project.saved, [])
        yes = ActionRunner(self.backend, store, tools_for("fmcg"), turn_id="t2")
        result = await yes.run("request_quote", QUOTE, "c_ana", "")
        self.assertEqual([r["reference"] for r in self.project.saved], [result["quote_ref"]])

    async def test_a_handoff_gives_the_reference_that_was_saved(self):
        runner = ActionRunner(self.backend, MemoryActionStore(), tools_for("fmcg"), turn_id="t1",
                              customer_words=["I want a person, ana@example.com"])
        reply, opened = await open_ticket(runner, "c_ana", Handoff("open_ticket", "customer_request", contact="ana@example.com"))
        self.assertTrue(opened)
        self.assertIn(self.project.saved[0]["reference"], reply)


SLACK = "https://hooks.slack.test/services/T0/B0/secret-part"


class AlertTest(unittest.IsolatedAsyncioTestCase):
    """The team hears about a new row in Slack. Saving it never depends on that."""

    def setUp(self):
        self.project, self.posts, self.slack_reply = FakeProject(), [], httpx.Response(200, text="ok")

        def slack(request):
            self.posts.append((str(request.url), json.loads(request.content)["text"]))
            if isinstance(self.slack_reply, Exception):
                raise self.slack_reply
            return self.slack_reply

        self.backend = self.make(SLACK, slack)

    def make(self, url, slack):
        network = httpx.Client(transport=httpx.MockTransport(self.project))
        return SupabaseBackend(
            client=create_client("https://project.supabase.co", "sb_secret_test", ClientOptions(httpx_client=network)),
            slack_url=url, slack=httpx.Client(transport=httpx.MockTransport(slack)))

    async def send(self, tool="escalate_to_human", args=TICKET, times=1):
        for _ in range(times):
            result = await self.backend.run(tool, args, "c_ana", "key-1")
        self.backend.alerts.shutdown(wait=True)
        return result

    async def test_a_ticket_is_announced_and_marked(self):
        result = await self.send()
        [(url, text)] = self.posts
        self.assertEqual(url, SLACK)
        self.assertIn(result["ticket_ref"], text)
        self.assertIn("complaint", text)
        self.assertTrue(self.project.saved[0]["alerted_at"])

    async def test_a_quote_is_announced(self):
        result = await self.send("request_quote", QUOTE)
        self.assertIn(f"New quote request {result['quote_ref']}", self.posts[0][1])

    async def test_no_customer_details_go_to_slack(self):
        await self.send()
        for private in ("ana@example.com", "Pallet", "c_ana"):
            self.assertNotIn(private, self.posts[0][1])

    async def test_the_same_request_twice_is_announced_once(self):
        await self.send(times=2)
        self.assertEqual(len(self.posts), 1)

    async def test_a_save_whose_answer_got_lost_is_announced_too(self):
        self.project.plan = ["lost"]
        await self.send()
        self.assertEqual(len(self.posts), 1)

    async def test_slack_down_changes_nothing_for_the_customer(self):
        for reply in (httpx.ConnectError("down"), httpx.Response(404, text="no_service")):
            with self.subTest(reply=reply), self.assertLogs("omni", "ERROR") as logs:
                self.setUp()
                self.slack_reply = reply
                self.assertEqual((await self.send())["status"], "escalated")
                self.assertIsNone(self.project.saved[0].get("alerted_at"))  # can be found in the table
            self.assertNotIn("secret-part", "".join(logs.output))

    async def test_the_customer_does_not_wait_for_slack(self):
        hold = threading.Event()
        self.backend = self.make(SLACK, lambda request: (hold.wait(5), httpx.Response(200))[1])
        result = await asyncio.wait_for(self.backend.run("escalate_to_human", TICKET, "c_ana", "key-1"), 2)
        self.assertEqual(result["status"], "escalated")
        hold.set()
        self.backend.alerts.shutdown(wait=True)

    async def test_nothing_saved_means_nothing_announced(self):
        self.project.plan = [httpx.ConnectError("down")]
        with self.assertLogs("omni", "ERROR"):
            await self.send()
        self.assertEqual(self.posts, [])

    async def test_without_an_address_nothing_is_sent(self):
        self.backend = self.make("", None)
        with mock.patch.object(self.backend, "_alert") as alert:
            self.assertEqual((await self.send())["status"], "escalated")
        alert.assert_not_called()

    def test_web_addresses_are_not_logged(self):
        """httpx logs every address it calls. Slack's is a secret, and ours contain customer ids."""
        self.assertFalse(logging.getLogger("httpx").isEnabledFor(logging.INFO))


class MigrationTest(unittest.TestCase):
    def test_the_seed_is_the_demo_data(self):
        seed = read("migrations", "seed_demo_fmcg.sql")
        demo = json.loads(read("retell", "tools", "demo_data.json"))
        rows = re.findall(r"\('(SHP-\d{5})',\s*'(.*?)',\s*'(.*?)',\s*'(.*?)',\s*'(.*?)',\s*(?:'(.*?)'|null)\)", seed)
        self.assertEqual({r[0]: {"mode": r[1], "route": r[2], "status": r[3], "last_event": r[4], "eta": r[5] or None}
                          for r in rows}, demo["shipments"])
        self.assertEqual(set(re.findall(r"\('((?:OIL|GRN|HH|BEV)-[A-Z0-9-]+)'", seed)), set(demo["catalogue"]))


if __name__ == "__main__":
    unittest.main()
