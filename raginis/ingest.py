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
import time
from collections import Counter
from datetime import UTC, datetime

from raginis import db
from raginis.config import settings
from raginis.extract import ExtractionError, extract_chunks
from raginis.llm import embed_sync, format_document
from raginis.sources import SOURCE_NAMES, Source, SourceItem
from raginis.sources.nextcloud import NextcloudSource
from raginis.sources.paperless import PaperlessSource

log = logging.getLogger("raginis.ingest")

SOURCES: dict[str, type[Source]] = {
    NextcloudSource.name: NextcloudSource,
    PaperlessSource.name: PaperlessSource,
}
assert set(SOURCES) == set(SOURCE_NAMES)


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
    for doc in db.iter_documents(conn, name):
        stats["seen"] += 1
        try:
            uri = rebuild_uri(name, doc)
        except Exception:
            stats["failed"] += 1
            log.exception("cannot rebuild link for %s #%d", name, doc.id)
            continue
        if uri is None:
            stats["skipped"] += 1
            log.debug("%s #%d: no fileid stored, link left as %s", name, doc.id, doc.uri)
            continue
        if db.set_document_uri(conn, doc.id, uri):
            stats["updated"] += 1
            log.info("%s #%d %s -> %s", name, doc.id, doc.source_id, uri)
    conn.commit()
    return stats


def index_item(conn, source: Source, item: SourceItem, started: datetime, full: bool) -> str:
    existing = db.get_document(conn, item.source, item.source_id)
    if existing and not full and existing.version == item.version and item.version:
        db.touch_document(conn, existing.id, started, item.uri)
        conn.commit()
        return "skipped"

    chunks = extract_chunks(item.name, source.fetch(item), title=item.title)
    canonical = "\n".join(c.text for c in chunks)
    sha = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    record = dict(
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

    if existing and existing.content_sha256 == sha and not full:
        # content identical (e.g. only renamed / touched) -> keep embeddings
        db.upsert_document(conn, **record, duplicate_of=existing.duplicate_of)
        conn.commit()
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
            log.info("duplicate of #%d: %s <%s>", dup_of, item.source_id, item.uri)
        else:
            log.warning("no text extracted: %s <%s>", item.source_id, item.uri)
        return "indexed"

    embeddings = embed_sync(format_document(c.embed_text, item.title) for c in chunks)
    db.replace_chunks(conn, doc_id, [(c.ord, c.heading, c.text) for c in chunks], embeddings)
    conn.commit()
    log.info("indexed %s (%d chunks) <%s>", item.source_id, len(chunks), item.uri)
    return "indexed"


def _keep_previous(conn, item: SourceItem, started: datetime) -> None:
    """After a failed re-index, mark the already indexed version as seen so pruning keeps it:
    stale-but-searchable beats gone."""
    existing = db.get_document(conn, item.source, item.source_id)
    if existing:
        db.touch_document(conn, existing.id, started, item.uri)
        conn.commit()
        log.info("keeping previously indexed version of %s", item.source_id)


def run_source(conn, name: str, full: bool, prune: bool) -> Counter:
    stats: Counter = Counter()
    started = datetime.now(UTC)
    source = _make_source(name)  # may raise (missing credentials): no run row is recorded then
    run_id = db.start_run(conn, name)
    error: str | None = None
    try:
        for item in source.list():
            stats["seen"] += 1
            try:
                stats[index_item(conn, source, item, started, full)] += 1
            except ExtractionError as e:
                conn.rollback()
                stats["failed"] += 1
                log.warning("extract failed %s: %s", item.source_id, e)
                _keep_previous(conn, item, started)
            except Exception:
                conn.rollback()
                stats["failed"] += 1
                log.exception("failed %s", item.source_id)
                _keep_previous(conn, item, started)
        if prune:
            stats["pruned"] = db.prune_unseen(conn, name, started)
            conn.commit()
    except Exception as e:
        conn.rollback()
        error = f"{type(e).__name__}: {e}"
        log.exception("run aborted")
    finally:
        source.close()
        db.finish_run(conn, run_id, dict(stats), error)
    return stats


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
    logging.basicConfig(
        level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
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
