"""OpenAI-compatible RAG proxy. Open WebUI (or any OpenAI client) talks to this server; it
retrieves context from pgvector, prepends it as a system message and forwards the request to the
upstream OpenAI-compatible server (Qwen3.8-Flash)."""

from __future__ import annotations

import json
import logging
import time
from contextlib import asynccontextmanager
from typing import Any

import httpx
import psycopg
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from raginis import __version__, db
from raginis.config import settings
from raginis.llm import apply_thinking_mode, chat, chat_stream, make_async_client
from raginis.retrieval import SYSTEM_PROMPT, build_context, retrieve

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
    if auth != f"Bearer {settings.api_key}":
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
async def search(q: str, k: int | None = None, request: Request = None,
                 conn: psycopg.AsyncConnection = Depends(get_conn)):
    hits = await retrieve(conn, request.app.state.http, q, k)
    return {"query": q, "hits": [h.__dict__ for h in hits]}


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
        log.info("retrieved %d chunks in %.2fs for %r", len(sources), time.monotonic() - t0,
                 query[:80])
        if sources:
            log.info("source links: %s", ", ".join(
                f"[{s['n']}] {s['uri'] or s['source_id']}" for s in sources))
        system = {"role": "system", "content": SYSTEM_PROMPT.format(context=context or "(none)")}
        # keep a client-provided system prompt, but put ours first
        messages = [system] + messages
    body["messages"] = messages

    if body.get("stream"):
        headers = {"X-Raginis-Sources": json.dumps(sources, ensure_ascii=True)[:7000]}
        return StreamingResponse(
            chat_stream(http, body), media_type="text/event-stream", headers=headers
        )
    try:
        result = await chat(http, body)
    except httpx.HTTPStatusError as e:
        return JSONResponse(status_code=e.response.status_code,
                            content={"error": {"message": e.response.text}})
    result["model"] = requested_model or settings.served_model_id
    result["raginis"] = {"sources": sources}
    return JSONResponse(result)


def main() -> None:
    import uvicorn

    logging.basicConfig(level=settings.log_level.upper(),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run("raginis.server:app", host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
