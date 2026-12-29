"""Citation links: RAGINIS_*_PUBLIC_URL decides the address shown to the user, which is not
necessarily the address raginis crawls. Also covers `raginis-ingest --refresh-uris`."""

from __future__ import annotations

from xml.etree import ElementTree as ET

import pytest

from raginis import db, ingest
from raginis.config import settings
from raginis.db import Hit, StoredDoc
from raginis.ingest import rebuild_uri, refresh_uris
from raginis.retrieval import build_context
from raginis.sources import SourceItem
from raginis.sources.nextcloud import NextcloudSource
from raginis.sources.paperless import PaperlessSource

NC_PROPFIND = """<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:response>
    <d:href>/remote.php/dav/files/bertrand/Documents/invoice.pdf</d:href>
    <d:propstat><d:prop>
      <d:getetag>"abc123"</d:getetag><d:getcontenttype>application/pdf</d:getcontenttype>
      <d:getcontentlength>1234</d:getcontentlength><d:resourcetype/>
      <oc:fileid>4242</oc:fileid>
    </d:prop></d:propstat>
  </d:response>
</d:multistatus>"""


@pytest.fixture
def nc_settings(monkeypatch):
    monkeypatch.setattr(settings, "nextcloud_url", "http://nexidi.lan/")
    monkeypatch.setattr(settings, "nextcloud_public_url", "")
    monkeypatch.setattr(settings, "nextcloud_user", "bertrand")
    monkeypatch.setattr(settings, "nextcloud_password", "app-password")
    monkeypatch.setattr(settings, "nextcloud_folders", ["/Documents"])
    monkeypatch.setattr(settings, "nextcloud_exclude", [])


@pytest.fixture
def pl_settings(monkeypatch):
    monkeypatch.setattr(settings, "paperless_url", "http://dock.lan:8081/")
    monkeypatch.setattr(settings, "paperless_public_url", "")
    monkeypatch.setattr(settings, "paperless_token", "tok")


def _items(source: NextcloudSource, body: str = NC_PROPFIND):
    source._propfind = lambda path: ET.fromstring(body)
    return list(source.list())


def test_nextcloud_exclude_glob_matches_nested_directory_and_descendants(nc_settings, monkeypatch):
    monkeypatch.setattr(settings, "nextcloud_exclude", ["**/bak/**"])
    src = NextcloudSource()
    try:
        assert src._is_excluded("/Documents/Work/bak")
        assert src._is_excluded("/Documents/Work/bak/old/file.pdf")
        assert not src._is_excluded("/Documents/Work/backup/file.pdf")
        requested = []
        src._propfind = lambda path: requested.append(path) or ET.Element("multistatus")
        assert list(src._walk("/Documents/Work/bak", set())) == []
        assert requested == []
    finally:
        src.close()


def test_nextcloud_exclude_glob_star_matches_one_path_component(nc_settings, monkeypatch):
    monkeypatch.setattr(settings, "nextcloud_exclude", ["*/bak/*"])
    src = NextcloudSource()
    try:
        assert src._is_excluded("/Documents/bak/file.pdf")
        assert not src._is_excluded("/Documents/Work/bak/file.pdf")
    finally:
        src.close()


def test_nextcloud_exclude_plain_path_keeps_prefix_behavior(nc_settings, monkeypatch):
    monkeypatch.setattr(settings, "nextcloud_exclude", ["/Photos"])
    src = NextcloudSource()
    try:
        assert src._is_excluded("/Photos/2025/image.jpg")
        assert not src._is_excluded("/Photographs/image.jpg")
    finally:
        src.close()


# --- the crawled address -------------------------------------------------------


def test_nextcloud_crawls_the_internal_url_even_with_a_public_one(nc_settings, monkeypatch):
    monkeypatch.setattr(settings, "nextcloud_public_url", "https://cloud.example.org")
    src = NextcloudSource()
    try:
        assert src.client.base_url.host == "nexidi.lan"
    finally:
        src.close()


