"""Read-only JSON API backing the Open WebUI tool (/v1/documents, /v1/related, /v1/stats and the
`source` filter on /v1/search), plus the sandbox contract of the raginis_tool.py plugin."""

from __future__ import annotations

import ast
import asyncio
import datetime as dt
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from raginis import db
from raginis.config import settings
from raginis.db import Hit
from raginis.server import app

TOOL_PATH = Path(__file__).resolve().parents[1] / "integrations" / "openwebui" / "raginis_tool.py"


def run(coro):
    return asyncio.run(coro)


def _hit(chunk_id: int = 1, document_id: int = 7, **kw) -> Hit:
    return Hit(
        chunk_id=chunk_id,
        document_id=document_id,
        ord=0,
        heading=kw.pop("heading", "Section"),
        content=kw.pop("content", "body text"),
        title=kw.pop("title", "Invoice"),
        uri="https://cloud.example.org/f/4242",
        source=kw.pop("source", "nextcloud"),
        source_id="/Documents/invoice.pdf",
        score=kw.pop("score", 0.5),
    )


class FakeAsyncConn:
    """Records statements and replays queued rows instead of talking to Postgres."""

    closed = False

    def __init__(self, results: list | None = None) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self.results: list = list(results or [])

    async def execute(self, sql: str, params=None):
        self.calls.append((sql, tuple(params or ())))
        rows = self.results.pop(0) if self.results else []

        class Result:
            async def fetchall(self):
                return rows

            async def fetchone(self):
                return rows[0] if rows else None

        return Result()


# ------------------------------------------------------------------ db layer


def test_vector_search_passes_source_filter():
    conn = FakeAsyncConn([[]])
    run(db.vector_search(conn, [0.0] * 4, 10, "paperless"))
    sql, params = conn.calls[0]
    assert "d.source = %s" in sql
    assert params == ([0.0] * 4, "paperless", "paperless", [0.0] * 4, 10)


def test_text_search_without_filter_sends_nulls():
    conn = FakeAsyncConn([[]])
    run(db.text_search(conn, "invoice", 10))
    _, params = conn.calls[0]
    assert params[2:4] == (None, None)


def test_list_documents_filters_and_reports_total():
    row = {
        "id": 3,
        "source": "paperless",
        "source_id": "77",
        "title": "Invoice",
        "uri": "u",
        "mime": "application/pdf",
        "indexed_at": dt.datetime(2026, 1, 2),
        "last_seen_at": dt.datetime(2026, 1, 3),
        "chunk_count": 2,
        "total": 41,
    }
    conn = FakeAsyncConn([[row, row]])
    docs, total = run(
        db.list_documents(
            conn, query="invo", source="paperless", mime="application/", limit=2, offset=4
        )
    )
    assert total == 41
    assert len(docs) == 2 and docs[0].chunk_count == 2
    assert not hasattr(docs[0], "total")
    sql, params = conn.calls[0]
    assert "ILIKE" in sql and "LIMIT %s OFFSET %s" in sql
    assert params == (
        "paperless",
        "paperless",
        "application/%",
        "application/%",
        "invo",
        "invo",
        "invo",
        2,
        4,
    )


def test_list_documents_empty_result_has_zero_total():
    assert run(db.list_documents(FakeAsyncConn([[]]), query="nothing")) == ([], 0)


def test_get_document_full_caps_chunk_content():
    doc = {
        "id": 5,
        "source": "nextcloud",
        "source_id": "/a.txt",
        "title": "A",
        "uri": None,
        "mime": "text/plain",
        "indexed_at": dt.datetime(2026, 1, 1),
        "last_seen_at": dt.datetime(2026, 1, 1),
        "chunk_count": 1,
    }
    conn = FakeAsyncConn([[doc], [{"id": 9, "ord": 0, "heading": None, "content": "abcdefghij"}]])
    found = run(db.get_document_full(conn, 5, max_chars=4))
    assert found is not None
    stored_doc, chunks = found
    assert stored_doc.id == 5
    assert chunks[0].content == "abcd…" and chunks[0].truncated is True
    assert run(db.get_document_full(FakeAsyncConn([[]]), 999, 100)) is None


