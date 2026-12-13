"""
n8n tool backend and its workflows (design 4, step 5).

- Each tool posts to its own webhook with an Idempotency-Key.
- A write counts as done only if the workflow says so. A bare HTTP 200 is not
  proof: n8n answers "Workflow was started" before the work has happened.
- "Never sent" and "don't know" are different failures, and only the second
  risks a duplicate, so the model is told which one it was.

Mock transport: no network, no n8n.

Run: python -m unittest discover -s tests
"""
import json
import os
import re
import sys
import unittest
from unittest import mock

import httpx

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell import server  # noqa: E402
from retell.tools.actions import ActionRunner, MemoryActionStore  # noqa: E402
from retell.tools.backends import N8N_TOOLS, DemoBackend, N8nBackend  # noqa: E402
from retell.tools.registry import tools_for  # noqa: E402

BASE = "https://n8n.test/webhook"
CUSTOMER = "c_" + "A" * 22
TRACK = ("track_shipment", {"reference": "SHP-48213"})
QUOTE = ("request_quote", {"items": [{"product_code": "OIL-SF-5L", "quantity": 200}],
                           "destination_country": "Nigeria", "incoterm": "CIF", "contact": "ana@example.com"})
ESCALATE = ("escalate_to_human", {"reason": "complaint", "summary": "Pallet arrived wet", "contact": ""})


