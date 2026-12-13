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
   | `RAGINIS_NEXTCLOUD_EXCLUDE` | ["/Photos","/Talk","/Documents/Archive"] | |

   Shares received from other users appear under the user's root and are indexed too, **unless excluded**.
5. Verify: `curl -u USER:APP_PASSWORD -X PROPFIND -H "Depth: 0" http://nexidi.lan/remote.php/dav/files/USER/`
   must return HTTP 207.
6. If you open Nextcloud in a browser through a **different address** than the one raginis crawls
   (reverse proxy, https hostname, VPN), put that browser-facing address into
   `RAGINIS_NEXTCLOUD_PUBLIC_URL` — see [7. Source links](#7-source-links).

### Paperless-ngx

http://dock.lan:8081

1. Log in → avatar menu → **My Profile** → **API Auth Token** → generate/copy.
2. `RAGINIS_PAPERLESS_TOKEN=<token>`.
3. All documents visible to that user are indexed (Paperless permissions apply). To restrict,
   create a dedicated Paperless user and share only the wanted documents/tags with it.
4. Verify: `curl -H "Authorization: Token $TOKEN" "http://dock.lan:8081/api/documents/?page_size=1"`.
5. If you open Paperless in a browser through a **different address** than the one raginis queries,
   put that browser-facing address into `RAGINIS_PAPERLESS_PUBLIC_URL` — see
   [7. Source links](#7-source-links).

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

## 7. Source links

Every answer ends with a **Sources** list whose titles link back to the original document, and the
same links are written to the server log (`source links: [1] https://…`). The link is built from
the *public* address, which does not have to be the address raginis itself talks to:

| Variable | Used for | Example |
|----------|----------|---------|
| `RAGINIS_NEXTCLOUD_URL` | WebDAV crawling (inside the container) | `http://nexidi.lan` |
| `RAGINIS_NEXTCLOUD_PUBLIC_URL` | links in answers / log | `https://cloud.example.org` |
| `RAGINIS_PAPERLESS_URL` | REST queries (inside the container) | `http://dock.lan:8081` |
| `RAGINIS_PAPERLESS_PUBLIC_URL` | links in answers / log | `https://docs.example.org` |

Link shapes: Nextcloud `<public>/f/<fileid>`, Paperless `<public>/documents/<id>/details`.

* Both public variables are **optional**; when empty the internal `*_URL` is used, so an existing
  setup keeps working unchanged.
* Set them when the crawler address is not clickable for you: container-only names, plain http on
  a LAN port, or an address only reachable through the VPN you are not on while reading answers.
* Links are stored per document at ingestion time, so changing a variable only affects documents
  indexed afterwards. To update the already indexed ones, run `scripts/ingest.sh --refresh-uris`:
  it rebuilds every stored link from the current settings without contacting Nextcloud or
  Paperless, without fetching any file and without re-embedding. Until you do, old documents keep
  citing the previous address.
* A trailing `/` is ignored; do not include a path (`…/nextcloud`) — the link is appended directly.

### `--refresh-uris`

```bash
scripts/ingest.sh --refresh-uris                    # both sources
scripts/ingest-nextcloud.sh --refresh-uris          # one source only
docker compose run --rm ingest --refresh-uris --log-level DEBUG   # log every changed link
```

| Fact | Detail |
|------|--------|
| Network | none — the link inputs (`fileid`, document id) are already in `documents.metadata` |
| Credentials | not required, so it also works before the Nextcloud app password is filled in |
| Cost | one `UPDATE` per document whose link actually changed; `chunks` untouched |
| Stats | logged as `{'seen': N, 'updated': M}`; `updated` counts real changes only |
| Runs table | deliberately **not** recorded in `ingest_runs`, so `status.sh` keeps showing the last real ingestion |
| Files never linked | Nextcloud entries indexed without a `fileid` stay link-less |
