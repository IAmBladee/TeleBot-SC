# Telegram Membership, Community Management & Support Bot

A lightweight, resilient Telegram community management and two-way support bot built with **Python 3.12**, **python-telegram-bot v22**, **AsyncIO**, **SQLAlchemy 2.x**, **asyncpg**, **Alembic**, **aiohttp**, and **Supabase PostgreSQL**.

Designed to run reliably on free-tier infrastructure (**Render Free Web Service** + **Supabase Free PostgreSQL**) with continuous mandatory channel membership verification, persistent support routing, restart-safe broadcasts, automated Telegram admin error alerts, and a lightweight `/health` endpoint.

---

## Architecture Diagram

```mermaid
flowchart TB
    TG["Telegram Bot API<br/>(Webhook / Polling)"] <-->|Updates & chat_member| WEB["HTTP Server (aiohttp)<br/>GET /health | GET /ready | POST /webhook"]
    WEB --> PTB["python-telegram-bot v22 Application"]
    PTB --> HANDLERS["Handlers<br/>start, user_messages, admin_reply, admin_commands"]
    HANDLERS --> MEM["Membership Service<br/>chat_member events + getChatMember"]
    HANDLERS --> BC["Broadcast Service<br/>Concurrency + RetryAfter + Resume"]
    HANDLERS --> MON["Monitoring Service<br/>Deduplication + Cooldown + IST Alerts"]
    MEM --> DB["SQLAlchemy Async Engine<br/>(asyncpg + Retry/Backoff)"]
    BC --> DB
    HANDLERS --> DB
    MON -->|CRITICAL / WARNING / INFO / RECOVERED| TG
    DB <--> SUPA[("Supabase PostgreSQL")]
    EXT["External Uptime Monitor<br/>(UptimeRobot / Better Stack)"] -->|GET /health every 10-14 min| WEB
```

---

## Features

- **Continuous Mandatory Membership Verification**
  - Listens to real-time `chat_member` updates (`creator`, `administrator`, `member`, `restricted` with `is_member`, `left`, `kicked`).
  - Persists per-(user, chat) membership records in `user_memberships`.
  - Revokes access automatically if a user leaves or is kicked from any required chat, displays only the missing channel Join button(s), and restores eligibility upon rejoining and re-verifying.
  - Performs fresh `getChatMember` validation on `/start`, `Verify`, and after short-lived cache expiry; separates transient Telegram API errors from actual non-membership so temporary outages do not corrupt stored memberships.
  - Exempts administrators (`ADMIN_IDS` / `OWNER_ID`) from force-join and maintenance restrictions.
- **Persistent Two-Way Support System**
  - Supports `/admin <message>` and direct text, photo, video, document, audio, voice, and sticker messages.
  - Persists `(admin_id, admin_message_id) -> user_id` mappings in PostgreSQL (`support_mappings`) for both the header and copied message, surviving restarts and Render redeploys.
  - Stores Telegram `file_id`s instead of downloading media; enforces configurable message retention (`MESSAGE_RETENTION_DAYS=30` by default).
- **Resilient Broadcast System (`/all`)**
  - Preview with accurate non-banned recipient count, HTML-safe rendering, Confirm, Cancel, and mid-broadcast Abort buttons.
  - Controlled concurrency, `RetryAfter` flood-control pausing/retrying, blocked-user skipping, and per-recipient persistence (`broadcast_deliveries`) so interrupted broadcasts resume on startup without duplicate deliveries.
- **Administration, Security & Maintenance Mode**
  - Commands: `/users`, `/stats`, `/ban`, `/unban`, `/message`, `/setwelcome`, `/all`, `/maintenance [on|off|status]`.
  - Centralized `@admin_only` enforcement across commands and inline callbacks.
  - Banned users cannot regain access via `/start`.
  - Configurable sliding-window anti-spam rate limiter (`ANTI_SPAM_LIMIT`, `ANTI_SPAM_WINDOW`).
  - Automatic secret redaction (`BOT_TOKEN`, `DATABASE_URL`, `WEBHOOK_SECRET_TOKEN`) in logs and alerts.
- **Centralized Error Monitoring & Telegram Admin Alerts**
  - Detects DB outages, pool exhaustion, failed migrations, webhook errors, API failures, broadcast failures, and unhandled exceptions.
  - Deduplicates incidents with configurable cooldowns (`ADMIN_ALERT_COOLDOWN`), sends structured IST-timestamped alerts, suppresses duplicate outage alerts, sends `RECOVERED` notifications on restoration, and prevents recursive alert loops.
- **Render Web Service Ready**
  - Supports **webhook mode** (`BOT_MODE=webhook` with `X-Telegram-Bot-Api-Secret-Token` validation) for Render and **polling mode** (`BOT_MODE=polling`) for local development — never both simultaneously.
  - Exposes lightweight `GET /health` (no DB query, no secrets) and `GET /ready`.

---

## Project Structure

