<div align="center">
    <img src="https://img.shields.io/badge/AI--coded-Human--reviewed-blue?style=for-the-badge" alt="This repo used AI">
</div>

# raginis

Single-user, self-hosted **RAG** (retrieval-augmented generation). Ask questions about your own documents in **Open WebUI** without duplicating your source files. Documents served by **Nextcloud** and **Paperless-ngx** are indexed in **PostgreSQL** with pgvector, and are answered by the models on your local **OpenAI-compatible** server. Built for a homelab: one container + PostgreSQL/pgvector. No cloud, no Hugging Face downloads. Nothing fetched at run time.

![image](docs/gemini-svg-read.svg)

## Features

* **Sources**: Nextcloud folders (WebDAV, incremental via ETags) and Paperless-ngx (REST API,
  uses Paperless' already-OCR'd text — scanned PDFs just work).
* **Formats**: `.msg`, `.eml`, `.pdf`, `.docx`, `.pptx`, `.txt`, `.md` — parsed and chunked with
  [Docling](https://docling-project.github.io/docling) (`docling-slim`, model-free backends);
  PDF text layers via pypdfium2. No OCR, no layout models, no torch.
* **Embeddings**: `embed-gemma:300m` (768-d) through your OpenAI-compatible server, using the
  EmbeddingGemma `title:/text:` and `task: search result | query:` prompt formats.
* **Retrieval**: pgvector HNSW cosine search fused with Postgres full-text search (RRF).
* **Chat**: an OpenAI-compatible `/v1` proxy — add it to Open WebUI as a connection and pick the
  `raginis` model. Retrieved passages are injected as a system prompt; Qwen3 *thinking mode* is
  switched off by default (`RAGINIS_THINKING`).
* **Tool calling**: an Open WebUI Tool plugin lets the model search, browse the index, read a whole
  document, find related material and check ingestion on demand — over the same pgvector index,
  through the raginis API ([guide](docs/openwebui-tool.md)).
* **No duplicated files**: raginis only stores chunk text + embeddings + metadata and deep links
  back to Nextcloud / Paperless. Unchanged documents are skipped, identical content across
  sources is indexed once.
* **Links that work from your browser**: cite through a different address than the container
  crawls (`RAGINIS_NEXTCLOUD_PUBLIC_URL` / `RAGINIS_PAPERLESS_PUBLIC_URL`), then apply the new
  address to the whole index with `raginis-ingest --refresh-uris` — no re-indexing needed.
* **Every outbound request** carries a configurable `User-Agent` (`raginis/<version>`).
* Container published to `ghcr.io/lukasz-lobocki/raginis` by GitHub Actions.

## Quick start

```bash
git clone https://github.com/lukasz-lobocki/raginis.git && cd raginis

cp .env.example .env              # fill in Nextcloud app password + Paperless token
docker compose up -d              # pgvector + raginis API on :8080
scripts/ingest.sh                 # first full ingestion
curl -s localhost:8080/healthz    # {"status":"ok", "documents": ..., "chunks": ...}
```

Then in Open WebUI → **Admin → Settings → Connections → OpenAI API → +**:
URL `http://<raginis-host>:8080/v1`, key = `RAGINIS_API_KEY` (or anything if unset).
Model **raginis** appears in the model picker.

## Documentation

| Guide | Contents |
|-------|----------|
| [Implementation](docs/implementation.md) | Architecture, deployment step by step, building the image, CI/CD to GHCR |
| [Configuration](docs/configuration.md) | Every setting, source credentials, Open WebUI wiring, tuning |
| [Usage](docs/usage.md) | Ingestion & scheduling, asking questions, inspecting the index, troubleshooting |
| [Open WebUI tool](docs/openwebui-tool.md) | Let the model call search / read documents / check the index itself |

## Repository layout

```
raginis/            Python package
  config.py         settings (env RAGINIS_*)
  db.py             PostgreSQL/pgvector access (sync for ingestion, async for the API)
  extract.py        docling conversion + chunk packing
  sources/          nextcloud.py (WebDAV), paperless.py (REST)
  ingest.py         raginis-ingest CLI
  llm.py            embeddings / chat client with User-Agent
  retrieval.py      hybrid search + prompt building
  server.py         raginis-server (FastAPI, OpenAI-compatible)
integrations/
  openwebui/        raginis_tool.py — Open WebUI Tool plugin (sandbox-safe)
db/init/            PostgreSQL schema (auto-applied on first start)
scripts/            ingest.sh (+ ingest-nextcloud.sh / ingest-paperless.sh), status.sh,
                    search.sh, install-timer.sh
docker-compose.yml  db + raginis + ingest (profile)
.github/workflows/  test + build + push to ghcr.io
```

## License

MIT. Test fixture `tests/fixtures/no-attachments.msg` is from
[python-oxmsg](https://github.com/scanny/python-oxmsg) (MIT).
