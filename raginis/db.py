"""PostgreSQL + pgvector access (sync for ingestion, async for the API server)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from pgvector.psycopg import register_vector, register_vector_async
from psycopg.rows import dict_row

from raginis.config import settings


def connect() -> psycopg.Connection:
    conn = psycopg.connect(settings.database_url, row_factory=dict_row, autocommit=False)
    register_vector(conn)
    return conn


async def connect_async() -> psycopg.AsyncConnection:
    conn = await psycopg.AsyncConnection.connect(settings.database_url, row_factory=dict_row)
    await register_vector_async(conn)
    return conn


@dataclass
class DocRecord:
    id: int
    version: str | None
    content_sha256: str
    duplicate_of: int | None


@dataclass
class StoredDoc:
    """An indexed document row, enough to rebuild its citation link without a source."""

    id: int
    source_id: str
    uri: str | None
    metadata: Any

    @property
    def meta(self) -> dict[str, Any]:
        """jsonb arrives as a dict; tolerate a raw string just in case."""
        if isinstance(self.metadata, str):
            return json.loads(self.metadata)
        return self.metadata or {}


# ---------------------------------------------------------------- ingestion side


def get_document(conn: psycopg.Connection, source: str, source_id: str) -> DocRecord | None:
    row = conn.execute(
        "SELECT id, version, content_sha256, duplicate_of FROM documents "
        "WHERE source=%s AND source_id=%s",
        (source, source_id),
    ).fetchone()
    return DocRecord(**row) if row else None


def find_by_sha(conn: psycopg.Connection, sha: str, exclude_id: int | None) -> int | None:
    """Return id of an already indexed (non-duplicate) document with identical text."""
    row = conn.execute(
        "SELECT id FROM documents WHERE content_sha256=%s AND duplicate_of IS NULL "
        "AND (%s::bigint IS NULL OR id<>%s) ORDER BY id LIMIT 1",
        (sha, exclude_id, exclude_id),
    ).fetchone()
    return row["id"] if row else None


def touch_document(
    conn: psycopg.Connection, doc_id: int, started: datetime, uri: str | None
) -> None:
    """Mark a skipped document as seen and keep its citation link current, so a change of
    RAGINIS_*_PUBLIC_URL takes effect on the next run without re-extracting anything."""
    conn.execute(
        "UPDATE documents SET last_seen_at=%s, uri=%s WHERE id=%s", (started, uri, doc_id)
    )


def iter_documents(conn: psycopg.Connection, source: str) -> list[StoredDoc]:
    """All indexed documents of one source, for an offline link refresh."""
    rows = conn.execute(
        "SELECT id, source_id, uri, metadata FROM documents WHERE source=%s ORDER BY id",
        (source,),
    ).fetchall()
    return [StoredDoc(**r) for r in rows]


def set_document_uri(conn: psycopg.Connection, doc_id: int, uri: str | None) -> bool:
    """Store a rebuilt citation link; returns True when it actually differed."""
    cur = conn.execute(
        "UPDATE documents SET uri=%s WHERE id=%s AND uri IS DISTINCT FROM %s", (uri, doc_id, uri)
    )
    return cur.rowcount > 0


def upsert_document(
    conn: psycopg.Connection,
    *,
    source: str,
    source_id: str,
    title: str | None,
    uri: str | None,
    mime: str | None,
    version: str | None,
    sha: str,
    duplicate_of: int | None,
    metadata: dict[str, Any],
    seen_at: datetime,
) -> int:
    row = conn.execute(
        """
        INSERT INTO documents (source, source_id, title, uri, mime, version, content_sha256,
                               duplicate_of, metadata, indexed_at, last_seen_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,now(),%s)
        ON CONFLICT (source, source_id) DO UPDATE SET
            title=EXCLUDED.title, uri=EXCLUDED.uri, mime=EXCLUDED.mime,
            version=EXCLUDED.version, content_sha256=EXCLUDED.content_sha256,
            duplicate_of=EXCLUDED.duplicate_of, metadata=EXCLUDED.metadata,
            indexed_at=now(), last_seen_at=EXCLUDED.last_seen_at
        RETURNING id
        """,
        (source, source_id, title, uri, mime, version, sha, duplicate_of,
         json.dumps(metadata), seen_at),
    ).fetchone()
    return row["id"]


def delete_chunks(conn: psycopg.Connection, doc_id: int) -> None:
    conn.execute("DELETE FROM chunks WHERE document_id=%s", (doc_id,))


def replace_chunks(
    conn: psycopg.Connection,
    doc_id: int,
    chunks: list[tuple[int, str | None, str]],
    embeddings: list[list[float]],
) -> None:
    delete_chunks(conn, doc_id)
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO chunks (document_id, ord, heading, content, embedding) "
            "VALUES (%s,%s,%s,%s,%s)",
            [(doc_id, ord_, heading, content, emb)
             for (ord_, heading, content), emb in zip(chunks, embeddings, strict=True)],
        )


def prune_unseen(conn: psycopg.Connection, source: str, started: datetime) -> int:
    cur = conn.execute(
        "DELETE FROM documents WHERE source=%s AND last_seen_at < %s", (source, started)
    )
    return cur.rowcount


def start_run(conn: psycopg.Connection, source: str) -> int:
    row = conn.execute(
        "INSERT INTO ingest_runs (source) VALUES (%s) RETURNING id", (source,)
    ).fetchone()
    conn.commit()
    return row["id"]


def finish_run(
    conn: psycopg.Connection, run_id: int, stats: dict[str, int], error: str | None
) -> None:
    conn.execute(
        "UPDATE ingest_runs SET finished_at=now(), seen=%s, indexed=%s, skipped=%s, failed=%s, "
        "pruned=%s, error=%s WHERE id=%s",
        (stats.get("seen", 0), stats.get("indexed", 0), stats.get("skipped", 0),
         stats.get("failed", 0), stats.get("pruned", 0), error, run_id),
    )
    conn.commit()


# ---------------------------------------------------------------- retrieval side


@dataclass
class Hit:
    chunk_id: int
    document_id: int
    ord: int
    heading: str | None
    content: str
    title: str | None
    uri: str | None
    source: str
    source_id: str
    score: float


_HIT_COLS = (
    "c.id AS chunk_id, c.document_id, c.ord, c.heading, c.content, "
    "d.title, d.uri, d.source, d.source_id"
)


async def vector_search(conn: psycopg.AsyncConnection, emb: list[float], k: int) -> list[Hit]:
    rows = await (
        await conn.execute(
            f"""
            SELECT {_HIT_COLS}, 1 - (c.embedding <=> %s::vector) AS score
            FROM chunks c JOIN documents d ON d.id = c.document_id
            WHERE d.duplicate_of IS NULL
            ORDER BY c.embedding <=> %s::vector
            LIMIT %s
            """,
            (emb, emb, k),
        )
    ).fetchall()
    return [Hit(**r) for r in rows]


async def text_search(conn: psycopg.AsyncConnection, query: str, k: int) -> list[Hit]:
    rows = await (
        await conn.execute(
            f"""
            SELECT {_HIT_COLS}, ts_rank_cd(c.tsv, q) AS score
            FROM chunks c JOIN documents d ON d.id = c.document_id,
                 websearch_to_tsquery(%s, %s) q
            WHERE d.duplicate_of IS NULL AND c.tsv @@ q
            ORDER BY score DESC
            LIMIT %s
            """,
            (settings.fts_config, query, k),
        )
    ).fetchall()
    return [Hit(**r) for r in rows]


async def stats(conn: psycopg.AsyncConnection) -> dict[str, Any]:
    row = await (
        await conn.execute(
            """
            SELECT (SELECT count(*) FROM documents) AS documents,
                   (SELECT count(*) FROM documents WHERE duplicate_of IS NOT NULL) AS duplicates,
                   (SELECT count(*) FROM chunks) AS chunks,
                   (SELECT max(finished_at) FROM ingest_runs) AS last_ingest
            """
        )
    ).fetchone()
    return dict(row)
