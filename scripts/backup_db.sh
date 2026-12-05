#!/usr/bin/env bash
set -euo pipefail

# Manual Supabase PostgreSQL backup script (requires pg_dump & pg_restore).
# Backups are written outside any web-served directory with 0600 permissions.

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

RAW_URL="${BACKUP_DATABASE_URL:-${DATABASE_URL:-}}"
if [ -z "$RAW_URL" ]; then
  echo "Error: DATABASE_URL (or BACKUP_DATABASE_URL) is not set." >&2
  exit 1
fi

PG_URL="${RAW_URL/postgresql+asyncpg:\/\//postgresql://}"
BACKUP_DIR="${BACKUP_DIR:-./backups}"
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

TIMESTAMP="$(date -u +%Y%m%d_%H%M%SZ)"
OUT_FILE="${BACKUP_DIR}/supabase_backup_${TIMESTAMP}.dump"

echo "Creating backup: ${OUT_FILE}"
pg_dump --format=custom --no-owner --no-privileges --file="$OUT_FILE" "$PG_URL"
chmod 600 "$OUT_FILE"

echo "Verifying backup archive..."
pg_restore --list "$OUT_FILE" > /dev/null
echo "Backup verified successfully: ${OUT_FILE}"
