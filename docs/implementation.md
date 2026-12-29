# Implementation guide

Step-by-step: from an empty host to a running raginis stack and an automated container build.

## 0. Prerequisites

| Component | Where | Notes |
|-----------|-------|-------|
| Docker Engine + Compose v2 | the homelab host (e.g. `dock.lan`) | `docker compose version` ≥ 2.20 |
| Nextcloud | `http://nexidi.lan` | an *app password* for the indexing user |
| Paperless-ngx | `http://dock.lan:8081` | an API token |
| OpenAI-compatible server | `http://dock.lan:4000/v1` | must serve `embed-gemma:300m` (embeddings) and `Qwen3.8-Flash` (chat) |
| Open WebUI | `http://dock.lan:3000` | admin access to add a connection |

Nothing else is required: the image bundles Docling's model-free backends; no models are
downloaded at build or run time (`HF_HUB_OFFLINE=1` is set in the image as a guard).

## 1. Architecture

![image](gemini-svg-arch.svg)

### Ingestion pipeline (`raginis/ingest.py`)

1. **List** – each source enumerates its documents with a *version* token
   (Nextcloud: WebDAV `getetag`; Paperless: `modified`). Only configured extensions pass.
2. **Skip** – if `(source, source_id)` exists with the same version, nothing is fetched.
3. **Fetch** – Nextcloud files are streamed into memory (never written to disk);
   Paperless returns its already-OCR'd `content` text. No copies of files are kept anywhere.
4. **Convert** – Docling (`docling-slim`) turns DOCX/PPTX/MD/TXT/MSG/EML into a `DoclingDocument`
   with its model-free `SimplePipeline`. PDFs: pypdfium2 extracts the text layer per page which is
   wrapped as Markdown (`## Page n`) and handed to the same Docling path. Paperless text is
   prefixed with a small Markdown header (title, correspondent, tags, date) so the metadata is
   searchable.
5. **Chunk** – Docling `HierarchicalChunker` (structure-aware, no tokenizer download) yields one
   chunk per element; raginis packs neighbours sharing a heading path up to
   `RAGINIS_CHUNK_MAX_CHARS` (default 1800 ≈ 450 tokens, safely below EmbeddingGemma's
   2048-token window) and splits oversize ones with overlap.
6. **De-duplicate** – a SHA-256 of the chunk text is compared with the previous version
   (unchanged ⇒ metadata refresh only, embeddings kept) and with every other document
   (identical ⇒ stored as `duplicate_of`, no chunks, so the same invoice in Nextcloud and
   Paperless is only embedded once). When the original later changes or disappears, its chunks
   are handed to the first duplicate (`db.promote_duplicates`) so nothing becomes unsearchable.
7. **Embed** – batches of `title: … | text: …` strings go to `/v1/embeddings`
   (`embed-gemma:300m`, 768 dims) and are written to `chunks.embedding`.
8. **Prune** – documents the source no longer lists are deleted (cascade to chunks).
   A document whose re-index failed is marked as seen first, so its previous version survives.
   Every run is recorded in `ingest_runs`.

Steps 3–5 run in `RAGINIS_INGEST_WORKERS` threads so downloads and Docling/pdfium work overlap
each other and the embedding waits; steps 2 and 6–8 (everything that touches the single psycopg
connection) stay on the main thread, which settles documents in listing order — so the
de-duplication decisions are the same as in a sequential run. Step 7 keeps one HTTP client per
run and posts the batches of a document `RAGINIS_EMBED_CONCURRENCY` at a time. Skipped
documents (step 2) are marked as seen with one batched `UPDATE` instead of one commit each.

### Query pipeline (`raginis/server.py`, `raginis/retrieval.py`)

1. Open WebUI calls `POST /v1/chat/completions` with model `raginis`.
2. The last user message is embedded with the EmbeddingGemma query prompt
   (`task: search result | query: …`).
3. pgvector cosine HNSW search (`candidate_k`) and Postgres `websearch_to_tsquery` full-text
   search run in parallel; results are fused with Reciprocal Rank Fusion and cut to `top_k`.
4. Passages are numbered and placed in a system prompt that instructs the model to answer only
   from them and to cite `[n]` with a *Sources* list (titles link to Nextcloud / Paperless).
5. The request is forwarded unchanged otherwise (streaming included) to the upstream server with
   `model` rewritten to `Qwen3.8-Flash`, `chat_template_kwargs.enable_thinking=false`
   (configurable) and the `User-Agent` header set.
6. Non-streaming responses additionally carry `raginis.sources`; streaming responses carry the
   same JSON in the `X-Raginis-Sources` header.

Requests flagged by Open WebUI as background *tasks* (`metadata.task`, e.g. title generation)
bypass retrieval.

### Tool pipeline (`integrations/openwebui/raginis_tool.py`)

The same index is also offered *pull-based*. The Open WebUI Tool plugin exposes five functions —
search, list documents, read a document, find related passages, report index status — which the
model calls when it decides it needs them. They only hit read-only JSON endpoints
(`/v1/search?source=`, `/v1/documents[/{id}]`, `/v1/related`, `/v1/stats`), so Open WebUI never
needs PostgreSQL credentials, and every count/size parameter is clamped server-side
(`RAGINIS_TOOL_MAX_LIMIT`, `RAGINIS_TOOL_DEFAULT_CHARS`).

