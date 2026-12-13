"""
Tools in voice calls (design 4, step 4).

- A streamed reply can contain a tool call in fragments: they are collected,
  and never spoken.
- A filler line is spoken once, only when a tool really runs (not for a
  proposal: "ok" after "One moment..." must not look like a confirmation).
- A turn = what the caller said since the agent last spoke. Retell may ask
  for several replies to the same speech and discards the older ones, so a
  repeated request must never count as a new "yes".

Fake socket, scripted LLM, in-memory action store: no network, no keys.

Run: python -m unittest discover -s tests
"""
import json
import os
import sys
import unittest
from unittest import mock

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.dirname(__file__))  # for test_history_dedup.FakeWS

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY"):
    os.environ[_k] = ""

from aiohttp.test_utils import make_mocked_request  # noqa: E402

from retell import graph, llm, server  # noqa: E402
from retell.dialogue import CHECK_IN, GOODBYE, OPEN_QUESTION_NOTE  # noqa: E402
from retell.handoff import VOICE_ASK_REPLY  # noqa: E402
from retell.kb.prompting import DONT_KNOW_OFFER  # noqa: E402
from retell.tools.actions import MemoryActionStore  # noqa: E402
from retell.tools.backends import DemoBackend  # noqa: E402

from test_history_dedup import FakeWS  # noqa: E402

QUOTE = {"items": [{"product_code": "OIL-SF-5L", "quantity": 200}],
         "destination_country": "Nigeria", "incoterm": "CIF", "contact": "ana@example.com"}


