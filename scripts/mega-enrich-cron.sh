#!/usr/bin/env bash
# Deep 8-Hop Mega OSINT + 120-Scenario + Free LLM Funnel enrichment burst (runs every 15 min).
set -euo pipefail

DB_IP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' kalki-mariadb | awk '{print $1}')
REDIS_URL=$(docker exec kalki-api printenv KALKI_REDIS_URL 2>/dev/null || echo "")
REDIS_IP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' kalki-redis | awk '{print $1}')
if [ -n "${REDIS_URL}" ]; then
  HOST_REDIS_URL="${REDIS_URL//@redis:/@${REDIS_IP}:}"
  HOST_REDIS_URL="${HOST_REDIS_URL/\/\/redis:/\/\/${REDIS_IP}:}"
else
  HOST_REDIS_URL="redis://${REDIS_IP}:6379/0"
fi
DB_PW=$(docker exec kalki-mariadb printenv MARIADB_ROOT_PASSWORD)

echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] mega-osint start"
KALKI_MARIADB_HOST="${DB_IP}" \
KALKI_MARIADB_PORT=3306 \
KALKI_DB_USER=root \
KALKI_DB_ROOT_PASSWORD="${DB_PW}" \
KALKI_REDIS_URL="${HOST_REDIS_URL}" \
PYTHONPATH=/opt/kalki \
/opt/kalki-osint-venv/bin/python3 /opt/kalki/scripts/run_mega_enrich_burst.py \
  --schema "${1:-kalki_t_m30ke1f5}" \
  --org8 "${2:-m30ke1f5}" \
  --limit "${3:-6}" \
  --deep \
  --env-file /opt/kalki/compose/.env
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] mega-osint done"
