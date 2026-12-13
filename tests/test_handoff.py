"""
Handing off to a person (design 5).

- The bot only offers a person when it can really create a ticket.
- A ticket carries a way to reach the customer, taken from the customer's own
  words: the model can't invent an email address.

No network, no keys.

Run: python -m unittest discover -s tests
"""
import json
import os
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell.handoff import (  # noqa: E402
    ASK_CONTACT, ASK_REPLY, SECOND_MISS_REPLY, VOICE_ASK_REPLY, VOICE_SECOND_MISS, Handoff, after_reply, before_reply, before_voice_reply, contact_error,
    open_ticket, read_back, spoken_number, voice_turns)
from retell.kb.prompting import DONT_KNOW, DONT_KNOW_OFFER, build_kb_instructions, is_dont_know  # noqa: E402
from retell.kb.retriever import Passage  # noqa: E402
from retell.tools.actions import ActionRunner, MemoryActionStore  # noqa: E402
from retell.tools.backends import DemoBackend  # noqa: E402
from retell.tools.registry import ToolArgsError, parse_tool_call, tools_for  # noqa: E402

CUSTOMER = "c_" + "A" * 22
SEA = Passage("shipping.md#sea", "Shipping", "Sea freight takes 3 to 6 weeks.", 0.7)


def ticket(contact):
    return {"reason": "customer_request", "summary": "Wants a person", "contact": contact}


class HonestWordingTest(unittest.TestCase):
    def test_a_person_is_offered_only_when_we_can_escalate(self):
        for passages in ([], [SEA]):
            can = build_kb_instructions(passages, tools_available=True, can_escalate=True)
            self.assertIn(DONT_KNOW_OFFER, can)
            self.assertNotIn(DONT_KNOW, can)
            self.assertIn("escalate_to_human", can)
            cannot = build_kb_instructions(passages, tools_available=True)  # read tools only
            self.assertIn(DONT_KNOW, cannot)
            self.assertNotIn(DONT_KNOW_OFFER, cannot)
            self.assertNotIn("escalate_to_human", cannot)

    def test_nothing_promises_that_a_person_is_already_coming(self):
        for text in (DONT_KNOW, DONT_KNOW_OFFER):
            self.assertNotIn("let me connect", text.lower())
            self.assertTrue(is_dont_know(text))
        self.assertTrue(DONT_KNOW_OFFER.endswith("?"))


class ContactTest(unittest.TestCase):
    def test_email_or_phone_the_customer_wrote_is_accepted(self):
        for contact, said in [("ana@example.com", "sure, it's Ana@Example.com."),
                              ("+237 699 123 456", "call me on 237-699-123-456"), ("", "no thanks")]:
            with self.subTest(contact=contact):
                self.assertIsNone(contact_error(contact, ["hello", said]))

    def test_invented_contact_is_refused(self):
        for contact in ("ana@example.com", "+237 699 123 456"):
            self.assertIn("did not write", contact_error(contact, ["I want a manager"]))
        # Digits from two different messages don't add up to a phone number
        self.assertIn("did not write", contact_error("6991234567", ["order 69912", "quantity 34567"]))
        # Part of a longer address or number is a different contact
        self.assertIn("did not write", contact_error("na@example.com", ["ana@example.com"]))
        self.assertIn("did not write", contact_error("6991234", ["call 699123456"]))

    def test_something_that_is_not_a_contact_is_refused(self):
        for contact in ("Ana", "SHP-48213", "asap", "a@b"):
            self.assertIn("email address or phone number", contact_error(contact, [contact]))

    def test_voice_checks_only_the_shape(self):
        self.assertIsNone(contact_error("ana@example.com", None))  # spoken as "ana at example dot com"
        self.assertIsNotNone(contact_error("Ana", None))

    def test_contact_is_part_of_the_tool(self):
        parse_tool_call("escalate_to_human", json.dumps(ticket("")), "fmcg")
        with self.assertRaises(ToolArgsError):
            parse_tool_call("escalate_to_human", json.dumps({"reason": "other", "summary": "x"}), "fmcg")


def user(text):
    return {"role": "user", "content": text}


def bot(text):
    return {"role": "assistant", "content": text}


class RecordingBackend(DemoBackend):
    def __init__(self):
        super().__init__()
        self.calls, self.result = [], None

    async def run(self, tool, args, customer_id, key):
        self.calls.append((tool, args))
        return self.result or await super().run(tool, args, customer_id, key)


