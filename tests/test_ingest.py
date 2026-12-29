"""Ingestion pipeline: fetch + extract in worker threads, DB on the main thread, batched
touches, and the shared concurrent embedder. No Postgres, no network."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Iterator

import httpx
import pytest

from raginis import db, ingest, llm
from raginis.config import settings
from raginis.extract import Chunk
from raginis.sources import SourceItem

MAIN = threading.main_thread()


def _on_main() -> None:
    assert threading.current_thread() is MAIN, "DB access from a worker thread"


class Conn:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    def commit(self) -> None:
        _on_main()
        self.commits += 1

    def rollback(self) -> None:
        _on_main()
        self.rollbacks += 1


class Store:
    """In-memory stand-in for the documents table, wired into `db.*` via monkeypatch."""

    def __init__(self, monkeypatch, existing: dict[str, db.DocRecord] | None = None) -> None:
        self.docs: dict[str, db.DocRecord] = dict(existing or {})
        self.next_id = 100 + len(self.docs)
        self.committed: list[str] = []  # source_ids in upsert order
        self.touched_single: list[int] = []
        self.touch_batches: list[list[tuple[int, str | None]]] = []
        self.finished: list[tuple[dict, str | None]] = []
        self.embedded: list[int] = []

        def guard(fn):
            def wrapper(*a, **k):
                _on_main()
                return fn(*a, **k)

            return wrapper

        monkeypatch.setattr(db, "start_run", guard(lambda c, name: 1))
        monkeypatch.setattr(
            db,
            "finish_run",
            guard(lambda c, run_id, stats, err: self.finished.append((stats, err))),
        )
        monkeypatch.setattr(db, "prune_unseen", guard(lambda c, name, started: 0))
        monkeypatch.setattr(db, "get_document", guard(lambda c, s, sid: self.docs.get(sid)))
        monkeypatch.setattr(db, "find_by_sha", guard(self._find_by_sha))
        monkeypatch.setattr(db, "upsert_document", guard(self._upsert))
        monkeypatch.setattr(db, "delete_chunks", guard(lambda c, doc_id: None))
        monkeypatch.setattr(db, "promote_duplicates", guard(lambda c, doc_id: None))
        monkeypatch.setattr(
            db, "replace_chunks", guard(lambda c, doc_id, chunks, emb: self.embedded.append(doc_id))
        )
        monkeypatch.setattr(
            db,
            "touch_document",
            guard(lambda c, doc_id, started, uri: self.touched_single.append(doc_id)),
        )
        monkeypatch.setattr(
            db,
            "touch_documents",
            guard(lambda c, rows, started: self.touch_batches.append(list(rows))),
        )

    def _find_by_sha(self, c, sha, exclude_id):
        for d in sorted(self.docs.values(), key=lambda d: d.id):
            if d.content_sha256 == sha and d.duplicate_of is None and d.id != exclude_id:
                return d.id
        return None

    def _upsert(self, c, **kw):
        sid = kw["source_id"]
        existing = self.docs.get(sid)
        doc_id = existing.id if existing else self.next_id
        if not existing:
            self.next_id += 1
        self.docs[sid] = db.DocRecord(doc_id, kw["version"], kw["sha"], kw["duplicate_of"])
        self.committed.append(sid)
        return doc_id


class FakeSource:
    name = "paperless"

    def __init__(
        self,
        items: list[SourceItem],
        texts: dict[str, str],
        failing: set[str] = frozenset(),
        delays: dict[str, float] | None = None,
        list_fails_after: int | None = None,
    ) -> None:
        self.items, self.texts, self.failing = items, texts, failing
        self.delays = delays or {}
        self.list_fails_after = list_fails_after
        self.fetch_threads: list[threading.Thread] = []
        self.closed = False

    def list(self) -> Iterator[SourceItem]:
        for i, item in enumerate(self.items):
            if self.list_fails_after is not None and i == self.list_fails_after:
                raise httpx.ReadTimeout("listing died")
            yield item

    def fetch(self, item: SourceItem) -> bytes:
        self.fetch_threads.append(threading.current_thread())
        time.sleep(self.delays.get(item.source_id, 0))
        if item.source_id in self.failing:
            raise OSError("connection reset")
        return self.texts[item.source_id].encode()

    def close(self) -> None:
        self.closed = True


class FakeEmbedder:
    instances = 0

    def __init__(self) -> None:
        FakeEmbedder.instances += 1
        self.closed = False

    def embed(self, texts):
        _on_main()
        return [[0.0] for _ in texts]

    def close(self) -> None:
        self.closed = True


def _item(sid: str, version: str = "v1") -> SourceItem:
    return SourceItem(
        source="paperless",
        source_id=sid,
        title=sid,
        name=f"paperless-{sid}.md",
        version=version,
        uri=f"https://docs.example.org/documents/{sid}/details",
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def pipeline(monkeypatch):
    """Patch extraction + embedding; return a runner taking (source, workers, existing)."""
    monkeypatch.setattr(
        ingest,
        "extract_chunks",
        lambda name, data, title=None: [Chunk(0, None, data.decode(), data.decode())],
    )
    monkeypatch.setattr(ingest, "Embedder", FakeEmbedder)

    def run(source: FakeSource, workers: int, existing=None):
        monkeypatch.setattr(settings, "ingest_workers", workers)
        monkeypatch.setattr(ingest, "_make_source", lambda name: source)
        store = Store(monkeypatch, existing)
        conn = Conn()
        stats = ingest.run_source(conn, "paperless", full=False, prune=True)
        return stats, store, conn

    return run


def _mixed_listing():
    """new a, b; c duplicates b's text; d unchanged; e same version-bump identical text;
    f changed text."""
    texts = {"a": "alpha", "b": "beta", "c": "beta", "d": "delta", "e": "eps", "f": "new-f"}
    items = [_item(s) for s in "abc"] + [_item("d", "old"), _item("e", "v2"), _item("f", "v2")]
    existing = {
        "d": db.DocRecord(1, "old", _sha("delta"), None),
        "e": db.DocRecord(2, "v1", _sha("eps"), None),
        "f": db.DocRecord(3, "v1", _sha("old-f"), None),
    }
    return items, texts, existing


@pytest.mark.parametrize("workers", [1, 4])
def test_pipeline_matches_serial_outcome_and_commit_order(pipeline, workers):
    items, texts, existing = _mixed_listing()
    # The earliest documents are the slowest, so an unordered pipeline would commit c before
    # b and record b as the duplicate of c instead of the other way round.
    delays = {"a": 0.08, "b": 0.05, "c": 0.0, "e": 0.0, "f": 0.0}
    source = FakeSource(items, texts, delays=delays)

    stats, store, conn = pipeline(source, workers, existing)

    assert dict(stats) == {"seen": 6, "indexed": 4, "skipped": 2, "pruned": 0}
    assert store.committed == ["a", "b", "c", "e", "f"]
    assert store.docs["c"].duplicate_of == store.docs["b"].id
    assert store.touch_batches == [[(1, items[3].uri)]] and store.touched_single == []
    assert sorted(store.embedded) == sorted([store.docs[s].id for s in "abf"])
    assert source.closed and store.finished[0][1] is None
    worker_threads = {t for t in source.fetch_threads if t is not MAIN}
    assert bool(worker_threads) is (workers > 1)


def test_worker_failure_keeps_previous_version_and_continues(pipeline):
    items = [_item("a"), _item("b", "v2"), _item("c")]
    texts = {"a": "alpha", "c": "gamma"}
    existing = {"b": db.DocRecord(7, "v1", _sha("old-b"), None)}
    source = FakeSource(items, texts, failing={"b"})

    stats, store, conn = pipeline(source, 4, existing)

    assert dict(stats) == {"seen": 3, "indexed": 2, "failed": 1, "pruned": 0}
    assert store.committed == ["a", "c"]
    assert store.touched_single == [7]  # previous version marked as seen, not pruned
    assert conn.rollbacks == 1
    assert store.finished[0][1] is None


def test_unchanged_documents_are_touched_in_batches_with_their_uri(pipeline):
    n = ingest._TOUCH_FLUSH_SIZE * 2 + 5
    items = [_item(str(i), "same") for i in range(n)]
    existing = {str(i): db.DocRecord(i, "same", "x", None) for i in range(n)}
    source = FakeSource(items, {})

    stats, store, conn = pipeline(source, 4, existing)

    assert dict(stats) == {"seen": n, "skipped": n, "pruned": 0}
    assert [len(b) for b in store.touch_batches] == [100, 100, 5]
    assert store.touch_batches[0][0] == (0, items[0].uri)
    assert store.touched_single == [] and source.fetch_threads == []
    assert conn.commits == len(store.touch_batches) + 1  # + prune


def test_listing_failure_aborts_the_run_without_hanging(pipeline):
    items = [_item(s) for s in "abcdef"]
    texts = {s: s for s in "abcdef"}
    source = FakeSource(items, texts, delays={s: 0.02 for s in "abcdef"}, list_fails_after=4)

    stats, store, conn = pipeline(source, 2, {})

    assert stats["seen"] == 4 and "ReadTimeout" in store.finished[0][1]
    assert store.touch_batches == [] and source.closed


def test_embedder_is_created_once_per_run_and_closed(pipeline):
    before = FakeEmbedder.instances
    items = [_item(s) for s in "abc"]
    pipeline(FakeSource(items, {s: s for s in "abc"}), 4, {})
    assert FakeEmbedder.instances == before + 1


# ------------------------------------------------------------------ Embedder (llm.py)


@pytest.fixture
def embed_server(monkeypatch):
    """Mock /embeddings that answers text "t-N" with the vector [N, 0]; the first batch is the
    slowest so completion order differs from submission order."""
    monkeypatch.setattr(settings, "embedding_dimensions", 2)
    monkeypatch.setattr(settings, "embedding_batch_size", 2)
    calls: list[list[str]] = []
    clients = 0

    def handler(request: httpx.Request) -> httpx.Response:
        texts = json.loads(request.read())["input"]
        calls.append(texts)
        batch_no = len(calls)
        if batch_no == 1:
            time.sleep(0.05)
        data = [
            {"index": i, "embedding": [float(t.split("-")[1]), 0.0]} for i, t in enumerate(texts)
        ]
        return httpx.Response(200, json={"data": data})

    original = llm._client_kwargs

    def kwargs():
        nonlocal clients
        clients += 1
        return {**original(), "transport": httpx.MockTransport(handler)}

    monkeypatch.setattr(llm, "_client_kwargs", kwargs)
    return calls, lambda: clients


@pytest.mark.parametrize("concurrency", [1, 3])
def test_embedder_keeps_input_order_and_reuses_one_client(embed_server, concurrency):
    calls, clients = embed_server
    texts = [f"t-{i}" for i in range(7)]
    with llm.Embedder(concurrency=concurrency) as e:
        vectors = e.embed(texts)
        vectors2 = e.embed(texts[:3])
    assert [v[0] for v in vectors] == [float(i) for i in range(7)]
    assert [v[0] for v in vectors2] == [0.0, 1.0, 2.0]
    assert len(calls) == 4 + 2 and all(len(b) <= 2 for b in calls)
    assert clients() == 1


def test_embedder_propagates_bad_dimension(embed_server, monkeypatch):
    monkeypatch.setattr(settings, "embedding_dimensions", 3)
    with llm.Embedder(concurrency=2) as e, pytest.raises(RuntimeError, match="dimension"):
        e.embed(["t-0", "t-1", "t-2"])


def test_embed_sync_wrapper_still_works(embed_server):
    assert [v[0] for v in llm.embed_sync(["t-0", "t-1", "t-2"])] == [0.0, 1.0, 2.0]
    assert llm.embed_sync([]) == []