def test_related_to_chunk_excludes_own_document_unless_asked():
    emb = [0.0] * 4
    conn = FakeAsyncConn([[{"embedding": emb}], []])
    run(db.related_to_chunk(conn, 11, 5, same_document=False))
    anchor_sql, anchor_params = conn.calls[0]
    assert "FROM chunks WHERE id = %s" in anchor_sql and anchor_params == (11,)
    sql, params = conn.calls[1]
    assert "c.id <> %s" in sql
    assert params == (emb, 11, False, 11, emb, 5)


def test_related_to_chunk_unknown_id_raises():
    with pytest.raises(LookupError):
        run(db.related_to_chunk(FakeAsyncConn([[]]), 12345, 5))


def test_related_to_document_uses_embedding_centroid():
    emb = [0.0] * 4
    conn = FakeAsyncConn([[{"embedding": emb}], []])
    run(db.related_to_document(conn, 8, 3))
    anchor_sql, anchor_params = conn.calls[0]
    assert "avg(embedding)" in anchor_sql and anchor_params == (8,)
    assert conn.calls[1][1] == (emb, False, 8, emb, 3)


def test_related_to_document_distinguishes_missing_from_empty():
    # centroid exists but every candidate belongs to the same document -> empty, not an error
    conn = FakeAsyncConn([[{"embedding": [0.0]}], []])
    assert run(db.related_to_document(conn, 8, 3)) == []
    # no centroid and no such document -> LookupError so the API can answer 404
    with pytest.raises(LookupError):
        run(db.related_to_document(FakeAsyncConn([[{"embedding": None}], []]), 424242, 3))


def test_ingest_history_reads_run_rows():
    run_row = {
        "id": 1,
        "source": "nextcloud",
        "started_at": dt.datetime(2026, 1, 1),
        "finished_at": dt.datetime(2026, 1, 1),
        "seen": 10,
        "indexed": 1,
        "skipped": 8,
        "failed": 1,
        "pruned": 0,
        "error": None,
    }
    conn = FakeAsyncConn([[run_row]])
    runs = run(db.ingest_history(conn, 5))
    assert runs[0].source == "nextcloud" and runs[0].indexed == 1
    assert conn.calls[0][1] == (5,)


def test_clamp_bounds_client_supplied_counts():
    assert db.clamp(None, 8, 50) == 8
    assert db.clamp(500, 8, 50) == 50
    assert db.clamp(-3, 8, 50) == 1


def test_truncate_flags_cut_text():
    assert db.truncate("short", 10) == ("short", False)
    assert db.truncate("exactly10!", 10) == ("exactly10!", False)
    assert db.truncate("longer text", 6) == ("longer…", True)


# ------------------------------------------------------------------ HTTP layer


@pytest.fixture
def client(monkeypatch):
    """TestClient backed by a recording connection; retrieval and stats are canned.

    Deliberately built without `with`: the lifespan would open a real database connection.
    """
    conn = FakeAsyncConn()
    app.state.db = conn
    app.state.http = None

    async def fake_retrieve(conn_, http, query, k=None, source=None):
        fake_retrieve.calls.append((query, k, source))
        return [_hit(content="x" * 5000)]

    fake_retrieve.calls = []
    monkeypatch.setattr("raginis.server.retrieve", fake_retrieve)

    async def fake_stats(conn_):
        return {"documents": 4, "duplicates": 1, "chunks": 12, "last_ingest": None}

    monkeypatch.setattr(db, "stats", fake_stats)
    c = TestClient(app)
    c.conn = conn
    c.retrieve = fake_retrieve
    return c


def test_search_applies_source_and_clamps_k(client):
    r = client.get("/v1/search", params={"q": "invoice", "k": 999, "source": "paperless"})
    assert r.status_code == 200
    body = r.json()["hits"][0]
    assert body["truncated"] is True
    assert body["content"] == "x" * settings.tool_default_chars + "…"
    assert client.retrieve.calls[-1] == ("invoice", settings.tool_max_limit, "paperless")


def test_search_rejects_unknown_source(client):
    r = client.get("/v1/search", params={"q": "x", "source": "dropbox"})
    assert r.status_code == 400
    assert "dropbox" in r.json()["error"]["message"]


