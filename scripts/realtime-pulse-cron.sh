#!/usr/bin/env bash
# Continuous 24/7 real-time consumer demand capture + micro-batch enrichment + live Redis SSE pulse.
# Runs every 2 minutes via flock inside an isolated 192 MB container (zero browser/PyTorch bloat).
set -euo pipefail

SCHEMA="${1:-kalki_t_m30ke1f5}"
ENRICH_LIMIT="${2:-20}"
WORKERS="${3:-4}"
ORG8="${4:-m30ke1f5}"
ORG_ID="${5:-0f000000-0000-4000-8000-0000000000a1}"

REDIS_URL=$(docker exec kalki-api printenv KALKI_REDIS_URL 2>/dev/null || echo "redis://redis:6379/0")

CID=$(docker create \
  --network kalki-net \
  --env-file /opt/kalki/compose/.env \
  -v /opt/kalki/collectors:/opt/kalki/collectors:ro \
  -v /opt/kalki/scripts:/opt/kalki/scripts:ro \
  -v /opt/kalki/geodata:/opt/kalki/geodata:ro \
  -e KALKI_MARIADB_HOST=mariadb \
  -e KALKI_MARIADB_PORT=3306 \
  -e KALKI_DB_USER=root \
  -e "KALKI_REDIS_URL=${REDIS_URL}" \
  -e PYTHONPATH=/opt/kalki \
  --memory=192m \
  kalki-api:2026.12.21-r1 \
  python /opt/kalki/scripts/run_realtime_pulse.py \
    --schema "${SCHEMA}" \
    --org8 "${ORG8}" \
    --org-id "${ORG_ID}" \
    --enrich-limit "${ENRICH_LIMIT}" \
    --workers "${WORKERS}" \
    --env-file /dev/null \
    --pins-db /opt/kalki/geodata/pins.sqlite3)

cleanup() {
  docker rm -f "${CID}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker network connect kalki-internal "${CID}"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] pulse start schema=${SCHEMA} enrich=${ENRICH_LIMIT}"
docker start -a "${CID}"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] pulse done"
