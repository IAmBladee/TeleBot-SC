# Error Monitoring, Telegram Admin Alerts & External Uptime Guide

This project combines **two complementary monitoring layers**:

1. **In-App Telegram Admin Alerts (`bot/services/monitoring.py`)** — detects database outages, migration failures, webhook errors, Telegram API errors, broadcast failures, and unexpected runtime exceptions while the service is running.
2. **External Uptime Monitoring (`GET /health`)** — detects when the entire Render web service becomes unreachable or stops responding.

---

## 1. Admin Alert Setup

Configure these environment variables:

```ini
OWNER_ID=111111111
ADMIN_IDS=111111111,222222222
LOG_GROUP_ID=-1001234567890
ADMIN_ALERTS_ENABLED=true
ADMIN_ALERT_COOLDOWN=300
ADMIN_ALERT_MAX_PER_HOUR=20
```

- `CRITICAL` and `RECOVERED` alerts are delivered to `LOG_GROUP_ID` (if configured) **and** directly to all `ADMIN_IDS`.
- `INFO` and `WARNING` alerts are delivered to `LOG_GROUP_ID` (if configured), falling back to `ADMIN_IDS` if no `LOG_GROUP_ID` is set.
- Every alert is formatted with an **IST (`UTC+05:30`)** timestamp, sanitized to redact tokens/passwords/URIs, and sent over a loop-safe delivery path so a failed alert never triggers another alert.

---

## 2. Severity Levels & Notification Matrix

| Severity | Examples | Admin Telegram Alert? | Deduplication Behavior |
| --- | --- | --- | --- |
| `INFO` | Application started, interrupted broadcasts resumed, maintenance mode toggled | Yes (startup & key lifecycle events) | Sent once per event |
| `RECOVERED` | Database reconnected, Telegram API recovered | Yes (if outage was previously alerted) | Sent once on recovery |
| `WARNING` | `RetryAfter` rate limits, partial broadcast failures, temporary Telegram `TimedOut`/`NetworkError`, webhook update parse error | Yes (rate-limited by cooldown) | Grouped by `(component, error_type)` within `ADMIN_ALERT_COOLDOWN` |
| `CRITICAL` | Database unreachable, startup failure, Alembic migration failure, webhook registration failure, bot removed as admin from force-join chat, unhandled handler exception | Yes | Outages (`database_connection_failed`) alert **once** until resolved; discrete crashes respect cooldown |
| Log-only (no alert) | User blocked bot (`Forbidden`) during reply/broadcast, normal anti-spam throttling, non-member verification denial, admin replying to unrelated message | **No** (logged locally / counted in broadcast totals) | N/A |

---

## 3. Health Check Endpoints

- **`GET /health`** (and `HEAD /health`):
  - Returns HTTP `200` `{"status": "ok", "mode": "webhook"}`.
  - Runs **zero database queries** and exposes **no secrets or internal diagnostics**.
- **`GET /ready`**:
  - Runs a lightweight `SELECT 1` check and returns HTTP `200` (`{"status": "ready", "database": "connected"}`) or HTTP `503` (`{"status": "degraded", "database": "unavailable"}`).

---

## 4. Configuring External Uptime Monitoring (Free)

Because a crashed or stopped Render container cannot send Telegram alerts while offline, configure a free external monitor (such as **UptimeRobot** or **Better Stack**) to check your public `/health` endpoint:

1. Create a free HTTP(S) monitor in UptimeRobot / Better Stack.
2. **URL**: `https://<your-service-name>.onrender.com/health`
3. **Method**: `GET` (or `HEAD`)
4. **Interval**: **10–14 minutes** (respecting free monitor limits).
5. **Expected Status Code**: `200`
6. **Alert Contacts**: Configure your email address and/or Telegram alert integration in the uptime provider so you receive both **Down** and **Up (Recovery)** alerts if Render goes offline.

> **Important Note on Render Free:** Periodic `/health` checks may reduce inactivity spin-downs while active within Render's free usage limits, but external pinging does **not** guarantee 24/7 uptime and must not be relied on as a policy bypass or sole recovery mechanism. Always inspect Render's current free-tier terms.