def test_documents_endpoint_shape(client):
    row = {
        "id": 3,
        "source": "paperless",
        "source_id": "77",
        "title": "Invoice",
        "uri": "u",
        "mime": "application/pdf",
        "indexed_at": "2026-01-02T00:00:00Z",
        "last_seen_at": "2026-01-03T00:00:00Z",
        "chunk_count": 2,
        "total": 41,
    }
    client.conn.results = [[row]]
    r = client.get("/v1/documents", params={"q": "inv", "limit": 500, "offset": -5})
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 41 and body["count"] == 1 and body["offset"] == 0
    assert body["documents"][0]["title"] == "Invoice"
    assert client.conn.calls[-1][1][-2] == settings.tool_max_limit  # limit clamped


def test_document_detail_truncates_and_404s(client):
    doc = {
        "id": 5,
        "source": "nextcloud",
        "source_id": "/a.txt",
        "title": "A",
        "uri": None,
        "mime": "text/plain",
        "indexed_at": "2026-01-01T00:00:00Z",
        "last_seen_at": "2026-01-01T00:00:00Z",
        "chunk_count": 1,
    }
    client.conn.results = [[doc], [{"id": 9, "ord": 0, "heading": None, "content": "y" * 50}]]
    r = client.get("/v1/documents/5", params={"max_chars": 6})
    assert r.status_code == 200
    body = r.json()
    assert body["chunk_count"] == 1  # count stays separate from the chunk bodies
    assert body["chunks"][0]["content"] == "yyyyyy…"
    assert body["chunks"][0]["truncated"] is True

    client.conn.results = [[]]
    assert client.get("/v1/documents/404").status_code == 404


def test_related_requires_exactly_one_anchor(client):
    assert client.get("/v1/related").status_code == 400
    both = client.get("/v1/related", params={"document_id": 1, "chunk_id": 2})
    assert both.status_code == 400


def test_related_maps_lookup_error_to_404(client):
    client.conn.results = [[]]
    assert client.get("/v1/related", params={"chunk_id": 999}).status_code == 404

    client.conn.results = [[{"embedding": [0.0, 0.0]}], [_hit().__dict__]]
    r = client.get("/v1/related", params={"chunk_id": 1, "same_document": "true"})
    assert r.status_code == 200
    assert r.json()["hits"][0]["chunk_id"] == 1
    assert client.conn.calls[-1][1][2] is True  # same_document reaches the SQL


def test_related_caps_passages_like_search(client):
    client.conn.results = [[{"embedding": [0.0]}], [_hit(content="z" * 100).__dict__]]
    hit = client.get("/v1/related", params={"chunk_id": 1, "max_chars": 10}).json()["hits"][0]
    assert hit["content"] == "z" * 10 + "…" and hit["truncated"] is True


def test_upstream_failure_is_a_json_502(client, monkeypatch):
    import httpx

    async def unreachable(conn_, http, query, k=None, source=None):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("raginis.server.retrieve", unreachable)
    r = client.get("/v1/search", params={"q": "x"})
    assert r.status_code == 502
    assert r.json()["error"]["type"] == "upstream_error"
    assert "connection refused" in r.json()["error"]["message"]


def test_bad_parameter_types_return_json_error(client):
    r = client.get("/v1/documents/not-a-number")
    assert r.status_code == 422
    assert "doc_id" in r.json()["error"]["message"]


def test_stats_includes_recent_runs(client):
    run_row = {
        "id": 2,
        "source": "nextcloud",
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": "2026-01-01T01:00:00Z",
        "seen": 10,
        "indexed": 1,
        "skipped": 8,
        "failed": 1,
        "pruned": 0,
        "error": "boom",
    }
    client.conn.results = [[run_row]]
    body = client.get("/v1/stats").json()
    assert body["documents"] == 4
    assert body["runs"][0]["error"] == "boom"


def test_auth_still_required_on_new_endpoints(monkeypatch):
    monkeypatch.setattr(settings, "api_key", "secret")
    app.state.db = FakeAsyncConn([[]])
    app.state.http = None
    c = TestClient(app)
    assert c.get("/v1/documents").status_code == 401
    assert c.get("/v1/stats").status_code == 401
    assert c.get("/v1/documents", headers={"Authorization": "Bearer secret"}).status_code == 200


# ------------------------------------------------------------------ tool plugin


def _tool_namespace() -> dict:
    """Exec the plugin with pydantic names available, like the Open WebUI host does."""
    from pydantic import BaseModel, Field

    ns: dict = {"BaseModel": BaseModel, "Field": Field, "__name__": "raginis_tool"}
    exec(compile(TOOL_PATH.read_text(encoding="utf-8"), str(TOOL_PATH), "exec"), ns)
    return ns


