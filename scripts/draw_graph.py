"""
Draw the LangGraph graphs into docs/ARCHITECTURE.md, from the code itself.

A drawing made by hand goes out of date. tests/test_graph_diagram.py fails if
the page no longer matches the code; run this to update it:

    python scripts/draw_graph.py
"""
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from retell.agent import AGENT_GRAPH  # noqa: E402
from retell.graph import CHAT_GRAPH  # noqa: E402

PAGE = os.path.join(ROOT, "docs", "ARCHITECTURE.md")
GRAPHS = {"conversation": CHAT_GRAPH, "agent": AGENT_GRAPH}


def with_diagrams(page: str) -> str:
    """The page with the text between each pair of markers replaced by a fresh diagram."""
    for name, graph in GRAPHS.items():
        start, end = f"<!-- graph:{name} -->\n", f"<!-- /graph:{name} -->"
        before, found_start, rest = page.partition(start)
        _, found_end, after = rest.partition(end)
        if not (found_start and found_end):
            raise ValueError(f"{start.strip()} ... {end} not found in ARCHITECTURE.md")
        drawing = graph.get_graph().draw_mermaid().strip()
        page = f"{before}{start}```mermaid\n{drawing}\n```\n{end}{after}"
    return page


def read_page() -> str:
    with open(PAGE, encoding="utf-8") as fh:  # text mode: Windows line endings become \n
        return fh.read()


if __name__ == "__main__":
    new = with_diagrams(read_page())
    with open(PAGE, "w", encoding="utf-8") as fh:
        fh.write(new)
    print("Updated docs/ARCHITECTURE.md")
