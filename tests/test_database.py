"""Tests for database persistence, migrations, retries, bans, and throttling."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from bot import config
from bot.database import crud, session
from bot.handlers import admin_commands, start
from bot.services.monitoring import monitor
from tests.conftest import make_context, make_update


@pytest.mark.asyncio
async def test_duplicate_registration_prevented(db_env):
    u1, created1 = await crud.get_or_create_user(501, "alice", "Alice")
    u2, created2 = await crud.get_or_create_user(501, "alice_new", "Alice New")
    assert created1 is True
    assert created2 is False
    assert u1.id == u2.id
    assert u2.username == "alice_new"
    stats = await crud.get_stats()
    assert stats["total_users"] == 1


@pytest.mark.asyncio
async def test_touch_user_throttled(db_env):
    user, _ = await crud.get_or_create_user(502, "bob", "Bob")
    first_ts = user.last_active_at
    await crud.touch_user(502)
    user_after = await crud.get_user(502)
    assert user_after is not None
    assert user_after.last_active_at == first_ts


@pytest.mark.asyncio
async def test_ban_persistence_and_start_block(db_env, fake_bot):
    await crud.get_or_create_user(503, "mallory", "Mallory")
    ok = await crud.ban_user(503)
    assert ok is True
    assert await crud.is_banned(503) is True

    fake_bot.get_chat_member.return_value = type(
        "M", (), {"status": "member"}
    )()
    u_start = make_update(503, text="/start")
    await start.start(u_start, make_context(fake_bot))
    assert "do not have access" in u_start.message.reply_text.call_args.args[0].lower()

    # Unban restores eligibility
    assert await crud.unban_user(503) is True
    assert await crud.is_banned(503) is False


@pytest.mark.asyncio
async def test_db_connection_failure_retry_and_recovery(db_env, fake_bot, monkeypatch):
    monitor.set_bot(fake_bot)
    attempts = {"count": 0}

    async def flaky_op():
        attempts["count"] += 1
        if attempts["count"] <= 3:
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))
        return "ok"

    # First call fails all 3 retries -> triggers CRITICAL alert & sets db down
    with pytest.raises(OperationalError):
        await session.run_with_db_retry(flaky_op, max_attempts=3, base_delay=0.01, operation="test_op")

    assert session.is_db_down() is True
    assert len(monitor.get_active_incidents()) == 1
    assert any("DATABASE CONNECTION FAILED" in c.kwargs["text"] for c in fake_bot.send_message.call_args_list)

    # Next call succeeds -> clears db down & sends RECOVERED alert
    res = await session.run_with_db_retry(flaky_op, max_attempts=3, base_delay=0.01, operation="test_op")
    assert res == "ok"
    assert session.is_db_down() is False
    assert len(monitor.get_active_incidents()) == 0
    assert any("RECOVERED" in c.kwargs["text"] for c in fake_bot.send_message.call_args_list)


def test_alembic_upgrade_preserves_existing_data(tmp_path, monkeypatch):
    """Upgrade 0001 -> insert legacy rows -> upgrade head (0002) -> verify data preserved."""
    db_file = tmp_path / "migration_test.db"
    async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    sync_url = f"sqlite:///{db_file.as_posix()}"

    monkeypatch.setenv("BOT_TOKEN", "123:TEST")
    monkeypatch.setenv("DATABASE_URL", async_url)
    config.reload_config()

    alembic_cfg = AlembicConfig("alembic.ini")
    command.upgrade(alembic_cfg, "0001")

    sync_engine = create_engine(sync_url)
    with sync_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users (telegram_id, username, first_name, is_banned, is_admin) "
                "VALUES (777, 'legacy_user', 'Legacy', 0, 0)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO settings (welcome_message, maintenance_mode) "
                "VALUES ('Legacy Welcome', 1)"
            )
        )
        conn.execute(
            text(
                "INSERT INTO broadcast_logs (total_users, success_count, failed_count) "
                "VALUES (10, 9, 1)"
            )
        )

    command.upgrade(alembic_cfg, "head")

    with sync_engine.connect() as conn:
        user_row = conn.execute(text("SELECT telegram_id, username FROM users")).fetchone()
        assert user_row == (777, "legacy_user")
        settings_row = conn.execute(text("SELECT welcome_message, maintenance_mode FROM settings")).fetchone()
        assert settings_row == ("Legacy Welcome", 1)
        b_row = conn.execute(text("SELECT total_users, status FROM broadcast_logs")).fetchone()
        assert b_row == (10, "completed")
        tables = {
            r[0]
            for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            ).fetchall()
        }
        assert {"user_memberships", "support_mappings", "broadcast_deliveries", "incident_states"} <= tables
    sync_engine.dispose()


def test_alembic_0003_reconciles_partial_0002_state(tmp_path, monkeypatch):
    """If alembic_version was stamped/stuck at 0002 with only 0001 tables, 0003 repairs it."""
    db_file = tmp_path / "reconcile_test.db"
    async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    sync_url = f"sqlite:///{db_file.as_posix()}"

    monkeypatch.setenv("BOT_TOKEN", "123:TEST")
    monkeypatch.setenv("DATABASE_URL", async_url)
    config.reload_config()

    alembic_cfg = AlembicConfig("alembic.ini")
    command.upgrade(alembic_cfg, "0001")

    sync_engine = create_engine(sync_url)
    with sync_engine.begin() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = '0002'"))

    command.upgrade(alembic_cfg, "head")

    with sync_engine.connect() as conn:
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(broadcast_logs)")).fetchall()}
        assert "admin_id" in cols
        assert "status" in cols
        tables = {
            r[0]
            for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table'")
            ).fetchall()
        }
        assert {"user_memberships", "support_mappings", "broadcast_deliveries", "incident_states"} <= tables
    sync_engine.dispose()


def test_alembic_0004_repairs_legacy_users_missing_is_admin(tmp_path, monkeypatch):
    """If an older users table lacked is_admin, 0004 adds it safely."""
    db_file = tmp_path / "legacy_users.db"
    async_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    sync_url = f"sqlite:///{db_file.as_posix()}"

    monkeypatch.setenv("BOT_TOKEN", "123:TEST")
    monkeypatch.setenv("DATABASE_URL", async_url)
    config.reload_config()

    sync_engine = create_engine(sync_url)
    with sync_engine.begin() as conn:
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
        conn.execute(text("INSERT INTO alembic_version (version_num) VALUES ('0003')"))
        conn.execute(
            text(
                "CREATE TABLE users (id INTEGER PRIMARY KEY, telegram_id BIGINT NOT NULL UNIQUE, "
                "username VARCHAR(255), first_name VARCHAR(255), is_banned BOOLEAN NOT NULL DEFAULT 0)"
            )
        )

    alembic_cfg = AlembicConfig("alembic.ini")
    command.upgrade(alembic_cfg, "head")

    with sync_engine.connect() as conn:
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(users)")).fetchall()}
        assert {"is_admin", "joined_at", "last_active_at"} <= cols
    sync_engine.dispose()


@pytest.mark.asyncio
async def test_maintenance_mode_blocks_users_allows_admins(db_env, fake_bot):
    admin_ctx = make_context(fake_bot, args=["on"])
    u_admin_cmd = make_update(999, text="/maintenance on")
    await admin_commands.maintenance_command(u_admin_cmd, admin_ctx)
    assert await crud.is_maintenance_mode() is True

    # Regular user is blocked on /start
    u_user = make_update(601, text="/start")
    await start.start(u_user, make_context(fake_bot))
    assert "Maintenance" in u_user.message.reply_text.call_args.args[0]

    # Admin still uses commands normally
    u_stats = make_update(999, text="/stats")
    await admin_commands.stats_command(u_stats, make_context(fake_bot))
    assert "Bot Analytics" in u_stats.message.reply_text.call_args.args[0]

    # Disable maintenance mode
    u_off = make_update(999, text="/maintenance off")
    await admin_commands.maintenance_command(u_off, make_context(fake_bot, args=["off"]))
    assert await crud.is_maintenance_mode() is False
