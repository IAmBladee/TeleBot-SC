"""Tests for persistent two-way support messaging and restart recovery."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.database import crud
from bot.handlers import admin_reply, user_messages
from tests.conftest import make_context, make_message, make_update


@pytest.mark.asyncio
async def test_support_text_photo_document_and_restart_reply(db_env, fake_bot):
    user_id = 701
    await crud.get_or_create_user(user_id, "supporter", "Supporter")
    fake_bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))

    # 1. Text message via /admin
    u_text = make_update(user_id, text="/admin Need help with my account")
    await user_messages.admin_command(u_text, make_context(fake_bot, args=["Need", "help", "with", "my", "account"]))
    assert "admin team tak pahunch gaya" in u_text.message.reply_text.call_args.args[0]

    # 2. Photo message
    photo_msg = make_message(
        user_id,
        message_id=22,
        photo=[SimpleNamespace(file_id="small_id"), SimpleNamespace(file_id="large_photo_file_id")],
    )
    u_photo = make_update(user_id, message=photo_msg)
    await user_messages.relay_user_content(u_photo, make_context(fake_bot))

    # 3. Document message
    doc_msg = make_message(
        user_id,
        message_id=23,
        document=SimpleNamespace(file_id="doc_file_id_123"),
    )
    u_doc = make_update(user_id, message=doc_msg)
    await user_messages.relay_user_content(u_doc, make_context(fake_bot))

    stats = await crud.get_stats()
    assert stats["total_messages"] == 3

    # Grab one of the message IDs sent to admin 999
    admin_sent_calls = [
        c for c in fake_bot.copy_message.call_args_list if c.kwargs.get("chat_id") == 999
    ]
    assert len(admin_sent_calls) == 2
    copied_msg_id = admin_sent_calls[-1].return_value if hasattr(admin_sent_calls[-1], "return_value") else None
    # Query mapping directly to confirm DB persistence across simulated restart (fresh empty bot_data!)
    # Message IDs in fake_bot start at 1001; header+content for 3 messages across 2 admins = 12 messages
    mapping = await crud.get_support_target(999, 1002)
    assert mapping is not None
    assert mapping.user_id == user_id

    # 4 & 5. Simulate restart: completely empty context.bot_data; admin 999 replies to 1002
    fresh_ctx = make_context(fake_bot)
    assert fresh_ctx.bot_data == {}

    reply_msg = make_message(
        999,
        text="Here is your fix",
        message_id=500,
        reply_to_message=SimpleNamespace(message_id=1002),
    )
    u_admin_reply = make_update(999, message=reply_msg)
    fake_bot.copy_message.reset_mock()
    await admin_reply.handle_admin_reply(u_admin_reply, fresh_ctx)

    fake_bot.copy_message.assert_awaited_once_with(
        chat_id=user_id,
        from_chat_id=999,
        message_id=500,
    )
    assert "Reply sent" in reply_msg.reply_text.call_args.args[0]
