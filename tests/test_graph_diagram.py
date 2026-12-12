"""
The graph diagrams in ARCHITECTURE.md come from the code and are up to date (design 6, step 6).

Run: python -m unittest discover -s tests
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

for _k in ("OPENAI_API_KEY", "RETELL_API_KEY", "SUPABASE_URL", "SUPABASE_KEY", "N8N_WEBHOOK_BASE"):
    os.environ[_k] = ""

from scripts.draw_graph import GRAPHS, read_page, with_diagrams  # noqa: E402


class GraphDiagramTest(unittest.TestCase):
    def test_the_page_matches_the_code(self):
        self.assertTrue(with_diagrams(read_page()) == read_page(),
                        "The graph changed. Run: python scripts/draw_graph.py")

    def test_a_change_is_noticed(self):
        page = read_page()
        self.assertNotEqual(with_diagrams(page.replace("route -.-> goodbye;", "")), page.replace("route -.-> goodbye;", ""))

    def test_every_node_is_explained(self):
        """The drawing updates itself; the table next to it doesn't."""
        for graph in GRAPHS.values():
            for node in graph.nodes:
                if not node.startswith("__"):
                    self.assertIn(f"| `{node}` |", read_page())


if __name__ == "__main__":
    unittest.main()
