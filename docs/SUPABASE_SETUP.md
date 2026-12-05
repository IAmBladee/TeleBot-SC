# Supabase PostgreSQL Setup & Free Backup Guide

## 1. Create a Supabase Project

1. Go to [supabase.com](https://supabase.com) → **New Project**.
2. Choose a region geographically close to your Render region (e.g., Oregon/Ohio/Frankfurt/Singapore) to minimize latency.
3. Save the database password securely.

## 2. Connection String (`DATABASE_URL`)

In **Project Settings → Database → Connection string**, choose the **Direct connection** or **Session pooler** (port `5432`) URI — not Transaction pooler (`6543`) for Alembic migrations.

Convert the scheme from `postgresql://` to `postgresql+asyncpg://`:

```text
postgresql+asyncpg://postgres:[YOUR-PASSWORD]@db.[PROJECT-REF].supabase.co:5432/postgres
```

> URL-encode special characters in passwords (`@` → `%40`, `:` → `%3A`, `/` → `%2F`). `alembic/env.py` safely handles `%`-encoded URLs.

## 3. Database Migrations

Run migrations before starting the bot (or let `bot.services.migration_alert` run them at startup):

```bash
alembic upgrade head
```

Tables created across `0001` and `0002`:
- `users`
- `user_memberships`
- `settings`
- `messages`
- `support_mappings`
- `broadcast_logs`
- `broadcast_deliveries`
- `incident_states`

All migrations preserve existing data cleanly.

## 4. Connection Pooling

`bot/database/session.py` defaults to `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=5`, `pool_pre_ping=True`, `pool_recycle=1800`, and `command_timeout=15`, keeping total connections well within Supabase Free limits for a single bot instance.

---

## 5. Manual Backup & Restore (Free)

Supabase Free does not include automated database backups. Use the free PostgreSQL CLI tools (`pg_dump` and `pg_restore`) via the scripts in `scripts/`.

> **Security:** Never store database backups inside a publicly accessible directory or commit them to Git (`.gitignore` excludes `backups/`, `*.dump`, and `*.sql`). Store backups in an encrypted local folder or private password-protected storage.

### Create & Verify a Backup

Using Python (cross-platform, requires `pg_dump` and `pg_restore` on `PATH`):

```bash
python scripts/backup_db.py backup --output-dir ./backups
```

Or on Linux/macOS:

```bash
./scripts/backup_db.sh
```

Both commands create a compressed custom-format archive (`supabase_backup_YYYYMMDD_HHMMSSZ.dump`), restrict permissions to owner-only (`0600` on POSIX), and automatically verify archive integrity with `pg_restore --list`.

### Verify an Existing Backup

```bash
python scripts/backup_db.py verify --file ./backups/supabase_backup_20261205_120000Z.dump
```

### Restore a Backup

Test restores against a staging/temporary database before touching production:

```bash
python scripts/backup_db.py restore --file ./backups/supabase_backup_20261205_120000Z.dump --yes
# Or on Linux/macOS:
./scripts/restore_db.sh ./backups/supabase_backup_20261205_120000Z.dump
```