def test_paperless_queries_the_internal_url_even_with_a_public_one(pl_settings, monkeypatch):
    monkeypatch.setattr(settings, "paperless_public_url", "https://docs.example.org")
    src = PaperlessSource()
    try:
        assert src.client.base_url.host == "dock.lan"
    finally:
        src.close()


# --- links built during ingestion ----------------------------------------------


def test_nextcloud_link_falls_back_to_crawled_url(nc_settings):
    src = NextcloudSource()
    try:
        assert _items(src)[0].uri == "http://nexidi.lan/f/4242"
    finally:
        src.close()


def test_nextcloud_link_uses_public_url(nc_settings, monkeypatch):
    monkeypatch.setattr(settings, "nextcloud_public_url", "https://cloud.example.org/")
    src = NextcloudSource()
    try:
        assert _items(src)[0].uri == "https://cloud.example.org/f/4242"
    finally:
        src.close()


def test_nextcloud_file_without_fileid_has_no_link(nc_settings):
    src = NextcloudSource()
    try:
        items = _items(src, NC_PROPFIND.replace("<oc:fileid>4242</oc:fileid>", ""))
        assert items[0].uri is None
    finally:
        src.close()


def test_paperless_link_falls_back_to_queried_url(pl_settings):
    src = PaperlessSource()
    try:
        item = src._to_item({"id": 77, "title": "Invoice", "tags": []})
        assert item.uri == "http://dock.lan:8081/documents/77/details"
    finally:
        src.close()


def test_paperless_link_uses_public_url(pl_settings, monkeypatch):
    monkeypatch.setattr(settings, "paperless_public_url", "https://docs.example.org")
    src = PaperlessSource()
    try:
        item = src._to_item({"id": 77, "title": "Invoice", "tags": []})
        assert item.uri == "https://docs.example.org/documents/77/details"
    finally:
        src.close()


def test_paperless_keeps_ocr_text_out_of_metadata(pl_settings):
    src = PaperlessSource()
    try:
        item = src._to_item({"id": 77, "title": "Invoice", "tags": [], "content": "total 42"})
        assert "_content" not in item.metadata and "content" not in item.metadata
        body = src.fetch(item).decode()
        assert body.startswith("# Invoice") and body.endswith("total 42")
        assert src.fetch(item) == b"# Invoice\n\n"  # handed out once
    finally:
        src.close()


def test_source_item_defaults_to_no_link():
    item = SourceItem(source="nextcloud", source_id="/x.txt", title="x", name="x.txt", version="v")
    assert item.uri is None


# --- links reaching the answer --------------------------------------------------


def test_context_and_sources_carry_the_link():
    hit = Hit(
        chunk_id=1,
        document_id=2,
        ord=0,
        heading=None,
        content="body text",
        title="Invoice",
        uri="https://cloud.example.org/f/4242",
        source="nextcloud",
        source_id="/Documents/invoice.pdf",
        score=0.5,
    )
    context, sources = build_context([hit])
    assert "<https://cloud.example.org/f/4242>" in context
    assert sources[0]["uri"] == "https://cloud.example.org/f/4242"


# --- --refresh-uris rebuilds links from stored data alone -----------------------


def test_rebuild_uri_nextcloud_from_metadata(nc_settings, monkeypatch):
    monkeypatch.setattr(settings, "nextcloud_public_url", "https://cloud.example.org")
    doc = StoredDoc(id=1, source_id="/Documents/invoice.pdf", uri=None, metadata={"fileid": "4242"})
    assert rebuild_uri("nextcloud", doc) == "https://cloud.example.org/f/4242"


def test_rebuild_uri_nextcloud_without_fileid(nc_settings):
    doc = StoredDoc(id=1, source_id="/x.txt", uri="http://old/x.txt", metadata={})
    assert rebuild_uri("nextcloud", doc) is None


