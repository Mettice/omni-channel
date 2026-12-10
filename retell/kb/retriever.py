"""
Retrieve knowledge-base passages for a question (design 3, step 4).

    question -> embed_query -> store.match (top-k by cosine) -> passages
    -> "don't know" gate: keep passages with similarity >= min_similarity

If nothing passes the gate, the result is not grounded and the caller should
answer "I don't know — let me connect you to a person" without calling the LLM.
min_similarity is chosen by evals/retrieval_eval.py, never by hand, and it is
specific to one embedding model.
"""
import asyncio
from dataclasses import dataclass, field
from typing import Optional

from .embedder import Embedder


@dataclass(frozen=True)
class Passage:
    source: str        # citation, e.g. "shipping.md#sea-freight"
    title: str
    content: str
    similarity: float


@dataclass
class Retrieval:
    passages: list[Passage] = field(default_factory=list)  # only those that passed the gate
    best: float = 0.0       # best similarity before the gate (for logs and evals)
    grounded: bool = False  # True if at least one passage passed


def build_search_query(message: str, previous_user_message: Optional[str] = None) -> str:
    """
    Follow-ups like "how long does that take?" mean nothing alone, so the
    previous user message is added. Cheap (no LLM call); the eval measures it.
    """
    if previous_user_message:
        return f"{previous_user_message}\n{message}"
    return message


class Retriever:
    def __init__(self, embedder: Embedder, store, domain: str, k: int = 4,
                 min_similarity: float = 0.0):
        self.embedder = embedder
        self.store = store
        self.domain = domain
        self.k = k
        self.min_similarity = min_similarity

    async def search(self, query: str, k: Optional[int] = None) -> list[Passage]:
        """Top-k passages, best first, with no gate applied."""
        vector = await self.embedder.embed_query(query)
        # store.match is a blocking network call for Supabase: keep it off the event loop
        rows = await asyncio.to_thread(self.store.match, vector, self.domain,
                                       self.embedder.name, k or self.k)
        return [Passage(r["source"], r["title"], r["content"], float(r["similarity"])) for r in rows]

    async def retrieve(self, query: str) -> Retrieval:
        passages = await self.search(query)
        kept = [p for p in passages if p.similarity >= self.min_similarity]
        return Retrieval(passages=kept, best=passages[0].similarity if passages else 0.0,
                         grounded=bool(kept))
