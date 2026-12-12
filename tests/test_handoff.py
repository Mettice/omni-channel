"""
Handing off to a person (design 5, step 1).

- The bot only offers a person when it can really create a ticket.
- A ticket carries a way to reach the customer, taken from the customer's own
  words: the model can't invent an email address.

No network, no keys.

Run: python -m unittest discover -s tests
"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell.handoff import contact_error  # noqa: E402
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


class RunnerContactTest(unittest.IsolatedAsyncioTestCase):
    async def test_refused_contact_creates_no_ticket(self):
        store = MemoryActionStore()
        runner = ActionRunner(DemoBackend(), store, tools_for("fmcg"), turn_id="t1", customer_words=["a manager please"])
        self.assertIn("error", await runner.run("escalate_to_human", ticket("made@up.com"), CUSTOMER, "k"))
        self.assertEqual(store.rows, {})
        self.assertEqual((await runner.run("escalate_to_human", ticket(""), CUSTOMER, "k"))["status"], "escalated")


if __name__ == "__main__":
    unittest.main()
