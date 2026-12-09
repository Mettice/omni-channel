"""
Intent centroids are cached only when every intent was embedded.

Bug: a failed (or partly failed) embeddings call was cached forever,
so one API hiccup disabled some or all semantic intents until restart.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from retell import embeddings  # noqa: E402

DOMAIN = "ecommerce"
ALL_INTENTS = set(embeddings.INTENT_EXAMPLES[DOMAIN])


class IntentEmbeddingCacheTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig = embeddings.get_embeddings_batch
        self.calls = 0
        self.fail_calls = set()  # 1-based call numbers that should fail

        async def fake_batch(texts):
            self.calls += 1
            if self.calls in self.fail_calls:
                return None  # what the real function returns on API errors
            return [[1.0, 0.0] for _ in texts]

        embeddings.get_embeddings_batch = fake_batch
        embeddings._intent_embeddings_cache.clear()

    def tearDown(self):
        embeddings.get_embeddings_batch = self._orig
        embeddings._intent_embeddings_cache.clear()

    async def test_total_failure_is_retried(self):
        self.fail_calls = set(range(1, len(ALL_INTENTS) + 1))  # whole first pass fails
        first = await embeddings.compute_intent_embeddings(DOMAIN)
        self.assertEqual(first, {})

        second = await embeddings.compute_intent_embeddings(DOMAIN)
        self.assertEqual(set(second), ALL_INTENTS)

    async def test_partial_failure_is_retried(self):
        self.fail_calls = {1}  # only the first intent fails
        first = await embeddings.compute_intent_embeddings(DOMAIN)
        self.assertEqual(len(first), len(ALL_INTENTS) - 1)

        second = await embeddings.compute_intent_embeddings(DOMAIN)
        self.assertEqual(set(second), ALL_INTENTS)

    async def test_full_success_is_cached(self):
        await embeddings.compute_intent_embeddings(DOMAIN)
        calls_after_first = self.calls
        await embeddings.compute_intent_embeddings(DOMAIN)
        self.assertEqual(self.calls, calls_after_first)  # no new API calls


if __name__ == "__main__":
    unittest.main()
