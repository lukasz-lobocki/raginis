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
    conn.execute("UPDATE documents SET last_seen_at=%s, uri=%s WHERE id=%s", (started, uri, doc_id))


def touch_documents(
    conn: psycopg.Connection, rows: list[tuple[int, str | None]], started: datetime
) -> None:
    """Batched `touch_document` for the ingestion skip path: one UPDATE for many unchanged
    documents, still refreshing each document's own citation link."""
    if not rows:
        return
    ids = [doc_id for doc_id, _ in rows]
    uris = [uri for _, uri in rows]
    conn.execute(
        "UPDATE documents AS d SET last_seen_at=%s, uri=u.uri "
        "FROM unnest(%s::bigint[], %s::text[]) AS u(id, uri) WHERE d.id = u.id",
        (started, ids, uris),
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
        (
            source,
            source_id,
            title,
            uri,
            mime,
            version,
            sha,
            duplicate_of,
            json.dumps(metadata),
            seen_at,
        ),
    ).fetchone()
    return row["id"]


def delete_chunks(conn: psycopg.Connection, doc_id: int) -> None:
    conn.execute("DELETE FROM chunks WHERE document_id=%s", (doc_id,))


def promote_duplicates(conn: psycopg.Connection, doc_id: int) -> int | None:
    """Hand the chunks of `doc_id` over to one of its duplicates before they are replaced or
    deleted, so documents recorded as `duplicate_of` it never end up chunk-less and unsearchable.

    The lowest-id duplicate becomes the heir: it receives the chunks and stops being a duplicate,
    the remaining duplicates are re-pointed at it. Returns the heir's id, or None when nothing
    depended on this document.
    """
    row = conn.execute(
        "SELECT id FROM documents WHERE duplicate_of=%s ORDER BY id LIMIT 1", (doc_id,)
    ).fetchone()
    if not row:
        return None
    heir = row["id"]
    conn.execute("UPDATE chunks SET document_id=%s WHERE document_id=%s", (heir, doc_id))
    conn.execute(
        "UPDATE documents SET duplicate_of=%s WHERE duplicate_of=%s AND id<>%s",
        (heir, doc_id, heir),
    )
    conn.execute("UPDATE documents SET duplicate_of=NULL WHERE id=%s", (heir,))
    return heir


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
            [
                (doc_id, ord_, heading, content, emb)
                for (ord_, heading, content), emb in zip(chunks, embeddings, strict=True)
            ],
        )


def prune_unseen(conn: psycopg.Connection, source: str, started: datetime) -> int:
    """Delete documents the source no longer lists. Their chunks are first handed to a
    duplicate, if any, so identical content indexed elsewhere stays searchable."""
    rows = conn.execute(
        "SELECT id FROM documents WHERE source=%s AND last_seen_at < %s ORDER BY id",
        (source, started),
    ).fetchall()
    for r in rows:
        promote_duplicates(conn, r["id"])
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
        (
            stats.get("seen", 0),
            stats.get("indexed", 0),
            stats.get("skipped", 0),
            stats.get("failed", 0),
            stats.get("pruned", 0),
            error,
            run_id,
        ),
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


async def vector_search(
    conn: psycopg.AsyncConnection, emb: list[float], k: int, source: str | None = None
) -> list[Hit]:
    rows = await (
        await conn.execute(
            f"""
            SELECT {_HIT_COLS}, 1 - (c.embedding <=> %s::vector) AS score
            FROM chunks c JOIN documents d ON d.id = c.document_id
            WHERE d.duplicate_of IS NULL AND (%s::text IS NULL OR d.source = %s)
            ORDER BY c.embedding <=> %s::vector
            LIMIT %s
            """,
            (emb, source, source, emb, k),
        )
    ).fetchall()
    return [Hit(**r) for r in rows]


async def text_search(
    conn: psycopg.AsyncConnection, query: str, k: int, source: str | None = None
) -> list[Hit]:
    rows = await (
        await conn.execute(
            f"""
            SELECT {_HIT_COLS}, ts_rank_cd(c.tsv, q) AS score
            FROM chunks c JOIN documents d ON d.id = c.document_id,
                 websearch_to_tsquery(%s, %s) q
            WHERE d.duplicate_of IS NULL AND c.tsv @@ q
              AND (%s::text IS NULL OR d.source = %s)
            ORDER BY score DESC
            LIMIT %s
            """,
            (settings.fts_config, query, source, source, k),
        )
    ).fetchall()
    return [Hit(**r) for r in rows]


# ---------------------------------------------------------------- tool / browse side
# Read-only queries backing GET /v1/documents, /v1/related and /v1/stats. Values are always
# passed as parameters; limits are clamped by the caller (server.py).


@dataclass
class DocumentRow:
    id: int
    source: str
    source_id: str
    title: str | None
    uri: str | None
    mime: str | None
    indexed_at: datetime
    last_seen_at: datetime
    chunk_count: int


@dataclass
class ChunkRow:
    id: int
    ord: int
    heading: str | None
    content: str
    truncated: bool


@dataclass
class IngestRun:
    id: int
    source: str
    started_at: datetime
    finished_at: datetime | None
    seen: int
    indexed: int
    skipped: int
    failed: int
    pruned: int
    error: str | None


def clamp(value: int | None, default: int, maximum: int) -> int:
    """Bound a client-supplied count: unset -> default, never below 1 nor above `maximum`."""
    value = default if value is None else value
    return max(1, min(value, maximum))


def truncate(text: str, max_chars: int) -> tuple[str, bool]:
    """Cap a passage for the API; the flag tells the client that text was cut."""
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars] + "…", True


