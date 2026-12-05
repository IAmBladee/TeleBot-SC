"""Tests for monitoring alerts, deduplication, loop prevention, config validation, and web endpoints."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from telegram import Bot
from telegram.error import Forbidden

from bot import config, main as bot_main
from bot.services.monitoring import Severity, monitor
from bot.web import create_web_app


@pytest.mark.asyncio
async def test_alert_deduplication_cooldown_and_secret_sanitization(db_env, fake_bot, monkeypatch):
    monitor.set_bot(fake_bot)

    # First occurrence sends alert
    sent1 = await monitor.report(
        Severity.CRITICAL,
        component="Supabase PostgreSQL",
        error_type="connection_timeout",
        error=f"Failed connecting to {config.DATABASE_URL} with token {config.BOT_TOKEN}",
        title="DATABASE CONNECTION FAILED",
        deduplicate_while_active=True,
    )
    assert sent1 is True
    assert fake_bot.send_message.await_count >= 1

    # Verify secrets were scrubbed
    alert_body = fake_bot.send_message.call_args_list[0].kwargs["text"]
    assert config.BOT_TOKEN not in alert_body
    assert "[REDACTED]" in alert_body or "[REDACTED_TOKEN]" in alert_body

    # Repeated occurrence while active is deduplicated (no additional Telegram sends)
    before_count = fake_bot.send_message.await_count
    sent2 = await monitor.report(
        Severity.CRITICAL,
        component="Supabase PostgreSQL",
        error_type="connection_timeout",
        error="Still timing out",
        title="DATABASE CONNECTION FAILED",
        deduplicate_while_active=True,
    )
    assert sent2 is False
    assert fake_bot.send_message.await_count == before_count

    # Recovery notification sent once
    recovered = await monitor.resolve(
        component="Supabase PostgreSQL",
        error_type="connection_timeout",
        title="DATABASE CONNECTION RECOVERED",
    )
    assert recovered is True
    assert fake_bot.send_message.await_count > before_count


@pytest.mark.asyncio
async def test_alert_cooldown_non_dedup_mode(db_env, fake_bot, monkeypatch):
    monitor.set_bot(fake_bot)
    monkeypatch.setattr(config, "ADMIN_ALERT_COOLDOWN", 60)

    t = {"now": 1000.0}
    monkeypatch.setattr("bot.services.monitoring.time.monotonic", lambda: t["now"])

    assert (
        await monitor.report(
            Severity.WARNING,
            component="Telegram API",
            error_type="rate_limit",
            error="429",
            deduplicate_while_active=False,
        )
        is True
    )
    # Within cooldown -> suppressed
    t["now"] = 1020.0
    assert (
        await monitor.report(
            Severity.WARNING,
            component="Telegram API",
            error_type="rate_limit",
            error="429",
            deduplicate_while_active=False,
        )
        is False
    )
    # After cooldown -> allowed again
    t["now"] = 1070.0
    assert (
        await monitor.report(
            Severity.WARNING,
            component="Telegram API",
            error_type="rate_limit",
            error="429",
            deduplicate_while_active=False,
        )
        is True
    )


@pytest.mark.asyncio
async def test_alert_notification_failure_does_not_loop(db_env, fake_bot):
    monitor.set_bot(fake_bot)
    fake_bot.send_message = AsyncMock(side_effect=Forbidden("admin blocked bot"))

    sent = await monitor.report(
        Severity.CRITICAL,
        component="Webhook Server",
        error_type="webhook_error",
        error="Test error",
    )
    assert sent is False


@pytest.mark.asyncio
async def test_health_ready_and_webhook_endpoints(db_env, monkeypatch):
    monkeypatch.setenv("BOT_MODE", "webhook")
    monkeypatch.setenv("WEBHOOK_URL", "https://example.onrender.com")
    monkeypatch.setenv("WEBHOOK_SECRET_TOKEN", "my_super_secret_token_123")
    config.reload_config()
    assert config.validate_config() == []

    class DummyQueue:
        def __init__(self):
            self.items = []

        async def put(self, item):
            self.items.append(item)

    real_bot = Bot(token=config.BOT_TOKEN)
    ptb_app = type("DummyPTB", (), {"bot": real_bot, "update_queue": DummyQueue()})()
    web_app = create_web_app(ptb_app, include_webhook=True)

    async with TestClient(TestServer(web_app)) as client:
        # Health check
        resp = await client.get("/health")
        assert resp.status == 200
        body = await resp.json()
        assert body["status"] == "ok"
        assert "DATABASE_URL" not in str(body)
        assert "BOT_TOKEN" not in str(body)

        # Readiness check
        resp_ready = await client.get("/ready")
        assert resp_ready.status == 200
        ready_body = await resp_ready.json()
        assert ready_body["database"] == "connected"

        # Webhook rejects missing/wrong secret
        resp_bad = await client.post("/webhook", json={"update_id": 1})
        assert resp_bad.status == 403

        # Webhook accepts valid secret and parses real Telegram Update
        resp_ok = await client.post(
            "/webhook",
            json={
                "update_id": 42,
                "message": {
                    "message_id": 1,
                    "date": 1700000000,
                    "chat": {"id": 10, "type": "private"},
                },
            },
            headers={"X-Telegram-Bot-Api-Secret-Token": "my_super_secret_token_123"},
        )
        assert resp_ok.status == 200
        assert len(ptb_app.update_queue.items) == 1
        assert ptb_app.update_queue.items[0].update_id == 42


@pytest.mark.asyncio
async def test_startup_failure_validation_and_db_unreachable(db_env, monkeypatch):
    # Invalid webhook config
    monkeypatch.setenv("BOT_MODE", "webhook")
    monkeypatch.setenv("WEBHOOK_URL", "http://insecure.example.com")
    monkeypatch.setenv("WEBHOOK_SECRET_TOKEN", "short")
    config.reload_config()
    errs = config.validate_config()
    assert len(errs) >= 2

    # Unreachable DB on startup triggers CRITICAL alert and raises RuntimeError
    monkeypatch.setenv("BOT_MODE", "polling")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://postgres:pw@127.0.0.1:59999/nope")
    config.reload_config()

    monkeypatch.setattr("bot.main.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("bot.database.session.check_db_connection", AsyncMock(return_value=(False, "connection refused")))
    fake_ptb = AsyncMock()
    fake_ptb.bot = AsyncMock()
    monkeypatch.setattr(bot_main, "build_application", lambda: fake_ptb)

    with pytest.raises(RuntimeError, match="Database unreachable on startup"):
        await bot_main.run_async()
    fake_ptb.bot.send_message.assert_awaited()
