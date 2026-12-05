#!/usr/bin/env bash
set -euo pipefail

# Restore a verified pg_dump custom archive into Supabase PostgreSQL.
# Usage: ./scripts/restore_db.sh ./backups/supabase_backup_YYYYMMDD_HHMMSSZ.dump

if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <path-to-backup.dump>" >&2
  exit 1
fi

DUMP_FILE="$1"
if [ ! -f "$DUMP_FILE" ]; then
  echo "Error: Backup file not found: $DUMP_FILE" >&2
  exit 1
fi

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

echo "Verifying archive before restore..."
pg_restore --list "$DUMP_FILE" > /dev/null

echo "Restoring database from ${DUMP_FILE}..."
pg_restore --clean --if-exists --no-owner --no-privileges --dbname="$PG_URL" "$DUMP_FILE"
echo "Restore complete."
