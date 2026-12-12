"""
One chat turn as a LangGraph graph (design 6, step 2).

Each test sends one message through the real graph with fake functions, and
checks which nodes ran. The HTTP side is covered by test_agent.py.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell.graph import CHAT_GRAPH, ChatContext, ChatState, run_chat_turn  # noqa: E402
from retell.handoff import ASK_REPLY, SECOND_MISS_REPLY  # noqa: E402
from retell.kb.prompting import DONT_KNOW_OFFER  # noqa: E402
from retell.kb.retriever import Passage  # noqa: E402
from retell.tools.actions import ActionRunner, MemoryActionStore  # noqa: E402
from retell.tools.backends import DemoBackend  # noqa: E402
from retell.tools.registry import tools_for  # noqa: E402

TOOLS = tools_for("fmcg")
SHIPPING = Passage("shipping.md#sea", "Sea freight", "Lagos takes 3 to 4 weeks.", 0.8)
MISSED = [{"role": "user", "content": "a tour?"}, {"role": "assistant", "content": DONT_KNOW_OFFER}]
ASKED = [{"role": "user", "content": "I want a manager"}, {"role": "assistant", "content": ASK_REPLY}]
NORMAL = ["route", "retrieve", "agent", "check_reply"]


class ChatGraphTest(unittest.IsolatedAsyncioTestCase):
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
                      can_escalate=True, runner=runner, complete=complete, plain=plain, retrieve=retrieve)
        return ChatContext(**{**values, **changes})

    async def send(self, message, history=(), **changes):
        """Returns (nodes that ran, final state)."""
        ctx = self.context(**changes)
        ran, state = [], {}
        async for step in CHAT_GRAPH.astream({"history": list(history), "message": message},
                                             context=ctx, stream_mode="updates"):
            for node, update in step.items():
                ran.append(node)
                state.update(update or {})
        return ran, state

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
            ("handoff", "__end__", False), ("retrieve", "agent", False), ("agent", "check_reply", False),
            ("check_reply", "__end__", False)})

    def test_identity_is_not_part_of_the_state(self):
        self.assertEqual(set(ChatState.__annotations__),
                         {"history", "message", "handoff", "passages", "response", "tools_used"})


if __name__ == "__main__":
    unittest.main()
