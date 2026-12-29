# Configuration guide

All configuration is done through environment variables (or a `.env` file next to
`docker-compose.yml`). Every `RAGINIS_*` variable maps 1:1 to a field in `raginis/config.py`.
List-valued settings are JSON arrays, e.g. `RAGINIS_NEXTCLOUD_FOLDERS=["/Documents","/Work"]`.

## 1. Credentials — step by step

### Nextcloud

http://nexidi.lan

1. Log in as the user whose files should be indexed.
2. **Settings → Personal → Security → Devices & sessions → App name:** `raginis` → **Create new app password**.
3. Put the login name into `RAGINIS_NEXTCLOUD_USER` and the generated password into
   `RAGINIS_NEXTCLOUD_PASSWORD`. (Never use the account password; app passwords can be revoked
   individually.)
4. Choose folders:
   | Variable | Default | Effect |
   |----------|---------|--------|
   | `RAGINIS_NEXTCLOUD_FOLDERS` | ["/"] | everything the user can see |
   | `RAGINIS_NEXTCLOUD_FOLDERS` | ["/Documents","/Scans"] | or a subset |
   | `RAGINIS_NEXTCLOUD_EXCLUDE` | [] | path prefixes or glob patterns to skip |

   Shares received from other users appear under the user's root and are indexed too, **unless excluded**.
   Plain paths such as `/Photos` exclude that folder and everything beneath it. Entries containing
   glob syntax use slash-separated matching: `*` and `?` match within one path component, while
   `**` can span components. For example, `["**/bak/**"]` excludes every folder named `bak` and
   its entire subtree, regardless of depth. Use `/` as the separator; backslashes are not path
   separators.
5. Verify: `curl -u USER:APP_PASSWORD -X PROPFIND -H "Depth: 0" http://nexidi.lan/remote.php/dav/files/USER/`
   must return HTTP 207.

### Paperless-ngx

http://dock.lan:8081

1. Log in → avatar menu → **My Profile** → **API Auth Token** → generate/copy.
2. `RAGINIS_PAPERLESS_TOKEN=<token>`.
3. All documents visible to that user are indexed (Paperless permissions apply). To restrict,
   create a dedicated Paperless user and share only the wanted documents/tags with it.
4. Verify: `curl -H "Authorization: Token $TOKEN" "http://dock.lan:8081/api/documents/?page_size=1"`.

### Crawled address vs. cited address

| Variable | Default | Effect |
|----------|---------|--------|
| `RAGINIS_NEXTCLOUD_URL` | http://nexidi.lan | address raginis crawls over WebDAV |
| `RAGINIS_NEXTCLOUD_PUBLIC_URL` | empty | address put into the links shown in answers |
| `RAGINIS_PAPERLESS_URL` | http://dock.lan:8081 | address raginis queries over REST |
| `RAGINIS_PAPERLESS_PUBLIC_URL` | empty | address put into the links shown in answers |

By default the two are the same, so nothing changes when you first upgrade. Set the `*_PUBLIC_URL`
when your browser reaches the apps through a different address than the container does — a public
or reverse-proxy hostname, HTTPS, a VPN range, or simply the name your laptop uses:

```bash
RAGINIS_NEXTCLOUD_URL=http://nexidi.lan            # raginis -> Nextcloud, stays internal
RAGINIS_NEXTCLOUD_PUBLIC_URL=https://cloud.example.org   # what you click in an answer
RAGINIS_PAPERLESS_URL=http://dock.lan:8081
RAGINIS_PAPERLESS_PUBLIC_URL=https://docs.example.org
```

Only the *base* is replaced; the paths stay `<base>/f/<fileid>` for Nextcloud and
`<base>/documents/<id>/details` for Paperless. The link is stored per document in
`documents.uri`, appears in the **Sources** list of every answer, in the `raginis.sources` field /
`X-Raginis-Sources` header, and is quoted in the ingestion log (`indexed … <url>`) and in the
server log (`source links: [1] …`).