def test_plugin_public_methods_are_async():
    """The Monty sandbox rejects synchronous public methods with HTTP 400 at save time."""
    tree = ast.parse(TOOL_PATH.read_text(encoding="utf-8"))
    tools = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Tools")
    public = [
        n
        for n in tools.body
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and not n.name.startswith("_")
    ]
    assert {n.name for n in public} == {
        "raginis_search",
        "raginis_list_documents",
        "raginis_get_document",
        "raginis_related",
        "raginis_index_status",
    }
    assert all(isinstance(n, ast.AsyncFunctionDef) for n in public)
    for n in public:
        assert ast.get_docstring(n), f"{n.name} needs a docstring: it becomes the tool spec"


def test_plugin_frontmatter_and_imports_pass_the_sandbox():
    source = TOOL_PATH.read_text(encoding="utf-8")
    doc = ast.get_docstring(ast.parse(source)) or ""
    frontmatter = doc.split("---")[0]  # the key: value block Open WebUI reads
    assert "title:" in frontmatter and "description:" in frontmatter
    assert "requirements" not in frontmatter  # the sandbox refuses to pip install
    allowed = {"pydantic", "__future__"}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            assert all(a.name.split(".")[0] in allowed for a in node.names), ast.unparse(node)
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] in allowed, ast.unparse(node)


def test_plugin_valves_defaults_are_literals():
    """Monty rebuilds Valves from AST literals only; a computed default fails the save."""
    tree = ast.parse(TOOL_PATH.read_text(encoding="utf-8"))
    tools = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Tools")
    valves = next(n for n in tools.body if isinstance(n, ast.ClassDef) and n.name == "Valves")
    for stmt in valves.body:
        assert isinstance(stmt, ast.AnnAssign) and stmt.value is not None, ast.unparse(stmt)
        node = stmt.value
        if isinstance(node, ast.Call):  # Field(default=..., description=...)
            kwargs = {k.arg: k.value for k in node.keywords}
            node = kwargs.get("default")
            assert node is not None, "Valves fields need an explicit default="
        assert isinstance(node, ast.Constant), ast.unparse(stmt)


def test_plugin_formats_results_without_network():
    ns = _tool_namespace()
    tool = ns["Tools"]()
    calls: list[tuple] = []

    async def fake_http(method, url, params=None, headers=None, json=None, data=None):
        calls.append((method, url, params, headers))
        if url.endswith("/search"):
            return {
                "status": 200,
                "json": {
                    "hits": [
                        {
                            "title": "Invoice",
                            "source": "nextcloud",
                            "source_id": "/a.pdf",
                            "heading": "Total",
                            "uri": "https://cloud.example.org/f/1",
                            "score": 0.42119,
                            "content": "z" * 3000,
                        }
                    ]
                },
            }
        if url.endswith("/documents"):
            return {
                "status": 200,
                "json": {
                    "total": 41,
                    "offset": 0,
                    "count": 1,
                    "documents": [
                        {
                            "id": 3,
                            "title": "Invoice",
                            "source": "paperless",
                            "source_id": "77",
                            "mime": "application/pdf",
                            "chunk_count": 2,
                            "indexed_at": "2026-01-02T00:00:00Z",
                            "uri": "https://docs.example.org/documents/77/details",
                        }
                    ],
                },
            }
        if url.endswith("/documents/3"):
            return {
                "status": 200,
                "json": {
                    "id": 3,
                    "title": "Invoice",
                    "source": "paperless",
                    "source_id": "77",
                    "uri": None,
                    "chunks": [
                        {"id": 1, "ord": 0, "heading": "Page 1", "content": "hello"},
                        {"id": 2, "ord": 1, "heading": None, "content": "world"},
                    ],
                },
            }
        if url.endswith("/related"):
            return {
                "status": 200,
                "json": {
                    "hits": [
                        {
                            "title": "Other",
                            "source": "paperless",
                            "source_id": "78",
                            "content": "text",
                        }
                    ]
                },
            }
        if url.endswith("/stats"):
            return {
                "status": 200,
                "json": {
                    "documents": 4,
                    "duplicates": 1,
                    "chunks": 12,
                    "last_ingest": "2026-01-02T01:00:00Z",
                    "runs": [
                        {
                            "source": "nextcloud",
                            "started_at": "2026-01-02T00:00:00Z",
                            "finished_at": None,
                            "seen": 10,
                            "indexed": 1,
                            "skipped": 8,
                            "failed": 1,
                            "pruned": 0,
                            "error": "auth expired",
                        }
                    ],
                },
            }
        raise AssertionError(url)

    ns["http_request"] = fake_http

    out = run(tool.raginis_search("invoice", k=3, source="nextcloud"))
    assert "[1] Invoice - nextcloud//a.pdf § Total" in out
    assert "[score 0.4212]" in out
    assert out.count("…") == 1  # passage capped by the valve
    method, url, params, headers = calls[-1]
    assert (method, url) == ("GET", "http://localhost:8080/v1/search")
    assert params == {
        "q": "invoice",
        "k": 3,
        "max_chars": tool.valves.max_chars,
        "source": "nextcloud",
    }
    assert headers == {}

    out = run(tool.raginis_list_documents(query="inv"))
    assert "41 matching document(s)" in out and "id=3" in out and "application/pdf" in out

    out = run(tool.raginis_get_document(3))
    assert "--- chunk 0 --- Page 1" in out and "world" in out

    assert "exactly one" in run(tool.raginis_related())
    assert "exactly one" in run(tool.raginis_related(document_id=1, chunk_id=2))
    out = run(tool.raginis_related(document_id=3))
    assert "Related passages" in out and "[1] Other" in out
    assert calls[-1][2] == {
        "document_id": 3,
        "k": tool.valves.top_k,
        "max_chars": tool.valves.max_chars,
        "same_document": "false",
    }

    out = run(tool.raginis_index_status())
    assert "Documents: 4 (1 of them duplicates)" in out
    assert "auth expired" in out and "still running" in out


