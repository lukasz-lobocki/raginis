# Configuration guide

All configuration is done through environment variables (or a `.env` file next to
`docker-compose.yml`). Every `RAGINIS_*` variable maps 1:1 to a field in `raginis/config.py`.
List-valued settings are JSON arrays, e.g. `RAGINIS_NEXTCLOUD_FOLDERS=["/Documents","/Work"]`.

## 1. Credentials — step by step

### Nextcloud

http://nexidi.lan

Set `RAGINIS_NEXTCLOUD_PUBLIC_URL` when users reach Nextcloud at a different browser-facing
address from `RAGINIS_NEXTCLOUD_URL`. The public URL is used in answer source links and logs.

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
   | `RAGINIS_NEXTCLOUD_EXCLUDE` | ["/Photos","/Talk","/Documents/Archive"] | |

   Shares received from other users appear under the user's root and are indexed too, **unless excluded**.
5. Verify: `curl -u USER:APP_PASSWORD -X PROPFIND -H "Depth: 0" http://nexidi.lan/remote.php/dav/files/USER/`
   must return HTTP 207.

### Paperless-ngx

http://dock.lan:8081

Set `RAGINIS_PAPERLESS_PUBLIC_URL` when users reach Paperless-ngx at a different browser-facing
address from `RAGINIS_PAPERLESS_URL`. The public URL is used in answer source links and logs.

1. Log in → avatar menu → **My Profile** → **API Auth Token** → generate/copy.
2. `RAGINIS_PAPERLESS_TOKEN=<token>`.
3. All documents visible to that user are indexed (Paperless permissions apply). To restrict,
   create a dedicated Paperless user and share only the wanted documents/tags with it.
4. Verify: `curl -H "Authorization: Token $TOKEN" "http://dock.lan:8081/api/documents/?page_size=1"`.

### OpenAI-compatible inference server

http://dock.lan:4000/v1

| Variable | Default | Effect |
|----------|---------|--------|
| `RAGINIS_OPENAI_BASE_URL` | http://dock.lan:4000/v1 | where models are served from |
| `RAGINIS_OPENAI_API_KEY` | sk-none | whatever your gateway expects (LiteLLM master key, …) |
| `RAGINIS_USER_AGENT` | raginis | sent on every embeddings/chat request |
| `RAGINIS_EMBEDDING_MODEL` | embed-gemma:300m | |
| `RAGINIS_EMBEDDING_DIMENSIONS` | 768 | must match the model AND db/init/001_schema.sql |
| `RAGINIS_CHAT_MODEL` | Qwen3.8-Flash | |
| `RAGINIS_THINKING` | off | off / on / passthrough |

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
curl -s http://dock.lan:4000/v1/embeddings -H 'Content-Type: application/json' -H 'User-Agent: raginis/0.1.0' \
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
| `POSTGRES_USER` | raginis | datbase user |
| `POSTGRES_PASSWORD` | change-me | |
| `POSTGRES_DB` | raginis | name of the database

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

## 4. Retrieval tuning

| Variable | Default | Effect |
|----------|---------|--------|
| `RAGINIS_TOP_K` | 8 | passages placed in the prompt |
| `RAGINIS_CANDIDATE_K` | 40 | candidates fetched per retriever before fusion |
| `RAGINIS_HYBRID` | true | add Postgres full-text search and fuse with RRF; `false` = pure vector |
| `RAGINIS_FTS_CONFIG` | simple | text-search config (`simple` is language neutral; `english` adds stemming; Polish needs an extra dictionary) |
| `RAGINIS_MIN_SIMILARITY` | 0.0 | drop vector hits with cosine similarity below this |
| `RAGINIS_MAX_CONTEXT_CHARS` | 24000 | cap on injected context (~6k tokens) |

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
| `RAGINIS_EXTENSIONS` | [".msg",".pdf",".docx",".pptx",".txt",".md"] | |
| `RAGINIS_MAX_FILE_BYTES` | 104857600 | skip Nextcloud files above 100 MiB
| `RAGINIS_PAPERLESS_PAGE_SIZE` | 100 | |
| `RAGINIS_LOG_LEVEL` | INFO | |

Formats supported out of the box: `.msg` (Outlook; body + headers via Docling's email backend),
`.pdf` (text layer only — scanned PDFs without text are skipped with a warning; put scans in
Paperless, whose OCR text is used), `.docx`, `.pptx`, `.txt`, `.md`. Docling can also parse
`.eml`, `.html`, `.xlsx`, `.csv` — add the extension to `RAGINIS_EXTENSIONS` and the matching
`docling-slim[...]` extra to `pyproject.toml` / allowed formats in `raginis/extract.py`.
