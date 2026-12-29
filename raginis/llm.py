"""Thin OpenAI-compatible HTTP client (embeddings + chat) with a mandatory User-Agent."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Iterable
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


def embed_sync(texts: Iterable[str]) -> list[list[float]]:
    """Blocking embeddings call; used by the ingestion CLI.

    Batches are posted concurrently (httpx.Client is thread-safe) so the embedding server stays
    busy while other documents are still being fetched or extracted; results keep input order."""
    texts = list(texts)
    if not texts:
        return []
    size = settings.embedding_batch_size
    batches = [texts[i : i + size] for i in range(0, len(texts), size)]
    workers = max(1, min(settings.embed_concurrency, len(batches)))
    with httpx.Client(**_client_kwargs()) as client:
        if workers == 1:
            out: list[list[float]] = []
            for batch in batches:
                out.extend(_embed_batch(client, batch))
            return out
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda b: _embed_batch(client, b), batches))
    return [v for part in results for v in part]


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
