# Deployment Guide (Render Free Web Service, Docker & Local)

## 1. Prerequisites

- Telegram Bot Token from `@BotFather`.
- Supabase PostgreSQL project (see [SUPABASE_SETUP.md](SUPABASE_SETUP.md)).
- Bot added as **Administrator** in every chat listed in `FORCE_JOIN_CHATS_JSON` and in `LOG_GROUP_ID`.
- Every admin in `ADMIN_IDS` has sent `/start` to the bot at least once.

---

## 2. Environment Variables

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `BOT_TOKEN` | Yes | — | Telegram bot token from `@BotFather` |
| `DATABASE_URL` | Yes | — | `postgresql+asyncpg://...` Supabase URI |
| `OWNER_ID` | Yes* | `0` | Primary owner Telegram ID (*or set `ADMIN_IDS`) |
| `ADMIN_IDS` | Yes* | — | Comma-separated numeric admin Telegram IDs |
| `LOG_GROUP_ID` | Recommended | — | Private log group numeric ID (`-100...`) |
| `FORCE_JOIN_CHATS_JSON` | Recommended | `[]` | JSON list of `{"chat_id", "invite_link", "title"}` |
| `BOT_MODE` | Yes | `polling` | `webhook` for Render Web Service; `polling` for local |
| `WEBHOOK_URL` | Webhook only | — | Public HTTPS base URL, e.g. `https://my-bot.onrender.com` |
| `WEBHOOK_SECRET_TOKEN` | Webhook only | — | 8–256 char random secret (`[A-Za-z0-9_-]`) |
| `WEBHOOK_PATH` | No | `/webhook` | HTTP path for Telegram webhook updates |
| `HOST` | No | `0.0.0.0` | HTTP bind host |
| `PORT` | No | `8080` | HTTP bind port (set automatically by Render) |
| `ADMIN_ALERTS_ENABLED` | No | `true` | Enable Telegram admin alerts |
| `ADMIN_ALERT_COOLDOWN` | No | `300` | Cooldown in seconds between repeated non-outage alerts |
| `ADMIN_ALERT_MAX_PER_HOUR` | No | `20` | Max admin alert messages per hour |
| `HEALTH_CHECK_ENABLED` | No | `true` | Expose `GET /health` and `GET /ready` |
| `MESSAGE_RETENTION_DAYS` | No | `30` | Auto-purge `messages` logs older than N days |
| `LAST_ACTIVE_UPDATE_INTERVAL` | No | `600` | Min seconds between `last_active_at` writes per user |
| `MEMBERSHIP_CACHE_TTL` | No | `60` | Short-lived positive membership cache TTL (seconds) |
| `ANTI_SPAM_LIMIT` | No | `10` | Max support messages per window |
| `ANTI_SPAM_WINDOW` | No | `60` | Sliding window in seconds |
| `BROADCAST_CONCURRENCY` | No | `5` | Max concurrent broadcast sends |
| `BROADCAST_THROTTLE_SECONDS` | No | `0.05` | Delay per send to respect Telegram rate limits |

> **Important:** Never run `polling` and `webhook` modes simultaneously against the same `BOT_TOKEN`. On Render, always set `BOT_MODE=webhook` and stop any local polling instance before deploying.

---

## 3. Deploying to Render (Free Web Service)

You can deploy either via the included `render.yaml` Blueprint or manually:

1. Push the repository to GitHub/GitLab (never commit `.env` or database backups).
2. In Render Dashboard → **New +** → **Web Service** (or **Blueprint** using `render.yaml`).
3. Configure:
   - **Runtime**: Python 3 (or Docker — `Dockerfile` works out of the box).
   - **Instance Type**: Free.
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `python -m bot.services.migration_alert && python -m bot.main`
   - **Health Check Path**: `/health`
4. Set Environment Variables in Render:
   - `BOT_MODE=webhook`
   - `WEBHOOK_URL=https://<your-render-service-name>.onrender.com`
   - `WEBHOOK_SECRET_TOKEN=<long-random-secret>`
   - `BOT_TOKEN`, `DATABASE_URL`, `OWNER_ID`, `ADMIN_IDS`, `LOG_GROUP_ID`, `FORCE_JOIN_CHATS_JSON`
5. Deploy. On boot:
   - `bot.services.migration_alert` runs `alembic upgrade head` (and sends a `CRITICAL` Telegram alert if a migration fails).
   - `bot.main` validates env vars, connects to Supabase with retry/backoff, registers the webhook with `allowed_updates=["message", "callback_query", "chat_member"]` and `secret_token`, binds `0.0.0.0:$PORT`, resumes any interrupted broadcasts, and sends an `INFO` startup alert.

### Webhook Verification

Telegram signs every webhook request with `X-Telegram-Bot-Api-Secret-Token`. Requests without a matching secret receive HTTP `403`. You can inspect webhook registration status via:

```text
https://api.telegram.org/bot<YOUR_BOT_TOKEN>/getWebhookInfo
```

Confirm `url` points to `https://<your-service>.onrender.com/webhook` and `allowed_updates` includes `chat_member` and `callback_query`.

### Cold Starts & Restarts on Render Free

- Render Free web services spin down after ~15 minutes without inbound HTTP traffic and can restart during platform maintenance or deploys.
- Because support mappings, membership states, settings, and per-recipient broadcast progress are stored in Supabase PostgreSQL, restarting does **not** lose user data, ban state, support reply routing, or in-progress broadcast tracking.
- Render Free does **not** guarantee 24/7 uptime. See [MONITORING.md](MONITORING.md) for configuring an external uptime monitor on `/health`.

---

## 4. Docker / VPS Deployment

```bash
cp .env.example .env
# Edit .env (set BOT_MODE=polling or webhook as appropriate)
docker compose build
docker compose up -d
docker compose logs -f bot
```
