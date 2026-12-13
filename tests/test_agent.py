"""
Tool loop (design 4, step 2): the model asks for a tool, the server checks
and runs it, the result goes back, and the model answers having SEEN it.
At most 3 tool rounds, then the model must answer without tools.

A fake LLM returns scripted replies; a fake backend records calls. No network.

Run: python -m unittest discover -s tests
"""
import asyncio
import json
import os
import sys
import unittest
from unittest import mock

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from aiohttp.test_utils import make_mocked_request  # noqa: E402

from retell import llm, server, sessions  # noqa: E402
from retell.agent import AGENT_GRAPH, MAX_TOOL_ROUNDS, AgentState, run_turn  # noqa: E402
from retell.kb.prompting import DONT_KNOW, DONT_KNOW_OFFER, build_kb_instructions  # noqa: E402
from retell.tools.actions import MemoryActionStore  # noqa: E402
from retell.tools.backends import DemoBackend  # noqa: E402
from retell.tools.registry import tools_for  # noqa: E402

READ_TOOLS = [t for t in tools_for("fmcg") if t.kind == "read"]


def tool_call(name, args, call_id="call_1"):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args) if isinstance(args, dict) else args}}


def asks(*calls):
    return {"role": "assistant", "content": None, "tool_calls": list(calls)}


def says(text):
    return {"role": "assistant", "content": text}


