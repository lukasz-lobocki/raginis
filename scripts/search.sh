#!/usr/bin/env bash
# Ad-hoc retrieval check without the LLM:  scripts/search.sh "invoice from march" [k] [source]
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -f .env ]; then set -a; . ./.env; set +a; fi

q="${1:?query required}"
curl -fsS -G "http://localhost:${RAGINIS_PUBLISH_PORT:-8080}/v1/search" \
  --data-urlencode "q=${q}" \
  ${2:+--data-urlencode "k=$2"} \
  ${3:+--data-urlencode "source=$3"} \
  ${RAGINIS_API_KEY:+-H "Authorization: Bearer ${RAGINIS_API_KEY}"} | python3 -m json.tool