class RunnerContactTest(unittest.IsolatedAsyncioTestCase):
    async def test_refused_contact_creates_no_ticket(self):
        store = MemoryActionStore()
        runner = ActionRunner(DemoBackend(), store, tools_for("fmcg"), turn_id="t1", customer_words=["a manager please"])
        self.assertIn("error", await runner.run("escalate_to_human", ticket("made@up.com"), CUSTOMER, "k"))
        self.assertEqual(store.rows, {})
        self.assertEqual((await runner.run("escalate_to_human", ticket(""), CUSTOMER, "k"))["status"], "escalated")


class RuleTest(unittest.TestCase):
    """before_reply runs before the LLM and after_reply after it. Both only read messages."""

    def test_asking_for_a_person_asks_for_a_contact_first(self):
        for text in ("I want to speak to a manager", "Can I talk to a real person please?", "get me a HUMAN",
                     "I need someone senior", "connect me to a person"):
            with self.subTest(text=text):
                self.assertEqual(before_reply([], text), Handoff("ask_contact", "customer_request"))

    def test_ordinary_messages_are_left_to_the_model(self):
        for text in ("How long does shipping take?", "Is it safe for human consumption?", "yes", "How do I file a complaint?"):
            with self.subTest(text=text):
                self.assertIsNone(before_reply([], text))

    def test_yes_to_the_offer_counts_as_asking(self):
        offered = [bot(DONT_KNOW_OFFER)]
        self.assertEqual(before_reply(offered, "Yes, please!").action, "ask_contact")
        self.assertIsNone(before_reply(offered, "yes but first, what is the minimum order?"))
        self.assertIsNone(before_reply(offered, "no thanks"))

    def test_answering_with_a_contact_opens_the_ticket(self):
        asked = [user("a manager please"), bot(ASK_REPLY)]
        for text, contact in (("ana@example.com", "ana@example.com"), ("It's Ana@Example.com.", "Ana@Example.com"),
                              ("call +237 699 123 456 after 5", "+237 699 123 456")):
            with self.subTest(text=text):
                self.assertEqual(before_reply(asked, text), Handoff("open_ticket", "customer_request", contact))

    def test_things_that_are_not_a_contact(self):
        asked = [bot(ASK_REPLY)]
        for text in ("Where is SHP-48213?", "I ordered on 2026-12-28", "container MSKU1234567", "actually, how much is rice?"):
            with self.subTest(text=text):
                self.assertIsNone(before_reply(asked, text))  # changed their mind: a normal answer

    def test_insisting_without_a_contact_still_opens_the_ticket(self):
        self.assertEqual(before_reply([bot(ASK_REPLY)], "no, just get me a human"),
                         Handoff("open_ticket", "customer_request", ""))

    def test_an_email_given_earlier_is_not_asked_for_again(self):
        self.assertEqual(before_reply([user("I'm bo@example.com"), bot("Hi Bo")], "I want a manager"),
                         Handoff("open_ticket", "customer_request", "bo@example.com"))
        # ... but only if the customer wrote it
        self.assertEqual(before_reply([bot("Write to sales@example.com")], "I want a manager").action, "ask_contact")

    def test_two_misses_in_a_row(self):
        miss = [user("a tour?"), bot(DONT_KNOW_OFFER)]
        self.assertIsNone(after_reply([], DONT_KNOW_OFFER))
        self.assertEqual(after_reply(miss, DONT_KNOW_OFFER), Handoff("ask_contact", "cannot_answer"))
        self.assertIsNone(after_reply(miss, "Rice is in 25 kg bags [1]."))
        self.assertIsNone(after_reply(miss + [user("rice?"), bot("25 kg bags [1].")], DONT_KNOW_OFFER))

    def test_misses_never_ask_twice_or_open_a_ticket_nobody_wanted(self):
        ignored = [bot(SECOND_MISS_REPLY)]  # asked, and the customer asked something else instead
        self.assertIsNone(after_reply(ignored, DONT_KNOW_OFFER))


