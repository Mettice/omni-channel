"""
Semantic intent detection must only use the active domain's own examples.

Bug: a domain without embedding examples (e.g. the default, fmcg) silently
borrowed the "generic" examples, so it could fire generic webhook paths.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell import embeddings  # noqa: E402


class SemanticDomainTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.batch_calls = 0
        self._orig = (embeddings.get_embeddings_batch, embeddings.get_embedding)

        # Every text maps to the same vector, so cosine similarity is 1.0:
        # any intent the detector considers will match.
        async def fake_batch(texts):
            self.batch_calls += 1
            return [[1.0, 0.0] for _ in texts]

        async def fake_one(text):
            return [1.0, 0.0]

        embeddings.get_embeddings_batch = fake_batch
        embeddings.get_embedding = fake_one
        embeddings._intent_embeddings_cache.clear()

    def tearDown(self):
        embeddings.get_embeddings_batch, embeddings.get_embedding = self._orig
        embeddings._intent_embeddings_cache.clear()

    async def test_domain_without_examples_detects_nothing_semantically(self):
        self.assertNotIn("fmcg", embeddings.INTENT_EXAMPLES)  # precondition

        result = await embeddings.detect_intent_semantic("book a meeting", domain="fmcg")

        self.assertIsNone(result)
        self.assertEqual(self.batch_calls, 0)  # no wasted embedding calls

    async def test_domain_with_examples_still_detects(self):
        result = await embeddings.detect_intent_semantic("I want my money", domain="igaming")

        self.assertIsNotNone(result)
        intent, _, webhook = result
        self.assertIn(intent, embeddings.INTENT_EXAMPLES["igaming"])
        self.assertEqual(webhook, embeddings.INTENT_EXAMPLES["igaming"][intent]["webhook"])


if __name__ == "__main__":
    unittest.main()