def test_rebuild_uri_paperless_from_source_id(pl_settings, monkeypatch):
    monkeypatch.setattr(settings, "paperless_public_url", "https://docs.example.org")
    doc = StoredDoc(id=7, source_id="77", uri=None, metadata={})
    assert rebuild_uri("paperless", doc) == "https://docs.example.org/documents/77/details"


def test_rebuild_uri_accepts_json_string_metadata(pl_settings, monkeypatch):
    monkeypatch.setattr(settings, "paperless_public_url", "https://docs.example.org")
    doc = StoredDoc(id=7, source_id="77", uri=None, metadata='{"asn": 12}')
    assert rebuild_uri("paperless", doc) == "https://docs.example.org/documents/77/details"


def test_rebuild_uri_unknown_source():
    with pytest.raises(ValueError):
        rebuild_uri("dropbox", StoredDoc(id=1, source_id="x", uri=None, metadata={}))


def test_skipped_document_gets_its_link_refreshed_without_fetching(monkeypatch, pl_settings):
    """Changing RAGINIS_*_PUBLIC_URL must apply on the next run, not only after --full."""
    monkeypatch.setattr(settings, "paperless_public_url", "https://docs.example.org")
    conn = FakeConn()
    monkeypatch.setattr(
        db,
        "get_document",
        lambda c, source, source_id: db.DocRecord(
            id=5, version="2026-01-01", content_sha256="deadbeef", duplicate_of=None
        ),
    )
    seen: list[tuple] = []
    monkeypatch.setattr(
        db,
        "touch_document",
        lambda c, doc_id, started, uri: seen.append((doc_id, uri)),
    )

    class NeverFetch:
        name = "paperless"

        def fetch(self, item):
            raise AssertionError("unchanged document must not be downloaded")

    item = SourceItem(
        source="paperless",
        source_id="77",
        title="Invoice",
        name="paperless-77.md",
        version="2026-01-01",
        uri="https://docs.example.org/documents/77/details",
    )
    assert ingest.index_item(conn, NeverFetch(), item, None, full=False) == "skipped"
    assert seen == [(5, "https://docs.example.org/documents/77/details")]


class FakeConn:
    """Records statements instead of talking to Postgres."""

    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params=None):
        self.statements.append((sql, params or ()))
        return self

    def commit(self) -> None:
        self.statements.append(("COMMIT", ()))

    def rollback(self) -> None:
        self.statements.append(("ROLLBACK", ()))

    def __enter__(self) -> FakeConn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_refresh_uris_updates_only_changed_links(monkeypatch, pl_settings):
    monkeypatch.setattr(settings, "paperless_public_url", "https://docs.example.org")
    docs = [
        StoredDoc(id=1, source_id="1", uri="http://dock.lan:8081/documents/1/details", metadata={}),
        StoredDoc(
            id=2, source_id="2", uri="https://docs.example.org/documents/2/details", metadata={}
        ),
    ]
    monkeypatch.setattr(db, "iter_documents", lambda conn, source: docs)
    written: list[tuple[int, str | None]] = []

    def fake_set(conn, doc_id, uri):
        written.append((doc_id, uri))
        return doc_id == 1  # only the stale link really differs

    monkeypatch.setattr(db, "set_document_uri", fake_set)
    stats = refresh_uris(FakeConn(), "paperless")
    assert written == [
        (1, "https://docs.example.org/documents/1/details"),
        (2, "https://docs.example.org/documents/2/details"),
    ]
    assert stats["seen"] == 2
    assert stats["updated"] == 1


def test_refresh_uris_keeps_missing_link_untouched(monkeypatch, nc_settings):
    monkeypatch.setattr(settings, "nextcloud_public_url", "https://cloud.example.org")
    docs = [StoredDoc(id=1, source_id="/x.txt", uri="http://nexidi.lan/x.txt", metadata={})]
    monkeypatch.setattr(db, "iter_documents", lambda conn, source: docs)
    calls: list[int] = []
    monkeypatch.setattr(db, "set_document_uri", lambda conn, doc_id, uri: calls.append(doc_id))
    stats = refresh_uris(FakeConn(), "nextcloud")
    assert calls == []  # no fileid stored -> leave the old value alone
    assert stats["skipped"] == 1


