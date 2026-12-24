# Usage guide

## 1. Feeding the vector database

All ingestion goes through the one-shot `ingest` compose service (same image as the server).
Files are never copied: Nextcloud documents are streamed into memory, converted, chunked and
discarded; Paperless supplies text only. The database holds chunk text, embeddings, metadata and
deep links.

```bash
scripts/ingest.sh                       # both sources, incremental (default)
scripts/ingest-nextcloud.sh             # only Nextcloud
scripts/ingest-paperless.sh             # only Paperless
scripts/ingest.sh --full                # re-extract and re-embed everything
scripts/ingest.sh --no-prune            # do not delete documents missing from the source
scripts/ingest.sh --refresh-uris        # only rewrite stored citation links, no crawling
scripts/ingest.sh --log-level DEBUG
```

Equivalent raw command: `docker compose run --rm ingest --source paperless`.

What "incremental" means on each run:

| Situation | Action |
|-----------|--------|
| new document | fetch → chunk → embed → store |
| same ETag / `modified` as last time | skipped without downloading |
| changed version but identical text | metadata refreshed, embeddings kept |
| identical text already indexed from another document / source | stored as `duplicate_of`, no chunks |
| document gone from the source | removed from the index (unless `--no-prune`) |
| scanned PDF without text, corrupt file, fetch / embedding error | counted as `failed`; a previously indexed version of that document is kept |
| unsupported extension or above `RAGINIS_MAX_FILE_BYTES` | never listed: skipped silently (a warning for oversize), not counted |

When a document's text changes, or the document is pruned, any documents that were recorded as
duplicates of it inherit its chunks, so their content stays searchable.

Exit code is non-zero if any document failed, so timers/cron can alert on it.

### Refreshing citation links

