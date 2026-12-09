"""
Keywords match at the START of a word, not anywhere inside one.

"ship" should match "shipping" and "shipment", but not "relationship".
Plurals and other endings still match ("oil" -> "oils").

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell import config, embeddings  # noqa: E402


class WordStartMatchingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig = (config.DOMAIN, embeddings.detect_intent_semantic)
        config.DOMAIN = "fmcg"

        async def no_semantic(message, domain=None):
            return None

        embeddings.detect_intent_semantic = no_semantic

    def tearDown(self):
        config.DOMAIN, embeddings.detect_intent_semantic = self._orig

    async def intents(self, text):
        return {i for i, _, _ in await embeddings.detect_intents_hybrid(text, "fmcg")}

    async def test_keyword_inside_a_word_does_not_match(self):
        cases = {
            "We value our relationship with you": "shipping_info",       # ship
            "We're a family business from the Netherlands": "shipping_info",  # land
            "Is the soil on your farms organic?": "product_inquiry",     # oil
        }
        for text, intent in cases.items():
            with self.subTest(text=text):
                self.assertNotIn(intent, await self.intents(text))

    async def test_keyword_at_word_start_still_matches(self):
        cases = {
            "Do you ship to Nigeria?": "shipping_info",
            "When is the next shipment?": "shipping_info",               # ship + ment
            "What cooking oils do you supply?": "product_inquiry",       # oil + s
            "Which detergents are in your catalogue?": "product_inquiry",  # plural
            "Is there a distributor application form?": "distributor_inquiry",
        }
        for text, intent in cases.items():
            with self.subTest(text=text):
                self.assertIn(intent, await self.intents(text))


if __name__ == "__main__":
    unittest.main()
