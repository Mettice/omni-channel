"""
Embedders for the knowledge base: text -> 384 numbers (design 3, step 2).

Three interchangeable implementations behind one small interface:
- FakeEmbedder:   hashed bag of words. Deterministic, instant, no downloads.
                  For unit tests only: it matches words, not meaning.
- LocalEmbedder:  BAAI/bge-small-en-v1.5 via fastembed (ONNX, CPU, ~67 MB once).
                  Free and offline: for development, ingestion and evals.
- OpenAIEmbedder: text-embedding-3-small shortened to 384 dims. For production.

All return unit-length vectors, so cosine similarity is just a dot product.
Vectors from different models live in different spaces and must never be
compared: each embedder has a distinct `name`, stored with every vector.

This module reads os.environ directly instead of retell.config, so it works
in scripts and in both server import modes without loading the whole app.
"""
import asyncio
import hashlib
import math
import os
import re
from typing import Optional, Protocol

import httpx

DIM = 384
_REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
MODEL_CACHE = os.environ.get("KB_MODEL_CACHE", os.path.join(_REPO, ".cache", "fastembed"))


class EmbeddingError(RuntimeError):
    """Embedding failed. Messages never contain API keys."""


class Embedder(Protocol):
    name: str

    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    async def embed_query(self, text: str) -> list[float]: ...


def _unit(vector) -> list[float]:
    length = math.sqrt(sum(float(x) * float(x) for x in vector)) or 1.0
    return [float(x) / length for x in vector]


class FakeEmbedder:
    """Each word lands in one of 384 buckets (by hash). Shared words -> similar vectors."""

    name = "fake:hashed-words-384"

    def _embed(self, text: str) -> list[float]:
        vector = [0.0] * DIM
        for word in re.findall(r"[a-z0-9]+", text.lower()):
            h = int(hashlib.md5(word.encode()).hexdigest(), 16)
            vector[h % DIM] += 1.0 if (h >> 9) % 2 else -1.0
        return _unit(vector)

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    async def embed_query(self, text: str) -> list[float]:
        return self._embed(text)


def local_model_available(cache_dir: str = MODEL_CACHE) -> bool:
    """True if the bge-small ONNX file is already downloaded (so tests stay offline)."""
    for dirpath, _, files in os.walk(cache_dir):
        if "bge-small-en-v1.5" in dirpath and any(f.endswith(".onnx") for f in files):
            return True
    return False


class LocalEmbedder:
    """bge-small-en-v1.5 on CPU. The first construction downloads the model (~67 MB)."""

    MODEL = "BAAI/bge-small-en-v1.5"
    NAME = f"local:{MODEL}"
    # BAAI's recommended instruction for retrieval QUERIES (never for documents).
    # Optional for v1.5; the retrieval eval decides whether to keep it.
    QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

    def __init__(self, cache_dir: str = MODEL_CACHE, query_prefix: Optional[str] = None):
        from fastembed import TextEmbedding  # imported here: production doesn't need it

        self.name = self.NAME
        self.query_prefix = self.QUERY_PREFIX if query_prefix is None else query_prefix
        self._model = TextEmbedding(model_name=self.MODEL, cache_dir=cache_dir)

    def _embed_sync(self, texts: list[str]) -> list[list[float]]:
        return [_unit(v) for v in self._model.embed(texts)]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        # CPU work: run in a thread so the event loop keeps serving other requests
        return await asyncio.to_thread(self._embed_sync, texts)

    async def embed_query(self, text: str) -> list[float]:
        return (await asyncio.to_thread(self._embed_sync, [self.query_prefix + text]))[0]


class OpenAIEmbedder:
    """text-embedding-3-small, shortened to 384 dims with the API's `dimensions` option."""

    MODEL = "text-embedding-3-small"
    URL = "https://api.openai.com/v1/embeddings"

    def __init__(self, api_key: str, client: Optional[httpx.AsyncClient] = None, batch_size: int = 100):
        if not api_key:
            raise EmbeddingError("OPENAI_API_KEY is not set")
        self.name = f"openai:{self.MODEL}:{DIM}"
        self._api_key = api_key
        self._client = client
        self._batch_size = batch_size

    async def _post(self, client: httpx.AsyncClient, batch: list[str]) -> list[list[float]]:
        resp = await client.post(
            self.URL,
            headers={"Authorization": f"Bearer {self._api_key}"},
            json={"model": self.MODEL, "input": batch, "dimensions": DIM},
            timeout=30,
        )
        if resp.status_code != 200:
            raise EmbeddingError(f"OpenAI embeddings failed (HTTP {resp.status_code})")
        items = sorted(resp.json()["data"], key=lambda d: d["index"])  # API order isn't promised
        return [_unit(d["embedding"]) for d in items]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        batches = [texts[i:i + self._batch_size] for i in range(0, len(texts), self._batch_size)]
        if self._client is not None:
            results = [await self._post(self._client, b) for b in batches]
        else:
            async with httpx.AsyncClient() as client:
                results = [await self._post(client, b) for b in batches]
        return [v for batch in results for v in batch]

    async def embed_query(self, text: str) -> list[float]:
        return (await self.embed_documents([text]))[0]


def get_embedder(kind: Optional[str] = None, api_key: Optional[str] = None) -> Embedder:
    """Pick by KB_EMBEDDER (fake | local | openai). Default: local."""
    kind = (kind or os.environ.get("KB_EMBEDDER") or "local").lower()
    if kind == "fake":
        return FakeEmbedder()
    if kind == "local":
        return LocalEmbedder()
    if kind == "openai":
        return OpenAIEmbedder(api_key if api_key is not None else os.environ.get("OPENAI_API_KEY", ""))
    raise ValueError(f"Unknown KB_EMBEDDER {kind!r}: use fake, local or openai")
