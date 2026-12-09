"""
Knowledge-base ingestion (design 3, step 3): chunk -> embed only what changed
-> upsert -> delete chunks of removed sections. Safe to re-run.
Uses an in-memory store and the fake embedder: no database, no model.

Run: python -m unittest discover -s tests
"""
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from retell.kb.embedder import DIM, FakeEmbedder  # noqa: E402
from retell.kb.ingest import IngestError, ingest  # noqa: E402

REAL_KB = os.path.join(os.path.dirname(__file__), "..", "docs", "kb", "fmcg")


class FakeStore:
    """Rows keyed like the DB's unique constraint: (domain, embedding_model, source)."""

    def __init__(self):
        self.rows = {}

    def existing(self, domain, model):
        return {s: r["content_hash"] for (d, m, s), r in self.rows.items() if d == domain and m == model}

    def upsert(self, rows):
        for r in rows:
            self.rows[(r["domain"], r["embedding_model"], r["source"])] = r

    def delete(self, domain, model, sources):
        for s in sources:
            self.rows.pop((domain, model, s), None)


class CountingEmbedder(FakeEmbedder):
    def __init__(self, name=None):
        self.embedded = []
        if name:
            self.name = name

    async def embed_documents(self, texts):
        self.embedded.extend(texts)
        return await super().embed_documents(texts)


class IngestTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.write("shipping.md", "# Shipping\n\n## Sea\n\nThree weeks.\n\n## Land\n\nFive days.\n")
        self.write("returns.md", "# Returns\n\n## Claims\n\nWithin 7 days.\n")
        self.store = FakeStore()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def write(self, name, text):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as fh:
            fh.write(text)

    async def run_ingest(self, embedder=None, **kw):
        self.embedder = embedder or CountingEmbedder()
        return await ingest("fmcg", self.dir, self.embedder, self.store, **kw)

    async def test_first_run_adds_everything(self):
        report = await self.run_ingest()
        self.assertEqual((report.added, report.updated, report.unchanged, report.deleted), (3, 0, 0, 0))
        self.assertEqual(len(self.store.rows), 3)
        row = self.store.rows[("fmcg", self.embedder.name, "shipping.md#sea")]
        self.assertEqual(row["title"], "Shipping › Sea")
        self.assertEqual(len(row["embedding"]), DIM)

    async def test_second_run_embeds_nothing(self):
        await self.run_ingest()
        report = await self.run_ingest()
        self.assertEqual(self.embedder.embedded, [])
        self.assertEqual((report.added, report.updated, report.unchanged, report.deleted), (0, 0, 3, 0))

    async def test_edit_reembeds_only_that_section(self):
        await self.run_ingest()
        self.write("shipping.md", "# Shipping\n\n## Sea\n\nFour weeks.\n\n## Land\n\nFive days.\n")
        report = await self.run_ingest()
        self.assertEqual(len(self.embedder.embedded), 1)
        self.assertIn("Four weeks", self.embedder.embedded[0])
        self.assertEqual((report.updated, report.unchanged), (1, 2))

    async def test_inserting_a_section_does_not_reembed_the_rest(self):
        await self.run_ingest()
        self.write("shipping.md", "# Shipping\n\n## Air\n\nTwo days.\n\n## Sea\n\nThree weeks.\n\n## Land\n\nFive days.\n")
        report = await self.run_ingest()
        self.assertEqual(len(self.embedder.embedded), 1)  # only the new "Air" section
        self.assertEqual((report.added, report.unchanged), (1, 3))

    async def test_removed_sections_and_files_are_deleted(self):
        await self.run_ingest()
        os.remove(os.path.join(self.dir, "returns.md"))
        self.write("shipping.md", "# Shipping\n\n## Sea\n\nThree weeks.\n")
        report = await self.run_ingest()
        self.assertEqual(report.deleted, 2)
        self.assertEqual(sorted(s for (_, _, s) in self.store.rows), ["shipping.md#sea"])

    async def test_dry_run_writes_nothing(self):
        report = await self.run_ingest(dry_run=True)
        self.assertEqual(report.added, 3)
        self.assertEqual(self.store.rows, {})
        self.assertEqual(self.embedder.embedded, [])

    async def test_other_models_rows_are_untouched(self):
        await self.run_ingest(CountingEmbedder(name="model-a"))
        os.remove(os.path.join(self.dir, "returns.md"))
        await self.run_ingest(CountingEmbedder(name="model-b"))
        models = sorted({m for (_, m, _) in self.store.rows})
        self.assertEqual(models, ["model-a", "model-b"])
        self.assertIn(("fmcg", "model-a", "returns.md#claims"), self.store.rows)

    async def test_empty_folder_refuses_instead_of_deleting_everything(self):
        await self.run_ingest()
        for name in os.listdir(self.dir):
            os.remove(os.path.join(self.dir, name))
        with self.assertRaises(IngestError):
            await self.run_ingest()
        self.assertEqual(len(self.store.rows), 3)

    async def test_missing_folder_is_an_error(self):
        with self.assertRaises(IngestError):
            await ingest("fmcg", os.path.join(self.dir, "nope"), CountingEmbedder(), self.store)


class RealKbIngestTest(unittest.IsolatedAsyncioTestCase):
    async def test_sample_kb_ingests_36_chunks(self):
        store = FakeStore()
        report = await ingest("fmcg", REAL_KB, FakeEmbedder(), store)
        self.assertEqual(report.added, 36)
        self.assertEqual(len(store.rows), 36)


if __name__ == "__main__":
    unittest.main()
