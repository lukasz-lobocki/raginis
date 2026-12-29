"""OpenAI-compatible RAG proxy. Open WebUI (or any OpenAI client) talks to this server; it
retrieves context from pgvector, prepends it as a system message and forwards the request to the
upstream OpenAI-compatible server (Qwen3.8-Flash)."""

from __future__ import annotations

import hmac
import json
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Any

import httpx
import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse

from raginis import __version__, db
from raginis.config import settings
from raginis.db import Hit
from raginis.llm import apply_thinking_mode, chat, chat_stream, make_async_client
from raginis.retrieval import SYSTEM_PROMPT, build_context, retrieve
from raginis.sources import SOURCE_NAMES

log = logging.getLogger("raginis.server")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http = make_async_client()
    app.state.db = await db.connect_async()
    try:
        yield
    finally:
        await app.state.http.aclose()
        await app.state.db.close()


app = FastAPI(title="raginis", version=__version__, lifespan=lifespan)


async def get_conn(request: Request) -> psycopg.AsyncConnection:
    conn: psycopg.AsyncConnection = request.app.state.db
    if conn.closed:
        request.app.state.db = conn = await db.connect_async()
    return conn


async def check_auth(request: Request) -> None:
    if not settings.api_key:
        return
    auth = request.headers.get("authorization", "")
    if not hmac.compare_digest(auth.encode(), f"Bearer {settings.api_key}".encode()):
        raise HTTPException(status_code=401, detail="invalid api key")


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # multimodal parts
        return "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def _last_user_query(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            return _message_text(m.get("content")).strip()
    return ""


def _is_task_request(body: dict) -> bool:
    """Open WebUI background tasks (title/tags/follow-ups) carry metadata.task; those should
    not trigger retrieval."""
    meta = body.get("metadata") or {}
    return bool(meta.get("task"))


def _source_or_400(source: str | None) -> str | None:
    """Validate the optional `source` filter; anything else is a client mistake, not a 500."""
    if source in (None, ""):
        return None
    if source not in SOURCE_NAMES:
        raise HTTPException(
            status_code=400,
            detail=f"unknown source {source!r}; expected one of {', '.join(SOURCE_NAMES)}",
        )
    return source


def _hit_dict(hit: Hit, max_chars: int) -> dict[str, Any]:
    """A search hit for the API, with the passage text capped."""
    d = asdict(hit)
    d["content"], d["truncated"] = db.truncate(d["content"], max_chars)
    return d


@app.exception_handler(HTTPException)
async def json_error(request: Request, exc: HTTPException):
    """Errors in the shape OpenAI clients (and the Open WebUI tool) expect."""
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"message": str(exc.detail), "code": exc.status_code}},
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def json_validation_error(request: Request, exc: RequestValidationError):
    """Same shape for bad parameters, e.g. /v1/documents/not-a-number."""
    first = exc.errors()[0] if exc.errors() else {}
    where = ".".join(str(p) for p in first.get("loc", ())[1:]) or "request"
    return JSONResponse(
        status_code=422,
        content={
            "error": {"message": f"{where}: {first.get('msg', 'invalid request')}", "code": 422}
        },
    )


@app.exception_handler(httpx.HTTPError)
async def json_upstream_error(request: Request, exc: httpx.HTTPError):
    """The embedding / chat server is unreachable or answered with an error: report it as a
    gateway problem instead of a bare 500 traceback."""
    if isinstance(exc, httpx.HTTPStatusError):
        status, message = exc.response.status_code, exc.response.text[:500]
    else:
        status, message = 502, f"upstream request failed: {exc!r}"
    log.error("upstream error on %s: %s %s", request.url.path, status, message)
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": "upstream_error", "code": status}},
    )


@app.get("/healthz")
async def healthz(conn: psycopg.AsyncConnection = Depends(get_conn)):
    return {"status": "ok", "version": __version__, **await db.stats(conn)}


@app.get("/v1/models", dependencies=[Depends(check_auth)])
async def models():
    return {
        "object": "list",
        "data": [
            {"id": settings.served_model_id, "object": "model", "created": 0, "owned_by": "raginis"}
        ],
    }


@app.get("/v1/search", dependencies=[Depends(check_auth)])
async def search(
    request: Request,
    q: str,
    k: int | None = None,
    source: str | None = None,
    max_chars: int | None = None,
    conn: psycopg.AsyncConnection = Depends(get_conn),
):
    """Hybrid retrieval; `source` narrows to one source, `max_chars` caps each passage."""
    k = db.clamp(k, settings.top_k, settings.tool_max_limit)
    cap = db.clamp(max_chars, settings.tool_default_chars, settings.max_context_chars)
    hits = await retrieve(conn, request.app.state.http, q, k, _source_or_400(source))
    return {"query": q, "hits": [_hit_dict(h, cap) for h in hits]}


