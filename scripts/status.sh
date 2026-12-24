#!/usr/bin/env bash
# Shows index statistics and the last ingestion runs.
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -f .env ]; then set -a; . ./.env; set +a; fi
curl -fsS "http://localhost:${RAGINIS_PUBLISH_PORT:-8080}/healthz" | python3 -m json.tool || true
docker compose exec -T db psql -U "${POSTGRES_USER:-raginis}" -d "${POSTGRES_DB:-raginis}" -c \
  "SELECT id, source, started_at, finished_at, seen, indexed, skipped, failed, pruned, left(error,60) AS error
   FROM ingest_runs ORDER BY id DESC LIMIT 10;"
