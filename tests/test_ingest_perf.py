"""Ingestion performance paths: parallel prepare workers, batched touch updates and
concurrent embedding batches. All offline - sources, Docling and the embedding server are
replaced by fakes."""

from __future__ import annotations

import threading
import time

import pytest

from raginis import db, ingest, llm
from raginis.config import settings
from raginis.sources import SourceItem


@pytest.fixture
def pl_settings(monkeypatch):
    monkeypatch.setattr(settings, "paperless_url", "http://dock.lan:8081/")
    monkeypatch.setattr(settings, "paperless_public_url", "")
    monkeypatch.setattr(settings, "paperless_token", "tok")


class Chunk:
    ord = 0
    heading = None
    text = "body"
    embed_text = "body"


class FakeSrc:
    name = "paperless"

    def __init__(self, items: list[SourceItem], fail_ids: set[str] = frozenset()) -> None:
        self.items = items
        self.fail_ids = fail_ids
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def list(self):
        yield from self.items

    def fetch(self, item):
        with self._lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            time.sleep(0.02)  # simulate network latency so overlap is observable
            if item.source_id in self.fail_ids:
                raise OSError("connection reset")
            return b"text of " + item.source_id.encode()
        finally:
            with self._lock:
                self.in_flight -= 1

    def close(self):
        pass


def _items(n: int) -> list[SourceItem]:
    return [
        SourceItem(
            source="paperless",
            source_id=str(i),
            title=f"doc {i}",
            name=f"paperless-{i}.md",
            version="v",
        )
        for i in range(1, n + 1)
    ]


def _wire_run(monkeypatch, conn, src: FakeSrc) -> None:
    monkeypatch.setattr(db, "start_run", lambda c, name: 1)
    monkeypatch.setattr(db, "finish_run", lambda c, run_id, stats, error: None)
    monkeypatch.setattr(db, "prune_unseen", lambda c, name, started: 0)
    monkeypatch.setattr(db, "get_document", lambda c, source, source_id: None)
    monkeypatch.setattr(ingest, "extract_chunks", lambda *a, **k: [Chunk()])
    monkeypatch.setattr(ingest, "embed_sync", lambda gen: [[0.0] * 3 for _ in gen])
    monkeypatch.setattr(db, "find_by_sha", lambda c, sha, exclude_id: None)
    monkeypatch.setattr(db, "upsert_document", lambda c, **kw: 4)
    monkeypatch.setattr(db, "replace_chunks", lambda c, doc_id, chunks, embeddings: None)
    monkeypatch.setattr(db, "delete_chunks", lambda c, doc_id: None)
    monkeypatch.setattr(ingest, "_make_source", lambda name: src)


class TouchConn:
    """Records only the statements relevant to batched touches."""

    def __init__(self) -> None:
        self.touches: list[tuple] = []
        self.commits = 0

    def execute(self, sql: str, params=None):
        if "last_seen_at=%s WHERE id = ANY" in sql:
            self.touches.append((params[0], list(params[1])))
        return self

    def commit(self):
        self.commits += 1


def test_touch_documents_batches_into_one_update():
    conn = TouchConn()
    db.touch_documents(conn, [1, 2, 3], "now")
    assert conn.touches == [(("now", [1, 2, 3]),)] or conn.touches == [("now", [1, 2, 3])]
    db.touch_documents(conn, [], "now")
    assert len(conn.touches) == 1  # empty list is a no-op


def test_unchanged_documents_are_touched_in_batches(monkeypatch, pl_settings):
    conn = TouchConn()
    monkeypatch.setattr(db, "start_run", lambda c, name: 1)
    monkeypatch.setattr(db, "finish_run", lambda c, run_id, stats, error: None)
    monkeypatch.setattr(db, "prune_unseen", lambda c, name, started: 0)
    monkeypatch.setattr(
        db,
        "get_document",
        lambda c, source, source_id: db.DocRecord(
            id=int(source_id), version="v", content_sha256="x", duplicate_of=None
        ),
    )
    touched: list[int] = []
    monkeypatch.setattr(
        db, "touch_document", lambda c, doc_id, started, uri: touched.append(doc_id)
    )
    monkeypatch.setattr(ingest, "_TOUCH_FLUSH_SIZE", 3)

    # workers=1 keeps the run deterministic; batching is orthogonal to parallelism
    monkeypatch.setattr(settings, "ingest_workers", 1)
    src = FakeSrc(_items(7))
    monkeypatch.setattr(ingest, "_make_source", lambda name: src)
    stats = ingest.run_source(conn, "paperless", full=False, prune=True)
    assert stats["skipped"] == 7 and stats["failed"] == 0
    assert touched == []  # nobody is touched one-by-one any more
    # 7 unchanged documents with flush size 3 -> batched UPDATEs of 3 + 3 + 1
    assert [ids for _, ids in conn.touches] == [[1, 2, 3], [4, 5, 6], [7]]