def test_plugin_reports_errors_as_text():
    ns = _tool_namespace()
    tool = ns["Tools"]()

    async def down(method, url, params=None, headers=None, json=None, data=None):
        raise RuntimeError("Connection refused")

    async def unauthorized(method, url, params=None, headers=None, json=None, data=None):
        return {"status": 401, "json": {"error": {"message": "invalid api key"}}}

    async def not_json(method, url, params=None, headers=None, json=None, data=None):
        return {"status": 200, "json": None, "text": "<html>gateway</html>"}

    for stub, needle in (
        (down, "Connection refused"),
        (unauthorized, "HTTP 401"),
        (not_json, "non-JSON"),
    ):
        ns["http_request"] = stub
        out = run(tool.raginis_search("anything"))
        assert out.startswith("Search failed.") and needle in out
        assert run(tool.raginis_index_status()).startswith("Could not read index status.")
        assert "Listing documents failed" in run(tool.raginis_list_documents())
        assert "Could not load document 5" in run(tool.raginis_get_document(5))
        assert "Looking for related passages failed" in run(tool.raginis_related(chunk_id=1))


def test_plugin_sends_bearer_token_when_valve_set():
    ns = _tool_namespace()
    tool = ns["Tools"]()
    tool.valves.api_key = "secret"
    seen: dict = {}

    async def capture(method, url, params=None, headers=None, json=None, data=None):
        seen.update(headers or {})
        return {"status": 200, "json": {"hits": [], "documents": [], "runs": []}}

    ns["http_request"] = capture
    run(tool.raginis_search("x"))
    assert seen == {"Authorization": "Bearer secret"}


def test_plugin_query_params_are_sandbox_safe_scalars():
    """The sandbox http_request() only takes str/int/float query values - bools must be serialised."""
    ns = _tool_namespace()
    tool = ns["Tools"]()
    seen: dict = {}

    async def strict(method, url, params=None, headers=None, json=None, data=None):
        for key, value in (params or {}).items():
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                raise TypeError(f"Invalid variable type for {key}: {type(value)}")
        seen.update(params or {})
        return {"status": 200, "json": {"hits": []}}

    ns["http_request"] = strict
    assert run(tool.raginis_related(document_id=3)) == "No related passages found."
    assert seen["same_document"] == "false"
    seen.clear()
    run(tool.raginis_related(chunk_id=5, include_same_document=True))
    assert seen["same_document"] == "true"


def test_plugin_survives_missing_http_request():
    """Without the sandbox bridge the tool explains itself instead of raising."""
    ns = _tool_namespace()
    ns.pop("http_request", None)
    tool = ns["Tools"]()
    out = run(tool.raginis_search("x"))
    assert "Search failed." in out and "http_request()" in out
