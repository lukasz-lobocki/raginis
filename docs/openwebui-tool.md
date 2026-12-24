# Open WebUI tool: let the model query the index itself

By default Open WebUI uses raginis as a **model**: every message is answered with passages that
raginis retrieves automatically (see [implementation.md](implementation.md)). The Tool plugin adds
a second way: the model **calls functions** during an answer — it can search, browse what is
indexed, open a whole document, look for related material and check how fresh the index is.

Both use the same pgvector index. The plugin talks to the raginis HTTP API only; no PostgreSQL
credentials ever enter Open WebUI.

```
Open WebUI ── Tool "raginis" ──HTTP──▶ raginis-server ──SQL──▶ PostgreSQL + pgvector
   (sandboxed)      http_request()        /v1/search …            chunks, documents
```

## 1. What the model gets

| Function | Purpose |
|----------|---------|
| `raginis_search(query, k, source)` | hybrid semantic + keyword search, returns numbered passages to cite as `[n]` |
| `raginis_list_documents(query, source, mime, limit, offset)` | which documents exist, newest first, with their `id` |
| `raginis_get_document(document_id, max_chars)` | one document in full: metadata, link, all chunks in order |
| `raginis_related(document_id \| chunk_id, k, include_same_document)` | other material near a document or passage |
| `raginis_index_status()` | documents/chunks, duplicates, last ingestion, recent runs and their errors |

Typical flow: `raginis_search` finds a promising invoice → `raginis_get_document` reads it end to
end → the answer cites the Nextcloud/Paperless deep link. When nothing matches,
`raginis_index_status` tells whether the index was ever built or a run failed with e.g.
`WebDAV 401`.

## 2. Install

1. **Admin Panel → Functions → `+`**, keep type **Tool**, paste
   [`integrations/openwebui/raginis_tool.py`](../integrations/openwebui/raginis_tool.py), **Save**,
   then switch the function on.
2. Open the tool's **settings (gear)** and set:

   | Valve | Example | Note |
   |-------|---------|------|
   | `base_url` | `http://dock.lan:8080/v1` | raginis address **including `/v1`**; from a container `localhost` is not the host |
   | `api_key` | value of `RAGINIS_API_KEY` | leave empty when auth is disabled |
   | `top_k` | 6 | passages returned when the model does not ask for `k` |
   | `max_chars` | 1200 | cap per passage, keeps the context small |
   | `show_links` | true | include Nextcloud / Paperless URLs in results |

3. Allow the sandbox to reach a private address (next section).

### Reaching a LAN address from the tool sandbox

Tools run in the Monty sandbox whose only network path is `http_request()`, and that path applies
Open WebUI's URL validation. Calling a private/LAN raginis host therefore needs, in the Open WebUI
container environment:

```bash
ENABLE_LOCAL_WEB_FETCH=true      # allow private networks for web fetch / tools
```

Restart Open WebUI afterwards. Without it every call fails with a message like
`Search failed. cannot reach raginis at http://dock.lan:8080/v1/search: …`. If Open WebUI and
raginis share a Docker network, `http://raginis:8080/v1` is still a private host and needs the same
setting.

### Networking checklist

* `curl http://<raginis-host>:8080/v1/stats -H "Authorization: Bearer $RAGINIS_API_KEY"` works from
  the Open WebUI container (`docker exec -it open-webui curl …`).
* The URL must include `/v1`; `…/v1/documents` etc. hang off it.
* `401 invalid api key` → `api_key` valve ≠ `RAGINIS_API_KEY`.

## 3. Using it with or without the `raginis` model

* **Direct model + tool** (recommended): connect your OpenAI server
  (`http://dock.lan:4000/v1`) as usual, pick e.g. `Qwen3.8-Flash` and enable the tool. Retrieval
  happens only when the model decides it is needed.
* **`raginis` model + tool**: the model already injects context on every message, so a tool call
  retrieves a second time. Works, but costs an extra embedding + search per call; useful if you
  want drill-down on top of automatic RAG.
* Give the model a nudge in **Models → Instructions**, e.g.:
  *"For questions about my documents use raginis_search first; read a document with
  raginis_get_document before claiming the information is missing; cite the links it returns."*

## 4. Server-side API used by the tool

All endpoints are read-only and require the same bearer token as `/v1/chat/completions`.

| Endpoint | Parameters | Returns |
|----------|-----------|---------|
| `GET /v1/search` | `q`, `k`, `source`, `max_chars` | `{query, hits[]}` hybrid retrieval; each hit carries `truncated` |
| `GET /v1/documents` | `q`, `source`, `mime`, `limit`, `offset` | `{count, total, offset, documents[]}` |
| `GET /v1/documents/{id}` | `max_chars` | document + `chunks[]` in reading order (each with `truncated`), `chunk_count` |
| `GET /v1/related` | `document_id` \| `chunk_id`, `k`, `same_document`, `max_chars` | `{hits[]}` nearest passages |
| `GET /v1/stats` | `limit` | counts + `runs[]` from `ingest_runs` |

Limits are clamped server-side so neither a person nor a model can pull the whole index into a
context window:

| Variable | Default | Effect |
|----------|---------|--------|
| `RAGINIS_TOOL_MAX_LIMIT` | 50 | largest `k` / `limit` accepted |
| `RAGINIS_TOOL_DEFAULT_CHARS` | 4000 | per-passage character cap when the client sends none |

Errors are JSON: `{"error": {"message": "document 999 not found", "code": 404}}`; when the
embedding server cannot be reached the search endpoints answer
`{"error": {"message": …, "type": "upstream_error", "code": 502}}`.

## 5. Sandbox constraints (why the plugin looks the way it does)

Open WebUI parses tool source with `ast` and runs it in Monty instead of its own process. Saving
fails when a public method is not `async def`, when frontmatter declares `requirements`, or when a
Valves default is not a literal. Inside the sandbox there is no `os`, no `aiohttp`, no
`psycopg` — only stdlib-ish modules and `http_request(method, url, params=None, headers=None,
json=None, data=None)` returning `{status, headers, text, json}`. Hence:

* every public method is `async def` and documented (the docstring *is* the tool spec);
* configuration lives in Valves, never in environment variables;
* all traffic goes through `http_request`, and failures come back as readable text instead of
  exceptions, so one bad lookup cannot break the chat turn.

`tests/test_tool_api.py` asserts these properties, so the plugin cannot silently drift out of
compliance.

## 6. Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| `Search failed. cannot reach raginis …` | wrong `base_url`, raginis not running, or the web-fetch/private-address setting above |
| `raginis returned HTTP 401: invalid api key` | `api_key` valve vs `RAGINIS_API_KEY` |
| `raginis answered with non-JSON text` | URL points at something else (missing `/v1`, reverse proxy login page) |
| Model never calls the tool | tool switched off, not enabled for that model/workspace, or the model has no native tool calling — try a different model or set tool mode to *Native* |
| `No passages found` but `scripts/search.sh` has hits | `source` filter too narrow, or `min_similarity` too high |
| Answers still miss the archive | ask it to `raginis_list_documents` first; raise `RAGINIS_TOP_K` |
| `no text stored for this document` | duplicate document (`duplicate_of` set) or extraction produced no text |
