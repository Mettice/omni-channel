"""
Silence, "say that again" and "that's all, bye" on a call (design 6, step 4).

Hanging up on someone who wasn't finished is the worst mistake here, so most
of these tests are about when NOT to end the call.

Run: python -m unittest discover -s tests
"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from retell.dialogue import (  # noqa: E402
    CHECK_IN, VOICE_FILLER, asks_to_repeat, checked_in, for_rules, last_heard, only_says_here, wants_to_end)
from retell.handoff import VOICE_ASK_REPLY, before_voice_reply, read_back  # noqa: E402

FACT = "Sea freight to Lagos takes 3 to 4 weeks."
ANYTHING_ELSE = f"{FACT} Is there anything else?"
OFFER = "I don't know that one. Would you like me to connect you to a person?"
SEND_IT = "That's 200 cartons to Nigeria. Shall I send it?"


def turns(*texts):
    """Alternating turns, the caller first."""
    return [{"role": "assistant" if i % 2 else "user", "content": t} for i, t in enumerate(texts)]


class EndingTest(unittest.TestCase):
    def check(self, expected, last, *messages):
        for message in messages:
            with self.subTest(last=last, message=message):
                self.assertEqual(wants_to_end(message, last), expected)

    def test_a_clear_goodbye_ends_the_call(self):
        self.check(True, FACT, "Goodbye.", "bye bye", "ok thanks, bye", "No, that's all.", "That's all, thank you very much.",
                   "that'll be all", "nothing else, thanks", "Great, that's everything. Have a nice day!",
                   "Okay, that's all I needed, thanks", "no I think that's all", "alright, bye now", "no that's fine, thank you, bye")

    def test_anything_else_can_be_answered_with_no(self):
        self.check(True, ANYTHING_ELSE, "No.", "no thanks", "Nope, I'm good", "that's it", "no, bye")
        self.check(True, "Anything else I can help with?", "no thank you")

    def test_a_goodbye_inside_a_request_does_not(self):
        self.check(False, FACT, "Goodbye to my old supplier, I want a quote", "that's all wrong", "that's all right",
                   "bye, actually one more question", "bye the way, how long is it",
                   "nothing else matters, cancel it", "that's all I needed to know about sea, and by air?", "is that all", "I said goodbye to them")

    def test_polite_words_alone_do_not(self):
        self.check(False, FACT, "", "no", "thanks", "ok great", "that's it", "thank you so much")

    def test_that_is_all_can_answer_our_question_instead(self):
        self.check(False, "Which products would you like?", "that's all", "no, that's all")
        self.check(False, "Would you like to add anything else?", "no", "no, that's all")

    def test_a_yes_with_a_goodbye_is_not_lost(self):
        """Hanging up here would silently drop the quote."""
        self.check(False, SEND_IT, "yes, bye", "ok thanks, bye", "yes please, that's all, goodbye")
        self.check(True, SEND_IT, "no thanks, bye", "goodbye")

    def test_no_to_the_offer_of_a_person_is_not_goodbye(self):
        self.check(False, OFFER, "no", "no thanks", "yes please, bye")
        self.check(True, OFFER, "no, that's all", "no thanks, bye")

    def test_the_check_in_is_not_the_open_question(self):
        self.check(True, f"{FACT} {CHECK_IN}", "that's all, thanks")
        self.check(False, f"{SEND_IT} {CHECK_IN}", "yes, bye")

    def test_long_input_is_fast(self):
        started = time.perf_counter()
        for text in ("bye " * 400 + "x", "that's all right " * 100, "ok thanks " * 200 + "x", "say that again " * 120 + "x"):
            wants_to_end(text, FACT)
            asks_to_repeat(text)
        self.assertLess(time.perf_counter() - started, 0.5)


class RepeatTest(unittest.TestCase):
    def test_asking_to_hear_it_again(self):
        for message in ("Can you repeat that?", "Sorry, could you say that again please?", "pardon", "Sorry?",
                        "what did you say", "I didn't catch that.", "come again?", "say it one more time",
                        "one more time please", "I can't hear you"):
            with self.subTest(message=message):
                self.assertTrue(asks_to_repeat(message))

    def test_other_requests_go_to_the_model(self):
        for message in ("", "I don't understand", "can you repeat my order from last month", "please",
                        "sorry, I meant 300", "can you repeat the phone number", "what is CIF", "again"):
            with self.subTest(message=message):
                self.assertFalse(asks_to_repeat(message))

    def test_the_last_reply_without_the_check_in(self):
        self.assertEqual(last_heard(turns("hi", f"{FACT} {CHECK_IN}"), FACT), FACT)

    def test_a_reply_cut_off_by_the_caller_is_said_in_full(self):
        self.assertEqual(last_heard(turns("hi", "Sea freight to"), FACT), FACT)
        self.assertEqual(last_heard(turns("hi", f"{VOICE_FILLER} Sea freight"), FACT), FACT)

    def test_a_reference_that_was_spelled_out_still_matches(self):
        text = "Your reference is T-3F9A21."
        self.assertEqual(last_heard(turns("hi", "Your reference is T, 3, F, 9,"), text), text)

    def test_a_reply_cut_off_inside_a_date_still_matches(self):
        text = "It arrives on 2026-12-28, in Lagos."
        self.assertEqual(last_heard(turns("hi", "It arrives on 28 Dec"), text), text)

    def test_a_newer_reply_the_caller_never_heard_is_not_used(self):
        self.assertEqual(last_heard(turns("hi", FACT), "Something else entirely."), FACT)

    def test_nothing_said_yet(self):
        self.assertEqual(last_heard([], "Never heard."), "")


class SilenceTest(unittest.TestCase):
    def test_checked_in_only_if_it_was_the_last_thing_said(self):
        self.assertTrue(checked_in(turns("hi", f"{FACT} {CHECK_IN}")))
        self.assertFalse(checked_in(turns("hi", FACT)))
        self.assertFalse(checked_in(turns("hi", CHECK_IN, "yes", FACT)))
        self.assertFalse(checked_in([]))

    def test_only_says_here(self):
        for message in ("Yes, I'm here.", "I'm still here", "yeah I am here sorry"):
            self.assertTrue(only_says_here(message), message)
        for message in ("yes", "I'm here, and that's right", "the goods are here"):
            self.assertFalse(only_says_here(message), message)


class RulesSkipTheSideTalkTest(unittest.TestCase):
    """The handoff rules look at the last question; check-ins and repeats must not hide it."""

    def after(self, *texts, says):
        return before_voice_reply(for_rules(turns(*texts)), says)

    def test_yes_confirms_the_number(self):
        back = read_back("699123456")
        for heard in ([f"{back} {CHECK_IN}"], [back, "can you repeat that", back], ["I have 6 9", "pardon?", back]):
            with self.subTest(heard=heard):
                result = self.after("a manager", VOICE_ASK_REPLY, "699 123 456", *heard, says="yes")
                self.assertEqual((result.action, result.contact), ("open_ticket", "699123456"))

    def test_a_repeated_question_is_asked_once(self):
        result = self.after("a manager", VOICE_ASK_REPLY, "say that again", VOICE_ASK_REPLY, says="yes")
        self.assertEqual(result.action, "ask_contact")  # asked twice would open a ticket without a number


if __name__ == "__main__":
    unittest.main()
