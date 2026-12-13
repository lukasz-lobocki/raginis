#!/usr/bin/env bash
# Ad-hoc retrieval check without the LLM:  scripts/search.sh "invoice from march"
set -euo pipefail

source ../.env

q="${1:?query required}"
curl -fsS -G "http://localhost:${RAGINIS_PUBLISH_PORT:-8080}/v1/search" --data-urlencode "q=${q}" \
  ${RAGINIS_API_KEY:+-H "Authorization: Bearer ${RAGINIS_API_KEY}"} | python3 -m json.tool
