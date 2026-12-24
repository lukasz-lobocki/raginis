-- raginis schema. Executed automatically by the postgres image on first start
-- (mounted into /docker-entrypoint-initdb.d). Idempotent so it can be re-run by hand.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS documents (
    id              bigserial PRIMARY KEY,
    source          text        NOT NULL,            -- 'nextcloud' | 'paperless'
    source_id       text        NOT NULL,            -- nextcloud path / paperless document id
    title           text,
    uri             text,                            -- deep link shown in citations
    mime            text,
    version         text,                            -- etag (nextcloud) / modified (paperless)
    content_sha256  text        NOT NULL,            -- hash of the extracted text
    duplicate_of    bigint      REFERENCES documents(id) ON DELETE SET NULL,
    metadata        jsonb       NOT NULL DEFAULT '{}'::jsonb,
    indexed_at      timestamptz NOT NULL DEFAULT now(),
    last_seen_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, source_id)
);

CREATE INDEX IF NOT EXISTS documents_sha_idx ON documents (content_sha256);

CREATE TABLE IF NOT EXISTS chunks (
    id          bigserial PRIMARY KEY,
    document_id bigint      NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    ord         integer     NOT NULL,
    heading     text,
    content     text        NOT NULL,
    embedding   vector(768) NOT NULL,                -- EmbeddingGemma-300m
    -- Full-text half of hybrid search. The config here must equal RAGINIS_FTS_CONFIG (default
    -- "simple"); see docs/configuration.md for the ALTER TABLE that switches both to e.g. "english".
    tsv         tsvector    GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED,
    UNIQUE (document_id, ord)
);

CREATE INDEX IF NOT EXISTS chunks_embedding_idx
    ON chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX IF NOT EXISTS chunks_tsv_idx ON chunks USING gin (tsv);
CREATE INDEX IF NOT EXISTS chunks_document_idx ON chunks (document_id);

CREATE TABLE IF NOT EXISTS ingest_runs (
    id          bigserial PRIMARY KEY,
    source      text        NOT NULL,
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    seen        integer     NOT NULL DEFAULT 0,
    indexed     integer     NOT NULL DEFAULT 0,
    skipped     integer     NOT NULL DEFAULT 0,
    failed      integer     NOT NULL DEFAULT 0,
    pruned      integer     NOT NULL DEFAULT 0,
    error       text
);
