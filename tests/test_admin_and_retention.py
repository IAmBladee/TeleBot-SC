"""Tests for admin commands, authorization checks, and message retention cleanup."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from bot.database import crud, models, session
from bot.handlers import admin_commands
from tests.conftest import make_context, make_update


@pytest.mark.asyncio
async def test_admin_commands_and_authorization(db_env, fake_bot):
    await crud.get_or_create_user(401, "user1", "User One")

    # Non-admin rejected on command and callback
    u_non_admin = make_update(401, text="/stats")
    await admin_commands.stats_command(u_non_admin, make_context(fake_bot))
    assert "administrators only" in u_non_admin.message.reply_text.call_args.args[0].lower()

    u_non_admin_cb = make_update(401, callback_data="broadcast_confirm:1")
    await admin_commands.broadcast_confirm_callback(u_non_admin_cb, make_context(fake_bot))
    u_non_admin_cb.callback_query.answer.assert_awaited_once()
    assert "Administrators only" in u_non_admin_cb.callback_query.answer.call_args.args[0]

    # /users and /stats
    u_users = make_update(999, text="/users")
    await admin_commands.users_command(u_users, make_context(fake_bot))
    assert "Total registered users: 1" in u_users.message.reply_text.call_args.args[0]

    u_stats = make_update(999, text="/stats")
    await admin_commands.stats_command(u_stats, make_context(fake_bot))
    assert "Total Users: 1" in u_stats.message.reply_text.call_args.args[0]

    # /message
    u_msg = make_update(999, text="/message 401 Hello there")
    await admin_commands.message_user_command(u_msg, make_context(fake_bot, args=["401", "Hello", "there"]))
    assert "Message sent" in u_msg.message.reply_text.call_args.args[0]

    # /setwelcome
    u_welcome = make_update(999, text="/setwelcome Custom Hello!")
    await admin_commands.set_welcome_command(u_welcome, make_context(fake_bot, args=["Custom", "Hello!"]))
    assert await crud.get_welcome_message() == "Custom Hello!"

    # /ban cannot ban an admin, can ban normal user, /unban restores
    u_ban_admin = make_update(999, text="/ban 888")
    await admin_commands.ban_command(u_ban_admin, make_context(fake_bot, args=["888"]))
    assert "cannot be banned" in u_ban_admin.message.reply_text.call_args.args[0].lower()

    u_ban = make_update(999, text="/ban 401")
    await admin_commands.ban_command(u_ban, make_context(fake_bot, args=["401"]))
    assert await crud.is_banned(401) is True

    u_unban = make_update(999, text="/unban 401")
    await admin_commands.unban_command(u_unban, make_context(fake_bot, args=["401"]))
    assert await crud.is_banned(401) is False


@pytest.mark.asyncio
async def test_message_retention_cleanup(db_env):
    await crud.log_message(1, 0, "text", "recent")
    await crud.log_message(2, 0, "text", "expired")

    old_ts = datetime.now(timezone.utc) - timedelta(days=45)
    async with session.async_session() as s:
        await s.execute(
            update(models.Message)
            .where(models.Message.content_reference == "expired")
            .values(created_at=old_ts)
        )
        await s.commit()

    deleted = await crud.cleanup_old_messages(retention_days=30)
    assert deleted == 1
    stats = await crud.get_stats()
    assert stats["total_messages"] == 1
