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


def store_from_env(env: Optional[dict] = None) -> SupabaseKBStore:
    import os
    env = os.environ if env is None else env
    return SupabaseKBStore(env.get("SUPABASE_URL", ""), env.get("SUPABASE_SERVICE_ROLE_KEY", ""))
