"""
Lightweight HTTP server for Render health checks and Telegram webhook ingestion.

Purpose
-------
Provides:
- `GET /health` -> lightweight HTTP 200 JSON (no DB queries, no secrets).
- `GET /ready`  -> non-sensitive readiness probe checking DB connectivity.
- `POST <WEBHOOK_PATH>` -> validates Telegram's `X-Telegram-Bot-Api-Secret-Token`
  header and enqueues incoming `Update` objects into the PTB Application.
"""

from __future__ import annotations

import hmac
import json
import logging

from aiohttp import web
from telegram import Update
from telegram.ext import Application

from bot import config
from bot.database import session
from bot.services.monitoring import Severity, monitor

logger = logging.getLogger(__name__)


async def health_handler(request: web.Request) -> web.Response:
    """Lightweight liveness check for Render and external uptime monitors."""
    return web.json_response(
        {
            "status": "ok",
            "mode": config.BOT_MODE,
        },
        status=200,
    )


async def ready_handler(request: web.Request) -> web.Response:
    """Internal/non-sensitive readiness check verifying database connectivity."""
    db_ok, _ = await session.check_db_connection()
    payload = {
        "status": "ready" if db_ok else "degraded",
        "database": "connected" if db_ok else "unavailable",
    }
    return web.json_response(payload, status=200 if db_ok else 503)


def make_webhook_handler(ptb_app: Application):
    async def webhook_handler(request: web.Request) -> web.Response:
        expected_secret = config.WEBHOOK_SECRET_TOKEN
        provided_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not expected_secret or not hmac.compare_digest(provided_secret, expected_secret):
            logger.warning("Rejected webhook request with invalid secret token")
            return web.json_response({"error": "forbidden"}, status=403)

        try:
            data = await request.json()
        except (json.JSONDecodeError, ValueError):
            return web.json_response({"error": "invalid json"}, status=400)

        try:
            update = Update.de_json(data, ptb_app.bot)
            if update is not None:
                await ptb_app.update_queue.put(update)
            return web.json_response({"ok": True}, status=200)
        except Exception as exc:
            await monitor.report(
                Severity.WARNING,
                component="Webhook Server",
                error_type="webhook_update_parse_error",
                error=exc,
                title="WEBHOOK UPDATE PROCESSING ERROR",
                impact="One incoming Telegram webhook update could not be queued.",
                action="Logged error; subsequent webhook updates continue normally.",
            )
            return web.json_response({"error": "internal error"}, status=500)

    return webhook_handler


def create_web_app(
    ptb_app: Application | None = None,
    *,
    include_webhook: bool = False,
) -> web.Application:
    web_app = web.Application()
    web_app.router.add_get("/health", health_handler)
    web_app.router.add_get("/ready", ready_handler)

    if include_webhook:
        if ptb_app is None:
            raise ValueError("ptb_app is required when include_webhook=True")
        web_app.router.add_post(config.WEBHOOK_PATH, make_webhook_handler(ptb_app))

    return web_app