Related passages are found against the **mean** of a document's chunk embeddings
(`SELECT avg(embedding)`), which pgvector computes exactly for the handful of chunks one document
has; ordering still uses the HNSW index.

The plugin is written to survive Open WebUI's Monty sandbox: public methods are `async def`, there
are no third-party imports or `requirements:` frontmatter, Valves defaults are plain literals, and
the only network path is the injected `http_request()` (which enforces Open WebUI's URL checks, so
a LAN raginis host requires `ENABLE_LOCAL_WEB_FETCH=true`). `tests/test_tool_api.py` asserts those
properties. See [openwebui-tool.md](openwebui-tool.md).

## 2. Deploy with Docker Compose

```bash
# on the Docker host
git clone https://github.com/lukasz-lobocki/raginis.git /opt/raginis
cd /opt/raginis
cp .env.example .env
$EDITOR .env                             # see docs/configuration.md – at minimum: POSTGRES_PASSWORD,
                                         # RAGINIS_NEXTCLOUD_USER/PASSWORD, RAGINIS_PAPERLESS_TOKEN
docker compose pull                      # pulls pgvector + ghcr.io/lukasz-lobocki/raginis:latest
docker compose up -d
docker compose logs -f raginis           # wait for "Application startup complete"
curl -s http://localhost:8080/healthz
```

The schema in `db/init/001_schema.sql` is applied automatically by the Postgres image on the
**first** start of the empty volume. To re-apply on an existing database:

```bash
docker compose exec -T db psql -U raginis -d raginis < db/init/001_schema.sql
```

### First ingestion

```bash
scripts/ingest.sh                     # both sources, incremental
scripts/status.sh                     # counts + last runs
scripts/search.sh "boiler invoice"    # retrieval only, no LLM
```

### Schedule incremental runs

```bash
sudo scripts/install-timer.sh hourly      # systemd timer (any OnCalendar spec works)
# or cron:
# 17 * * * * /opt/raginis/scripts/ingest.sh >> /var/log/raginis-ingest.log 2>&1
```

## 3. Connect Open WebUI

1. **Admin Panel → Settings → Connections → OpenAI API → “+”**
   * URL: `http://dock.lan:8080/v1` (or whatever host/port publishes raginis)
   * Key: the value of `RAGINIS_API_KEY`, or any string if it is empty
   * Save; the model **raginis** is now listed (you can rename/alias it under *Models*).
2. **Admin Panel → Settings → Interface → Task Model (external)**: pick a *direct* model
   (e.g. `Qwen3.8-Flash` from your dock.lan:4000 connection), not `raginis`, so that title/tag
   generation does not trigger retrieval. raginis also detects Open WebUI task metadata and
   skips RAG, but setting the task model keeps things cheap and explicit.
3. Optional: in **Models → raginis** set a description and make it the default model for a
   workspace; disable Open WebUI's own *Web Search / RAG* features for it to avoid double context.

## 4. Build the image yourself

```bash
docker compose build raginis            # uses the Dockerfile in the repo
# or
docker build -t ghcr.io/lukasz-lobocki/raginis:dev .
```

The Dockerfile installs `docling-slim` with only the model-free extras
(`convert-core, format-docx, format-pptx, format-markdown, format-email, format-pdf-pypdfium2`):
no torch, no transformers, no Hugging Face hub access. Image size is a few hundred MB.

## 5. CI/CD: GitHub Actions → GHCR

`.github/workflows/publish.yml`:

* **test** job – `ruff check`, `ruff format --check` + `pytest` on every push / PR (offline unit
  tests covering all seven formats, the chunk packer, the ingestion bookkeeping, the read-only
  API and the tool plugin's sandbox contract).
* **publish** job – `docker/build-push-action` pushes to
  `ghcr.io/lukasz-lobocki/raginis` with tags
  `latest` (main), `main`, `sha-<short>`, and `X.Y.Z` / `X.Y` for `vX.Y.Z` git tags.
  Authentication uses the built-in `GITHUB_TOKEN` (`packages: write`); no secrets to add.

Release flow:

```bash
# bump __version__ in raginis/__init__.py (pyproject.toml reads it), then
git tag v2.4.0 && git push --tags
```

After the first push, open the package on GitHub (**Packages → raginis → Package settings**) and
set visibility to *public* if you want `docker pull` without a login; otherwise log in on the
homelab host with a PAT that has `read:packages`:

```bash
echo $GHCR_PAT | docker login ghcr.io -u lukasz-lobocki --password-stdin
```

## 6. Local development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest -q && ruff check raginis tests integrations && ruff format --check raginis tests integrations
# run against the compose database and real services:
set -a; . ./.env; set +a
export RAGINIS_DATABASE_URL=postgresql://raginis:$POSTGRES_PASSWORD@localhost:5433/raginis  # after publishing db port
raginis-ingest --source paperless
raginis-server
```
