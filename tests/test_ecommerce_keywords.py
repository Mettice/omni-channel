"""
Ecommerce keyword patterns: casual messages must not fire webhooks,
clear requests must. Offline; semantic detection is switched off.

These are regression guards for the tuned keyword list. The eval
(evals/intent_eval.py --keyword-only) is the real measurement.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell import config, embeddings  # noqa: E402


class EcommerceKeywordTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig = (config.DOMAIN, embeddings.detect_intent_semantic)
        config.DOMAIN = "ecommerce"

        async def no_semantic(message, domain=None):
            return None

        embeddings.detect_intent_semantic = no_semantic

    def tearDown(self):
        config.DOMAIN, embeddings.detect_intent_semantic = self._orig

    async def intents(self, text):
        return {i for i, _, _ in await embeddings.detect_intents_hybrid(text, "ecommerce")}

    async def test_casual_messages_fire_nothing(self):
        for text in [
            "My manager recommended your shop",
            "Is the human hair wig in stock?",
            "Is shipping free on orders over $50?",
            "I don't want the newsletter emails",
        ]:
            with self.subTest(text=text):
                self.assertEqual(await self.intents(text), set())

    async def test_clear_requests_still_fire(self):
        cases = {
            "Can a human help me please": {"escalate"},
            "Put your manager on the line": {"escalate"},
            "I'd like to escalate this issue": {"escalate"},
            "I want to file a complaint": {"escalate"},
            "Where is my order?": {"order_status"},
            "I want a refund": {"return"},
            "Cancel my order": {"cancel"},
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(await self.intents(text), expected)


if __name__ == "__main__":
    unittest.main()
