"""Ingestion CLI: python -m raginis.ingest [--source all|nextcloud|paperless] [--full] [--no-prune]

Incremental by design:
  * unchanged `version` (etag / modified)      -> skipped, nothing fetched
  * changed version but identical text hash   -> metadata refreshed, no re-embedding
  * identical text already indexed elsewhere  -> recorded as duplicate_of, no chunks stored
  * documents no longer listed by the source  -> pruned (unless --no-prune)
  * fetch / extraction / embedding fails      -> counted as failed, previous version kept

When the text of a document changes or the document is pruned, documents that were duplicates
of it inherit its chunks, so nothing indexed ever becomes unsearchable.

`--refresh-uris` is a separate mode: it crawls nothing and needs no source credentials, it only
rewrites the citation links in `documents.uri` from the current
RAGINIS_NEXTCLOUD_PUBLIC_URL / RAGINIS_PAPERLESS_PUBLIC_URL.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import sys
import threading
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime

from raginis import db
from raginis.config import settings
from raginis.extract import ExtractionError, extract_chunks
from raginis.llm import embed_sync, format_document
from raginis.sources import SOURCE_NAMES, Source, SourceItem
from raginis.sources.nextcloud import NextcloudSource
from raginis.sources.paperless import PaperlessSource

log = logging.getLogger("raginis.ingest")

# The psycopg connection is shared between prepare workers (read-only lookups) and the main
# thread (all writes); this lock keeps two statements from being in flight at once.
_DB_LOCK = threading.Lock()

SOURCES: dict[str, type[Source]] = {
    NextcloudSource.name: NextcloudSource,
    PaperlessSource.name: PaperlessSource,
}
assert set(SOURCES) == set(SOURCE_NAMES)


class Progress:
    """Reports per-document progress against the known total.

    On a terminal a tqdm bar is drawn on stderr; otherwise one log line per document
    (`[42/312 13%] indexed /path/file.pdf`) so progress also shows up in log files."""

    def __init__(self, total: int) -> None:
        self.total = total
        self.done = 0
        self._bar = None
        if sys.stderr.isatty():
            try:
                from tqdm import tqdm

                self._bar = tqdm(total=total, unit="doc", file=sys.stderr)
            except ImportError:
                pass

    def report(self, outcome: str, label: str, level: int = logging.INFO) -> None:
        self.done += 1
        pct = 100 * self.done // self.total if self.total else 100
        if self._bar is not None:
            self._bar.set_postfix_str(f"{pct}% {outcome}", refresh=False)
            self._bar.update()
        else:
            log.log(level, "[%d/%d %3d%%] %s %s", self.done, self.total, pct, outcome, label)

    def close(self) -> None:
        if self._bar is not None:
            self._bar.close()


def _progress(
    progress: Progress | None, outcome: str, item: SourceItem, level: int = logging.INFO
) -> None:
    if progress is not None:
        progress.report(outcome, item.source_id, level)


def _source_class(name: str) -> type[Source]:
    try:
        return SOURCES[name]
    except KeyError:
        raise ValueError(name) from None


def _make_source(name: str) -> Source:
    return _source_class(name)()


def rebuild_uri(name: str, doc: db.StoredDoc) -> str | None:
    """Citation link of an already indexed document, rebuilt from stored data only."""
    return _source_class(name).rebuild_uri(doc.source_id, doc.meta)


def refresh_uris(conn, name: str) -> Counter:
    """Rewrite stored citation links from the configured public URL. Needs no source access and
    touches neither chunks nor embeddings."""
    stats: Counter = Counter()
    docs = db.iter_documents(conn, name)
    log.info("%s: %d documents found", name, len(docs))
    progress = Progress(len(docs))
    try:
        for doc in docs:
            stats["seen"] += 1
            try:
                uri = rebuild_uri(name, doc)
            except Exception:
                stats["failed"] += 1
                log.exception("cannot rebuild link for %s #%d", name, doc.id)
                progress.report(f"link rebuild failed #{doc.id}", doc, level=logging.ERROR)
                continue
            if uri is None:
                stats["skipped"] += 1
                log.debug("%s #%d: no fileid stored, link left as %s", name, doc.id, doc.uri)
                progress.report(f"no fileid, link kept #{doc.id}", doc, level=logging.DEBUG)
                continue
            if db.set_document_uri(conn, doc.id, uri):
                stats["updated"] += 1
                progress.report(f"link updated -> {uri} (#{doc.id})", doc)
            else:
                progress.report(f"link already current #{doc.id}", doc)
    finally:
        progress.close()
    conn.commit()
    return stats


@dataclass
class Prepared:
    """Result of the fetch + extract phase, ready for the serial commit phase."""

    item: SourceItem
    existing: db.DocRecord | None
    chunks: list  # list[extract.Chunk]
    sha: str
    record: dict


def _build_record(item: SourceItem, sha: str, started: datetime) -> dict:
    return dict(
        source=item.source,
        source_id=item.source_id,
        title=item.title,
        uri=item.uri,
        mime=item.mime,
        version=item.version,
        sha=sha,
        metadata=item.metadata,
        seen_at=started,
    )


def lookup_existing(conn, item: SourceItem) -> db.DocRecord | None:
    """Read-only version check; must run on the connection's owning thread (the main thread),
    never inside a prepare worker - psycopg connections are not thread-safe."""
    return db.get_document(conn, item.source, item.source_id)


def prepare_item(
    conn, source: Source, item: SourceItem, started: datetime, full: bool
) -> Prepared | None:
    """Sequential path: look up the stored record, then fetch + extract. Returns None when the
    document is unchanged and only needs a batched touch."""
    existing = lookup_existing(conn, item)
    if existing and not full and existing.version == item.version and item.version:
        return None
    return _fetch_and_extract(source, item, existing, started)


def _fetch_and_extract(
    source: Source, item: SourceItem, existing: db.DocRecord | None, started: datetime
) -> Prepared:
    """Pure network + CPU work, no DB access: safe to run in a worker thread."""
    chunks = extract_chunks(item.name, source.fetch(item), title=item.title)
    canonical = "\n".join(c.text for c in chunks)
    sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    record = _build_record(item, sha, started)
    return Prepared(item=item, existing=existing, chunks=chunks, sha=sha, record=record)


def commit_prepared(conn, prepared: Prepared, full: bool, progress: Progress | None = None) -> str:
    """Serial half of indexing: all DB writes for one prepared document, keeping the original
    decision order (identical text -> promote duplicates -> dedupe by sha -> upsert -> embed)."""
    item, existing, chunks, sha, record = (
        prepared.item,
        prepared.existing,
        prepared.chunks,
        prepared.sha,
        prepared.record,
    )

    if existing and existing.content_sha256 == sha and not full:
        # content identical (e.g. only renamed / touched) -> keep embeddings
        db.upsert_document(conn, **record, duplicate_of=existing.duplicate_of)
        conn.commit()
        _progress(progress, "unchanged (metadata refreshed)", item)
        return "skipped"

    if existing and existing.content_sha256 != sha:
        # the text is about to change: documents that were duplicates of the old text must not
        # be left pointing at it (and chunk-less) -> hand the old chunks over to one of them.
        # (--full with identical text re-embeds in place; the duplicates stay valid.)
        heir = db.promote_duplicates(conn, existing.id)
        if heir is not None:
            log.info("old content of %s now lives under #%d", item.source_id, heir)

    dup_of = db.find_by_sha(conn, sha, existing.id if existing else None)
    doc_id = db.upsert_document(conn, **record, duplicate_of=dup_of)
    if dup_of is not None or not chunks:
        db.delete_chunks(conn, doc_id)
        conn.commit()
        if dup_of is not None:
            _progress(progress, f"duplicate of #{dup_of}", item)
        else:
            log.warning("no text extracted: %s <%s>", item.source_id, item.uri)
            _progress(progress, "no text extracted", item, level=logging.WARNING)
        return "indexed"

    embeddings = embed_sync(format_document(c.embed_text, item.title) for c in chunks)
    db.replace_chunks(conn, doc_id, [(c.ord, c.heading, c.text) for c in chunks], embeddings)
    conn.commit()
    _progress(progress, f"indexed ({len(chunks)} chunks)", item)
    return "indexed"


def index_item(
    conn,
    source: Source,
    item: SourceItem,
    started: datetime,
    full: bool,
    progress: Progress | None = None,
) -> str:
    """Sequential single-document path: prepare (fetch + extract) then commit (DB writes)."""
    prepared = prepare_item(conn, source, item, started, full)
    if prepared is None:
        existing = db.get_document(conn, item.source, item.source_id)
        db.touch_document(conn, existing.id, started, item.uri)
        conn.commit()
        _progress(progress, "unchanged", item)
        return "skipped"
    return commit_prepared(conn, prepared, full, progress)


def _keep_previous(conn, item: SourceItem, started: datetime) -> None:
    """After a failed re-index, mark the already indexed version as seen so pruning keeps it:
    stale-but-searchable beats gone."""
    existing = db.get_document(conn, item.source, item.source_id)
    if existing:
        db.touch_document(conn, existing.id, started, item.uri)
        conn.commit()
        log.info("keeping previously indexed version of %s", item.source_id)


# Unchanged documents are collected and flushed with one batched UPDATE instead of one
# UPDATE + COMMIT each; the buffer is also drained before any document that writes.
_TOUCH_FLUSH_SIZE = 50


def _flush_touches(conn, pending: list[int], started: datetime) -> None:
    if pending:
        db.touch_documents(conn, pending, started)
        conn.commit()
        pending.clear()


def run_source(conn, name: str, full: bool, prune: bool) -> Counter:
    stats: Counter = Counter()
    started = datetime.now(UTC)
    source = _make_source(name)  # may raise (missing credentials): no run row is recorded then
    run_id = db.start_run(conn, name)
    error: str | None = None
    progress: Progress | None = None
    workers = max(1, settings.ingest_workers)
    try:
        # Materialise the listing first so progress can be reported against the total.
        items = list(source.list())
        log.info("%s: %d documents found", name, len(items))
        progress = Progress(len(items))
        pending_touches: list[int] = []

        def handle_failure(exc: BaseException, item: SourceItem) -> None:
            conn.rollback()
            stats["failed"] += 1
            if isinstance(exc, ExtractionError):
                progress.report(f"extract failed: {exc}", item, level=logging.WARNING)
            else:
                log.exception("failed %s", item.source_id)
                progress.report("failed (see traceback above)", item.source_id, level=logging.ERROR)
            _keep_previous(conn, item, started)

        def commit(prep: Prepared | None, item: SourceItem, existing: db.DocRecord | None) -> None:
            if prep is None:
                # unchanged: batch the touch, but drain before anything that writes so a
                # document is never pruned while its "seen" marker is still buffered.
                if existing is not None:
                    pending_touches.append(existing.id)
                if len(pending_touches) >= _TOUCH_FLUSH_SIZE:
                    _flush_touches(conn, pending_touches, started)
                _progress(progress, "unchanged", item)
                stats["skipped"] += 1
                return
            _flush_touches(conn, pending_touches, started)
            stats[commit_prepared(conn, prep, full, progress)] += 1

        def skip_unchanged(item: SourceItem, existing: db.DocRecord | None) -> bool:
            """True when the stored version matches and nothing needs fetching."""
            if existing and not full and existing.version == item.version and item.version:
                stats["seen"] += 1
                commit(None, item, existing)
                return True
            return False

        def process(item: SourceItem) -> None:
            stats["seen"] += 1
            try:
                existing = lookup_existing(conn, item)
                if not skip_unchanged(item, existing):
                    commit(_fetch_and_extract(source, item, existing, started), item, existing)
            except Exception as e:
                handle_failure(e, item)

        if workers == 1 or len(items) <= 1:
            for item in items:
                process(item)
        else:
            # Pipeline: fetch + extract run in worker threads (network and CPU overlap);
            # results are consumed in listing order so DB writes keep their original sequence.
            # Only a bounded window of documents is prepared ahead - the consumer embeds and
            # writes, so an unbounded backlog would pile up extracted text in memory.
            # The version lookup happens here on the main thread: workers must never touch
            # the psycopg connection (not thread-safe; a lookup colliding with the consumer's
            # COMMIT/ROLLBACK raises "another command is already in progress").
            def worker(
                item: SourceItem, existing: db.DocRecord | None
            ) -> tuple[SourceItem, Prepared, Exception | None]:
                try:
                    return item, _fetch_and_extract(source, item, existing, started), None
                except Exception as e:  # handled by the consumer, which owns the connection
                    return item, None, e

            def consume(fut) -> None:
                item, prep, exc = fut.result()
                stats["seen"] += 1
                if exc is not None:
                    handle_failure(exc, item)
                else:
                    commit(prep, item, prep.existing)

            max_ahead = workers * 2
            with ThreadPoolExecutor(max_workers=workers) as pool:
                pending: deque = deque()
                for item in items:
                    existing = lookup_existing(conn, item)
                    if skip_unchanged(item, existing):
                        continue
                    pending.append(pool.submit(worker, item, existing))
                    if len(pending) >= max_ahead:
                        consume(pending.popleft())
                while pending:
                    consume(pending.popleft())
        _flush_touches(conn, pending_touches, started)
        if prune:
            stats["pruned"] = db.prune_unseen(conn, name, started)
            conn.commit()
    except Exception as e:
        conn.rollback()
        error = f"{type(e).__name__}: {e}"
        log.exception("run aborted")
    finally:
        if progress is not None:
            progress.close()
        source.close()
        db.finish_run(conn, run_id, dict(stats), error)
    return stats


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # Docling logs per-document INFO chatter ("Going to convert document batch...",
    # "Finished converting document X in Y sec") that duplicates what raginis reports;
    # its warnings (e.g. undecodable .msg parts) stay useful.
    for noisy in ("httpx", "docling"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="raginis-ingest", description=__doc__.split("\n")[0])
    p.add_argument("--source", choices=["all", *SOURCE_NAMES], default="all")
    p.add_argument("--full", action="store_true", help="re-extract and re-embed everything")
    p.add_argument("--no-prune", action="store_true", help="keep documents missing from source")
    p.add_argument(
        "--refresh-uris",
        action="store_true",
        help="only rewrite stored citation links from RAGINIS_*_PUBLIC_URL; no crawling,"
        " no credentials, no re-embedding",
    )
    p.add_argument("--log-level", default=settings.log_level)
    args = p.parse_args(argv)
    _configure_logging(args.log_level)
    if args.refresh_uris and (args.full or args.no_prune):
        log.warning("--refresh-uris only rewrites links; --full / --no-prune are ignored")

    names = list(SOURCE_NAMES) if args.source == "all" else [args.source]
    rc = 0
    with db.connect() as conn:
        for name in names:
            t0 = time.monotonic()
            log.info("=== %s%s ===", name, " (refresh-uris)" if args.refresh_uris else "")
            try:
                if args.refresh_uris:
                    stats = refresh_uris(conn, name)
                else:
                    stats = run_source(conn, name, args.full, not args.no_prune)
            except Exception as e:  # e.g. missing credentials
                conn.rollback()  # keep the connection usable for the next source
                log.error("%s: %s", name, e)
                rc = 1
                continue
            log.info("%s done in %.0fs: %s", name, time.monotonic() - t0, dict(stats))
            if stats["failed"]:
                rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
