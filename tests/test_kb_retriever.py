"""
Retriever (design 3, step 4): embed the query, fetch top-k from the store,
and apply the "don't know" gate (min_similarity). Plus the in-memory store
used by the eval, which must rank exactly like pgvector's cosine search.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from retell.kb.embedder import FakeEmbedder  # noqa: E402
from retell.kb.ingest import ingest  # noqa: E402
from retell.kb.retriever import Retriever, build_search_query  # noqa: E402
from retell.kb.store import MemoryKBStore  # noqa: E402

REAL_KB = os.path.join(os.path.dirname(__file__), "..", "docs", "kb", "fmcg")


class MemoryStoreTest(unittest.IsolatedAsyncioTestCase):
    async def test_match_orders_by_similarity_and_scopes_model(self):
        store = MemoryKBStore()
        store.upsert([
            {"domain": "d", "embedding_model": "m", "source": "a", "title": "A", "content": "a",
             "content_hash": "1", "chunk_index": 0, "embedding": [1.0, 0.0]},
            {"domain": "d", "embedding_model": "m", "source": "b", "title": "B", "content": "b",
             "content_hash": "2", "chunk_index": 1, "embedding": [0.6, 0.8]},
            {"domain": "d", "embedding_model": "other", "source": "c", "title": "C", "content": "c",
             "content_hash": "3", "chunk_index": 2, "embedding": [1.0, 0.0]},
        ])
        rows = store.match([1.0, 0.0], "d", "m", k=4)
        self.assertEqual([r["source"] for r in rows], ["a", "b"])
        self.assertAlmostEqual(rows[1]["similarity"], 0.6)
        self.assertEqual(store.match([1.0, 0.0], "d", "m", k=1)[0]["source"], "a")


class RetrieverTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.embedder = FakeEmbedder()
        self.store = MemoryKBStore()
        await ingest("fmcg", REAL_KB, self.embedder, self.store)

    async def test_search_returns_k_passages_best_first(self):
        r = Retriever(self.embedder, self.store, "fmcg", k=4)
        passages = await r.search("sunflower oil jerrycans")
        self.assertEqual(len(passages), 4)
        self.assertEqual(passages[0].source, "products.md#cooking-oils")
        scores = [p.similarity for p in passages]
        self.assertEqual(scores, sorted(scores, reverse=True))

    async def test_gate_drops_weak_passages_and_marks_ungrounded(self):
        strict = Retriever(self.embedder, self.store, "fmcg", min_similarity=0.99)
        result = await strict.retrieve("sunflower oil jerrycans")
        self.assertFalse(result.grounded)
        self.assertEqual(result.passages, [])
        self.assertGreater(result.best, 0)  # best score is still reported, for logs and evals

    async def test_gate_keeps_strong_passages(self):
        r = Retriever(self.embedder, self.store, "fmcg", min_similarity=0.1)
        result = await r.retrieve("sunflower oil jerrycans")
        self.assertTrue(result.grounded)
        self.assertTrue(all(p.similarity >= 0.1 for p in result.passages))

    async def test_other_domain_finds_nothing(self):
        result = await Retriever(self.embedder, self.store, "ecommerce").retrieve("sunflower oil")
        self.assertEqual((result.passages, result.best, result.grounded), ([], 0.0, False))


class SearchQueryTest(unittest.TestCase):
    def test_plain_message(self):
        self.assertEqual(build_search_query("How long to Lagos?"), "How long to Lagos?")

    def test_follow_up_includes_previous_user_message(self):
        q = build_search_query("How many weeks?", previous_user_message="Ship a container to Dubai")
        self.assertEqual(q, "Ship a container to Dubai\nHow many weeks?")


if __name__ == "__main__":
    unittest.main()