class StreamCompletionTest(unittest.IsolatedAsyncioTestCase):
    async def stream(self, deltas, finish="stop", **kwargs):
        lines = [f"data: {json.dumps({'choices': [{'delta': d, 'finish_reason': None}]})}\n\n" for d in deltas]
        lines += [f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': finish}]})}\n\n"]
        lines += ['data: {"choices": []}\n\n', "data: [DONE]\n\n"]  # usage-style chunk with no choices
        self.sent = {}

        def handler(request):
            self.sent = json.loads(request.content)
            return httpx.Response(200, content="".join(lines).encode())

        client, spoken = httpx.AsyncClient(transport=httpx.MockTransport(handler)), []

        async def on_text(text):
            spoken.append(text)

        with mock.patch.object(llm, "OPENAI_API_KEY", "sk-test"), \
                mock.patch.object(llm.httpx, "AsyncClient", lambda *a, **k: client):
            msg = await llm.stream_completion([{"role": "user", "content": "hi"}], on_text=on_text, **kwargs)
        return msg, spoken

    async def test_text_is_passed_on_as_it_arrives(self):
        msg, spoken = await self.stream([{"role": "assistant", "content": ""}, {"content": "Hel"}, {"content": "lo"}])
        self.assertEqual(spoken, ["Hel", "lo"])
        self.assertEqual(msg["content"], "Hello")
        self.assertNotIn("tool_calls", msg)
        self.assertNotIn("tools", self.sent)

    async def test_a_reply_that_hit_the_length_limit_is_marked(self):
        for finish, cut in (("stop", False), ("length", True), ("tool_calls", False)):
            msg, _ = await self.stream([{"content": "It takes"}], finish=finish)
            self.assertEqual(msg.get("cut", False), cut)

    async def test_tool_call_fragments_are_joined_and_never_spoken(self):
        msg, spoken = await self.stream([
            {"tool_calls": [{"index": 0, "id": "a", "type": "function",
                             "function": {"name": "track_shipment", "arguments": ""}}]},
            {"tool_calls": [{"index": 0, "function": {"arguments": '{"refer'}}]},
            {"tool_calls": [{"index": 1, "id": "b", "type": "function",
                             "function": {"name": "escalate_to_human", "arguments": "{}"}}]},
            {"tool_calls": [{"index": 0, "function": {"arguments": 'ence": "SHP-48213"}'}}]},
        ], tools=[{"type": "function"}], tool_choice="none")
        self.assertEqual(spoken, [])
        self.assertEqual([c["id"] for c in msg["tool_calls"]], ["a", "b"])
        self.assertEqual(json.loads(msg["tool_calls"][0]["function"]["arguments"]), {"reference": "SHP-48213"})
        self.assertEqual(self.sent["tool_choice"], "none")



class VoiceTurnIdTest(unittest.TestCase):
    def turn(self, *roles):
        return server._voice_turn_id("call1", [{"role": r, "content": "x"} for r in roles])

    def test_same_speech_is_the_same_turn(self):
        self.assertEqual(self.turn("agent", "user"), self.turn("agent", "user"))

    def test_more_speech_before_the_agent_replies_is_the_same_turn(self):
        self.assertEqual(self.turn("agent", "user"), self.turn("agent", "user", "user"))

    def test_speech_after_the_agent_is_a_new_turn(self):
        self.assertNotEqual(self.turn("agent", "user"), self.turn("agent", "user", "agent", "user"))

    def test_other_call_is_another_turn(self):
        self.assertNotEqual(self.turn("user"), server._voice_turn_id("call2", [{"role": "user", "content": "x"}]))


class CountingBackend(DemoBackend):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def run(self, tool, args, customer_id, idempotency_key):
        self.calls.append((tool, customer_id))
        return await super().run(tool, args, customer_id, idempotency_key)


def asks(name, args, text=""):
    return (text, [{"id": "call_1", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}])


SILENCE = ("silence", "")


def says(text):
    return (text, None)


def cut_off(text):
    """The model hit its length limit."""
    return (text, None, "cut")


class VoiceToolsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.rows, self.requests, self.script = [], [], []
        self.savers = []
        self.saved, self.loads = [], []  # messages from before the call; whose were loaded
        self.store, self.backend = MemoryActionStore(), CountingBackend()

        async def stream_completion(messages, on_text, tools=None, tool_choice="auto"):
            self.requests.append({"messages": [dict(m) for m in messages], "tools": tools})
            text, calls, *cut = self.script.pop(0)
            for i, word in enumerate(text.split(" ") if text else []):
                await on_text(" " + word if i else word)
            msg = {"role": "assistant", "content": text or None}
            return {**msg, **({"tool_calls": calls} if calls else {}), **({"cut": True} if cut else {})}

        async def noop(*a, **k):
            return None

        for name, value in {
            "LLM_WS_SECRET": "s3cret", "KB_ENABLED": False, "TOOLS_ENABLED": True,
            "stream_completion": stream_completion,
            "_get_tool_backend": lambda: self.backend, "_get_action_store": lambda: self.store,
            "save_message": self.save,
            "get_customer_messages": self.load, "get_call_mapping": lambda c: "c_" + "V" * 22,
            "delete_call_mapping": lambda c: True, "start_conversation": lambda *a, **k: None,
            "track_message": lambda *a, **k: None, "_process_intents": noop,
        }.items():
            patcher = mock.patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def save(self, customer_id, role, message, channel="voice"):
        self.savers.append(customer_id)
        self.rows.append((role, message))

    def load(self, customer_id):
        """Like the database: it also returns what this call has saved so far."""
        self.loads.append(customer_id)
        return self.saved + [{"role": "assistant" if r == "agent" else "user", "content": m} for r, m in self.rows]

    def conversation(self):
        """What the model was last sent, without the system prompt."""
        return [(m["role"], m["content"]) for m in self.requests[-1]["messages"][1:]]

    async def call(self, *transcripts, first=()):
        """
        One response_required per transcript (reminder_required if it ends with SILENCE).
        Returns the spoken text of each reply. The greeting is reply 0, so the first answer is 1.
        """
        ws = FakeWS([*first] + [{
            "interaction_type": "reminder_required" if t and t[-1] == SILENCE else "response_required",
            "response_id": i + 1, "transcript": [{"role": u[0], "content": u[1]} for u in t if u != SILENCE],
        } for i, t in enumerate(transcripts)])
        self.ws = ws
        with mock.patch.object(server.web, "WebSocketResponse", lambda *a, **k: ws):
            await server.llm_websocket(make_mocked_request(
                "GET", "/llm-websocket/s3cret/call1", match_info={"secret": "s3cret", "call_id": "call1"}))
        self.sent = [json.loads(s) for s in ws.sent]
        self.settings = [e["agent_config"] for e in self.sent if e.get("response_type") == "update_agent"]
        self.events = [e for e in self.sent if "response_id" in e]
        for i in range(len(transcripts) + 1):
            done = [e["content_complete"] for e in self.events if e["response_id"] == i]
            self.assertEqual((done.count(True), done[-1]), (1, True))  # completed exactly once, at the end
        return ["".join(e["content"] for e in self.events if e["response_id"] == i)
                for i in range(1, len(transcripts) + 1)]

    async def test_filler_then_answer_and_only_the_answer_is_saved(self):
        self.script = [asks("track_shipment", {"reference": "SHP-48213"}), says("It is at sea.")]
        spoken = await self.call([("user", "where is SHP-48213")])
        self.assertEqual(spoken, [f"{server.VOICE_FILLER} It is at sea."])
        self.assertEqual(self.backend.calls, [("track_shipment", "c_" + "V" * 22)])
        self.assertEqual(self.rows[-1], ("agent", "It is at sea."))

    async def test_filler_is_spoken_once_per_reply(self):
        self.script = [asks("track_shipment", {"reference": "SHP-48213"}),
                       asks("track_shipment", {"reference": "SHP-51907"}), says("Both found.")]
        spoken = await self.call([("user", "where are SHP-48213 and SHP-51907")])
        self.assertEqual(spoken[0].count(server.VOICE_FILLER), 1)

    async def test_no_filler_when_the_model_already_spoke(self):
        self.script = [asks("track_shipment", {"reference": "SHP-48213"}, "Let me look."), says("It is at sea.")]
        self.assertEqual(await self.call([("user", "where is SHP-48213")]), ["Let me look. It is at sea."])

    async def test_no_tool_means_no_filler(self):
        self.script = [says("Hello there.")]
        self.assertEqual(await self.call([("user", "hi")]), ["Hello there."])

    async def test_proposal_has_no_filler_then_yes_runs_once(self):
        ask, sent = "Quote for 200 cartons to Nigeria. Shall I send it?", "Sent."
        self.script = [asks("request_quote", QUOTE), says(ask), asks("request_quote", QUOTE), says(sent)]
        first = [("user", "quote me 200 cartons")]
        spoken = await self.call(first, first + [("agent", ask), ("user", "yes")])
        self.assertEqual(spoken, [ask, f"{server.VOICE_FILLER} {sent}"])
        self.assertEqual(len(self.backend.calls), 1)

    async def test_repeated_request_for_the_same_speech_is_not_a_yes(self):
        self.script = [asks("request_quote", QUOTE), says("Shall I send it?")] * 2
        # The first reply was discarded (the caller kept talking), so the agent never spoke
        await self.call([("user", "quote me 200 cartons")],
                        [("user", "quote me 200 cartons"), ("user", "to Nigeria, CIF, yes")])
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(json.loads(self.requests[-1]["messages"][-1]["content"])["status"], "waiting_for_customer")

    async def test_what_is_said_is_not_logged(self):
        self.script = [says("So that is 699 123 456, correct?")]
        with self.assertLogs("omni", "DEBUG") as logs:
            await self.call([("user", "my email is ana@example.com")])
        self.assertNotIn("ana@example.com", "\n".join(logs.output))
        self.assertNotIn("699 123 456", "\n".join(logs.output))

    async def test_caller_is_handed_to_a_person_without_the_model(self):
        t = [("user", "I want to speak to a manager")]
        [ask] = await self.call(t)
        self.assertIn("phone number", ask)
        t += [("agent", ask), ("user", "699 123 456")]
        [back] = await self.call(t)
        self.assertIn("6 9 9, 1 2 3, 4 5 6", back)
        self.assertEqual(self.backend.calls, [])
        t += [("agent", back), ("user", "yes")]
        [done, repeat] = await self.call(t, t)  # Retell asks twice for the same speech
        self.assertTrue(done.startswith(server.VOICE_FILLER))
        self.assertRegex(done, r"reference is T, [0-9A-F](?: [0-9A-F]){5}\.")  # spelled out for speech
        self.assertIn("already", repeat)
        self.assertEqual(self.requests, [])
        self.assertEqual([c[0] for c in self.backend.calls], ["escalate_to_human"])
        row = next(iter(self.store.rows.values()))
        self.assertEqual(row["args"]["contact"], "699123456")
        self.assertIn("I want to speak to a manager", row["args"]["summary"])
        self.assertRegex(self.rows[-1][1], r"T-[0-9A-F]{6}")  # saved the normal way, for chat

    async def test_second_miss_that_the_caller_heard_asks_for_a_number(self):
        async def passages(*a):
            return []

        with mock.patch.object(server, "KB_ENABLED", True), mock.patch.object(server, "_retrieve_passages", passages):
            self.script = [says(DONT_KNOW_OFFER)] * 3
            first = [("user", "can I tour the warehouse")]
            # Two replies to the same speech: the first was discarded, so this is still the first miss
            one, two = await self.call(first, first + [("user", "or visit")])
            self.assertEqual([one, two], [DONT_KNOW_OFFER, DONT_KNOW_OFFER])
            [heard] = await self.call(first + [("agent", DONT_KNOW_OFFER), ("user", "is there any way to visit")])
        self.assertEqual(heard, f"{DONT_KNOW_OFFER} If so, what's the best phone number to reach you?")
        self.assertEqual(self.backend.calls, [])

    async def test_without_write_tools_the_model_answers(self):
        self.store, self.script = None, [says("Please email us.")]
        self.assertEqual(await self.call([("user", "I want a manager")]), ["Please email us."])

    async def test_citations_are_still_stripped(self):
        async def passages(*a):
            return []

        self.script = [asks("track_shipment", {"reference": "SHP-48213"}), says("It is at sea [1].")]
        with mock.patch.object(server, "KB_ENABLED", True), mock.patch.object(server, "_retrieve_passages", passages):
            spoken = await self.call([("user", "where is SHP-48213")])
        self.assertEqual(spoken, [f"{server.VOICE_FILLER} It is at sea."])
        self.assertEqual(self.rows[-1], ("agent", "It is at sea."))
        self.assertIn("tools for live data", self.requests[0]["messages"][0]["content"])

    # --- What the model is told was said (design 6, step 3) ---

    async def test_a_reply_the_caller_never_heard_is_not_in_the_conversation(self):
        self.script = [says("Which product?"), says("To which country?")]
        await self.call([("user", "I want 200 cartons")],
                        [("user", "I want 200 cartons"), ("user", "of sunflower oil")])
        self.assertEqual(self.conversation(), [("user", "I want 200 cartons of sunflower oil")])

    async def test_an_interrupted_reply_is_cut_where_the_caller_stopped_it(self):
        self.script = [says("We ship by sea, by air and by road.")] * 2
        t = [("user", "how do you ship")]
        await self.call(t, t + [("agent", "We ship by sea,"), ("user", "how long by sea")])
        self.assertEqual(self.conversation()[1], ("assistant", "We ship by sea,"))

    async def test_a_long_detour_keeps_the_quantity(self):
        self.script = [says("CIF it is.")]
        t = [("user", "200 cartons of OIL-SF-5L to Nigeria"), ("agent", "Which delivery terms?")]
        for i in range(12):
            t += [("user", f"side question {i}"), ("agent", f"side answer {i}")]
        await self.call(t + [("user", "CIF please")])
        self.assertEqual(self.conversation()[0], ("user", "200 cartons of OIL-SF-5L to Nigeria"))
        self.assertEqual(len(self.conversation()), 27)

    async def test_an_earlier_chat_is_remembered_and_nothing_appears_twice(self):
        self.saved = [{"role": "user", "content": "I'm Ana"}, {"role": "assistant", "content": "Hi Ana."}]
        self.script = [says("Hello Ana."), says("Yes, we do.")]
        hello = server.get_greeting()
        t = [("agent", hello), ("user", "it's me again")]
        await self.call([], t, t + [("agent", "Hello Ana."), ("user", "do you sell oil")])
        self.assertEqual(self.conversation(), [
            ("user", "I'm Ana"), ("assistant", "Hi Ana."), ("assistant", hello), ("user", "it's me again"),
            ("assistant", "Hello Ana."), ("user", "do you sell oil")])
        self.assertEqual(len(self.loads), 1)  # one database read per call, not one per turn

    async def test_call_details_decide_whose_history_is_loaded(self):
        self.script = [says("Hi.")]
        await self.call([("user", "hello")], first=[
            {"interaction_type": "call_details", "call": {"metadata": {"customer_id": "c_real"}}}])
        self.assertEqual(self.loads, ["c_real"])

    async def test_old_words_are_not_repeated_when_the_caller_said_nothing_new(self):
        """An old "yes" put after a new question would look like the answer to it."""
        self.script = [says("Are you there?")]
        await self.call([("user", "yes"), ("agent", "Shall I send the quote?")])
        self.assertEqual(self.conversation(), [("user", "yes"), ("assistant", "Shall I send the quote?")])

    # --- Written and spoken (design 7, step 2) ---

    async def test_the_caller_hears_the_spoken_form_and_the_written_one_is_saved(self):
        said = "The estimate for SHP-48213 is 2026-12-28. Anything else?"
        self.script = [asks("track_shipment", {"reference": "SHP-48213"}), says(said)]
        spoken = (await self.call([("user", "where is it")]))[0]
        self.assertRegex(spoken, r"^One moment, let me check that\. The estimate for S H P, 4 8 2 1 3 is 28 December")
        self.assertEqual(self.rows[-1], ("agent", said))

    async def test_the_model_and_the_tools_get_the_written_form_back(self):
        """Otherwise the model copies "S H P, 4 8 2 1 3" into the tool, which only accepts SHP-48213."""
        self.script = [says("Is that SHP-48213? We open at 08:00."), says("Yes.")]
        t = [("user", "where is my order")]
        heard = (await self.call(t, t + [("agent", "Is that S H P, 4 8 2 1 3? We open at"), ("user", "yes")]))[0]
        self.assertEqual(heard, "Is that S H P, 4 8 2 1 3? We open at 8 AM.")
        self.assertEqual(self.conversation()[-2:], [("assistant", "Is that SHP-48213? We open at"), ("user", "yes")])

    async def test_what_the_caller_says_is_never_rewritten(self):
        self.script = [says("It is SHP-48213."), says("Yes.")]
        t = [("user", "where is my order")]
        await self.call(t, t + [("agent", "It is S H P, 4 8 2 1 3."), ("user", "S H P, 4 8 2 1 3 you say")])
        self.assertEqual(self.conversation()[-1], ("user", "S H P, 4 8 2 1 3 you say"))

    async def test_whole_sentences_are_sent_one_by_one(self):
        self.script = [says("It takes 3 to 4 weeks. Shall I send a quote?")]
        await self.call([("user", "how long")])
        self.assertEqual([e["content"] for e in self.events if e["response_id"] == 1],
                         ["It takes 3 to 4 weeks. ", "Shall I send a quote?", ""])

    async def test_text_before_a_tool_is_not_held_until_the_tool_is_done(self):
        sent_before_tool = []

        class Watching(CountingBackend):
            async def run(inner, *args):
                sent_before_tool.extend(json.loads(s).get("content") for s in self.ws.sent)
                return await super().run(*args)

        self.backend = Watching()
        for first in ("Let me look", ""):  # no full stop yet; or no words, so the filler
            sent_before_tool.clear()
            self.script = [asks("track_shipment", {"reference": "SHP-48213"}, first), says("It is at sea.")]
            await self.call([("user", "where is SHP-48213")])
            self.assertEqual(sent_before_tool[-1], first or server.VOICE_FILLER)

    async def test_repeating_a_reply_spells_it_out_again(self):
        self.script = [says("It is SHP-48213, due 2026-12-28.")]
        t = [("user", "where is my order")]
        spoken = await self.call(t, t + [("agent", "It is S H P, 4 8"), ("user", "can you repeat that?")])
        self.assertTrue(spoken[0].startswith("It is S H P, 4 8 2 1 3, due 28 December"))
        self.assertEqual(spoken[0], spoken[1])

    # --- Short turns (design 7, step 3) ---

    async def test_an_unfinished_sentence_is_not_spoken_or_saved(self):
        self.script = [cut_off("It takes 3 weeks [1]. We open at 08:00. Our ships also go to")]
        spoken = await self.call([("user", "how long")])
        self.assertEqual(spoken, ["It takes 3 weeks. We open at 8 AM. "])
        self.assertEqual(self.rows[-1], ("agent", "It takes 3 weeks. We open at 08:00."))

    async def test_a_source_number_cut_in_half_is_dropped_too(self):
        self.script = [cut_off("It takes 3 weeks. We also sail to Lagos [1")]
        self.assertEqual(await self.call([("user", "how long")]), ["It takes 3 weeks. "])

    async def test_half_an_answer_is_better_than_silence(self):
        self.script = [cut_off("It takes about three")]
        self.assertEqual(await self.call([("user", "how long")]), ["It takes about three"])

    async def test_a_reply_cut_after_a_tool_keeps_what_came_before(self):
        self.script = [asks("track_shipment", {"reference": "SHP-48213"}, "Let me look."),
                       cut_off("It is at sea. It left on the")]
        self.assertEqual(await self.call([("user", "where is it")]), ["Let me look. It is at sea. "])
        self.assertEqual(self.rows[-1], ("agent", "Let me look. It is at sea."))

    async def test_the_rest_of_a_long_sentence_that_has_started_is_said(self):
        long = "One. " + "and so on " * 40 + "until"
        self.script = [cut_off(long)]
        self.assertEqual(await self.call([("user", "tell me")]), [long])  # the caller already hears its start
        self.assertEqual(self.rows[-1], ("agent", long))

    async def test_the_size_of_each_turn_is_logged_without_its_words(self):
        self.script = [says("It takes 3 to 4 weeks. Shall I send a quote?")]
        with self.assertLogs("omni", "INFO") as logs:
            await self.call([("user", "how long")])
        self.assertIn("2 sentences, 11 words, 1 questions", "\n".join(logs.output))
        self.assertNotIn("Shall I", "\n".join(logs.output))

    # --- Returning to an open question (design 6, step 5) ---

    async def test_a_side_question_comes_back_to_the_open_one_once(self):
        terms = "Which delivery terms would you like?"
        self.script = [says(terms), says(f"Three weeks. {terms}"), says("Yes.")]
        t = [("user", "quote me 200 cartons")]
        second = t + [("agent", terms), ("user", "how long does shipping take")]
        await self.call(t, second, second + [("agent", f"Three weeks. {terms}"), ("user", "do you sell rice")])
        self.assertEqual([OPEN_QUESTION_NOTE in r["messages"][0]["content"] for r in self.requests],
                         [False, True, False])
        self.assertNotIn("call1", repr(dict(graph.CHECKPOINTS.storage)))  # forgotten when the call ends

    async def test_the_call_ending_mid_question_forgets_it(self):
        self.script = [says("Which delivery terms would you like?")]
        await self.call([("user", "quote me 200 cartons")])
        self.assertNotIn("call1", repr(dict(graph.CHECKPOINTS.storage)))

    # --- The start of a call, as Retell's docs describe it ---

    def greeting(self):
        return "".join(e["content"] for e in self.events if e["response_id"] == 0)

    async def test_the_caller_is_greeted_without_retell_asking(self):
        await self.call(first=[{"interaction_type": "call_details", "call": {"metadata": {"customer_id": "c_real"}}}])
        self.assertEqual(self.greeting(), server.get_greeting())
        self.assertEqual(self.rows, [("agent", server.get_greeting())])
        self.assertEqual(self.savers, ["c_real"])  # saved once we know who is calling

    async def test_the_greeting_is_sent_in_one_piece(self):
        """Word by word, the server couldn't hear the caller until the last word was out."""
        await self.call()
        self.assertEqual([(e["content"], e["content_complete"]) for e in self.events if e["response_id"] == 0],
                         [(server.get_greeting(), True)])

    async def test_settings_are_sent_before_the_greeting(self):
        await self.call()
        self.assertEqual([e["response_type"] for e in self.sent[:3]], ["config", "update_agent", "response"])
        # Reconnecting needs an answer every 2 seconds, and a slow database call would be in the way
        self.assertEqual(self.sent[0]["config"], {"call_details": True, "auto_reconnect": False})

    async def test_every_reply_has_its_type(self):
        self.script = [asks("track_shipment", {"reference": "SHP-48213"}), says("At sea.")]
        t = [("user", "where is SHP-48213")]
        await self.call([], t, t + [("agent", "At sea."), SILENCE], t + [("agent", "At sea."), ("user", "bye")])
        self.assertEqual({e["response_type"] for e in self.events}, {"response"})

    async def test_replies_without_tools_are_spoken_the_same_way(self):
        self.script = [says("Yes. It opens at 08:00.")]
        with mock.patch.object(server, "TOOLS_ENABLED", False):
            await self.call([("user", "are you open")])
        self.assertEqual([(e["response_type"], e["content"], e["content_complete"])
                          for e in self.events if e["response_id"] == 1],
                         [("response", "Yes. ", False), ("response", "It opens at 8 AM.", False), ("response", "", True)])
        self.assertEqual(self.rows[-1], ("agent", "Yes. It opens at 08:00."))

    async def test_a_discarded_greeting_is_said_again_without_the_model(self):
        self.assertEqual(await self.call([], []), [server.get_greeting()] * 2)
        self.assertEqual((self.requests, len(self.rows)), ([], 1))

    async def test_a_cut_off_greeting_can_be_repeated(self):
        self.assertEqual(await self.call([("agent", "Hello, you're"), ("user", "sorry?")]), [server.get_greeting()])

    # --- Silence, repeats and hanging up (design 6, step 4) ---

    def hung_up(self):
        return [e["response_id"] - 1 for e in self.events if e.get("end_call")]

    async def test_silence_checks_in_once_then_ends_the_call(self):
        t = [("agent", "Hello"), ("user", "hi"), ("agent", "How can I help?")]
        spoken = await self.call(t + [SILENCE], t + [("agent", CHECK_IN), SILENCE])
        self.assertEqual(spoken, [CHECK_IN, GOODBYE])
        self.assertEqual(self.hung_up(), [1])
        self.assertTrue(self.events[-1]["content_complete"])
        self.assertEqual((self.requests, self.rows), ([], [("agent", server.get_greeting())]))  # no model, nothing else saved
        self.assertEqual(self.settings, [{"reminder_max_count": 2}])  # Retell sends only one by default

    async def test_a_caller_who_never_speaks(self):
        hello = server.get_greeting()
        spoken = await self.call([], [("agent", hello), SILENCE], [("agent", hello), ("agent", CHECK_IN), SILENCE])
        self.assertEqual(spoken, [hello, CHECK_IN, GOODBYE])
        self.assertEqual(self.hung_up(), [2])

    async def test_speaking_after_the_check_in_carries_on(self):
        self.script = [says("Two weeks.")]
        t = [("user", "hi"), ("agent", "How can I help?"), ("agent", CHECK_IN), ("user", "how long by road")]
        self.assertEqual(await self.call(t), ["Two weeks."])
        self.assertEqual(await self.call(t + [("agent", "Two weeks."), SILENCE]), [CHECK_IN])  # starts again
        self.assertEqual(self.hung_up(), [])

    async def test_silence_never_confirms_a_quote(self):
        ask = "Quote for 200 cartons to Nigeria. Shall I send it?"
        self.script = [asks("request_quote", QUOTE), says(ask)]
        t = [("user", "quote me 200 cartons")]
        await self.call(t, t + [("agent", ask), SILENCE], t + [("agent", ask), ("agent", CHECK_IN), SILENCE])
        self.assertEqual((self.backend.calls, self.hung_up()), ([], [2]))

    async def test_yes_after_the_check_in_confirms_the_phone_number(self):
        back = "I have 6 9 9, 1 2 3, 4 5 6. Is that right?"
        [done] = await self.call([("user", "I want a manager"), ("agent", VOICE_ASK_REPLY), ("user", "699 123 456"),
                                  ("agent", back), ("agent", CHECK_IN), ("user", "yes")])
        self.assertIn("passed this to our team", done)
        self.assertEqual(next(iter(self.store.rows.values()))["args"]["contact"], "699123456")

    async def test_repeat_says_a_cut_off_reply_in_full(self):
        self.script = [says("We ship by sea, by air and by road.")]
        t = [("user", "how do you ship")]
        spoken = await self.call(t, t + [("agent", "We ship by"), ("user", "sorry, say that again?")])
        self.assertEqual(spoken, ["We ship by sea, by air and by road."] * 2)
        self.assertEqual(len(self.requests), 1)

    async def test_goodbye_ends_the_call_even_without_tools(self):
        for tools_on in (True, False):
            with mock.patch.object(server, "TOOLS_ENABLED", tools_on):
                t = [("user", "how long"), ("agent", "Three weeks."), ("user", "no, that's all")]
                self.assertEqual(await self.call(t), [GOODBYE])
                self.assertEqual(self.hung_up(), [0])
        self.script = [says("Sure, which product?")]
        await self.call([("user", "Goodbye to my old supplier, I want a quote")])
        self.assertEqual(self.hung_up(), [])

    async def test_an_email_typed_in_the_chat_before_the_call_is_still_used(self):
        self.saved = [{"role": "user", "content": "my email is ana@example.com"}]
        [done] = await self.call([("user", "I want a manager")])
        self.assertIn("passed this to our team", done)
        self.assertEqual(next(iter(self.store.rows.values()))["args"]["contact"], "ana@example.com")


if __name__ == "__main__":
    unittest.main()
