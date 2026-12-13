"""
Returning to an open question after a side question (design 6, step 5).

    Assistant: Which delivery terms: FOB, CIF or DAP?
    Customer:  How long does shipping take?
    Assistant: 3 to 4 weeks to Lagos. For your quote, which delivery terms?   <- returns once

The graph's checkpointer remembers the question between messages. It must
save nothing else: no customer words, no replies, and no leftover decision
such as end_call, which would hang up on the next sentence.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell import graph  # noqa: E402
from retell.dialogue import CHECK_IN, OPEN_QUESTION_NOTE, is_side_question, open_question  # noqa: E402
from retell.graph import ChatContext, ChatState, ForThisTurn, run_chat_turn  # noqa: E402
from retell.kb.prompting import DONT_KNOW_OFFER  # noqa: E402
from retell.tools.actions import ActionRunner, MemoryActionStore  # noqa: E402
from retell.tools.backends import DemoBackend  # noqa: E402
from retell.tools.registry import tools_for  # noqa: E402

from test_graph import FakeVoice  # noqa: E402

TERMS = "Which delivery terms would you like: FOB, CIF or DAP?"
HOW_LONG = "How long does shipping take?"
TOOLS = tools_for("fmcg")
QUOTE = ('{"items": [{"product_code": "OIL-SF-5L", "quantity": 200}], '
         '"destination_country": "Nigeria", "incoterm": "CIF", "contact": "ana@example.com"}')


class FindingTheQuestionTest(unittest.TestCase):
    def test_the_question_in_a_reply(self):
        self.assertEqual(open_question(f"Happy to help. {TERMS}"), TERMS)
        self.assertEqual(open_question("Which product (e.g. OIL-SF-5L)? The code is on the box."),
                         "Which product (e.g. OIL-SF-5L)?")
        self.assertEqual(open_question("Shipping takes 3 weeks."), "")

    def test_polite_questions_are_not_open(self):
        for reply in ("Hello! How can I help you today?", "Done. Is there anything else?", DONT_KNOW_OFFER,
                      "Can I help with anything else?", CHECK_IN):
            self.assertEqual(open_question(reply), "", reply)

    def test_side_questions(self):
        for message in (HOW_LONG, "how long does shipping take", "ok, but what is CIF", "Do you sell rice",
                        "Wait, is the oil refined"):
            self.assertTrue(is_side_question(message), message)
        for message in ("CIF please", "200 cartons", "", "yes", "I don't know what that is", "Doha"):
            self.assertFalse(is_side_question(message), message)


class OpenQuestionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prompts, self.history, self.turn = [], [], 0
        self.runner_store = MemoryActionStore()
        self.addAsyncCleanup(self.clean)

    async def clean(self):
        for thread in ("chat:a", "chat:b"):
            await graph.forget(thread)

    async def send(self, message, answer, thread="chat:a", turn=None, voice=False, heard=True, **changes):
        """One message; `answer` is the model's reply, or a list of raw model messages."""
        self.turn += 1
        script = list(answer) if isinstance(answer, list) else [{"role": "assistant", "content": answer}]
        speaker = FakeVoice("") if voice else None

        async def complete(messages, tools, choice):
            self.prompts.append(messages[0]["content"])
            if not script:
                raise RuntimeError("model down")
            msg = script.pop(0)
            if speaker and msg["content"]:
                await speaker.say(msg["content"])
            return msg

        turn_id = turn or f"t{self.turn}"
        ctx = ChatContext(**{**dict(
            customer_id="CUSTOMER-ID", domain="fmcg", system_prompt="You are Omni.", tools=TOOLS, can_escalate=True,
            runner=ActionRunner(DemoBackend(), self.runner_store, TOOLS, turn_id=turn_id), complete=complete,
            plain=None, retrieve=None, voice=speaker, thread_id=thread, turn_id=turn_id), **changes})
        state = await run_chat_turn(list(self.history), message, ctx)
        if heard:
            self.history += [{"role": "user", "content": message}, {"role": "assistant", "content": state["response"]}]
        return state

    def noted(self):
        return [OPEN_QUESTION_NOTE in p for p in self.prompts]

    async def test_the_note_is_given_once(self):
        await self.send("a quote for 200 cartons", TERMS)
        await self.send(HOW_LONG, f"3 weeks. {TERMS}")
        await self.send("do you sell rice", "Yes, we do.")
        await self.send("is it white", "Yes.")
        self.assertEqual(self.noted(), [False, True, False, False])

    async def test_an_answer_closes_the_question(self):
        await self.send("a quote", TERMS)
        await self.send("CIF", "Noted.")
        await self.send(HOW_LONG, "3 weeks.")
        self.assertEqual(self.noted(), [False, False, False])

    async def test_a_new_question_replaces_the_old_one(self):
        await self.send("a quote", TERMS)
        await self.send("CIF", "To which country?")
        await self.send(HOW_LONG, "3 weeks. And the country?")
        self.assertEqual(self.noted(), [False, False, True])

    async def test_customers_never_share_a_question(self):
        await self.send("a quote", TERMS)
        await self.send(HOW_LONG, "3 weeks.", thread="chat:b")
        await self.send(HOW_LONG, "3 weeks.")
        self.assertEqual(self.noted(), [False, False, True])

    async def test_an_old_question_is_dropped(self):
        await self.send("a quote", TERMS)
        with mock.patch.object(graph.time, "time", lambda: 10 ** 10):
            await self.send(HOW_LONG, "3 weeks.")
        self.assertEqual(self.noted(), [False, False])

    # --- Calls ---

    async def test_it_survives_silence_and_a_repeat(self):
        await self.send("a quote", TERMS, voice=True)
        ctx = ChatContext("c1", "fmcg", "", [], False, None, None, None, None, "chat:a", "x", FakeVoice(""))
        await run_chat_turn(list(self.history), "", ctx, silent=True)
        await run_chat_turn(list(self.history), "pardon?", ctx, last_reply=TERMS)
        await self.send(HOW_LONG, "3 weeks.", voice=True)
        self.assertEqual(self.noted(), [False, True])

    async def test_a_question_the_caller_never_heard_is_not_open(self):
        await self.send("a quote", TERMS, voice=True, heard=False)
        await self.send(HOW_LONG, "3 weeks.", voice=True)
        self.assertEqual(self.noted(), [False, False])

    async def test_a_discarded_return_does_not_count(self):
        """Retell asks again for the same speech and throws the first reply away."""
        await self.send("a quote", TERMS, voice=True)
        await self.send(HOW_LONG, "3 weeks.", voice=True, turn="same", heard=False)
        await self.send(f"{HOW_LONG} To Lagos?", "3 weeks.", voice=True, turn="same")
        await self.send("And to Accra?", "4 weeks.", voice=True)
        self.assertEqual(self.noted(), [False, True, True, False])

    # --- What is saved ---

    def saved(self):
        return repr([dict(graph.CHECKPOINTS.storage), dict(graph.CHECKPOINTS.blobs), dict(graph.CHECKPOINTS.writes)])

    async def test_only_the_question_is_saved(self):
        await self.send("SECRETWORDS a quote please", f"SECRETREPLY. {TERMS}")
        self.assertIn("Which delivery terms", self.saved())
        self.assertNotIn("SECRET", self.saved())
        self.assertNotIn("CUSTOMER-ID", self.saved())
        values = (await graph.CHAT_GRAPH.aget_state({"configurable": {"thread_id": "chat:a"}})).values
        self.assertEqual(set(values), {"open"})

    def test_every_other_field_is_for_this_turn_only(self):
        """A new field is saved by default: this fails until someone decides."""
        saved = [name for name, kind in ChatState.__annotations__.items()
                 if ForThisTurn not in getattr(kind, "__metadata__", ())]
        self.assertEqual(saved, ["open"])

    async def test_nothing_is_kept_when_no_question_is_open(self):
        await self.send("a quote", TERMS)
        await self.send("CIF", "Noted.")
        self.assertNotIn("chat:a", self.saved())

    async def test_a_failed_turn_leaves_nothing_behind(self):
        with self.assertRaises(RuntimeError):
            await self.send("SECRETWORDS", [])
        self.assertNotIn("chat:a", self.saved())

    async def test_a_hang_up_is_not_remembered(self):
        await self.send("a quote", TERMS, voice=True)
        self.assertTrue((await self.send("goodbye", "", voice=True))["end_call"])
        self.assertNotIn("end_call", await self.send("wait, one more thing", "Sure.", voice=True))

    # --- The stage, for logs and tests ---

    async def test_the_stage_after_each_reply(self):
        def tool(name, args):
            return {"role": "assistant", "content": None, "tool_calls": [
                {"id": "1", "type": "function", "function": {"name": name, "arguments": args}}]}

        def text(content):
            return {"role": "assistant", "content": content}

        steps = [
            ("a quote", TERMS, "gather"),
            ("CIF to Nigeria, 200 of OIL-SF-5L", [tool("request_quote", QUOTE), text("Shall I send it?")], "confirm"),
            ("yes", [tool("request_quote", QUOTE), text("Sent.")], "act"),
            ("where is SHP-48213", [tool("track_shipment", '{"reference": "SHP-48213"}'), text("At sea.")], "answer"),
            ("I want a manager", "", "handoff"),
        ]
        for message, answer, stage in steps:
            self.assertEqual((await self.send(message, answer))["stage"], stage, message)
        self.assertEqual((await self.send("goodbye", "", voice=True))["stage"], "close")


if __name__ == "__main__":
    unittest.main()
