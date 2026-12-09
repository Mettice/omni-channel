"""
Ingest a folder of markdown docs into the knowledge base (design 3, step 3).

    chunk every .md file -> compare hashes with what's stored for this
    domain + model -> embed only new/changed chunks -> upsert them ->
    delete chunks whose section or file no longer exists.

Re-running with no changes embeds nothing. The store is passed in (Supabase in
production, an in-memory fake in tests), so this logic needs no database to test.
"""
import asyncio
import os
from dataclasses import dataclass, field
from typing import Protocol

from .chunker import chunk_markdown
from .embedder import Embedder


class IngestError(RuntimeError):
    pass


class KBStore(Protocol):
    def existing(self, domain: str, model: str) -> dict[str, str]: ...  # source -> content_hash

    def upsert(self, rows: list[dict]) -> None: ...

    def delete(self, domain: str, model: str, sources: list[str]) -> None: ...


@dataclass
class IngestReport:
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    deleted: int = 0
    deleted_sources: list[str] = field(default_factory=list)

    def __str__(self) -> str:
        return (f"added {self.added}, updated {self.updated}, "
                f"unchanged {self.unchanged}, deleted {self.deleted}")


async def ingest(domain: str, kb_dir: str, embedder: Embedder, store: KBStore,
                 dry_run: bool = False) -> IngestReport:
    if not os.path.isdir(kb_dir):
        raise IngestError(f"Knowledge base folder not found: {kb_dir}")
    files = sorted(f for f in os.listdir(kb_dir) if f.endswith(".md"))
    if not files:
        # Without this, "delete what no longer exists" would wipe the whole
        # domain after a typo in the path or an accidentally emptied folder.
        raise IngestError(f"No .md files in {kb_dir}; refusing to delete every chunk")

    chunks = []
    for name in files:
        with open(os.path.join(kb_dir, name), encoding="utf-8") as fh:
            chunks.extend(chunk_markdown(fh.read(), name))

    stored = await asyncio.to_thread(store.existing, domain, embedder.name)
    report = IngestReport()
    to_embed = []
    for chunk in chunks:
        old_hash = stored.get(chunk.source)
        if old_hash == chunk.content_hash:
            report.unchanged += 1
            continue
        if old_hash is None:
            report.added += 1
        else:
            report.updated += 1
        to_embed.append(chunk)

    current = {c.source for c in chunks}
    report.deleted_sources = sorted(s for s in stored if s not in current)
    report.deleted = len(report.deleted_sources)

    if dry_run:
        return report

    if to_embed:
        vectors = await embedder.embed_documents([c.content for c in to_embed])
        rows = [{
            "domain": domain,
            "source": c.source,
            "title": c.title,
            "chunk_index": c.chunk_index,
            "content": c.content,
            "content_hash": c.content_hash,
            "embedding_model": embedder.name,
            "embedding": vector,
        } for c, vector in zip(to_embed, vectors)]
        # Upsert before deleting: if we crash in between, we're left with an
        # extra stale chunk, never with a missing one.
        await asyncio.to_thread(store.upsert, rows)
    if report.deleted_sources:
        await asyncio.to_thread(store.delete, domain, embedder.name, report.deleted_sources)
    return report
