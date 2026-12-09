"""
fmcg escalate keywords: a casual mention of a manager or "human resources"
must not page a human; real requests must. Offline; semantic is off
(fmcg has no semantic examples anyway).

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell import config, embeddings  # noqa: E402


class FmcgEscalateKeywordTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig = (config.DOMAIN, embeddings.detect_intent_semantic)
        config.DOMAIN = "fmcg"

        async def no_semantic(message, domain=None):
            return None

        embeddings.detect_intent_semantic = no_semantic

    def tearDown(self):
        config.DOMAIN, embeddings.detect_intent_semantic = self._orig

    async def escalates(self, text):
        found = await embeddings.detect_intents_hybrid(text, "fmcg")
        return any(name == "escalate" for name, _, _ in found)

    async def test_casual_mentions_do_not_escalate(self):
        for text in [
            "My manager told me to check out your company",
            "Is the human resources team hiring?",
        ]:
            with self.subTest(text=text):
                self.assertFalse(await self.escalates(text))

    async def test_real_requests_escalate(self):
        for text in [
            "I want to speak to a manager right away",
            "Get me a human",
            "Please put me through to your supervisor",
            "I have a complaint about the last invoice",
            "I'd like to escalate this",
        ]:
            with self.subTest(text=text):
                self.assertTrue(await self.escalates(text))


if __name__ == "__main__":
    unittest.main()
