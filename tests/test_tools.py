"""
Tool registry, argument validation and demo backend (design 4, step 1).

The LLM proposes a tool call as a name plus a JSON string of arguments. The
server must reject anything unknown or malformed BEFORE running it, and the
customer is never taken from the arguments.

Run: python -m unittest discover -s tests
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from retell.tools.backends import DemoBackend  # noqa: E402
from retell.tools.registry import ToolArgsError, parse_tool_call, tools_for, validate_args  # noqa: E402

QUOTE = {"items": [{"product_code": "OIL-SF-5L", "quantity": 200}],
         "destination_country": "Nigeria", "incoterm": "CIF", "contact": "ana@example.com"}


def call(name, args, domain="fmcg"):
    return parse_tool_call(name, json.dumps(args) if not isinstance(args, str) else args, domain)


class RegistryTest(unittest.TestCase):
    def test_fmcg_has_the_three_tools(self):
        self.assertEqual({t.name for t in tools_for("fmcg")},
                         {"track_shipment", "request_quote", "escalate_to_human"})

    def test_other_domains_have_no_tools_yet(self):
        self.assertEqual(tools_for("igaming"), [])

    def test_kinds_and_confirmation(self):
        tools = {t.name: t for t in tools_for("fmcg")}
        self.assertEqual((tools["track_shipment"].kind, tools["track_shipment"].needs_confirmation), ("read", False))
        self.assertEqual((tools["request_quote"].kind, tools["request_quote"].needs_confirmation), ("write", True))
        self.assertEqual((tools["escalate_to_human"].kind, tools["escalate_to_human"].needs_confirmation),
                         ("write", False))

    def test_openai_schema_is_strict(self):
        for tool in tools_for("fmcg"):
            spec = tool.openai_schema()
            self.assertEqual(spec["type"], "function")
            fn = spec["function"]
            self.assertTrue(fn["strict"])
            params = fn["parameters"]
            # Strict mode: every property required, no extra keys allowed
            self.assertFalse(params["additionalProperties"])
            self.assertEqual(set(params["required"]), set(params["properties"]))


class ParseToolCallTest(unittest.TestCase):
    def test_valid_call(self):
        tool, args = call("track_shipment", {"reference": "SHP-48213"})
        self.assertEqual((tool.name, args), ("track_shipment", {"reference": "SHP-48213"}))

    def test_unknown_tool(self):
        with self.assertRaisesRegex(ToolArgsError, "Unknown tool"):
            call("delete_database", {})

    def test_tool_from_another_domain_is_unknown(self):
        with self.assertRaisesRegex(ToolArgsError, "Unknown tool"):
            call("track_shipment", {"reference": "SHP-48213"}, domain="igaming")

    def test_bad_json(self):
        with self.assertRaisesRegex(ToolArgsError, "JSON"):
            call("track_shipment", '{"reference": ')

    def test_reference_must_match_pattern(self):
        with self.assertRaisesRegex(ToolArgsError, "reference"):
            call("track_shipment", {"reference": "48213"})

    def test_missing_required(self):
        with self.assertRaisesRegex(ToolArgsError, "reference"):
            call("track_shipment", {})

    def test_customer_id_cannot_be_smuggled_in(self):
        with self.assertRaisesRegex(ToolArgsError, "customer_id"):
            call("track_shipment", {"reference": "SHP-48213", "customer_id": "c_victim"})

    def test_quote_valid(self):
        _, args = call("request_quote", QUOTE)
        self.assertEqual(args, QUOTE)

    def test_quote_rejects_bad_incoterm_quantity_and_empty_items(self):
        for bad in ({**QUOTE, "incoterm": "EXW"},
                    {**QUOTE, "items": [{"product_code": "OIL-SF-5L", "quantity": 0}]},
                    {**QUOTE, "items": [{"product_code": "OIL-SF-5L", "quantity": 2.5}]},
                    {**QUOTE, "items": [{"product_code": "OIL-SF-5L", "quantity": True}]},
                    {**QUOTE, "items": []},
                    {**QUOTE, "items": [{"product_code": "oil; drop table", "quantity": 1}]}):
            with self.assertRaises(ToolArgsError, msg=bad):
                call("request_quote", bad)

    def test_error_messages_are_safe_to_show_the_model(self):
        with self.assertRaises(ToolArgsError) as ctx:
            call("request_quote", {**QUOTE, "incoterm": "EXW"})
        self.assertIn("incoterm", str(ctx.exception))
        self.assertLess(len(str(ctx.exception)), 200)


class ValidatorTest(unittest.TestCase):
    def test_nested_paths_in_errors(self):
        schema = next(t for t in tools_for("fmcg") if t.name == "request_quote").parameters
        with self.assertRaisesRegex(ToolArgsError, r"items\[0\]\.quantity"):
            validate_args(schema, {**QUOTE, "items": [{"product_code": "OIL-SF-5L", "quantity": -1}]})


class DemoBackendTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.backend = DemoBackend()

    async def test_known_shipment(self):
        result = await self.backend.run("track_shipment", {"reference": "SHP-48213"}, "c_x", "key1")
        self.assertEqual(result["reference"], "SHP-48213")
        self.assertIn("status", result)

    async def test_unknown_shipment_is_an_error_result_not_an_exception(self):
        result = await self.backend.run("track_shipment", {"reference": "SHP-00000"}, "c_x", "key1")
        self.assertIn("error", result)

    async def test_quote_rejects_codes_not_in_catalogue(self):
        args = {**QUOTE, "items": [{"product_code": "OIL-XX-9L", "quantity": 5}]}
        result = await self.backend.run("request_quote", args, "c_x", "key1")
        self.assertIn("OIL-XX-9L", result["error"])

    async def test_quote_ref_is_stable_for_the_same_idempotency_key(self):
        a = await self.backend.run("request_quote", QUOTE, "c_x", "same-key")
        b = await self.backend.run("request_quote", QUOTE, "c_x", "same-key")
        c = await self.backend.run("request_quote", QUOTE, "c_x", "other-key")
        self.assertEqual(a["quote_ref"], b["quote_ref"])
        self.assertNotEqual(a["quote_ref"], c["quote_ref"])
        self.assertRegex(a["quote_ref"], r"^Q-[0-9A-F]{6}$")

    async def test_escalation_returns_ticket(self):
        result = await self.backend.run("escalate_to_human",
                                        {"reason": "customer_request", "summary": "Wants a person"}, "c_x", "k")
        self.assertEqual(result["status"], "escalated")
        self.assertRegex(result["ticket_ref"], r"^T-[0-9A-F]{6}$")

    async def test_every_demo_shipment_has_a_valid_reference(self):
        for ref in self.backend.shipments:
            call("track_shipment", {"reference": ref})  # raises if the fixture breaks the schema


if __name__ == "__main__":
    unittest.main()