def test_refresh_uris_cli_does_not_crawl(monkeypatch, pl_settings):
    monkeypatch.setattr(settings, "paperless_public_url", "https://docs.example.org")
    conn = FakeConn()
    monkeypatch.setattr(db, "connect", lambda: conn)
    monkeypatch.setattr(
        db,
        "iter_documents",
        lambda c, source: [StoredDoc(id=9, source_id="9", uri=None, metadata={})],
    )
    written: list[tuple[int, str | None]] = []

    def fake_set(c, doc_id, uri):
        written.append((doc_id, uri))
        return True

    monkeypatch.setattr(db, "set_document_uri", fake_set)

    def no_source(name: str) -> None:
        raise AssertionError(f"--refresh-uris must not open the {name} source")

    monkeypatch.setattr(ingest, "_make_source", no_source)
    monkeypatch.setattr(
        ingest,
        "run_source",
        lambda *a, **k: pytest.fail("--refresh-uris must not run an ingestion"),
    )

    assert ingest.main(["--source", "paperless", "--refresh-uris"]) == 0
    assert written == [(9, "https://docs.example.org/documents/9/details")]
    # A link refresh re-indexes nothing, so it must not be recorded as an ingestion run
    # (`/healthz` derives `last_ingest` from ingest_runs.finished_at).
    assert not any(s.startswith("INSERT INTO ingest_runs") for s, _ in conn.statements)


def test_refresh_uris_reports_failure_and_leaves_next_source_runnable(monkeypatch, pl_settings):
    conn = FakeConn()
    monkeypatch.setattr(db, "connect", lambda: conn)

    def boom(c, source):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "iter_documents", boom)
    assert ingest.main(["--source", "paperless", "--refresh-uris"]) == 1
    assert ("ROLLBACK", ()) in conn.statements


# --- duplicates survive changes to / removal of their original ------------------


class RowConn(FakeConn):
    """FakeConn that also answers fetchone/fetchall from a queue of canned rows."""

    def __init__(self, rows: list | None = None) -> None:
        super().__init__()
        self.rows: list = list(rows or [])
        self.rowcount = 0

    def fetchone(self):
        rows = self.rows.pop(0) if self.rows else []
        return rows[0] if rows else None

    def fetchall(self):
        return self.rows.pop(0) if self.rows else []


def _sql_of(conn: FakeConn) -> list[str]:
    return [" ".join(s.split()) for s, _ in conn.statements]


def test_promote_duplicates_hands_chunks_to_the_first_duplicate():
    conn = RowConn([[{"id": 9}]])
    assert db.promote_duplicates(conn, 4) == 9
    sql = _sql_of(conn)
    assert "UPDATE chunks SET document_id=%s WHERE document_id=%s" in sql
    assert conn.statements[1][1] == (9, 4)
    assert "UPDATE documents SET duplicate_of=%s WHERE duplicate_of=%s AND id<>%s" in sql
    assert "UPDATE documents SET duplicate_of=NULL WHERE id=%s" in sql


def test_promote_duplicates_is_a_noop_without_duplicates():
    conn = RowConn([[]])
    assert db.promote_duplicates(conn, 4) is None
    assert len(conn.statements) == 1  # only the lookup


def test_prune_promotes_before_deleting(monkeypatch):
    conn = RowConn([[{"id": 4}, {"id": 5}]])
    promoted: list[int] = []
    monkeypatch.setattr(db, "promote_duplicates", lambda c, doc_id: promoted.append(doc_id))
    db.prune_unseen(conn, "nextcloud", None)
    assert promoted == [4, 5]
    assert _sql_of(conn)[-1].startswith("DELETE FROM documents")