class QuoteContactTest(unittest.TestCase):
    """A contact for a quote must not open a ticket. The model asks for it, in its own words."""

    def test_chat(self):
        history = [user("200 cartons to Nigeria, CIF"), bot(f"For the quote: {ASK_CONTACT}")]
        self.assertIsNone(before_reply(history, "ana@example.com"))
        self.assertEqual(before_reply(history, "I want a manager").action, "ask_contact")

    def test_a_call(self):
        def rule(*turns):
            return before_voice_reply(*voice_turns(said(*turns)))

        ask = "a: What's the best phone number for the quote?"
        confirm = "a: A quote for 200 cartons to Nigeria, sent to 6 9 9, 1 2 3, 4 5 6. Shall I send it?"
        self.assertIsNone(rule("u: a quote please", ask, "u: 699 123 456"))
        self.assertIsNone(rule("u: a quote please", ask, "u: 699 123 456", confirm, "u: yes"))
        # Also when we asked for a number to hand the caller over, earlier in the call
        earlier = ("u: I want a manager", "a: " + VOICE_ASK_REPLY, "u: no, just a quote")
        self.assertIsNone(rule(*earlier, ask, "u: 699 123 456"))
        for answer in ("yes", "no"):
            self.assertIsNone(rule(*earlier, ask, "u: 699 123 456", confirm, f"u: {answer}"))
        # A person is still a person
        self.assertEqual(rule("u: a quote please", ask, "u: I want a manager").action, "ask_contact")

    def test_our_own_question_still_counts_when_the_reply_mentions_a_quote(self):
        history, message = voice_turns(said(
            "u: how long is a quote valid", f"a: I don't know how long a quote is valid. {VOICE_SECOND_MISS}",
            "u: 699 123 456"))
        self.assertEqual(before_voice_reply(history, message).action, "read_back")


class OpenTicketTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store, self.backend, self.turn = MemoryActionStore(), RecordingBackend(), 0
        self.now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)

    async def open(self, contact="", words=("I want a manager",), customer=CUSTOMER):
        self.turn += 1
        runner = ActionRunner(self.backend, self.store, tools_for("fmcg"), turn_id=f"t{self.turn}",
                              now=lambda: self.now, customer_words=list(words) + [contact])
        return await open_ticket(runner, customer, Handoff("open_ticket", "customer_request", contact))

    async def test_ticket_has_the_contact_and_the_customers_words(self):
        reply, ok = await self.open("ana@example.com", ["old", "x", "Pallet broke", "I want a manager"])
        self.assertTrue(ok)
        self.assertRegex(reply, r"reference is T-[0-9A-F]{6}")
        args = self.backend.calls[0][1]
        self.assertEqual((args["reason"], args["contact"]), ("customer_request", "ana@example.com"))
        self.assertIn("Pallet broke", args["summary"])
        self.assertNotIn("old", args["summary"])  # the last few messages, not the whole history

    async def test_summary_is_about_the_problem_not_the_phone_number(self):
        await self.open("", ["My pallet arrived wet", "can I visit", "six nine nine, one two three, four five six",
                             "no, it's 669 123 456", "yeah that's right", "ana@example.com", "yes please", "No refund yet, why?"])
        self.assertEqual(self.backend.calls[0][1]["summary"],
                         "Last messages: My pallet arrived wet / can I visit / No refund yet, why?")
        await self.open("ana@example.com", ["699 123 456"])  # nothing else was said: better than nothing
        self.assertIn("699 123 456", self.backend.calls[1][1]["summary"])

    async def test_long_messages_fit_the_summary_limit(self):
        await self.open("", ["x" * 1900, "y" * 1900])
        parse_tool_call("escalate_to_human", json.dumps(self.backend.calls[0][1]), "fmcg")

    async def test_no_contact_is_said_plainly(self):
        self.assertIn("no contact details", (await self.open())[0])

    async def test_second_request_within_two_hours_gets_the_same_ticket(self):
        first, _ = await self.open("ana@example.com")
        ref = re.search(r"T-[0-9A-F]{6}", first).group()
        again, ok = await self.open()
        self.assertTrue(ok)
        self.assertIn(ref, again)
        self.assertIn("already", again)
        self.assertEqual(len(self.backend.calls), 1)
        self.assertNotIn(ref, (await self.open(customer="c_" + "B" * 22))[0])  # never another customer's
        self.now += timedelta(hours=2, minutes=1)
        await self.open("ana@example.com")
        self.assertEqual(len(self.backend.calls), 3)

    async def test_a_contact_given_later_opens_a_useful_ticket(self):
        await self.open()
        await self.open("ana@example.com")
        self.assertEqual(len(self.backend.calls), 2)

    async def test_failures_are_told_honestly(self):
        self.backend.result = {"error": "x", "reference": "T-ABC123"}  # may or may not have arrived
        reply, ok = await self.open()
        self.assertFalse(ok)
        self.assertIn("T-ABC123", reply)
        self.assertIn("couldn't confirm", reply)
        self.backend.result = {"error": "x"}  # never sent
        reply, ok = await self.open()
        self.assertFalse(ok)
        self.assertIn("couldn't reach our team", reply)
        self.store.find_recent_done = None  # database broken
        self.assertIn("couldn't reach our team", (await self.open())[0])


