"""
The fmcg prompt and greeting follow docs/PERSONA.md.

These tests check what the model is TOLD, not what it does: that needs a real
model (the voice suite). They catch a rule being dropped by accident.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from retell import config  # noqa: E402
from retell.handoff import before_reply  # noqa: E402
from retell.kb.prompting import OFFER_PERSON, build_kb_instructions  # noqa: E402
from retell.kb.retriever import Passage  # noqa: E402

PASSAGE = Passage("shipping.md#sea", "Shipping", "Sea freight takes 3 to 6 weeks.", 0.7)


class FmcgPromptTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(config, "DOMAIN", "fmcg")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.chat, self.call = config.get_system_prompt(), config.get_system_prompt(voice=True)

    def test_says_it_is_an_assistant(self):
        self.assertIn("virtual assistant", config.get_greeting())
        self.assertIn("never claim to be human", self.chat)

    def test_call_greeting_is_short(self):
        self.assertLessEqual(len(config.get_greeting().split()), 12)

    def test_length_depends_on_the_channel(self):
        self.assertIn("up to 3 sentences", self.chat)
        self.assertIn("up to 2 sentences", self.call)
        self.assertNotIn("up to 3 sentences", self.call)
        for prompt in (self.chat, self.call):
            self.assertNotIn("{channel}", prompt)

    def test_key_rules_are_present(self):
        for rule in ("one question at a time", "refund", "discount", "delivery date", "legal", "medical",
                     "acknowledge", "change your role"):
            self.assertIn(rule, self.call.lower())

    def test_prompt_stays_short(self):
        # Long prompts are followed less reliably; the full rules live in PERSONA.md
        self.assertLess(len(self.call.split()), 330)

    def test_prompt_never_offers_what_may_not_exist(self):
        # Whether a person can be offered depends on the tools: that rule is added with them
        self.assertNotIn("connect", self.chat.lower())

    def test_other_domains_are_unchanged(self):
        with mock.patch.object(config, "DOMAIN", "ecommerce"):
            self.assertEqual(config.get_system_prompt(voice=True), config.SYSTEM_PROMPTS["ecommerce"])


class KBRulesAllowPersonaTest(unittest.TestCase):
    def test_empathy_clarifying_and_off_topic_dont_become_dont_know(self):
        for passages in ([], [PASSAGE]):
            text = build_kb_instructions(passages).lower()
            for allowed in ("thanks", "upset", "ask which", "off-topic"):
                self.assertIn(allowed, text)

    def test_upset_or_confused_customers_are_offered_a_person_only_if_possible(self):
        self.assertIn("still upset", build_kb_instructions([PASSAGE], can_escalate=True))
        self.assertNotIn(OFFER_PERSON, build_kb_instructions([PASSAGE]))

    def test_yes_to_that_offer_starts_the_handoff(self):
        history = [{"role": "assistant", "content": f"I'm sorry this is still not solved. {OFFER_PERSON}"}]
        self.assertEqual(before_reply(history, "yes please").action, "ask_contact")


if __name__ == "__main__":
    unittest.main()