def test_changed_content_promotes_duplicates_of_the_old_text(monkeypatch, pl_settings):
    monkeypatch.setattr(
        db,
        "get_document",
        lambda c, source, source_id: db.DocRecord(
            id=4, version="old", content_sha256="aaaa", duplicate_of=None
        ),
    )
    monkeypatch.setattr(ingest, "extract_chunks", lambda *a, **k: [])
    order: list[str] = []
    monkeypatch.setattr(
        db, "promote_duplicates", lambda c, doc_id: order.append(f"promote {doc_id}") or 9
    )
    monkeypatch.setattr(db, "find_by_sha", lambda c, sha, exclude_id: None)
    monkeypatch.setattr(db, "upsert_document", lambda c, **kw: order.append("upsert") or 4)
    monkeypatch.setattr(db, "delete_chunks", lambda c, doc_id: order.append("delete"))

    class Src:
        name = "paperless"

        def fetch(self, item):
            return b"new text"

    item = SourceItem(
        source="paperless", source_id="77", title="Invoice", name="paperless-77.md", version="new"
    )
    assert ingest.index_item(FakeConn(), Src(), item, None, full=False) == "indexed"
    assert order == ["promote 4", "upsert", "delete"]


@pytest.mark.parametrize("full,outcome", [(False, "skipped"), (True, "indexed")])
def test_unchanged_content_does_not_promote(monkeypatch, pl_settings, full, outcome):
    """Identical text keeps the duplicates valid - also under --full, which must re-embed the
    original in place rather than demote it to a duplicate of its own heir."""
    import hashlib

    monkeypatch.setattr(ingest, "extract_chunks", lambda *a, **k: [])
    sha = hashlib.sha256(b"").hexdigest()
    monkeypatch.setattr(
        db,
        "get_document",
        lambda c, source, source_id: db.DocRecord(
            id=4, version="old", content_sha256=sha, duplicate_of=None
        ),
    )
    monkeypatch.setattr(
        db, "promote_duplicates", lambda c, doc_id: pytest.fail("identical text must not promote")
    )
    monkeypatch.setattr(db, "find_by_sha", lambda c, sha, exclude_id: None)
    monkeypatch.setattr(db, "upsert_document", lambda c, **kw: 4)
    monkeypatch.setattr(db, "delete_chunks", lambda c, doc_id: None)

    class Src:
        name = "paperless"

        def fetch(self, item):
            return b""

    item = SourceItem(
        source="paperless", source_id="77", title="Invoice", name="paperless-77.md", version="new"
    )
    assert ingest.index_item(FakeConn(), Src(), item, None, full=full) == outcome


# --- run bookkeeping -----------------------------------------------------------


def test_missing_credentials_do_not_record_an_ingest_run(monkeypatch):
    monkeypatch.setattr(settings, "paperless_token", "")
    conn = FakeConn()
    with pytest.raises(RuntimeError, match="RAGINIS_PAPERLESS_TOKEN"):
        ingest.run_source(conn, "paperless", full=False, prune=True)
    assert not any(s.startswith("INSERT INTO ingest_runs") for s, _ in conn.statements)


