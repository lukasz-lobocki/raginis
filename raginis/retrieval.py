"""Hybrid retrieval (pgvector cosine + Postgres full-text) fused with Reciprocal Rank Fusion."""

from __future__ import annotations

import httpx
import psycopg

from raginis import db
from raginis.config import settings
from raginis.db import Hit
from raginis.llm import embed_query

RRF_K = 60


def rrf(*rankings: list[Hit]) -> list[Hit]:
    scores: dict[int, float] = {}
    by_id: dict[int, Hit] = {}
    for ranking in rankings:
        for rank, hit in enumerate(ranking):
            scores[hit.chunk_id] = scores.get(hit.chunk_id, 0.0) + 1.0 / (RRF_K + rank + 1)
            by_id.setdefault(hit.chunk_id, hit)
    fused = []
    for cid, s in sorted(scores.items(), key=lambda kv: kv[1], reverse=True):
        hit = by_id[cid]
        hit.score = s
        fused.append(hit)
    return fused


async def retrieve(
    conn: psycopg.AsyncConnection, http: httpx.AsyncClient, query: str, k: int | None = None
) -> list[Hit]:
    k = k or settings.top_k
    emb = await embed_query(http, query)
    vec = await db.vector_search(conn, emb, settings.candidate_k)
    vec = [h for h in vec if h.score >= settings.min_similarity]
    if not settings.hybrid:
        return vec[:k]
    txt = await db.text_search(conn, query, settings.candidate_k)
    return rrf(vec, txt)[:k]


SYSTEM_PROMPT = """You are raginis, an assistant answering questions about the user's personal \
documents (Nextcloud files and Paperless-ngx archive).

Rules:
- Answer using ONLY the context passages below. If the context does not contain the answer, \
say so plainly and do not invent facts.
- Cite passages inline as [n] using the numbers given. Finish with a "Sources" list that \
repeats, for each cited number, the title as a markdown link to its URL when available.
- Answer in the language of the user's question.
- Be concise.

Context passages:
{context}"""


def build_context(hits: list[Hit]) -> tuple[str, list[dict]]:
    blocks: list[str] = []
    sources: list[dict] = []
    used = 0
    for i, h in enumerate(hits, start=1):
        uri = h.uri
        if h.source == "nextcloud" and settings.nextcloud_public_url:
            public_base = settings.nextcloud_public_url.rstrip("/")
            if uri and "/f/" in uri:
                uri = public_base + uri[uri.index("/f/") :]
        elif h.source == "paperless" and settings.paperless_public_url:
            public_base = settings.paperless_public_url.rstrip("/")
            if uri and "/documents/" in uri:
                uri = public_base + uri[uri.index("/documents/") :]
        head = f"[{i}] {h.title or h.source_id} ({h.source})"
        if h.heading:
            head += f" — {h.heading}"
        if uri:
            head += f" <{uri}>"
        block = f"{head}\n{h.content}"
        if used + len(block) > settings.max_context_chars and blocks:
            break
        used += len(block)
        blocks.append(block)
        sources.append(
            {"n": i, "title": h.title, "uri": uri, "source": h.source,
             "source_id": h.source_id, "heading": h.heading, "score": round(h.score, 4)}
        )
    return "\n\n".join(blocks), sources