Ingestion always uses `RAGINIS_*_URL`; the public address is never contacted by raginis itself.
After changing a public URL, restart the container and either run a normal ingestion (unchanged
documents get their link refreshed without being downloaded) or rewrite every stored link at once
with [`--refresh-uris`](./usage.md#refreshing-citation-links).

### OpenAI-compatible inference server

http://dock.lan:4000/v1

| Variable | Default | Effect |
|----------|---------|--------|
| `RAGINIS_OPENAI_BASE_URL` | http://dock.lan:4000/v1 | where models are served from |
| `RAGINIS_OPENAI_API_KEY` | sk-none | whatever your gateway expects (LiteLLM master key, …) |
| `RAGINIS_USER_AGENT` | raginis/\<version\> | sent on every outbound request (inference, Nextcloud, Paperless) |
| `RAGINIS_EMBEDDING_MODEL` | embed-gemma:300m | |
| `RAGINIS_EMBEDDING_DIMENSIONS` | 768 | must match the model AND db/init/001_schema.sql |
| `RAGINIS_EMBEDDING_BATCH_SIZE` | 32 | texts per `/v1/embeddings` request during ingestion |
| `RAGINIS_EMBED_CONCURRENCY` | 4 | embedding requests of one document in flight at the same time; 1 = one after another |
| `RAGINIS_CHAT_MODEL` | Qwen3.8-Flash | |
| `RAGINIS_THINKING` | off | off / on / passthrough |
| `RAGINIS_UPSTREAM_TIMEOUT_S` | 300 | seconds to wait for the inference server |

#### Thinking

* `off` (default) – adds `chat_template_kwargs: {enable_thinking: false}`; RAG answers are
  faster and the model does not emit `<think>` blocks.
* `on` – forces thinking on (useful for complex multi-document reasoning).
* `passthrough` – forwards whatever the client sent. Qwen3 also honours the soft switches
  `/think` and `/no_think` typed at the end of a message, in any mode.

If your gateway rejects unknown fields, use `passthrough`.

### Verify

Verify both models before the first ingestion:

```bash
curl -s http://dock.lan:4000/v1/embeddings -H 'Content-Type: application/json' -H 'User-Agent: raginis/manual-check' \
  -d '{"model":"embed-gemma:300m","input":["title: none | text: test"]}' | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["data"][0]["embedding"]))'
# -> 768
```

```bash
curl -s http://dock.lan:4000/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model":"Qwen3.8-Flash","messages":[{"role":"user","content":"ping"}],"chat_template_kwargs":{"enable_thinking":false}}'
```

## 2. Database

The compose file runs `pgvector/pgvector:pg17`:

| Variable | Default | Effect |
|----------|---------|--------|
| `POSTGRES_USER` | raginis | database user |
| `POSTGRES_PASSWORD` | change-me | |
| `POSTGRES_DB` | raginis | name of the database |

`RAGINIS_DATABASE_URL` is derived from these by `docker-compose.yml`. To use an **existing**
PostgreSQL instead, make sure the `vector` extension is installable, run
`db/init/001_schema.sql`, set `RAGINIS_DATABASE_URL=postgresql://user:pass@host:5432/db` in
`.env` and delete the `db` service / `depends_on` entries.

Changing the embedding model to a different dimension requires editing `vector(768)` in the
schema, recreating the `chunks` table, and `scripts/ingest.sh --full`.

## 3. API exposed to Open WebUI

| Variable | Default | Effect |
|----------|---------|--------|
| `RAGINIS_PUBLISH_PORT` | 8080 | host port |
| `RAGINIS_SERVED_MODEL_ID` | raginis | name of served model |
| `RAGINIS_API_KEY` | empty | No auth (LAN only!), otherwise a bearer token |
| `RAGINIS_TOOL_MAX_LIMIT` | 50 | largest `k` / `limit` accepted on the read-only `/v1/search`, `/v1/documents`, `/v1/related`, `/v1/stats` |
| `RAGINIS_TOOL_DEFAULT_CHARS` | 4000 | per-passage character cap on those endpoints when the client sends none |

Those four extra endpoints (`/v1/documents`, `/v1/documents/{id}`, `/v1/related`, `/v1/stats`, plus
the `source` / `max_chars` parameters on `/v1/search`) are read-only and use the same bearer token;
they back the [Open WebUI Tool plugin](openwebui-tool.md).

### Open WebUI

http://dock.lan:3000

1. **Admin Panel → Settings → Connections**.
2. Under **OpenAI API** click **+**:
   * **URL** `http://dock.lan:8080/v1` — if Open WebUI runs in Docker on the same host, do not use
     `localhost`; use the host's LAN name/IP or attach both to one Docker network and use
     `http://raginis:8080/v1`.
   * **Key** `RAGINIS_API_KEY` value (or `none` when auth is disabled — the field cannot be empty).
   * Click the refresh icon; it should list `raginis`. Save.
3. **Admin Panel → Settings → Interface**:
   * **Task Model (External)** → choose `Qwen3.8-Flash` from your dock.lan:4000 connection.
     Title/tag/follow-up generation then goes straight to the LLM without retrieval.
4. **Workspace → Models → raginis** (optional): description, default *System Prompt* left empty
   (raginis injects its own), disable *Web Search* and *Knowledge* so context is not doubled.
5. Start a new chat, pick **raginis**, ask a question about your documents.
6. Optional — let the model query the index itself instead of only receiving injected passages:
   **Admin Panel → Functions → + → Tool**, paste `integrations/openwebui/raginis_tool.py`, set its
   `base_url` valve, and allow private addresses with `ENABLE_LOCAL_WEB_FETCH=true`. Details in
   [openwebui-tool.md](openwebui-tool.md).

## 4. Retrieval tuning

| Variable | Default | Effect |
|----------|---------|--------|
| `RAGINIS_TOP_K` | 8 | passages placed in the prompt |
| `RAGINIS_CANDIDATE_K` | 40 | candidates fetched per retriever before fusion |
| `RAGINIS_HYBRID` | true | add Postgres full-text search and fuse with RRF; `false` = pure vector |
| `RAGINIS_FTS_CONFIG` | simple | text-search config used for queries; must match the index, see below |
| `RAGINIS_MIN_SIMILARITY` | 0.0 | drop vector hits with cosine similarity below this |
| `RAGINIS_MAX_CONTEXT_CHARS` | 24000 | cap on injected context (~6k tokens) |

### Changing the text-search language

`chunks.tsv` is a generated column: `to_tsvector('simple', content)` is baked into the schema,
and `RAGINIS_FTS_CONFIG` only tells the *query* side which config to parse the question with.
The two must agree — with `RAGINIS_FTS_CONFIG=english` and a `simple` index, stemmed query terms
(`invoic`) never match the unstemmed index. `simple` is language neutral; `english` adds stemming
and stop words; Polish needs an extra dictionary installed in PostgreSQL.

To switch, rebuild the column with the same config you put in `.env`:

```sql
ALTER TABLE chunks DROP COLUMN tsv;
ALTER TABLE chunks ADD COLUMN tsv tsvector
    GENERATED ALWAYS AS (to_tsvector('english', content)) STORED;
CREATE INDEX chunks_tsv_idx ON chunks USING gin (tsv);
```

then set `RAGINIS_FTS_CONFIG=english` and restart the container. No re-embedding is needed.

## 5. Chunking tuning

| Variable | Default | Notes |
|----------|---------|-------|
| `RAGINIS_CHUNK_MAX_CHARS` | 1800 | keep < ~6000 to stay inside EmbeddingGemma's 2048-token input |
| `RAGINIS_CHUNK_MIN_CHARS` | 200 | smaller neighbours are merged |
| `RAGINIS_CHUNK_OVERLAP_CHARS` | 150 | overlap when a single element must be split |

Changing chunking only affects newly (re-)indexed documents; use `scripts/ingest.sh --full` to
rebuild everything.

## 6. Ingestion limits

| Variable | Default | Notes |
|----------|---------|-------|
| `RAGINIS_EXTENSIONS` | [".msg",".eml",".pdf",".docx",".pptx",".txt",".md"] | |
| `RAGINIS_MAX_FILE_BYTES` | 104857600 | skip Nextcloud files above 100 MiB |
| `RAGINIS_PAPERLESS_PAGE_SIZE` | 100 | documents per REST page while listing |
| `RAGINIS_INGEST_WORKERS` | 4 | documents downloaded + converted in parallel; database writes stay sequential. 1 = fully sequential |
| `RAGINIS_LOG_LEVEL` | INFO | also the log level of the API server |

Formats supported out of the box: `.msg` (Outlook) and `.eml` (RFC 822; body + headers via
Docling's email backend, which decodes legacy charsets and quoted-printable / base64 bodies),
`.pdf` (text layer only — scanned PDFs without text are skipped with a warning; put scans in
Paperless, whose OCR text is used), `.docx`, `.pptx`, `.txt`, `.md`. Docling can also parse
`.html`, `.xlsx`, `.csv` — add the extension to `RAGINIS_EXTENSIONS` and the matching
`docling-slim[...]` extra to `pyproject.toml` / allowed formats in `raginis/extract.py`.

### Ingestion throughput

`RAGINIS_INGEST_WORKERS` threads download and convert documents while the main thread embeds
and writes them in listing order, so raising it mostly helps when Nextcloud is slow to serve
files or many PDFs/DOCX need converting; it also multiplies the memory held by documents in
flight (at most `2 × workers` converted documents are buffered). `RAGINIS_EMBED_CONCURRENCY`
only matters for documents with more than `RAGINIS_EMBEDDING_BATCH_SIZE` chunks — it posts
their batches at once instead of one after another. Set both to `1` to reproduce the fully
sequential behaviour, e.g. when the inference server or Nextcloud rate-limits concurrent requests.