async def list_documents(
    conn: psycopg.AsyncConnection,
    *,
    query: str | None = None,
    source: str | None = None,
    mime: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[DocumentRow], int]:
    """One page of indexed documents plus how many match in total."""
    sql = """
        SELECT d.id, d.source, d.source_id, d.title, d.uri, d.mime,
               d.indexed_at, d.last_seen_at, count(c.id)::int AS chunk_count,
               count(*) OVER ()::int AS total
        FROM documents d LEFT JOIN chunks c ON c.document_id = d.id
        WHERE d.duplicate_of IS NULL
          AND (%s::text IS NULL OR d.source = %s)
          AND (%s::text IS NULL OR d.mime LIKE %s)
          AND (%s::text IS NULL
               OR d.title ILIKE '%%' || %s || '%%' OR d.source_id ILIKE '%%' || %s || '%%')
        GROUP BY d.id
        ORDER BY d.indexed_at DESC, d.id DESC
        LIMIT %s OFFSET %s
    """
    like = f"{mime}%" if mime else None
    rows = await (
        await conn.execute(sql, (source, source, like, like, query, query, query, limit, offset))
    ).fetchall()
    total = rows[0]["total"] if rows else 0
    return [DocumentRow(**{k: r[k] for k in DocumentRow.__dataclass_fields__}) for r in rows], total


async def get_document_full(
    conn: psycopg.AsyncConnection, doc_id: int, max_chars: int
) -> tuple[DocumentRow, list[ChunkRow]] | None:
    """One document plus its chunks in reading order, with each chunk body capped."""
    doc = await (
        await conn.execute(
            """
            SELECT d.id, d.source, d.source_id, d.title, d.uri, d.mime,
                   d.indexed_at, d.last_seen_at, count(c.id)::int AS chunk_count
            FROM documents d LEFT JOIN chunks c ON c.document_id = d.id
            WHERE d.id = %s
            GROUP BY d.id
            """,
            (doc_id,),
        )
    ).fetchone()
    if not doc:
        return None
    rows = await (
        await conn.execute(
            "SELECT id, ord, heading, content FROM chunks WHERE document_id = %s ORDER BY ord",
            (doc_id,),
        )
    ).fetchall()
    chunks = []
    for r in rows:
        content, truncated = truncate(r["content"], max_chars)
        chunks.append(
            ChunkRow(
                id=r["id"],
                ord=r["ord"],
                heading=r["heading"],
                content=content,
                truncated=truncated,
            )
        )
    return DocumentRow(**doc), chunks


async def related_to_chunk(
    conn: psycopg.AsyncConnection, chunk_id: int, k: int, same_document: bool = False
) -> list[Hit]:
    """Chunks closest to one chunk; by default the document itself is excluded.

    Raises LookupError when the anchor chunk does not exist, so the caller can answer 404 while a
    legitimately empty neighbourhood stays an empty list.
    """
    emb = await (
        await conn.execute("SELECT embedding FROM chunks WHERE id = %s", (chunk_id,))
    ).fetchone()
    if not emb:
        raise LookupError(f"chunk {chunk_id} not found")
    rows = await (
        await conn.execute(
            f"""
            SELECT {_HIT_COLS}, 1 - (c.embedding <=> %s::vector) AS score
            FROM chunks c JOIN documents d ON d.id = c.document_id
            WHERE d.duplicate_of IS NULL AND c.id <> %s
              AND (%s OR c.document_id <> (SELECT document_id FROM chunks WHERE id = %s))
            ORDER BY c.embedding <=> %s::vector
            LIMIT %s
            """,
            (emb["embedding"], chunk_id, same_document, chunk_id, emb["embedding"], k),
        )
    ).fetchall()
    return [Hit(**r) for r in rows]


async def related_to_document(
    conn: psycopg.AsyncConnection, document_id: int, k: int, same_document: bool = False
) -> list[Hit]:
    """Chunks closest to a document, measured against the mean of its chunk embeddings.

    Raises LookupError for an unknown document id; a known document whose chunks are all itself
    simply yields few or no rows.
    """
    emb = await (
        await conn.execute(
            "SELECT avg(embedding) AS embedding FROM chunks WHERE document_id = %s",
            (document_id,),
        )
    ).fetchone()
    if not emb or emb["embedding"] is None:
        known = await (
            await conn.execute("SELECT 1 FROM documents WHERE id = %s", (document_id,))
        ).fetchone()
        if not known:
            raise LookupError(f"document {document_id} not found")
        return []
    rows = await (
        await conn.execute(
            f"""
            SELECT {_HIT_COLS}, 1 - (c.embedding <=> %s::vector) AS score
            FROM chunks c JOIN documents d ON d.id = c.document_id
            WHERE d.duplicate_of IS NULL
              AND (%s OR c.document_id <> %s)
            ORDER BY c.embedding <=> %s::vector
            LIMIT %s
            """,
            (emb["embedding"], same_document, document_id, emb["embedding"], k),
        )
    ).fetchall()
    return [Hit(**r) for r in rows]


async def ingest_history(conn: psycopg.AsyncConnection, limit: int = 10) -> list[IngestRun]:
    rows = await (
        await conn.execute(
            """
            SELECT id, source, started_at, finished_at, seen, indexed, skipped, failed, pruned,
                   error
            FROM ingest_runs ORDER BY started_at DESC, id DESC LIMIT %s
            """,
            (limit,),
        )
    ).fetchall()
    return [IngestRun(**r) for r in rows]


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