The address cited in answers comes from `RAGINIS_NEXTCLOUD_PUBLIC_URL` /
`RAGINIS_PAPERLESS_PUBLIC_URL` (see
[configuration](./configuration.md#crawled-address-vs-cited-address)). It is stored per document,
so changing it needs the stored links to be rewritten:

```bash
scripts/ingest.sh --refresh-uris                    # both sources
scripts/ingest.sh --source paperless --refresh-uris # one source
```

This is a separate mode: it reads `documents` and rebuilds every link from data already in the
index (`metadata->>'fileid'` for Nextcloud, the document id for Paperless). Nothing is crawled or
downloaded, no source credentials are needed, and chunks, embeddings and `last_seen_at` are left
untouched — pruning therefore cannot delete anything. Only rows whose link really differs are
updated, each one logged as `nextcloud #123 /Documents/invoice.pdf -> https://…/f/4242`, and the
run ends with a summary such as `{'seen': 412, 'updated': 407}`.

A plain incremental run also refreshes links (including for documents skipped as unchanged), so
`--refresh-uris` matters mainly when you want the new links *without* contacting the sources.
Nextcloud files indexed without a `fileid` keep their old value and are counted as `skipped`.

### Scheduling

```bash
sudo scripts/install-timer.sh hourly          # systemd timer; "daily", "*:0/30", … also fine
systemctl list-timers raginis-ingest.timer
journalctl -u raginis-ingest.service -n 50
```

### Inspecting the index

```bash
scripts/status.sh                                    # /healthz counters + last 10 ingest runs
scripts/search.sh "car insurance premium"            # raw hybrid retrieval, no LLM
scripts/search.sh "car insurance premium" 5 paperless  # top 5, one source only
docker compose exec db psql -U raginis -d raginis
```

Handy SQL:

```sql
-- biggest documents
SELECT d.source, d.title, count(*) chunks FROM chunks c JOIN documents d ON d.id=c.document_id
GROUP BY 1,2 ORDER BY 3 DESC LIMIT 20;
-- duplicates detected across sources
SELECT d.source, d.source_id, p.source, p.source_id FROM documents d JOIN documents p ON p.id=d.duplicate_of;
-- force re-index of one document on the next run
UPDATE documents SET version='' WHERE source='nextcloud' AND source_id='/Documents/contract.pdf';
-- which addresses the citations point at
SELECT source, regexp_replace(uri, '/(f|documents)/.*$', '') AS base, count(*)
FROM documents GROUP BY 1,2 ORDER BY 3 DESC;
```

## 2. Asking questions

In Open WebUI pick the **raginis** model and chat normally. Each turn:

1. your latest message is used as the retrieval query,
2. the best passages are shown to the model with numbered labels,
3. the answer cites `[n]` and ends with a **Sources** list whose titles link straight to the file
   in Nextcloud (`/f/<fileid>`) or the document in Paperless (`/documents/<id>/details`), at the
   address from `RAGINIS_*_PUBLIC_URL` when set.

Tips:

* Ask specific questions ("What is the policy number of the car insurance?") — the query is
  embedded as-is.
* Follow-up questions should repeat the key terms; only the last user message is retrieved for.
* Want the model to search on its own, read a whole document or check what is indexed at all?
  Install the Tool plugin — see [openwebui-tool.md](openwebui-tool.md).
* Append `/think` to a message to let Qwen3 reason step by step for that turn (when
  `RAGINIS_THINKING=off`), or `/no_think` when it is `on`.
* If the model says the context does not contain the answer, try `scripts/search.sh "…"` to see
  whether the passage exists at all; if not, check the document was indexed (`status.sh`).

### Using the API directly

raginis is a normal OpenAI-compatible endpoint:

```bash
curl -s http://dock.lan:8080/v1/chat/completions \
  -H 'Content-Type: application/json' -H "Authorization: Bearer $RAGINIS_API_KEY" \
  -d '{"model":"raginis","messages":[{"role":"user","content":"When was the boiler last serviced?"}]}' \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["choices"][0]["message"]["content"]); print(d["raginis"]["sources"])'
```

Streaming (`"stream": true`) passes upstream SSE through unchanged; the retrieved sources are in
the `X-Raginis-Sources` response header. `GET /v1/search?q=…&k=5` returns raw hits with scores.

## 3. Maintenance

| Task | Command |
|------|---------|
| Upgrade | `docker compose pull && docker compose up -d` |
| Pin a version | `RAGINIS_TAG=2.4.0` in `.env` |
| Logs | `docker compose logs -f raginis` |
| Rebuild index after changing chunking/embedding settings | `scripts/ingest.sh --full` |
| Apply a changed `RAGINIS_*_PUBLIC_URL` to already-indexed documents | `scripts/ingest.sh --refresh-uris` |
| Backup | `docker compose exec -T db pg_dump -U raginis raginis | gzip > raginis.sql.gz` |
| Wipe and start over | `docker compose down`, delete the Postgres data directory mounted in `docker-compose.yml` (`/media/storage/raginis/pgdata`), `docker compose up -d && scripts/ingest.sh` |

## 4. Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| `raginis` not listed in Open WebUI | URL must end in `/v1`; from a container `localhost` is not the host — use `dock.lan`. Check `curl http://dock.lan:8080/v1/models`. |
| `401 invalid api key` | `RAGINIS_API_KEY` is set; put the same value in the Open WebUI connection. |
| `embedding dimension X != configured 768` | wrong embedding model on the gateway; fix `RAGINIS_EMBEDDING_MODEL` or the gateway alias. |
| `502 upstream_error` from `/v1/search` or `/v1/chat/completions` | the inference server is unreachable or failed; check `RAGINIS_OPENAI_BASE_URL` and the gateway logs. |
| `/v1/stats` shows a run as `still running` long after it ended | the ingest container was killed mid-run (missing credentials no longer leave such rows); `UPDATE ingest_runs SET finished_at=now(), error='aborted' WHERE finished_at IS NULL;` |
| Ingest: `RAGINIS_NEXTCLOUD_USER / PASSWORD are required` | fill `.env`; the compose `ingest` service reads it via `env_file`. |
| Links in answers point at an address your browser cannot open | set `RAGINIS_NEXTCLOUD_PUBLIC_URL` / `RAGINIS_PAPERLESS_PUBLIC_URL`, restart, then `scripts/ingest.sh --refresh-uris`. |
| Ingest: `401` from Nextcloud | app password revoked / 2FA — create a new app password. |
| `PDF has no extractable text layer` | scanned PDF; raginis runs no OCR by design. Store scans in Paperless (its OCR text is indexed) or pre-OCR with `ocrmypdf`. |
| Answers ignore the documents | run `scripts/search.sh` to confirm hits; raise `RAGINIS_TOP_K`; set `RAGINIS_FTS_CONFIG` to your language; check the Open WebUI model has no competing system prompt/knowledge attached. |
| Model answers with `<think>` blocks | gateway drops `chat_template_kwargs`; set `RAGINIS_THINKING=passthrough` and add `/no_think` to the Open WebUI model's system prompt, or configure thinking off on the gateway. |
| Title generation is slow / weird | set Open WebUI **Task Model (External)** to the direct `Qwen3.8-Flash` connection. |
| Nothing may download at run time — is that true? | yes: the image contains all code; `HF_HUB_OFFLINE=1`/`TRANSFORMERS_OFFLINE=1` are set as a guard, and no torch/transformers are installed at all (`docker run --rm ghcr.io/lukasz-lobocki/raginis pip list`). |
