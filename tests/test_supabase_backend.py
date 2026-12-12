"""
Tools on Supabase (design 8).

The real supabase client runs against a fake network, so these tests see the request it
really sends. The SQL itself was run on a real Postgres when it was written.

Run: python -m unittest discover -s tests
"""
import json
import os
import re
import sys
import unittest
from unittest import mock

import httpx
from supabase import ClientOptions, create_client

ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, ROOT)

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell import server  # noqa: E402
from retell.tools.backends import DemoBackend, SupabaseBackend  # noqa: E402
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

    async def test_quotes_and_tickets_are_not_pretended(self):
        """Saving them comes with step 8-2. Until then: an honest no."""
        for tool in ("request_quote", "escalate_to_human"):
            result = await self.backend(httpx.Response(200, json=[])).run(tool, {}, "c_ana", "k")
            self.assertIn("error", result)
            self.assertEqual(self.requests, [])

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


class MigrationTest(unittest.TestCase):
    def test_the_seed_is_the_demo_data(self):
        seed = read("migrations", "seed_demo_fmcg.sql")
        demo = json.loads(read("retell", "tools", "demo_data.json"))
        rows = re.findall(r"\('(SHP-\d{5})',\s*'(.*?)',\s*'(.*?)',\s*'(.*?)',\s*'(.*?)',\s*(?:'(.*?)'|null)\)", seed)
        self.assertEqual({r[0]: {"mode": r[1], "route": r[2], "status": r[3], "last_event": r[4], "eta": r[5] or None}
                          for r in rows}, demo["shipments"])
        self.assertEqual(set(re.findall(r"\('((?:OIL|GRN|HH|BEV)-[A-Z0-9-]+)'", seed)), set(demo["catalogue"]))

    def test_every_new_table_is_closed_to_browsers_and_open_to_the_server(self):
        sql = read("migrations", "005_supabase_tools.sql")
        for table in re.findall(r"create table if not exists (\w+)", sql):
            with self.subTest(table=table):
                self.assertIn(f"alter table {table} enable row level security;", sql)
                self.assertRegex(sql, rf"revoke all on [^;]*\b{table}\b[^;]* from anon, authenticated;")
                # Supabase gives a new table no API access by itself
                self.assertRegex(sql, rf"grant select[^;]* on [^;]*\b{table}\b[^;]* to service_role;")


if __name__ == "__main__":
    unittest.main()