def test_failed_reindex_keeps_the_previous_version(monkeypatch, pl_settings):
    """A document whose re-index fails must still count as seen, or pruning deletes it."""
    conn = FakeConn()
    monkeypatch.setattr(db, "start_run", lambda c, name: 1)
    finished: list[tuple] = []
    monkeypatch.setattr(
        db, "finish_run", lambda c, run_id, stats, error: finished.append((stats, error))
    )
    monkeypatch.setattr(db, "prune_unseen", lambda c, name, started: 0)
    monkeypatch.setattr(
        db,
        "get_document",
        lambda c, source, source_id: db.DocRecord(
            id=5, version="old", content_sha256="x", duplicate_of=None
        ),
    )
    touched: list[int] = []
    monkeypatch.setattr(
        db, "touch_document", lambda c, doc_id, started, uri: touched.append(doc_id)
    )

    item = SourceItem(
        source="paperless", source_id="77", title="Invoice", name="paperless-77.md", version="new"
    )

    class Flaky:
        name = "paperless"

        def list(self):
            yield item

        def fetch(self, item):
            raise OSError("connection reset")

        def close(self):
            pass

    monkeypatch.setattr(ingest, "_make_source", lambda name: Flaky())
    stats = ingest.run_source(conn, "paperless", full=False, prune=True)
    assert stats["failed"] == 1 and stats["seen"] == 1
    assert touched == [5]
    assert finished and finished[0][1] is None  # the run itself completed


# --- progress logging ----------------------------------------------------------


def test_run_source_logs_progress_against_the_total(monkeypatch, pl_settings, caplog):
    """The listing is materialised first so every document reports [n/total xx%]."""
    import logging

    conn = FakeConn()
    monkeypatch.setattr(db, "start_run", lambda c, name: 1)
    monkeypatch.setattr(db, "finish_run", lambda c, run_id, stats, error: None)
    monkeypatch.setattr(db, "prune_unseen", lambda c, name, started: 0)
    monkeypatch.setattr(db, "get_document", lambda c, source, source_id: None)

    class Chunk:
        ord = 0
        heading = None
        text = "body"
        embed_text = "body"

    monkeypatch.setattr(ingest, "extract_chunks", lambda *a, **k: [Chunk()])
    monkeypatch.setattr(ingest, "embed_sync", lambda gen: list(gen))
    monkeypatch.setattr(db, "find_by_sha", lambda c, sha, exclude_id: None)
    monkeypatch.setattr(db, "upsert_document", lambda c, **kw: 4)
    monkeypatch.setattr(db, "replace_chunks", lambda c, doc_id, chunks, embeddings: None)
    monkeypatch.setattr(db, "delete_chunks", lambda c, doc_id: None)

    items = [
        SourceItem(
            source="paperless",
            source_id=str(i),
            title=f"doc {i}",
            name=f"paperless-{i}.md",
            version="v",
        )
        for i in (1, 2, 3)
    ]

    class Src:
        name = "paperless"

        def list(self):
            yield from items

        def fetch(self, item):
            return b""

        def close(self):
            pass

    monkeypatch.setattr(ingest, "_make_source", lambda name: Src())
    with caplog.at_level(logging.INFO, logger="raginis.ingest"):
        stats = ingest.run_source(conn, "paperless", full=False, prune=True)
    assert stats["seen"] == 3 and stats["indexed"] == 3
    messages = [r.getMessage() for r in caplog.records]
    assert "paperless: 3 documents found" in messages
    assert "[1/3  33%] indexed (1 chunks) 1" in messages
    assert "[2/3  66%] indexed (1 chunks) 2" in messages
    assert "[3/3 100%] indexed (1 chunks) 3" in messages


def test_refresh_uris_logs_progress_against_the_total(monkeypatch, pl_settings, caplog):
    import logging

    monkeypatch.setattr(settings, "paperless_public_url", "https://docs.example.org")
    docs = [StoredDoc(id=i, source_id=str(i), uri=None, metadata={}) for i in (1, 2)]
    monkeypatch.setattr(db, "iter_documents", lambda conn, source: docs)
    monkeypatch.setattr(db, "set_document_uri", lambda conn, doc_id, uri: True)
    with caplog.at_level(logging.INFO, logger="raginis.ingest"):
        stats = refresh_uris(FakeConn(), "paperless")
    assert stats["updated"] == 2
    messages = [r.getMessage() for r in caplog.records]
    assert "paperless: 2 documents found" in messages
    assert any(m.startswith("[1/2  50%] link updated ->") for m in messages)
    assert any("[2/2 100%] link updated ->" in m for m in messages)
