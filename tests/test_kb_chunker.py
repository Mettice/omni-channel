"""
Markdown chunker for the knowledge base (design 3, step 1).
Pure function: text in, chunks out. No I/O, no models.

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from retell.kb.chunker import chunk_markdown  # noqa: E402

DOC = """<!-- Sample content: not real policies. -->
# Shipping

Intro to shipping.

## Sea freight

Sea freight takes 3 to 6 weeks.

### Containers

We ship 20ft and 40ft containers.

## Land freight

Trucks within Europe.

## Empty section

## Sea freight

A second section with the same heading.
"""


def words(text):
    return len(text.split())


class ChunkerTest(unittest.TestCase):
    def setUp(self):
        self.chunks = chunk_markdown(DOC, "shipping.md")

    def test_title_path_and_anchor(self):
        by_title = {c.title: c for c in self.chunks}
        self.assertIn("Shipping › Sea freight › Containers", by_title)
        self.assertEqual(by_title["Shipping › Sea freight › Containers"].source, "shipping.md#containers")
        self.assertEqual(by_title["Shipping"].source, "shipping.md#shipping")

    def test_section_excludes_its_subsections(self):
        sea = next(c for c in self.chunks if c.title == "Shipping › Sea freight")
        self.assertIn("3 to 6 weeks", sea.content)
        self.assertNotIn("40ft", sea.content)

    def test_content_starts_with_title_for_context(self):
        for c in self.chunks:
            self.assertTrue(c.content.startswith(c.title + "\n\n"), c.title)

    def test_empty_sections_are_skipped(self):
        self.assertNotIn("Shipping › Empty section", [c.title for c in self.chunks])

    def test_html_comments_are_removed(self):
        self.assertFalse(any("Sample content" in c.content for c in self.chunks))

    def test_duplicate_anchors_get_suffixes(self):
        sources = [c.source for c in self.chunks]
        self.assertIn("shipping.md#sea-freight", sources)
        self.assertIn("shipping.md#sea-freight-1", sources)
        self.assertEqual(len(sources), len(set(sources)), "citation sources must be unique")

    def test_chunk_index_is_sequential(self):
        self.assertEqual([c.chunk_index for c in self.chunks], list(range(len(self.chunks))))

    def test_hash_is_stable_and_content_sensitive(self):
        again = chunk_markdown(DOC, "shipping.md")
        self.assertEqual([c.content_hash for c in self.chunks], [c.content_hash for c in again])
        changed = chunk_markdown(DOC.replace("3 to 6", "4 to 7"), "shipping.md")
        diff = [a.title for a, b in zip(self.chunks, changed) if a.content_hash != b.content_hash]
        self.assertEqual(diff, ["Shipping › Sea freight"])

    def test_headings_inside_code_fences_are_not_headings(self):
        doc = "# Guide\n\nUse this:\n\n```\n# not a heading\n```\n\nDone.\n"
        chunks = chunk_markdown(doc, "guide.md")
        self.assertEqual(len(chunks), 1)
        self.assertIn("# not a heading", chunks[0].content)

    def test_long_section_is_split_with_size_limit(self):
        paras = "\n\n".join(" ".join(f"p{i}w{j}" for j in range(60)) for i in range(10))  # 600 words
        chunks = chunk_markdown(f"# Big\n\n{paras}\n", "big.md", max_words=200)
        self.assertGreater(len(chunks), 2)
        for c in chunks:
            self.assertLessEqual(words(c.content) - words(c.title), 200)
        # Split chunks of one section get distinct sources: big.md#big, big.md#big-part-2, ...
        self.assertEqual(chunks[1].source, "big.md#big-part-2")
        # Nothing is lost: every paragraph's first word appears somewhere
        joined = " ".join(c.content for c in chunks)
        for i in range(10):
            self.assertIn(f"p{i}w0", joined)

    def test_one_huge_paragraph_is_split_with_overlap(self):
        para = " ".join(f"w{j}" for j in range(500))
        chunks = chunk_markdown(f"# Huge\n\n{para}\n", "huge.md", max_words=200, overlap_words=20)
        self.assertGreaterEqual(len(chunks), 3)
        first_body = chunks[0].content.split("\n\n", 1)[1].split()
        second_body = chunks[1].content.split("\n\n", 1)[1].split()
        self.assertEqual(first_body[-20:], second_body[:20])  # 20-word overlap
        self.assertIn("w499", chunks[-1].content)

    def test_text_before_first_heading_uses_file_name(self):
        chunks = chunk_markdown("Just some text.\n", "notes.md")
        self.assertEqual(chunks[0].title, "notes")
        self.assertEqual(chunks[0].source, "notes.md")


class RealKnowledgeBaseTest(unittest.TestCase):
    """The shipped sample KB must chunk cleanly."""

    KB = os.path.join(os.path.dirname(__file__), "..", "docs", "kb", "fmcg")

    def test_every_doc_chunks_cleanly(self):
        files = sorted(f for f in os.listdir(self.KB) if f.endswith(".md"))
        self.assertGreaterEqual(len(files), 6)
        all_sources = []
        for name in files:
            with open(os.path.join(self.KB, name), encoding="utf-8") as fh:
                chunks = chunk_markdown(fh.read(), name)
            self.assertTrue(chunks, name)
            for c in chunks:
                body = words(c.content) - words(c.title)
                self.assertGreater(body, 0, c.source)
                self.assertLessEqual(body, 300, c.source)
                self.assertNotIn("Sample content", c.content, c.source)
            all_sources += [c.source for c in chunks]
        self.assertEqual(len(all_sources), len(set(all_sources)), "citation sources must be unique")


if __name__ == "__main__":
    unittest.main()
