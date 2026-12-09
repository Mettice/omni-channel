"""
Swappable embedders (design 3, step 2): fake (tests), local (fastembed,
offline), OpenAI (production, shortened to 384 dims).

The local-model tests run only when the model is already downloaded, so
the suite stays offline. Download once with: python scripts/download_kb_model.py

Run: python -m unittest discover -s tests
"""
import json
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import httpx  # noqa: E402

from retell.kb import embedder as emb  # noqa: E402


def norm(v):
    return math.sqrt(sum(x * x for x in v))


def dot(a, b):
    return sum(x * y for x, y in zip(a, b))


class FakeEmbedderTest(unittest.IsolatedAsyncioTestCase):
    async def test_shape_determinism_and_unit_length(self):
        e = emb.FakeEmbedder()
        a, b = await e.embed_documents(["sea freight to Lagos", "sea freight to Lagos"])
        self.assertEqual(len(a), emb.DIM)
        self.assertEqual(a, b)
        self.assertAlmostEqual(norm(a), 1.0, places=6)

    async def test_shared_words_score_higher(self):
        e = emb.FakeEmbedder()
        q = await e.embed_query("how long is sea freight")
        near, far = await e.embed_documents(["sea freight takes 3 weeks", "we accept bank transfer"])
        self.assertGreater(dot(q, near), dot(q, far))

    def test_name_identifies_the_model(self):
        self.assertTrue(emb.FakeEmbedder().name.startswith("fake:"))


class OpenAIEmbedderTest(unittest.IsolatedAsyncioTestCase):
    def make(self, handler, batch_size=100):
        self.requests = []

        def record(request):
            body = json.loads(request.content)
            self.requests.append(body)
            return handler(request, body)

        client = httpx.AsyncClient(transport=httpx.MockTransport(record))
        return emb.OpenAIEmbedder(api_key="sk-test", client=client, batch_size=batch_size)

    @staticmethod
    def ok(request, body):
        # Return items in reverse order to prove we sort by "index"
        data = [{"index": i, "embedding": [float(i + 1)] + [0.0] * (emb.DIM - 1)}
                for i in range(len(body["input"]))]
        return httpx.Response(200, json={"data": list(reversed(data))})

    async def test_requests_384_dims_and_model(self):
        e = self.make(self.ok)
        await e.embed_documents(["a", "b"])
        self.assertEqual(self.requests[0]["model"], "text-embedding-3-small")
        self.assertEqual(self.requests[0]["dimensions"], emb.DIM)
        self.assertEqual(self.requests[0]["input"], ["a", "b"])

    async def test_keeps_input_order_and_normalizes(self):
        vecs = await self.make(self.ok).embed_documents(["a", "b", "c"])
        self.assertEqual([round(v[0], 6) for v in vecs], [1.0, 1.0, 1.0])  # each unit length
        self.assertEqual(len(vecs), 3)

    async def test_batches_large_inputs(self):
        e = self.make(self.ok, batch_size=2)
        vecs = await e.embed_documents(["a", "b", "c", "d", "e"])
        self.assertEqual([len(r["input"]) for r in self.requests], [2, 2, 1])
        self.assertEqual(len(vecs), 5)

    async def test_http_error_raises_without_leaking_key(self):
        e = self.make(lambda req, body: httpx.Response(429, json={"error": {"message": "quota"}}))
        with self.assertRaises(emb.EmbeddingError) as ctx:
            await e.embed_query("hi")
        self.assertNotIn("sk-test", str(ctx.exception))

    def test_missing_key_is_refused(self):
        with self.assertRaises(emb.EmbeddingError):
            emb.OpenAIEmbedder(api_key="")


class FactoryTest(unittest.TestCase):
    def test_picks_by_name(self):
        self.assertIsInstance(emb.get_embedder("fake"), emb.FakeEmbedder)
        self.assertIsInstance(emb.get_embedder("openai", api_key="sk-test"), emb.OpenAIEmbedder)

    def test_unknown_is_an_error(self):
        with self.assertRaises(ValueError):
            emb.get_embedder("word2vec")

    def test_model_names_differ(self):
        # The DB keys vectors by model name; two models must never share one
        names = {emb.FakeEmbedder().name, emb.OpenAIEmbedder(api_key="sk-test").name,
                 emb.LocalEmbedder.NAME}
        self.assertEqual(len(names), 3)


@unittest.skipUnless(emb.local_model_available(), "local model not downloaded")
class LocalEmbedderTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.e = emb.LocalEmbedder()

    async def test_shape_and_unit_length(self):
        (v,) = await self.e.embed_documents(["hello"])
        self.assertEqual(len(v), emb.DIM)
        self.assertAlmostEqual(norm(v), 1.0, places=4)

    async def test_meaning_not_just_words(self):
        q = await self.e.embed_query("How long does delivery to Nigeria take?")
        ship, pay = await self.e.embed_documents([
            "Shipping › Sea freight\n\nWest Africa (Lagos, Tema): 3 to 4 weeks.",
            "Ordering › Payment terms\n\nNew customers pay 30% on confirmation.",
        ])
        self.assertGreater(dot(q, ship), dot(q, pay))


if __name__ == "__main__":
    unittest.main()