class N8nBackendTest(unittest.IsolatedAsyncioTestCase):
    async def call(self, tool_args, reply, base=BASE):
        """reply: an httpx.Response, or an exception to raise."""
        self.requests = []

        def handler(request):
            self.requests.append(request)
            if isinstance(reply, Exception):
                raise reply
            return reply

        backend = N8nBackend(base, timeout=1, transport=httpx.MockTransport(handler))
        return await backend.run(tool_args[0], tool_args[1], CUSTOMER, "key-1")

    async def test_posts_to_the_tools_webhook_with_the_key(self):
        result = await self.call(QUOTE, httpx.Response(200, json={"status": "submitted", "quote_ref": "Q-1"}))
        self.assertEqual(result, {"status": "submitted", "quote_ref": "Q-1"})
        request = self.requests[0]
        self.assertEqual(str(request.url), f"{BASE}/request-quote")
        self.assertEqual(request.headers["Idempotency-Key"], "key-1")
        body = json.loads(request.content)
        self.assertEqual((body["tool"], body["customer_id"], body["args"]), ("request_quote", CUSTOMER, QUOTE[1]))
        self.assertRegex(body["reference"], r"^Q-[0-9A-F]{6}$")

    async def test_same_key_sends_the_same_reference(self):
        refs = []
        for _ in range(2):
            await self.call(ESCALATE, httpx.Response(200, json={"status": "escalated"}))
            refs.append(json.loads(self.requests[0].content)["reference"])
        self.assertEqual(refs[0], refs[1])
        self.assertTrue(refs[0].startswith("T-"))

    async def test_read_result_and_its_error_are_passed_on(self):
        self.assertEqual(await self.call(TRACK, httpx.Response(200, json={"status": "at sea"})), {"status": "at sea"})
        self.assertEqual(await self.call(TRACK, httpx.Response(200, json={"error": "No shipment found"})),
                         {"error": "No shipment found"})

    async def test_write_is_not_done_unless_the_workflow_says_so(self):
        for reply in (httpx.Response(200, json={"message": "Workflow was started"}), httpx.Response(200, text=""),
                      httpx.Response(200, json=[1]), httpx.Response(500, json={"message": "Error in workflow"}),
                      httpx.ReadTimeout("slow")):
            with self.subTest(reply=reply):
                result = await self.call(QUOTE, reply)
                self.assertIn("not known whether", result["error"])
                self.assertIn(json.loads(self.requests[0].content)["reference"], result["error"])
                self.assertEqual(len(self.requests), 1)  # never retried

    async def test_never_sent_is_reported_as_unavailable(self):
        for reply in (httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"), httpx.Response(404, json={})):
            with self.subTest(reply=reply):
                result = await self.call(QUOTE, reply)
                self.assertIn("not available right now", result["error"])
                self.assertIn("Nothing was sent", result["error"])

    async def test_failed_read_is_just_unavailable(self):
        for reply in (httpx.ReadTimeout("slow"), httpx.Response(500), httpx.Response(200, text="<html>")):
            with self.subTest(reply=reply):
                self.assertIn("not available right now", (await self.call(TRACK, reply))["error"])

    async def test_oversized_reply_is_not_given_to_the_model(self):
        result = await self.call(TRACK, httpx.Response(200, json={"status": "x" * 10000}))
        self.assertIn("not available right now", result["error"])

    async def test_no_base_url_means_no_request(self):
        result = await self.call(QUOTE, httpx.Response(200, json={"status": "submitted"}), base="")
        self.assertIn("not available right now", result["error"])
        self.assertEqual(self.requests, [])

    async def test_unknown_outcome_is_stored_as_failed(self):
        store = MemoryActionStore()
        backend = N8nBackend(BASE, transport=httpx.MockTransport(lambda r: httpx.Response(500)))
        result = await ActionRunner(backend, store, tools_for("fmcg"), turn_id="t1").run(*ESCALATE, CUSTOMER, "k")
        self.assertIn("not known whether", result["error"])
        self.assertEqual([r["status"] for r in store.rows.values()], ["failed"])

    def test_every_tool_has_a_webhook(self):
        self.assertEqual(set(N8N_TOOLS), {t.name for t in tools_for("fmcg")})


class BackendChoiceTest(unittest.TestCase):
    def choose(self, name, base=""):
        with mock.patch.object(server, "TOOL_BACKEND", name), mock.patch.object(server, "_tool_backend", None), \
                mock.patch.object(server, "N8N_WEBHOOK_BASE", base):
            return server._get_tool_backend()

    def test_demo_is_the_default_and_n8n_is_opt_in(self):
        self.assertEqual(server.TOOL_BACKEND, "demo")
        self.assertIsInstance(self.choose("demo", BASE), DemoBackend)
        self.assertIsInstance(self.choose("n8n", BASE), N8nBackend)

    def test_n8n_without_a_url_never_falls_back_to_invented_data(self):
        with self.assertLogs("omni", "ERROR"):
            self.assertIsInstance(self.choose("n8n"), N8nBackend)


class WorkflowFileTest(unittest.TestCase):
    """The JSON that gets imported into n8n."""
    FILES = {"escalate_to_human": "escalation-workflow.json", "request_quote": "request-quote-workflow.json",
             "track_shipment": "track-shipment-workflow.json"}

    def load(self, tool):
        with open(os.path.join(ROOT, "n8n-workflows", self.FILES[tool]), encoding="utf-8") as fh:
            text = fh.read()
        return text, json.loads(text)

    def test_path_matches_the_backend_and_waits_for_the_work(self):
        for tool in self.FILES:
            with self.subTest(tool=tool):
                webhook = next(n for n in self.load(tool)[1]["nodes"] if n["type"].endswith(".webhook"))
                self.assertEqual("/" + webhook["parameters"]["path"], N8N_TOOLS[tool].path)
                self.assertEqual(webhook["parameters"]["responseMode"], "responseNode")

    def test_one_straight_line_so_success_is_sent_last(self):
        # A side branch could fail (Slack) while the main one still answers "escalated"
        for tool in ("escalate_to_human", "request_quote"):
            with self.subTest(tool=tool):
                flow = self.load(tool)[1]
                kinds = {n["name"]: n["type"].split(".")[-1] for n in flow["nodes"]}
                name, order = next(n for n, k in kinds.items() if k == "webhook"), []
                while name:
                    order.append(kinds[name])
                    nexts = [c["node"] for out in flow["connections"].get(name, {}).get("main", []) for c in out]
                    self.assertLessEqual(len(nexts), 1)
                    name = nexts[0] if nexts else None
                self.assertEqual(order, ["webhook", "set", "slack", "respondToWebhook"])
                self.assertEqual(len(order), len(kinds))

    def test_write_workflows_answer_the_status_the_server_waits_for(self):
        for tool in ("escalate_to_human", "request_quote"):
            respond = next(n for n in self.load(tool)[1]["nodes"] if n["type"].endswith(".respondToWebhook"))
            self.assertIn(f"status: '{N8N_TOOLS[tool].done_status}'", respond["parameters"]["responseBody"])

    def test_the_team_sees_how_to_reach_the_customer(self):
        for tool in ("escalate_to_human", "request_quote"):
            nodes = {n["type"].split(".")[-1]: n["parameters"] for n in self.load(tool)[1]["nodes"]}
            fields = {a["name"]: a["value"] for a in nodes["set"]["assignments"]["assignments"]}
            self.assertRegex(fields["contact"], r"args\??\.contact")
            self.assertIn("&lt;", fields["contact"])  # no Slack markup from a customer
            self.assertIn("{{ $json.contact }}", nodes["slack"]["text"])

    def test_no_old_database_old_field_or_secret(self):
        for tool in self.FILES:
            text = self.load(tool)[0]
            self.assertNotIn("supabase.co", text)
            self.assertNotIn("player_id", text)
            self.assertIsNone(re.search(r"eyJ[A-Za-z0-9_-]{10}|xoxb-|sk-[A-Za-z0-9]{20}", text))


if __name__ == "__main__":
    unittest.main()