def test_parallel_workers_overlap_fetches_and_keep_results(monkeypatch, pl_settings):
    monkeypatch.setattr(settings, "ingest_workers", 4)
    conn = FakeConnForRun()
    src = FakeSrc(_items(8), fail_ids={"3"})
    _wire_run(monkeypatch, conn, src)
    stats = ingest.run_source(conn, "paperless", full=False, prune=True)
    assert stats["seen"] == 8
    assert stats["indexed"] == 7
    assert stats["failed"] == 1  # one bad document never aborts the run
    assert src.max_in_flight > 1  # fetches actually overlapped


class FakeConnForRun:
    """Minimal connection double for run_source (no rows needed; lookups are patched)."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params=None):
        self.statements.append((sql, params or ()))
        return self

    def commit(self):
        self.statements.append(("COMMIT", ()))

    def rollback(self):
        self.statements.append(("ROLLBACK", ()))


def test_workers_never_touch_the_connection(monkeypatch, pl_settings):
    """psycopg connections are not thread-safe: a lookup in a prepare worker colliding with
    the consumer's COMMIT/ROLLBACK raises 'another command is already in progress'. The
    version lookup must therefore happen on the main thread only."""
    monkeypatch.setattr(settings, "ingest_workers", 4)
    main_thread = threading.get_ident()
    violations: list[str] = []

    class ThreadGuardConn(FakeConnForRun):
        def _guard(self):
            if threading.get_ident() != main_thread:
                violations.append(threading.current_thread().name)

        def execute(self, sql, params=None):
            self._guard()
            return super().execute(sql, params)

        def commit(self):
            self._guard()
            super().commit()

        def rollback(self):
            self._guard()
            super().rollback()

    conn = ThreadGuardConn()
    src = FakeSrc(_items(24))
    _wire_run(monkeypatch, conn, src)
    stats = ingest.run_source(conn, "paperless", full=False, prune=True)
    assert not violations, f"connection used from worker threads: {violations[:3]}"
    assert stats["seen"] == 24 and stats["indexed"] == 24 and stats["failed"] == 0


# --- concurrent embedding batches --------------------------------------------------


class EmbedServer:
    """Counts concurrent /embeddings requests and answers with deterministic vectors."""

    def __init__(self) -> None:
        self.in_flight = 0
        self.max_in_flight = 0
        self.seen_inputs: list[list[str]] = []
        self.n = 0  # vectors issued so far, so every vector is globally unique
        self._lock = threading.Lock()

    def post(self, url, json=None):
        with self._lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.seen_inputs.append(json["input"])
            start = self.n
            self.n += len(json["input"])
        try:
            time.sleep(0.02)
            return _Response(
                [
                    {"index": i, "embedding": [float(start + i)] * settings.embedding_dimensions}
                    for i in range(len(json["input"]))
                ]
            )
        finally:
            with self._lock:
                self.in_flight -= 1


class _Response:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return {"data": self._data}


def test_embed_sends_batches_concurrently_and_keeps_order(monkeypatch):
    monkeypatch.setattr(settings, "embedding_batch_size", 2)
    monkeypatch.setattr(settings, "embed_concurrency", 4)
    server = EmbedServer()
    monkeypatch.setattr(llm.httpx, "Client", lambda **kw: _FakeClient(server))
    texts = [f"t{i}" for i in range(10)]
    out = llm.embed_sync(texts)
    # each vector encodes its global position -> order must match the input exactly
    dim = settings.embedding_dimensions
    assert out == [[float(i)] * dim for i in range(10)]
    assert server.max_in_flight > 1  # batches were posted in parallel
    assert sum(len(b) for b in server.seen_inputs) == 10


def test_embed_serialises_when_concurrency_is_one(monkeypatch):
    monkeypatch.setattr(settings, "embedding_batch_size", 2)
    monkeypatch.setattr(settings, "embed_concurrency", 1)
    server = EmbedServer()
    monkeypatch.setattr(llm.httpx, "Client", lambda **kw: _FakeClient(server))
    out = llm.embed_sync(["aa", "bbb", "c"])
    dim = settings.embedding_dimensions
    assert out == [[0.0] * dim, [1.0] * dim, [2.0] * dim]
    assert server.max_in_flight == 1


class _FakeClient:
    def __init__(self, server):
        self.server = server

    def post(self, url, json=None):
        return self.server.post(url, json=json)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None
