#!/bin/bash
# Nightly offsite backup to Cloudflare R2 (bucket kalki-r2-vault).
# Credentials live in /etc/kalki/rclone.conf (0600). Never print secrets.
set -euo pipefail
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
RC=(rclone --config /etc/kalki/rclone.conf)
STAGE="/opt/kalki/backups/offsite-staging/$STAMP"
mkdir -p "$STAGE"
trap 'rm -rf "$STAGE"' EXIT

docker exec kalki-mariadb sh -c 'mariadb-dump -uroot -p"$MARIADB_ROOT_PASSWORD" --single-transaction --quick --all-databases' \
  | gzip -9 > "$STAGE/kalki-db-$STAMP.sql.gz"
gzip -t "$STAGE/kalki-db-$STAMP.sql.gz"

LATEST=$(ls -1dt /opt/astradesk/backups/astradesk-* | head -1)
tar czf "$STAGE/astradesk-backup-$STAMP.tar.gz" -C "$(dirname "$LATEST")" "$(basename "$LATEST")"

"${RC[@]}" copy "$STAGE" "kalki-r2:kalki-r2-vault/backups/$STAMP"
"${RC[@]}" check "$STAGE" "kalki-r2:kalki-r2-vault/backups/$STAMP"
"${RC[@]}" delete "kalki-r2:kalki-r2-vault/backups" --min-age 30d
"${RC[@]}" rmdirs "kalki-r2:kalki-r2-vault/backups" --leave-root
logger -t kalki-r2-backup "offsite backup $STAMP uploaded and verified"