def said(*turns):
    """"u: hello", "a: hi" -> a Retell transcript."""
    return [{"role": {"u": "user", "a": "agent"}[t[0]], "content": t[3:]} for t in turns]


class VoiceRuleTest(unittest.TestCase):
    ASK = "a: " + VOICE_ASK_REPLY

    def rule(self, *turns, known=()):
        return before_voice_reply(*voice_turns(said(*turns)), known_words=known)

    def test_split_speech_is_joined(self):
        history, message = voice_turns(said("a: hello", "u: I want", "u: a manager"))
        self.assertEqual((history, message), ([bot("hello")], "I want a manager"))
        self.assertEqual(voice_turns(said("u: hi", "a: hello"))[1], "")  # the caller said nothing new

    def test_number_formats(self):
        for text, number in (("it's 699 123 456", "699123456"), ("six nine nine, one two three, four five six", "699123456"),
                             ("plus 237 double six nine 123 456", "+237669123456"), ("6, 9, 9, 1, 2, 3, oh, 5, 6.", "699123056"),
                             ("my order is SHP-48213", ""), ("200 cartons", ""), ("one question", "")):
            with self.subTest(text=text):
                self.assertEqual(spoken_number(text), number)

    def test_asks_for_a_number_then_reads_it_back_then_opens_the_ticket(self):
        self.assertEqual(self.rule("u: I want a manager"), Handoff("ask_contact", "customer_request"))
        step = self.rule("u: I want a manager", self.ASK, "u: 699 123 456")
        self.assertEqual(step, Handoff("read_back", "customer_request", "699123456"))
        self.assertEqual(read_back("699123456"), "I have 6 9 9, 1 2 3, 4 5 6. Is that right?")
        heard = ("u: I want a manager", self.ASK, "u: 699 123 456", "a: " + read_back("699123456"))
        for yes in ("u: yes", "u: Yeah, that's right.", "u: correct"):
            self.assertEqual(self.rule(*heard, yes), Handoff("open_ticket", "customer_request", "699123456"))

    def test_a_wrong_number_is_corrected(self):
        heard = ("u: a manager", self.ASK, "u: 699 123 456", "a: " + read_back("699123456"))
        self.assertEqual(self.rule(*heard, "u: no, it's 699 123 457"), Handoff("read_back", "customer_request", "699123457"))
        self.assertEqual(self.rule(*heard, "u: no").action, "ask_contact")
        # Wrong twice: send the ticket without a number instead of asking forever
        again = heard + ("u: no", self.ASK, "u: 699 123 400", "a: " + read_back("699123400"), "u: no, that's wrong")
        self.assertEqual(self.rule(*again), Handoff("open_ticket", "customer_request", ""))

    def test_yes_before_hearing_the_whole_number_is_not_a_confirmation(self):
        self.assertEqual(self.rule("u: a manager", self.ASK, "u: 699 123 456", "a: I have 6 9 9,", "u: yes"),
                         Handoff("read_back", "customer_request", "699123456"))

    def test_other_speech_goes_to_the_model(self):
        self.assertIsNone(self.rule("u: a manager", self.ASK, "u: actually, do you sell rice?"))
        self.assertIsNone(self.rule("u: how long is shipping?"))
        self.assertIsNone(self.rule("u: 699 123 456"))  # nobody asked for a number
        self.assertIsNone(self.rule("u: a manager", self.ASK))  # the caller hasn't answered yet

    def test_insisting_without_a_number(self):
        self.assertEqual(self.rule("u: a manager", self.ASK, "u: just get me a human"),
                         Handoff("open_ticket", "customer_request", ""))

    def test_email_typed_in_chat_is_used(self):
        self.assertEqual(self.rule("u: I want a manager", known=["hi", "I'm ana@example.com"]),
                         Handoff("open_ticket", "customer_request", "ana@example.com"))

    def test_yes_to_the_offer(self):
        self.assertEqual(self.rule("u: a tour?", "a: " + DONT_KNOW_OFFER, "u: yes please").action, "ask_contact")
        # After a second miss the offer and the question come together: "yes" still needs a number
        both = f"a: {DONT_KNOW_OFFER} {VOICE_SECOND_MISS}"
        self.assertEqual(self.rule("u: a tour?", both, "u: yes").action, "ask_contact")
        self.assertEqual(self.rule("u: a tour?", both, "u: 699 123 456"), Handoff("read_back", "cannot_answer", "699123456"))


if __name__ == "__main__":
    unittest.main()
