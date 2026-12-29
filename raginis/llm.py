"""Thin OpenAI-compatible HTTP client (embeddings + chat) with a mandatory User-Agent."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from raginis.config import settings

log = logging.getLogger(__name__)

# EmbeddingGemma prompt formats (see model card). Using the same formats for indexing and
# querying is what makes the retrieval work well.
QUERY_PREFIX = "task: search result | query: "
DOC_PREFIX = "title: {title} | text: "


def _client_kwargs() -> dict[str, Any]:
    return {
        "base_url": settings.openai_base_url,
        "headers": {
            "Authorization": f"Bearer {settings.openai_api_key}",
            "User-Agent": settings.user_agent,
            "Content-Type": "application/json",
        },
        "timeout": settings.upstream_timeout_s,
    }


def make_async_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(**_client_kwargs())


def format_document(text: str, title: str | None) -> str:
    return DOC_PREFIX.format(title=(title or "none").replace("|", "/")) + text


def format_query(text: str) -> str:
    return QUERY_PREFIX + text


def _parse_embeddings(payload: dict[str, Any], expected: int) -> list[list[float]]:
    data = sorted(payload["data"], key=lambda d: d["index"])
    vectors = [d["embedding"] for d in data]
    if len(vectors) != expected:
        raise RuntimeError(f"embedding server returned {len(vectors)} vectors, expected {expected}")
    for v in vectors:
        if len(v) != settings.embedding_dimensions:
            raise RuntimeError(
                f"embedding dimension {len(v)} != configured {settings.embedding_dimensions}"
            )
    return vectors


def _embed_batch(client: httpx.Client, batch: list[str]) -> list[list[float]]:
    r = client.post("/embeddings", json={"model": settings.embedding_model, "input": batch})
    r.raise_for_status()
    return _parse_embeddings(r.json(), len(batch))


class Embedder:
    """Blocking embeddings client for the ingestion CLI.

    One `httpx.Client` (and its connection pool) serves a whole run instead of one per document,
    and the `embedding_batch_size`-sized batches of a document are posted up to
    `embed_concurrency` at a time so the embedding server is kept busy. Results are always
    returned in input order. `httpx.Client` is thread-safe, so `embed()` may also be called from
    several threads."""

    def __init__(self, concurrency: int | None = None) -> None:
        self.client = httpx.Client(**_client_kwargs())
        self.concurrency = max(1, concurrency or settings.embed_concurrency)
        self._pool = (
            ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="embed")
            if self.concurrency > 1
            else None
        )

    def embed(self, texts: Iterable[str]) -> list[list[float]]:
        texts = list(texts)
        if not texts:
            return []
        size = settings.embedding_batch_size
        batches = [texts[i : i + size] for i in range(0, len(texts), size)]
        if self._pool is None or len(batches) == 1:
            results = (_embed_batch(self.client, b) for b in batches)
        else:
            # executor.map yields in submission order whatever the completion order.
            results = self._pool.map(lambda b: _embed_batch(self.client, b), batches)
        out: list[list[float]] = []
        for vectors in results:
            out.extend(vectors)
        return out

    def close(self) -> None:
        if self._pool is not None:
            self._pool.shutdown(wait=True)
        self.client.close()

    def __enter__(self) -> Embedder:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def embed_sync(texts: Iterable[str]) -> list[list[float]]:
    """One-off blocking embeddings call (opens and closes its own client)."""
    with Embedder() as embedder:
        return embedder.embed(texts)


async def embed_query(client: httpx.AsyncClient, text: str) -> list[float]:
    r = await client.post(
        "/embeddings", json={"model": settings.embedding_model, "input": [format_query(text)]}
    )
    r.raise_for_status()
    return _parse_embeddings(r.json(), 1)[0]


def apply_thinking_mode(body: dict[str, Any]) -> dict[str, Any]:
    """Qwen3 switches thinking via chat_template_kwargs.enable_thinking (vLLM/SGLang/llama.cpp
    and LiteLLM pass it through). "passthrough" keeps whatever the client sent."""
    if settings.thinking == "passthrough":
        return body
    kwargs = dict(body.get("chat_template_kwargs") or {})
    kwargs["enable_thinking"] = settings.thinking == "on"
    body["chat_template_kwargs"] = kwargs
    return body


async def chat(client: httpx.AsyncClient, body: dict[str, Any]) -> dict[str, Any]:
    r = await client.post("/chat/completions", json=body)
    if r.status_code >= 400:
        log.error("upstream chat error %s: %s", r.status_code, r.text[:500])
    r.raise_for_status()
    return r.json()


async def chat_stream(client: httpx.AsyncClient, body: dict[str, Any]) -> AsyncIterator[bytes]:
    """Yield raw SSE bytes from upstream unchanged; an upstream HTTP error becomes one SSE
    error event followed by [DONE] so the client stream terminates cleanly."""
    async with client.stream("POST", "/chat/completions", json=body) as r:
        if r.status_code >= 400:
            text = (await r.aread()).decode(errors="replace")
            log.error("upstream chat error %s: %s", r.status_code, text[:500])
            err = {"error": {"message": text, "type": "upstream_error", "code": r.status_code}}
            yield f"data: {json.dumps(err)}\n\n".encode()
            yield b"data: [DONE]\n\n"
            return
        async for chunk in r.aiter_bytes():
            yield chunk
