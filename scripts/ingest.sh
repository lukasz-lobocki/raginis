#!/usr/bin/env bash
# Incremental ingestion of all sources. Pass through any raginis-ingest flags, e.g.
#   scripts/ingest.sh --source paperless
#   scripts/ingest.sh --full
#   scripts/ingest.sh --refresh-uris
set -euo pipefail
cd "$(dirname "$0")/.."
exec docker compose run --rm --quiet-pull ingest "$@"