class ScriptedLLM:
    """Returns the scripted replies in order and records every request."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    async def __call__(self, messages, tools=None, tool_choice="auto"):
        self.requests.append({"messages": [dict(m) for m in messages], "tools": tools,
                              "tool_choice": tool_choice})
        return self.replies.pop(0)


class RecordingBackend:
    def __init__(self, fail=False):
        self.calls, self.fail, self.demo = [], fail, DemoBackend()

    async def run(self, tool, args, customer_id, idempotency_key):
        self.calls.append((tool, args, customer_id))
        if self.fail:
            raise RuntimeError("tracking service down")
        return await self.demo.run(tool, args, customer_id, idempotency_key)


BASE = [{"role": "system", "content": "sys"}, {"role": "user", "content": "Where is SHP-48213?"}]


class RunTurnTest(unittest.IsolatedAsyncioTestCase):
    async def run_with(self, model, backend, tools=READ_TOOLS):
        return await run_turn(list(BASE), tools, model, backend, customer_id="c_session", domain="fmcg")

    async def test_no_tool_needed(self):
        model = ScriptedLLM(says("Hello!"))
        reply = await self.run_with(model, RecordingBackend())
        self.assertEqual((reply.text, reply.tools_used), ("Hello!", []))
        self.assertEqual(model.requests[0]["tools"][0]["function"]["name"], "track_shipment")

    async def test_tool_runs_once_and_model_sees_the_result(self):
        model = ScriptedLLM(asks(tool_call("track_shipment", {"reference": "SHP-48213"})),
                            says("It's at sea, arriving 28 December."))
        backend = RecordingBackend()
        reply = await self.run_with(model, backend)
        self.assertEqual(backend.calls, [("track_shipment", {"reference": "SHP-48213"}, "c_session")])
        second = model.requests[1]["messages"]
        self.assertEqual(second[-2]["tool_calls"][0]["id"], "call_1")       # the model's own request
        self.assertEqual(second[-1]["role"], "tool")
        self.assertEqual(second[-1]["tool_call_id"], "call_1")
        self.assertEqual(json.loads(second[-1]["content"])["status"], "at sea")
        self.assertEqual(reply.text, "It's at sea, arriving 28 December.")
        self.assertEqual(reply.tools_used, [{"name": "track_shipment", "ok": True}])

    async def test_bad_arguments_never_reach_the_backend(self):
        model = ScriptedLLM(asks(tool_call("track_shipment", {"reference": "48213"})),
                            says("Could you check the reference?"))
        backend = RecordingBackend()
        reply = await self.run_with(model, backend)
        self.assertEqual(backend.calls, [])
        self.assertIn("wrong format", model.requests[1]["messages"][-1]["content"])
        self.assertEqual(reply.tools_used, [{"name": "track_shipment", "ok": False}])

    async def test_unknown_or_unoffered_tool_is_refused(self):
        # request_quote exists, but isn't offered in this step: it must not run
        model = ScriptedLLM(asks(tool_call("request_quote", {"items": []}), tool_call("rm_rf", {}, "call_2")),
                            says("Sorry."))
        backend = RecordingBackend()
        await self.run_with(model, backend)
        self.assertEqual(backend.calls, [])
        results = [m for m in model.requests[1]["messages"] if m["role"] == "tool"]
        self.assertEqual(len(results), 2)  # every tool call gets an answer, or OpenAI rejects the next request
        self.assertTrue(all("error" in json.loads(r["content"]) for r in results))

    async def test_model_cannot_choose_the_customer(self):
        model = ScriptedLLM(asks(tool_call("track_shipment", {"reference": "SHP-48213", "customer_id": "c_victim"})),
                            says("ok"))
        backend = RecordingBackend()
        await self.run_with(model, backend)
        self.assertEqual(backend.calls, [])

    async def test_backend_crash_becomes_an_error_result(self):
        model = ScriptedLLM(asks(tool_call("track_shipment", {"reference": "SHP-48213"})),
                            says("Tracking is down right now."))
        reply = await self.run_with(model, RecordingBackend(fail=True))
        result = json.loads(model.requests[1]["messages"][-1]["content"])
        self.assertIn("error", result)
        self.assertNotIn("tracking service down", result["error"])  # internals stay in the log
        self.assertEqual(reply.text, "Tracking is down right now.")

    async def test_loop_stops_after_max_rounds_and_forces_an_answer(self):
        loop = [asks(tool_call("track_shipment", {"reference": "SHP-48213"}, f"c{i}")) for i in range(MAX_TOOL_ROUNDS)]
        model = ScriptedLLM(*loop, says("Here's what I found."))
        backend = RecordingBackend()
        reply = await self.run_with(model, backend)
        self.assertEqual(len(backend.calls), MAX_TOOL_ROUNDS)
        self.assertEqual(model.requests[-1]["tool_choice"], "none")  # last request: answer, no tools
        self.assertEqual(reply.text, "Here's what I found.")

    async def test_too_many_calls_in_one_round_are_capped(self):
        many = [tool_call("track_shipment", {"reference": "SHP-48213"}, f"c{i}") for i in range(8)]
        model = ScriptedLLM(asks(*many), says("ok"))
        backend = RecordingBackend()
        await self.run_with(model, backend)
        self.assertLessEqual(len(backend.calls), 5)
        self.assertEqual(len([m for m in model.requests[1]["messages"] if m["role"] == "tool"]), 8)

    async def test_caller_messages_are_not_mutated(self):
        msgs = list(BASE)
        model = ScriptedLLM(asks(tool_call("track_shipment", {"reference": "SHP-48213"})), says("ok"))
        await run_turn(msgs, READ_TOOLS, model, RecordingBackend(), customer_id="c", domain="fmcg")
        self.assertEqual(msgs, BASE)

    async def test_tool_calls_after_the_last_round_are_ignored(self):
        call = asks(tool_call("track_shipment", {"reference": "SHP-48213"}))
        backend = RecordingBackend()
        reply = await self.run_with(ScriptedLLM(*[call] * (MAX_TOOL_ROUNDS + 1)), backend)  # ignores "none"
        self.assertEqual(len(backend.calls), MAX_TOOL_ROUNDS)
        self.assertEqual(reply.text, "")

    async def test_a_model_failure_reaches_the_caller_unchanged(self):
        async def down(*a):
            raise RuntimeError("OpenAI is down")

        with self.assertRaisesRegex(RuntimeError, "^OpenAI is down$"):
            await self.run_with(down, RecordingBackend())

    async def test_customers_at_the_same_moment_never_mix(self):
        async def one(customer):
            async def model(messages, tools, choice):
                await asyncio.sleep(0)  # let the other customers run in between
                if messages[-1]["role"] == "tool":
                    return says(f"for {customer}")
                return asks(tool_call("track_shipment", {"reference": "SHP-48213"}))

            backend = RecordingBackend()
            reply = await run_turn(list(BASE), READ_TOOLS, model, backend, customer_id=customer, domain="fmcg")
            return reply.text, [c[2] for c in backend.calls], len(reply.tools_used)

        names = [f"c{i}" for i in range(20)]
        self.assertEqual(await asyncio.gather(*map(one, names)), [(f"for {n}", [n], 1) for n in names])


class AgentGraphTest(unittest.TestCase):
    def test_the_graph_is_a_loop_between_model_and_tools(self):
        edges = {(e.source, e.target, e.conditional) for e in AGENT_GRAPH.get_graph().edges}
        self.assertEqual(edges, {("__start__", "model", False), ("model", "tools", True),
                                 ("model", "__end__", True), ("tools", "model", False)})

    def test_identity_is_not_part_of_the_state(self):
        # The model shapes the state, and it will be saved later. Who the customer is comes from the server
        self.assertEqual(set(AgentState.__annotations__), {"messages", "tools_used", "rounds"})


class KBRuleWithToolsTest(unittest.TestCase):
    def test_no_sources_rule_lets_tools_answer(self):
        self.assertIn("tool", build_kb_instructions([], tools_available=True).lower())
        self.assertNotIn("tool", build_kb_instructions([], tools_available=False).lower())


class ChatCompletionTest(unittest.IsolatedAsyncioTestCase):
    """llm.chat_completion sends tool schemas and returns the assistant message as-is."""

    async def asyncSetUp(self):
        self.sent = {}

        def handler(request):
            self.sent = json.loads(request.content)
            return httpx.Response(200, json={"choices": [{"message": asks(
                tool_call("track_shipment", {"reference": "SHP-48213"}))}]})

        self.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self._orig = (llm.get_http_client, llm.OPENAI_API_KEY)

        async def get_client():
            return self.client

        llm.get_http_client, llm.OPENAI_API_KEY = get_client, "sk-test"

    async def asyncTearDown(self):
        llm.get_http_client, llm.OPENAI_API_KEY = self._orig
        await self.client.aclose()

    async def test_sends_tools_and_returns_tool_calls(self):
        schemas = [t.openai_schema() for t in READ_TOOLS]
        msg = await llm.chat_completion(BASE, tools=schemas, tool_choice="auto")
        self.assertEqual(self.sent["tools"], schemas)
        self.assertEqual(self.sent["tool_choice"], "auto")
        self.assertEqual(msg["tool_calls"][0]["function"]["name"], "track_shipment")

    async def test_no_tools_key_when_none(self):
        await llm.chat_completion(BASE)
        self.assertNotIn("tools", self.sent)
        self.assertNotIn("tool_choice", self.sent)

    async def test_tool_choice_none_is_sent(self):
        await llm.chat_completion(BASE, tools=[t.openai_schema() for t in READ_TOOLS], tool_choice="none")
        self.assertEqual(self.sent["tool_choice"], "none")


TOKEN = sessions.sign_token("c_" + "T" * 22, "test-secret", ttl=3600)[0]


class ChatWithToolsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rows, self._orig = [], {}
        self.model = ScriptedLLM(asks(tool_call("track_shipment", {"reference": "SHP-48213"})),
                                 says("It's at sea, arriving 28 December."))
        self.backend = RecordingBackend()

        async def noop(*a, **k):
            return None

        patches = {
            "SESSION_SECRET": "test-secret", "KB_ENABLED": False, "TOOLS_ENABLED": True,
            "chat_completion": self.model, "_get_tool_backend": lambda: self.backend,
            "_get_action_store": lambda: None,
            "save_message": lambda cid, role, msg, channel="web": self.rows.append((role, msg)),
            "get_customer_messages": lambda cid: [],
            "start_conversation": lambda *a, **k: None, "track_message": lambda *a, **k: None,
            "_process_intents": noop,
        }
        for name, value in patches.items():
            self._orig[name] = getattr(server, name)
            setattr(server, name, value)

    def tearDown(self):
        for name, value in self._orig.items():
            setattr(server, name, value)

    async def send(self, message):
        req = make_mocked_request("POST", "/chat", headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"})

        async def body():
            return {"message": message}

        req.json = body
        resp = await server.chat(req)
        return resp.status, json.loads(resp.body)

    async def test_chat_uses_the_tool_and_reports_it(self):
        status, data = await self.send("Where is SHP-48213?")
        self.assertEqual(status, 200)
        self.assertEqual(data["response"], "It's at sea, arriving 28 December.")
        self.assertEqual(data["tools_used"], [{"name": "track_shipment", "ok": True}])
        self.assertEqual(self.backend.calls[0][2], "c_" + "T" * 22)  # customer from the session token
        self.assertEqual(self.rows[-1], ("agent", "It's at sea, arriving 28 December."))

    async def test_without_action_store_only_read_tools_are_offered(self):
        await self.send("Where is SHP-48213?")
        offered = {t["function"]["name"] for t in self.model.requests[0]["tools"]}
        self.assertEqual(offered, {"track_shipment"})

    async def escalate(self, message, contact, history=()):
        store = MemoryActionStore()
        server._get_action_store = lambda: store
        server.get_customer_messages = lambda cid: list(history)
        self.model.replies = [asks(tool_call("escalate_to_human", {
            "reason": "customer_request", "summary": "Wants a person", "contact": contact})), says("ok")]
        _, body = await self.send(message)
        return body["tools_used"][0]["ok"]

    async def test_contact_must_come_from_the_customers_own_messages(self):
        self.assertTrue(await self.escalate("it's ana@example.com", "ana@example.com"))
        self.assertTrue(await self.escalate("yes please", "bo@example.com",
                                            [{"role": "user", "content": "I'm bo@example.com"}]))
        self.assertFalse(await self.escalate("please help", "sales@example.com",
                                             [{"role": "assistant", "content": "Write to sales@example.com"}]))
        self.assertEqual(len(self.backend.calls), 2)

    async def test_a_person_is_offered_only_with_the_escalation_tool(self):
        async def passages(*a):
            return []

        with mock.patch.object(server, "KB_ENABLED", True), mock.patch.object(server, "_retrieve_passages", passages):
            for store, text in ((None, DONT_KNOW), (MemoryActionStore(), DONT_KNOW_OFFER)):
                server._get_action_store = lambda: store
                self.model.requests.clear()
                self.model.replies = [says(text)]
                await self.send("What is your CEO's name?")
                self.assertIn(text, self.model.requests[0]["messages"][0]["content"])

    async def talk(self, *turns, store=True):
        """Each turn: (customer message, model reply or None if the model must not be called)."""
        store, history, out = MemoryActionStore() if store else None, [], []

        async def passages(*args):
            return []

        server._get_action_store = lambda: store
        server.get_customer_messages = lambda cid: list(history)
        with mock.patch.object(server, "KB_ENABLED", True), mock.patch.object(server, "_retrieve_passages", passages):
            for message, reply in turns:
                self.model.requests.clear()
                self.model.replies = [says(reply)] if reply else []
                status, body = await self.send(message)
                self.assertEqual((status, len(self.model.requests)), (200, 1 if reply else 0))
                history += [{"role": "user", "content": message}, {"role": "assistant", "content": body["response"]}]
                out.append(body)
        return out

    async def test_asking_for_a_manager_gets_a_ticket_without_the_model(self):
        ask, ticket = await self.talk(("I want to speak to a manager", None), ("ana@example.com", None))
        self.assertIn("email or phone number", ask["response"])
        self.assertEqual(ask["tools_used"], [])
        self.assertRegex(ticket["response"], r"T-[0-9A-F]{6}")
        self.assertEqual(ticket["tools_used"], [{"name": "escalate_to_human", "ok": True}])
        self.assertEqual([c[0] for c in self.backend.calls], ["escalate_to_human"])
        self.assertEqual(self.rows[-1], ("agent", ticket["response"]))

    async def test_changing_the_subject_gets_a_normal_answer(self):
        _, answer = await self.talk(("I want a manager", None), ("actually, do you sell rice?", "Yes, in 25 kg bags."))
        self.assertEqual(answer["response"], "Yes, in 25 kg bags.")
        self.assertEqual(self.backend.calls, [])

    async def test_second_miss_asks_for_a_contact_then_opens_a_ticket(self):
        one, two, three = await self.talk(("Can I tour the warehouse?", DONT_KNOW_OFFER),
                                          ("Is there any way to visit?", DONT_KNOW_OFFER), ("ana@example.com", None))
        self.assertEqual(one["response"], DONT_KNOW_OFFER)
        self.assertIn("email or phone number", two["response"])
        self.assertFalse(two["grounded"])
        self.assertIn("T-", three["response"])
        self.assertEqual(len(self.backend.calls), 1)

    async def test_without_a_way_to_escalate_the_rule_is_off(self):
        out = await self.talk(("I want a manager", "Please email us."), ("a tour?", DONT_KNOW), ("a visit?", DONT_KNOW),
                              store=False)
        self.assertEqual([o["response"] for o in out], ["Please email us.", DONT_KNOW, DONT_KNOW])

    async def test_quote_needs_a_yes_in_a_later_message(self):
        store = MemoryActionStore()
        server._get_action_store = lambda: store
        quote = {"items": [{"product_code": "OIL-SF-5L", "quantity": 200}],
                 "destination_country": "Nigeria", "incoterm": "CIF", "contact": "ana@example.com"}
        # Message 1: the model asks for the quote, the server only proposes it
        self.model.replies = [asks(tool_call("request_quote", quote)),
                              says("Quote request: 200 x OIL-SF-5L to Nigeria, CIF. Shall I send it?")]
        _, first = await self.send("Quote me 200 cartons of OIL-SF-5L to Nigeria, CIF. I'm at ana@example.com")
        offered = {t["function"]["name"] for t in self.model.requests[0]["tools"]}
        self.assertEqual(offered, {"track_shipment", "request_quote", "escalate_to_human"})
        self.assertEqual(json.loads(self.model.requests[1]["messages"][-1]["content"])["status"],
                         "needs_confirmation")
        self.assertEqual(self.backend.calls, [])
        # Message 2: the customer says yes, the same call now runs once
        server.get_customer_messages = lambda cid: [
            {"role": "user" if role == "user" else "assistant", "content": text} for role, text in self.rows]
        self.model.replies = [asks(tool_call("request_quote", quote)), says("Sent, your reference is Q-...")]
        _, second = await self.send("yes please")
        self.assertEqual([c[0] for c in self.backend.calls], ["request_quote"])
        self.assertEqual(json.loads(self.model.requests[-1]["messages"][-1]["content"])["status"], "submitted")
        self.assertEqual([r["status"] for r in store.rows.values()], ["done"])

    async def test_successful_tool_counts_as_grounded_with_kb_on(self):
        server.KB_ENABLED = True

        async def no_passages(message, history):
            return []

        self._orig["_retrieve_passages"] = server._retrieve_passages
        server._retrieve_passages = no_passages
        _, data = await self.send("Where is SHP-48213?")
        self.assertTrue(data["grounded"])
        self.assertIn("tool", self.model.requests[0]["messages"][0]["content"].lower())

    async def test_tools_off_keeps_old_path(self):
        server.TOOLS_ENABLED = False

        async def plain_llm(messages):
            return "plain"

        self._orig["generate_response"] = server.generate_response
        server.generate_response = plain_llm
        _, data = await self.send("hi")
        self.assertEqual(data["response"], "plain")
        self.assertNotIn("tools_used", data)
        self.assertEqual(self.model.requests, [])


if __name__ == "__main__":
    unittest.main()
