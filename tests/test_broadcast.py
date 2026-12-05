"""Tests for broadcast workflow, rate limits, cancellation, and restart recovery."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from telegram.error import Forbidden, RetryAfter

from bot.database import crud
from bot.handlers import admin_commands
from bot.services import broadcast as broadcast_service
from tests.conftest import make_context, make_update


@pytest.mark.asyncio
async def test_broadcast_normal_and_blocked_and_rate_limit(db_env, fake_bot):
    await crud.get_or_create_user(1001, "u1", "U1")
    await crud.get_or_create_user(1002, "u2", "U2")
    await crud.get_or_create_user(1003, "u3", "U3")
    await crud.get_or_create_user(1004, "banned", "Banned")
    await crud.ban_user(1004)

    retried = {"1001": False}

    async def fake_send(chat_id, text, **kwargs):
        if chat_id == 1001 and not retried["1001"]:
            retried["1001"] = True
            raise RetryAfter(0)
        if chat_id == 1002:
            raise Forbidden("bot was blocked by the user")
        return type("Msg", (), {"message_id": 9000, "chat_id": chat_id, "text": text})()

    fake_bot.send_message = AsyncMock(side_effect=fake_send)

    # Preview
    ctx = make_context(fake_bot, args=["Hello", "community"])
    u_cmd = make_update(999, text="/all Hello community")
    await admin_commands.broadcast_command(u_cmd, ctx)
    preview_text = u_cmd.message.reply_text.call_args.args[0]
    assert "Recipients: 3 users" in preview_text  # banned user 1004 excluded

    # Confirm
    u_confirm = make_update(999, callback_data="broadcast_confirm:1")
    await admin_commands.broadcast_confirm_callback(u_confirm, make_context(fake_bot))
    await asyncio.gather(*list(broadcast_service._active_tasks.values()), return_exceptions=True)

    b = await crud.get_broadcast(1)
    assert b is not None
    assert b.status == "completed"
    assert b.total_users == 3
    assert b.success_count == 2  # 1001 (after RetryAfter) + 1003
    assert b.failed_count == 1   # 1002 (Forbidden)


@pytest.mark.asyncio
async def test_broadcast_cancel_and_restart_recovery_no_duplicates(db_env, fake_bot):
    for uid in (2001, 2002, 2003, 2004):
        await crud.get_or_create_user(uid, f"u{uid}", f"U{uid}")

    # 1. Cancel before start
    b_cancel = await crud.create_pending_broadcast(999, [2001, 2002], message_text="Test cancel")
    u_cancel = make_update(999, callback_data=f"broadcast_cancel:{b_cancel.id}")
    await admin_commands.broadcast_cancel_callback(u_cancel, make_context(fake_bot))
    assert (await crud.get_broadcast(b_cancel.id)).status == "cancelled"

    # 2. Simulate crash/restart mid-broadcast: 2001 & 2002 already sent, 2003 & 2004 still pending
    b_resume = await crud.create_pending_broadcast(
        999, [2001, 2002, 2003, 2004], message_text="Resumed msg"
    )
    await crud.start_broadcast_job(b_resume.id)
    await crud.mark_broadcast_delivery(b_resume.id, 2001, "sent")
    await crud.mark_broadcast_delivery(b_resume.id, 2002, "sent")

    delivered_to: list[int] = []

    async def track_send(chat_id, text, **kwargs):
        if text == "Resumed msg":
            delivered_to.append(chat_id)
        return type("Msg", (), {"message_id": 9100, "chat_id": chat_id, "text": text})()

    fake_bot.send_message = AsyncMock(side_effect=track_send)

    resumed_count = await broadcast_service.resume_pending_broadcasts(fake_bot)
    assert resumed_count == 1
    await asyncio.gather(*list(broadcast_service._active_tasks.values()), return_exceptions=True)

    # Only 2003 and 2004 received the resumed broadcast — ZERO duplicate deliveries to 2001/2002!
    assert sorted(delivered_to) == [2003, 2004]
    final_b = await crud.get_broadcast(b_resume.id)
    assert final_b.status == "completed"
    assert final_b.success_count == 4
    assert final_b.failed_count == 0
