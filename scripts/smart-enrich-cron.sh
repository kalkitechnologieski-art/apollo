#!/usr/bin/env bash
# Periodic 24/7 smart enrichment & noise-quarantine job for KALKI OS.
# Runs direct-first (0 MB mobile proxy) and retries only 403/429/503 via
# KALKI_PROXY_OSINT_URL inside an isolated ephemeral container.
set -euo pipefail

SCHEMA="${1:-kalki_t_m30ke1f5}"
LIMIT="${2:-100}"
WORKERS="${3:-6}"

mkdir -p /opt/kalki/data/ai-funnel
CID=$(docker create \
  --network kalki-net \
  --env-file /opt/kalki/compose/.env \
  -v /opt/kalki/collectors:/opt/kalki/collectors:ro \
  -v /opt/kalki/scripts/run_smart_enrich.py:/opt/kalki/scripts/run_smart_enrich.py:ro \
  -v /opt/kalki/data/ai-funnel:/var/lib/kalki/ai-funnel \
  -e KALKI_AI_FUNNEL_CACHE_PATH=/var/lib/kalki/ai-funnel/cache.sqlite3 \
  -e KALKI_MARIADB_HOST=mariadb \
  -e KALKI_MARIADB_PORT=3306 \
  -e KALKI_DB_USER=root \
  --memory=192m \
  kalki-api:2026.12.21-r1 \
  python /opt/kalki/scripts/run_smart_enrich.py \
    --schema "${SCHEMA}" \
    --limit "${LIMIT}" \
    --workers "${WORKERS}" \
    --env-file /dev/null)

cleanup() {
  docker rm -f "${CID}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker network connect kalki-internal "${CID}"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] start schema=${SCHEMA} limit=${LIMIT}"
docker start -a "${CID}"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] done schema=${SCHEMA}"
