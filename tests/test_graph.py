"""
One turn, chat or call, as a LangGraph graph (design 6, steps 2 and 3).

Each test sends one message through the real graph with fake functions, and
checks which nodes ran. The HTTP side is covered by test_agent.py, the call side by test_voice_tools.py.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell.dialogue import CHECK_IN, GOODBYE  # noqa: E402
from retell.graph import CHAT_GRAPH, ChatContext, ChatState, forget, run_chat_turn  # noqa: E402
from retell.handoff import ASK_REPLY, SECOND_MISS_REPLY, VOICE_ASK_REPLY, VOICE_SECOND_MISS  # noqa: E402
from retell.kb.prompting import DONT_KNOW_OFFER  # noqa: E402
from retell.kb.retriever import Passage  # noqa: E402
from retell.tools.actions import ActionRunner, MemoryActionStore  # noqa: E402
from retell.tools.backends import DemoBackend  # noqa: E402
from retell.tools.registry import tools_for  # noqa: E402

TOOLS = tools_for("fmcg")
SHIPPING = Passage("shipping.md#sea", "Sea freight", "Lagos takes 3 to 4 weeks.", 0.8)
MISSED = [{"role": "user", "content": "a tour?"}, {"role": "assistant", "content": DONT_KNOW_OFFER}]
ASKED = [{"role": "user", "content": "I want a manager"}, {"role": "assistant", "content": ASK_REPLY}]
NORMAL = ["route", "retrieve", "agent", "check_reply", "remember"]


class FakeVoice:
    """Stands in for server._VoiceReply: remembers what was spoken."""

    def __init__(self, answer):
        self.answer, self.text, self.spoken = answer, "", []

    async def complete(self, messages, tools, choice):
        await self.say(self.answer)
        return {"role": "assistant", "content": self.answer}

    async def say(self, text, spoken=""):
        self.text = f"{self.text} {text}".strip()
        self.spoken.append(spoken or text)


class GraphTest(unittest.IsolatedAsyncioTestCase):
    def context(self, answer="Three weeks [1].", **changes):
        self.prompts, self.searches = [], []

        async def complete(messages, tools, choice):
            self.prompts.append(messages)
            return {"role": "assistant", "content": answer}

        async def plain(messages):
            self.prompts.append(messages)
            return answer

        async def retrieve(message, history):
            self.searches.append(message)
            return [SHIPPING]

        runner = ActionRunner(DemoBackend(), MemoryActionStore(), TOOLS, turn_id="t1",
                              customer_words=["ana@example.com"])
        values = dict(customer_id="c1", domain="fmcg", system_prompt="You are Omni.", tools=TOOLS,
                      can_escalate=True, runner=runner, complete=complete, plain=plain, retrieve=retrieve,
                      thread_id="test", turn_id="t1")
        return ChatContext(**{**values, **changes})

    async def send(self, message, history=(), earlier=(), state_in={}, **changes):
        """Returns (nodes that ran, final state)."""
        ctx = self.context(**changes)
        ran, state = [], {}
        await forget("test")  # each test starts a new conversation
        async for step in CHAT_GRAPH.astream({"history": list(history), "message": message, "earlier": list(earlier), **state_in},
                                             context=ctx, stream_mode="updates", durability="exit",
                                             config={"configurable": {"thread_id": "test"}}):
            for node, update in step.items():
                ran.append(node)
                state.update(update or {})
        return ran, state


class ChatGraphTest(GraphTest):
    async def test_a_question_is_searched_then_answered(self):
        ran, state = await self.send("How long to Lagos?", history=MISSED)
        self.assertEqual(ran, NORMAL)
        self.assertEqual((state["response"], state["tools_used"]), ("Three weeks [1].", []))
        self.assertEqual(state["passages"], [SHIPPING])
        prompt = self.prompts[0]
        self.assertTrue(prompt[0]["content"].startswith("You are Omni."))
        self.assertIn("Lagos takes 3 to 4 weeks.", prompt[0]["content"])
        self.assertEqual(prompt[1:], MISSED + [{"role": "user", "content": "How long to Lagos?"}])

    async def test_asking_for_a_person_skips_search_and_model(self):
        ran, state = await self.send("I want a manager")
        self.assertEqual(ran, ["route", "handoff"])
        self.assertEqual((state["response"], state["tools_used"]), (ASK_REPLY, []))
        self.assertEqual((self.prompts, self.searches), ([], []))

    async def test_giving_the_contact_opens_a_ticket(self):
        ran, state = await self.send("ana@example.com", history=ASKED)
        self.assertEqual(ran, ["route", "handoff"])
        self.assertRegex(state["response"], r"T-[0-9A-F]{6}")
        self.assertEqual(state["tools_used"], [{"name": "escalate_to_human", "ok": True}])

    async def test_second_miss_is_replaced_by_the_check(self):
        ran, state = await self.send("a visit?", history=MISSED, answer=DONT_KNOW_OFFER)
        self.assertEqual((ran, state["response"]), (NORMAL, SECOND_MISS_REPLY))

    async def test_without_escalation_the_model_answers_everything(self):
        ran, state = await self.send("I want a manager", can_escalate=False, answer="Please email us.")
        self.assertEqual((ran, state["response"]), (NORMAL, "Please email us."))

    async def test_knowledge_base_off_leaves_the_prompt_alone(self):
        _, state = await self.send("hi", retrieve=None, answer="Hello!")
        self.assertIsNone(state["passages"])
        self.assertEqual(self.prompts[0][0]["content"], "You are Omni.")

    async def test_tools_off_uses_the_plain_model_call(self):
        state = await run_chat_turn([], "hi", self.context(answer="Hello!", tools=[], can_escalate=False,
                                                           runner=None, complete=None))
        self.assertEqual((state["response"], state["tools_used"]), ("Hello!", None))

    def test_the_routes(self):
        edges = {(e.source, e.target, e.conditional) for e in CHAT_GRAPH.get_graph().edges}
        self.assertEqual(edges, {
            ("__start__", "route", False), ("route", "handoff", True), ("route", "retrieve", True),
            ("route", "check_in", True), ("route", "goodbye", True), ("route", "repeat", True),
            ("check_in", "__end__", False), ("goodbye", "__end__", False), ("repeat", "__end__", False),
            ("handoff", "__end__", False), ("retrieve", "agent", False), ("agent", "check_reply", False),
            ("check_reply", "remember", False), ("remember", "__end__", False)})

    def test_identity_is_not_part_of_the_state(self):
        self.assertEqual(set(ChatState.__annotations__),
                         {"earlier", "history", "message", "silent", "last_reply", "next", "handoff", "ask_again",
                          "passages", "waiting", "stage", "open",
                          "response", "tools_used", "end_call"})


class VoiceGraphTest(GraphTest):
    """A call takes the same route; the nodes speak, with the voice rules and wording."""

    async def call(self, message, history=(), earlier=(), answer="About three weeks.", **changes):
        voice = FakeVoice(answer)
        ran, state = await self.send(message, history, earlier, voice=voice, complete=voice.complete, **changes)
        return ran, state, voice.spoken

    async def test_a_question_is_searched_then_spoken(self):
        ran, state, spoken = await self.call("How long to Lagos?")
        self.assertEqual((ran, spoken), (NORMAL, ["About three weeks."]))
        self.assertEqual(state["response"], "About three weeks.")

    async def test_the_model_gets_earlier_messages_then_this_call(self):
        seen = []

        async def plain(messages):
            seen.extend(messages)
            return "ok"

        earlier = [{"role": "user", "content": "I'm Ana"}]
        await self.call("and now?", MISSED, earlier, plain=plain, tools=[], can_escalate=False)
        self.assertEqual(seen[1:], earlier + MISSED + [{"role": "user", "content": "and now?"}])
        self.assertIn("according to our", seen[0]["content"])  # the spoken version of the rules

    async def test_asking_for_a_person_asks_for_a_phone_number(self):
        ran, state, spoken = await self.call("I want a manager")
        self.assertEqual((ran, spoken), (["route", "handoff"], [VOICE_ASK_REPLY]))
        self.assertEqual((state["response"], self.searches), (VOICE_ASK_REPLY, []))

    async def test_a_number_is_read_back_then_a_yes_opens_the_ticket(self):
        t = [{"role": "user", "content": "I want a manager"}, {"role": "assistant", "content": VOICE_ASK_REPLY}]
        _, state, [back] = await self.call("699 123 456", t)
        self.assertIn("6 9 9, 1 2 3, 4 5 6", back)
        self.assertEqual(state["tools_used"], [])
        t += [{"role": "user", "content": "699 123 456"}, {"role": "assistant", "content": back}]
        runner = ActionRunner(DemoBackend(), MemoryActionStore(), TOOLS, turn_id="t1")
        _, state, [done] = await self.call("yes", t, runner=runner)
        self.assertRegex(done, r"T(, [0-9A-F]){6}")                 # spelled out when spoken
        self.assertRegex(state["response"], r"T-[0-9A-F]{6}")       # saved the normal way
        self.assertEqual(state["tools_used"], [{"name": "escalate_to_human", "ok": True}])

    async def test_second_miss_is_added_because_the_first_part_was_already_spoken(self):
        ran, state, spoken = await self.call("a visit?", MISSED, answer=DONT_KNOW_OFFER)
        self.assertEqual((ran, spoken), (NORMAL, [DONT_KNOW_OFFER, VOICE_SECOND_MISS]))
        self.assertEqual(state["response"], f"{DONT_KNOW_OFFER} {VOICE_SECOND_MISS}")

    async def test_a_miss_before_the_call_is_not_the_first_of_two(self):
        _, _, spoken = await self.call("a visit?", earlier=MISSED, answer=DONT_KNOW_OFFER)
        self.assertEqual(spoken, [DONT_KNOW_OFFER])

    async def test_silence_is_a_check_in_then_goodbye_without_the_model(self):
        ran, state, spoken = await self.call("", MISSED, state_in={"silent": True})
        self.assertEqual((ran, spoken), (["route", "check_in"], [CHECK_IN]))
        self.assertNotIn("end_call", state)
        asked = [MISSED[0], {"role": "assistant", "content": f"{DONT_KNOW_OFFER} {CHECK_IN}"}]
        ran, state, spoken = await self.call("", asked, state_in={"silent": True})
        self.assertEqual((ran, spoken), (["route", "goodbye"], [GOODBYE]))
        self.assertTrue(state["end_call"])
        self.assertEqual((self.prompts, self.searches), ([], []))

    async def test_the_caller_says_goodbye(self):
        ran, state, spoken = await self.call("no, that's all", MISSED)
        self.assertEqual((ran, spoken, state["end_call"]), (["route", "goodbye"], [GOODBYE], True))

    async def test_a_repeat_is_the_last_reply_without_the_model(self):
        ran, state, spoken = await self.call("can you repeat that?", MISSED, state_in={"last_reply": DONT_KNOW_OFFER})
        self.assertEqual((ran, spoken), (["route", "repeat"], [DONT_KNOW_OFFER]))
        self.assertEqual((self.prompts, state["response"]), ([], DONT_KNOW_OFFER))

    async def test_i_am_here_does_not_confirm_a_phone_number(self):
        t = [{"role": "user", "content": "a manager"}, {"role": "assistant", "content": VOICE_ASK_REPLY},
             {"role": "user", "content": "699 123 456"},
             {"role": "assistant", "content": f"I have 6 9 9, 1 2 3, 4 5 6. Is that right? {CHECK_IN}"}]
        ran, _, _ = await self.call("yes, I'm here", t)
        self.assertEqual(ran, NORMAL)

    async def test_chat_has_no_hang_up_and_no_repeat(self):
        for message in ("that's all, bye", "can you repeat that?"):
            ran, state = await self.send(message, MISSED)
            self.assertEqual(ran, NORMAL)
            self.assertNotIn("end_call", state)

    async def test_nothing_new_said_adds_no_empty_message(self):
        seen = []

        async def plain(messages):
            seen.extend(messages)
            return "ok"

        await self.call("", MISSED, plain=plain, tools=[], can_escalate=False)
        self.assertEqual(seen[1:], MISSED)


if __name__ == "__main__":
    unittest.main()
