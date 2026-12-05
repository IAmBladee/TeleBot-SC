"""
Manual Supabase PostgreSQL backup & verification utility (free, local pg_dump/pg_restore).

Usage:
  python scripts/backup_db.py backup --output-dir ./backups
  python scripts/backup_db.py verify --file ./backups/supabase_backup_20261205.dump
  python scripts/backup_db.py restore --file ./backups/supabase_backup_20261205.dump --yes
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv


def _normalize_pg_url(raw_url: str) -> str:
    if raw_url.startswith("postgresql+asyncpg://"):
        return "postgresql://" + raw_url[len("postgresql+asyncpg://") :]
    return raw_url


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(
            f"Required PostgreSQL CLI tool '{name}' was not found on PATH. "
            "Install postgresql-client / PostgreSQL command-line tools first."
        )
    return path


def cmd_backup(output_dir: Path, db_url: str) -> int:
    pg_dump = _require_tool("pg_dump")
    output_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%SZ")
    out_file = output_dir / f"supabase_backup_{ts}.dump"

    proc = subprocess.run(
        [
            pg_dump,
            "--format=custom",
            "--no-owner",
            "--no-privileges",
            f"--file={out_file}",
            db_url,
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        print(f"Backup failed: {proc.stderr.strip()}", file=sys.stderr)
        return proc.returncode

    try:
        os.chmod(out_file, 0o600)
    except OSError:
        pass

    print(f"Backup created: {out_file} ({out_file.stat().st_size} bytes)")
    return cmd_verify(out_file)


def cmd_verify(dump_file: Path) -> int:
    pg_restore = _require_tool("pg_restore")
    if not dump_file.exists():
        print(f"Backup file not found: {dump_file}", file=sys.stderr)
        return 1

    proc = subprocess.run([pg_restore, "--list", str(dump_file)], capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"Backup verification failed: {proc.stderr.strip()}", file=sys.stderr)
        return proc.returncode

    lines = [ln for ln in proc.stdout.splitlines() if ln.strip() and not ln.startswith(";")]
    print(f"Verified backup archive ({len(lines)} toc entries): {dump_file}")
    return 0


def cmd_restore(dump_file: Path, db_url: str, confirmed: bool) -> int:
    if not confirmed:
        print("Refusing to restore without --yes confirmation flag.", file=sys.stderr)
        return 1
    pg_restore = _require_tool("pg_restore")
    if not dump_file.exists():
        print(f"Backup file not found: {dump_file}", file=sys.stderr)
        return 1

    proc = subprocess.run(
        [
            pg_restore,
            "--clean",
            "--if-exists",
            "--no-owner",
            "--no-privileges",
            "--dbname",
            db_url,
            str(dump_file),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        print(f"Restore finished with errors: {proc.stderr.strip()}", file=sys.stderr)
        return proc.returncode

    print(f"Database restored successfully from {dump_file}")
    return 0


def main() -> int:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Supabase PostgreSQL backup/restore helper")
    sub = parser.add_subparsers(dest="command", required=True)

    p_bak = sub.add_parser("backup", help="Create and verify a custom-format pg_dump backup")
    p_bak.add_argument("--output-dir", type=Path, default=Path("backups"))

    p_ver = sub.add_parser("verify", help="Verify a backup archive using pg_restore --list")
    p_ver.add_argument("--file", type=Path, required=True)

    p_res = sub.add_parser("restore", help="Restore a backup archive into DATABASE_URL")
    p_res.add_argument("--file", type=Path, required=True)
    p_res.add_argument("--yes", action="store_true", help="Confirm destructive restore")

    args = parser.parse_args()
    raw_url = os.getenv("BACKUP_DATABASE_URL") or os.getenv("DATABASE_URL") or ""
    if args.command in ("backup", "restore") and not raw_url:
        print("DATABASE_URL (or BACKUP_DATABASE_URL) is not set.", file=sys.stderr)
        return 1

    db_url = _normalize_pg_url(raw_url)
    if args.command == "backup":
        return cmd_backup(args.output_dir, db_url)
    if args.command == "verify":
        return cmd_verify(args.file)
    return cmd_restore(args.file, db_url, args.yes)


if __name__ == "__main__":
    raise SystemExit(main())