```text
bot/
  config.py                  # Environment configuration, validation, secret sanitization
  main.py                    # Lifecycle, handler wiring, background DB & retention tasks
  web.py                     # aiohttp server (/health, /ready, /webhook)
  database/
    models.py                # SQLAlchemy 2.x ORM schema
    session.py               # Async engine/pool + exponential backoff retry wrapper
    crud.py                  # Parameterized repository queries & atomic upserts
  handlers/
    decorators.py            # @admin_only and centralized ensure_user_access() gate
    start.py                 # /start, /help, Join/Verify flow
    user_messages.py         # /admin & direct media/text relay + persistent mappings
    admin_reply.py           # Native reply-to-user routing via DB mappings
    admin_commands.py        # /users /stats /ban /unban /message /setwelcome /all /maintenance
  services/
    membership.py            # chat_member handler + centralized getChatMember verification
    broadcast.py             # Concurrent, resumable, RetryAfter-aware broadcast worker
    monitoring.py            # Deduplicated Telegram admin alerting (INFO/WARNING/CRITICAL/RECOVERED)
    migration_alert.py       # Alembic runner with CRITICAL Telegram alert on failure
  utils/
    antispam.py              # Bounded sliding-window rate limiter
    force_join.py            # Compatibility wrapper over bot.services.membership
    logging_group.py         # Private LOG_GROUP_ID event logger
alembic/                     # Async Alembic migrations (0001 -> 0002)
scripts/                     # Free pg_dump / pg_restore backup & verification tools
tests/                       # Automated pytest suite
docs/                        # Render, Supabase, Monitoring, Troubleshooting, Upgrade guides
```

---

## BotFather & Telegram Setup

1. **Create Bot with `@BotFather`**:
   - Send `/newbot`, choose a name and username, and copy the `BOT_TOKEN`.
   - Optionally set commands via `/setcommands`:
     - `start - Start and verify membership`
     - `help - Show usage instructions`
     - `admin - Send a support message`
2. **Required Administrator Permissions**:
   - Add the bot as an **Administrator** in **every** channel/group listed in `FORCE_JOIN_CHATS_JSON`.
   - Why: Telegram only delivers `chat_member` updates and reliably allows `getChatMember` queries when the bot is an administrator in that channel/group.
   - Minimum recommended rights: **Invite Users via Link** (if managing invite links) and standard admin status in channels/groups; in `LOG_GROUP_ID`, permission to **Send Messages**.
   - **Important**: Every administrator listed in `ADMIN_IDS` / `OWNER_ID` must open a private chat with the bot and send `/start` once so Telegram allows the bot to send them direct support messages and alerts.
3. **Channel Configuration (`FORCE_JOIN_CHATS_JSON`)**:
   - Single-line JSON array of objects:
     ```json
     [{"chat_id":-1001111111111,"invite_link":"https://t.me/+YourPermanentInvite","title":"Main Channel"}]
     ```
   - Private channels/supergroups use negative numeric IDs starting with `-100`.

---

## Local Installation

```bash
git clone <your-repo-url>
cd telegram-membership-bot
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env
# Fill in BOT_TOKEN, DATABASE_URL, OWNER_ID, ADMIN_IDS, LOG_GROUP_ID, FORCE_JOIN_CHATS_JSON
alembic upgrade head
python -m bot.main
```

Keep `BOT_MODE=polling` for local development.

---

## Commands Reference

- **Users**
  - `/start` — Verify mandatory channel memberships and register/welcome user
  - `/help` — Show help instructions
  - `/admin <message>` — Send a support text message (or send text/photo/video/document/audio/voice/sticker directly)
- **Administrators**
  - `/users` — Total registered user count
  - `/stats` — Detailed user, activity, ban, message, and broadcast analytics
  - `/ban <user_id>` — Ban a user (blocks `/start`, support, and broadcasts)
  - `/unban <user_id>` — Unban a user
  - `/message <user_id> <text>` — Send a direct message to a user
  - `/setwelcome <text>` — Update the dynamic welcome message
  - `/all <text>` — Preview and broadcast a message (or reply to media with `/all`)
  - `/maintenance [on|off|status] [custom message]` — Toggle maintenance mode

---

## Further Documentation

- [Deployment Guide (Render & Docker)](docs/DEPLOYMENT.md)
- [Supabase Setup & Backups](docs/SUPABASE_SETUP.md)
- [Error Monitoring, Alerts & External Uptime](docs/MONITORING.md)
- [Troubleshooting Guide](docs/TROUBLESHOOTING.md)
- [Upgrade Guide](docs/UPGRADE_GUIDE.md)

---

## Known Limitations

- **Render Free Spin-Down & Cold Starts**: Render Free web services spin down after ~15 minutes without inbound HTTP requests and take ~30–60 seconds to cold-start on the next request. Render Free does **not** guarantee 24/7 availability.
- **Process Crash / Platform Outage Detection**: While the bot is completely offline, it cannot send Telegram alerts itself. Configure an external uptime monitor against `GET /health` (see [docs/MONITORING.md](docs/MONITORING.md)).
- **Supabase Free Backups**: Supabase Free does not include automated backups; use the included free `pg_dump` scripts regularly (see [docs/SUPABASE_SETUP.md](docs/SUPABASE_SETUP.md)).
- **In-Memory Anti-Spam**: Rate-limit counters reset on restart (appropriate for a single-instance deployment without Redis).
