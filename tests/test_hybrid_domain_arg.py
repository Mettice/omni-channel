"""
detect_intents_hybrid must use the keyword patterns of the domain it is
given, not the global DOMAIN.

Bug: semantic detection used the `domain` argument, but keyword matching
read config.DOMAIN, so one call could mix two domains' intents.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell import config, embeddings  # noqa: E402


class HybridDomainArgTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig = (config.DOMAIN, embeddings.detect_intent_semantic)
        config.DOMAIN = "fmcg"  # global says fmcg...

        async def no_semantic(message, domain=None):
            return None

        embeddings.detect_intent_semantic = no_semantic

    def tearDown(self):
        config.DOMAIN, embeddings.detect_intent_semantic = self._orig

    async def intents(self, text, domain):
        return {i for i, _, _ in await embeddings.detect_intents_hybrid(text, domain)}

    async def test_explicit_domain_wins_over_global(self):
        # ...but we ask for ecommerce: "cancel" is an ecommerce intent, not an fmcg one
        self.assertEqual(await self.intents("Cancel my order", "ecommerce"), {"cancel"})

    async def test_other_direction(self):
        config.DOMAIN = "ecommerce"
        self.assertEqual(await self.intents("How can I become a distributor?", "fmcg"),
                         {"distributor_inquiry"})

    async def test_no_domain_uses_configured_default(self):
        # Default comes from embeddings.DOMAIN (read from env at import time)
        orig = embeddings.DOMAIN
        try:
            embeddings.DOMAIN = "ecommerce"
            self.assertEqual(await self.intents("Cancel my order", None), {"cancel"})
        finally:
            embeddings.DOMAIN = orig


if __name__ == "__main__":
    unittest.main()
