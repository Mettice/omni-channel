"""
Supabase storage for knowledge-base chunks (table kb_chunks, migration 003).

Uses the SERVICE-ROLE key: kb_chunks has RLS on with no policies, so the anon
key can't touch it. The service-role key bypasses RLS and must stay on the
server; never put it in a frontend or a URL.
"""
from typing import Optional

_PAGE = 1000   # PostgREST returns at most 1000 rows per request by default
_BATCH = 100   # rows per upsert/delete request


class SupabaseKBStore:
    def __init__(self, url: str, service_key: str, client=None):
        if client is None:
            if not url or not service_key:
                raise ValueError("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required for the knowledge base")
            from supabase import create_client
            client = create_client(url, service_key)
        self._db = client

    def existing(self, domain: str, model: str) -> dict[str, str]:
        found, start = {}, 0
        while True:
            page = (self._db.table("kb_chunks").select("source,content_hash")
                    .eq("domain", domain).eq("embedding_model", model)
                    .order("source").range(start, start + _PAGE - 1).execute().data)
            found.update({row["source"]: row["content_hash"] for row in page})
            if len(page) < _PAGE:
                return found
            start += _PAGE

    def upsert(self, rows: list[dict]) -> None:
        for i in range(0, len(rows), _BATCH):
            (self._db.table("kb_chunks")
             .upsert(rows[i:i + _BATCH], on_conflict="domain,embedding_model,source")
             .execute())

    def delete(self, domain: str, model: str, sources: list[str]) -> None:
        for i in range(0, len(sources), _BATCH):
            (self._db.table("kb_chunks").delete()
             .eq("domain", domain).eq("embedding_model", model)
             .in_("source", sources[i:i + _BATCH]).execute())

    def match(self, query_embedding: list[float], domain: str, model: str,
              k: int = 4) -> list[dict]:
        """Top-k chunks by cosine similarity (SQL function match_kb_chunks)."""
        return self._db.rpc("match_kb_chunks", {
            "query_embedding": query_embedding,
            "p_domain": domain,
            "p_model": model,
            "match_count": k,
        }).execute().data or []


class MemoryKBStore:
    """
    In-memory store with the same interface. Used by tests and by the retrieval
    eval: cosine on unit vectors is a dot product, which matched pgvector's
    scores exactly on the real database (step 3-3 check).
    """

    def __init__(self):
        self.rows: dict[tuple[str, str, str], dict] = {}

    def existing(self, domain: str, model: str) -> dict[str, str]:
        return {s: r["content_hash"] for (d, m, s), r in self.rows.items() if d == domain and m == model}

    def upsert(self, rows: list[dict]) -> None:
        for r in rows:
            self.rows[(r["domain"], r["embedding_model"], r["source"])] = dict(r)

    def delete(self, domain: str, model: str, sources: list[str]) -> None:
        for s in sources:
            self.rows.pop((domain, model, s), None)

    def match(self, query_embedding: list[float], domain: str, model: str, k: int = 4) -> list[dict]:
        scored = [
            {"source": r["source"], "title": r["title"], "content": r["content"],
             "similarity": sum(a * b for a, b in zip(query_embedding, r["embedding"]))}
            for (d, m, _), r in self.rows.items() if d == domain and m == model
        ]
        return sorted(scored, key=lambda r: r["similarity"], reverse=True)[:max(1, min(k, 20))]


def store_from_env(env: Optional[dict] = None) -> SupabaseKBStore:
    import os
    env = os.environ if env is None else env
    return SupabaseKBStore(env.get("SUPABASE_URL", ""), env.get("SUPABASE_SERVICE_ROLE_KEY", ""))
