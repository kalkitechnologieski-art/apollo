#!/usr/bin/env bash
# Hourly prime-notification digest: ephemeral container, same pattern as
# smart-enrich (kalki-net + kalki-internal, env-file credentials, mounted
# collectors + digest script). LLM-composed Hinglish digest, deduped by
# state hash inside the script; deterministic fallback when LLM is unusable.
set -euo pipefail

mkdir -p /opt/kalki/data/ai-funnel
CID=$(docker create \
  --network kalki-net \
  --env-file /opt/kalki/compose/.env \
  -v /opt/kalki/collectors:/opt/kalki/collectors:ro \
  -v /opt/kalki/scripts/digest-notifications.py:/opt/kalki/scripts/digest-notifications.py:ro \
  -v /opt/kalki/data/ai-funnel:/var/lib/kalki/ai-funnel \
  -e KALKI_AI_FUNNEL_CACHE_PATH=/var/lib/kalki/ai-funnel/cache.sqlite3 \
  -e KALKI_MARIADB_HOST=mariadb \
  -e KALKI_MARIADB_PORT=3306 \
  -e KALKI_DB_USER=root \
  --memory=192m \
  kalki-api:2026.12.21-r1 \
  python3 /opt/kalki/scripts/digest-notifications.py \
    --env-file /opt/kalki/compose/.env)

cleanup() {
  docker rm -f "${CID}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker network connect kalki-internal "${CID}"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] digest start"
docker start -a "${CID}"
echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] digest done"