@app.get("/v1/documents", dependencies=[Depends(check_auth)])
async def documents(
    q: str | None = None,
    source: str | None = None,
    mime: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    conn: psycopg.AsyncConnection = Depends(get_conn),
):
    """Browse indexed documents (newest first), filtered by title/path, source or mime prefix."""
    limit = db.clamp(limit, 20, settings.tool_max_limit)
    offset = max(0, offset)
    rows, total = await db.list_documents(
        conn, query=q, source=_source_or_400(source), mime=mime, limit=limit, offset=offset
    )
    return {
        "count": len(rows),
        "total": total,
        "offset": offset,
        "documents": [asdict(r) for r in rows],
    }


@app.get("/v1/documents/{doc_id}", dependencies=[Depends(check_auth)])
async def document(
    doc_id: int, max_chars: int | None = None, conn: psycopg.AsyncConnection = Depends(get_conn)
):
    """One document with its chunks in reading order."""
    cap = db.clamp(max_chars, settings.tool_default_chars, settings.max_context_chars)
    found = await db.get_document_full(conn, doc_id, cap)
    if not found:
        raise HTTPException(status_code=404, detail=f"document {doc_id} not found")
    doc, chunks = found
    return {**asdict(doc), "chunks": [asdict(c) for c in chunks]}


@app.get("/v1/related", dependencies=[Depends(check_auth)])
async def related(
    document_id: int | None = None,
    chunk_id: int | None = None,
    k: int | None = None,
    same_document: bool = False,
    max_chars: int | None = None,
    conn: psycopg.AsyncConnection = Depends(get_conn),
):
    """Neighbours of a document (mean of its chunk embeddings) or of a single chunk."""
    if bool(document_id) == bool(chunk_id):
        raise HTTPException(
            status_code=400, detail="provide exactly one of document_id or chunk_id"
        )
    k = db.clamp(k, settings.top_k, settings.tool_max_limit)
    cap = db.clamp(max_chars, settings.tool_default_chars, settings.max_context_chars)
    try:
        if chunk_id:
            hits = await db.related_to_chunk(conn, chunk_id, k, same_document)
        else:
            hits = await db.related_to_document(conn, document_id, k, same_document)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from None
    return {"hits": [_hit_dict(h, cap) for h in hits]}


@app.get("/v1/stats", dependencies=[Depends(check_auth)])
async def stats_endpoint(
    limit: int | None = None, conn: psycopg.AsyncConnection = Depends(get_conn)
):
    """Index size plus the most recent ingestion runs."""
    limit = db.clamp(limit, 5, settings.tool_max_limit)
    runs = await db.ingest_history(conn, limit)
    return {**await db.stats(conn), "runs": [asdict(r) for r in runs]}


@app.post("/v1/chat/completions", dependencies=[Depends(check_auth)])
async def chat_completions(request: Request, conn: psycopg.AsyncConnection = Depends(get_conn)):
    body: dict[str, Any] = await request.json()
    http: httpx.AsyncClient = request.app.state.http
    messages: list[dict] = list(body.get("messages") or [])
    requested_model = body.get("model")
    is_task = _is_task_request(body)
    body["model"] = settings.chat_model
    body.pop("metadata", None)
    apply_thinking_mode(body)

    sources: list[dict] = []
    query = _last_user_query(messages)
    if query and not is_task:
        t0 = time.monotonic()
        try:
            hits = await retrieve(conn, http, query)
        except Exception:
            log.exception("retrieval failed; answering without context")
            hits = []
        context, sources = build_context(hits)
        log.info(
            "retrieved %d chunks in %.2fs for %r", len(sources), time.monotonic() - t0, query[:80]
        )
        if sources:
            log.info(
                "source links: %s",
                ", ".join(f"[{s['n']}] {s['uri'] or s['source_id']}" for s in sources),
            )
        system = {"role": "system", "content": SYSTEM_PROMPT.format(context=context or "(none)")}
        # keep a client-provided system prompt, but put ours first
        messages = [system] + messages
    body["messages"] = messages

    if body.get("stream"):
        headers = {"X-Raginis-Sources": json.dumps(sources, ensure_ascii=True)[:7000]}
        return StreamingResponse(
            chat_stream(http, body), media_type="text/event-stream", headers=headers
        )
    result = await chat(http, body)  # upstream failures -> json_upstream_error
    result["model"] = requested_model or settings.served_model_id
    result["raginis"] = {"sources": sources}
    return JSONResponse(result)


def main() -> None:
    import uvicorn

    logging.basicConfig(
        level=settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # Docling's per-document INFO chatter adds nothing here; keep its warnings.
    logging.getLogger("docling").setLevel(logging.WARNING)
    uvicorn.run(
        "raginis.server:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
