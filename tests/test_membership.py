"""Tests for continuous mandatory channel/group membership verification."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import TimedOut

from bot import config
from bot.database import crud
from bot.handlers import admin_commands, start, user_messages
from bot.services.membership import (
    clear_membership_cache,
    handle_chat_join_request,
    handle_chat_member_update,
    verify_membership,
)
from tests.conftest import make_context, make_update


def _member(status: str, *, is_member: bool | None = None, user_id: int = 101):
    obj = SimpleNamespace(status=status, user=SimpleNamespace(id=user_id, is_bot=False))
    if is_member is not None:
        obj.is_member = is_member
    return obj


@pytest.mark.asyncio
async def test_membership_scenarios_join_verify_leave_rejoin(db_env, fake_bot, monkeypatch):
    user_id = 101
    state = {-100111: "left", -100222: "left"}

    async def fake_get_chat_member(chat_id, user_id):
        return _member(state[chat_id], user_id=user_id)

    fake_bot.get_chat_member = AsyncMock(side_effect=fake_get_chat_member)

    # 1. Joins neither channel
    res = await verify_membership(fake_bot, user_id, force_refresh=True)
    assert not res.is_allowed
    assert [c["chat_id"] for c in res.unjoined_chats] == [-100111, -100222]

    # 2. Joins only Channel A
    state[-100111] = "member"
    res = await verify_membership(fake_bot, user_id, force_refresh=True)
    assert not res.is_allowed
    assert [c["chat_id"] for c in res.unjoined_chats] == [-100222]

    # 3 & 4. Joins both channels and verifies via /start + Verify callback
    ctx = make_context(fake_bot)
    u_start = make_update(user_id, text="/start")
    await start.start(u_start, ctx)
    assert "Join" in str(u_start.message.reply_text.call_args.kwargs["reply_markup"])

    state[-100222] = "member"
    u_verify = make_update(user_id, callback_data="verify_join")
    await start.verify_callback(u_verify, ctx)
    u_verify.callback_query.answer.assert_awaited_once()
    assert "Verification ho gaya" in u_verify.callback_query.answer.call_args.args[0]
    assert await crud.get_user(user_id) is not None
    fake_bot.send_message.assert_awaited()

    # 5. User leaves Channel A -> detected via chat_member event -> access revoked immediately
    cmu_update = SimpleNamespace(
        chat_member=SimpleNamespace(
            chat=SimpleNamespace(id=-100111, username=None),
            new_chat_member=_member("left", user_id=user_id),
        )
    )
    await handle_chat_member_update(cmu_update, ctx)
    db_map = await crud.get_user_membership_map(user_id)
    assert db_map["-100111"].is_member is False
    assert db_map["-100111"].status == "left"

    state[-100111] = "left"
    # 9. Attempting protected support command without membership is blocked with Join button
    u_admin = make_update(user_id, text="/admin help me")
    ctx_admin = make_context(fake_bot, args=["help", "me"])
    await user_messages.admin_command(u_admin, ctx_admin)
    prompt_msg = u_admin.message.reply_text.call_args.args[0]
    assert "pehle join" in prompt_msg.lower()
    assert "❌" in prompt_msg and "✅" in prompt_msg

    # 6. User rejoins A, then leaves Channel B (detected after cache TTL expires)
    state[-100111] = "member"
    u_verify2 = make_update(user_id, callback_data="verify_join")
    await start.verify_callback(u_verify2, ctx)

    state[-100222] = "kicked"
    monkeypatch.setattr(config, "MEMBERSHIP_CACHE_TTL", 0)
    clear_membership_cache(user_id)

    u_msg = make_update(user_id, text="hello support")
    await user_messages.relay_user_content(u_msg, make_context(fake_bot))
    markup = u_msg.message.reply_text.call_args.kwargs["reply_markup"]
    assert len(markup.inline_keyboard) == 2  # Channel B button + Verify button
    assert "Channel B" in markup.inline_keyboard[0][0].text

    # 7 & 8. User rejoins Channel B (via chat_member) and verifies again -> access restored
    state[-100222] = "member"
    cmu_rejoin = SimpleNamespace(
        chat_member=SimpleNamespace(
            chat=SimpleNamespace(id=-100222, username=None),
            new_chat_member=_member("member", user_id=user_id),
        )
    )
    await handle_chat_member_update(cmu_rejoin, ctx)

    u_verify3 = make_update(user_id, callback_data="verify_join")
    await start.verify_callback(u_verify3, ctx)

    u_msg2 = make_update(user_id, text="now it works")
    await user_messages.relay_user_content(u_msg2, make_context(fake_bot))
    assert "admin team tak pahunch gaya" in u_msg2.message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_restricted_member_status_handling(db_env, fake_bot):
    user_id = 202
    # restricted with is_member=False must be treated as NOT joined
    fake_bot.get_chat_member = AsyncMock(return_value=_member("restricted", is_member=False, user_id=user_id))
    res = await verify_membership(fake_bot, user_id, force_refresh=True)
    assert not res.is_allowed
    assert len(res.unjoined_chats) == 2

    # restricted with is_member=True is valid membership
    fake_bot.get_chat_member = AsyncMock(return_value=_member("restricted", is_member=True, user_id=user_id))
    res = await verify_membership(fake_bot, user_id, force_refresh=True)
    assert res.is_allowed


@pytest.mark.asyncio
async def test_admin_exempt_from_force_join(db_env, fake_bot):
    # Admin 999 has not joined any channel
    fake_bot.get_chat_member = AsyncMock(return_value=_member("left", user_id=999))
    res = await verify_membership(fake_bot, 999, force_refresh=True)
    assert res.is_allowed
    fake_bot.get_chat_member.assert_not_awaited()

    ctx = make_context(fake_bot)
    u_start = make_update(999, text="/start", username="owner")
    await start.start(u_start, ctx)
    assert "Swagat hai" in u_start.message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_transient_telegram_error_preserves_stored_membership(db_env, fake_bot, monkeypatch):
    user_id = 303
    await crud.upsert_user_membership(
        user_id, -100111, "member", True, verified_at=datetime.now(timezone.utc) - timedelta(minutes=5)
    )
    await crud.upsert_user_membership(
        user_id, -100222, "member", True, verified_at=datetime.now(timezone.utc) - timedelta(minutes=5)
    )

    fake_bot.get_chat_member = AsyncMock(side_effect=TimedOut("network timeout"))
    res = await verify_membership(fake_bot, user_id, force_refresh=True)
    assert not res.is_allowed
    assert res.api_unavailable is True
    assert res.unjoined_chats == []

    # Stored membership must NOT be overwritten to is_member=False
    db_map = await crud.get_user_membership_map(user_id)
    assert db_map["-100111"].is_member is True
    assert db_map["-100222"].is_member is True


@pytest.mark.asyncio
async def test_join_request_allows_access_and_respects_subsequent_leave_or_kick(db_env, fake_bot):
    user_id = 404
    ctx = make_context(fake_bot)
    fake_bot.get_chat_member = AsyncMock(return_value=_member("left", user_id=user_id))

    # 1. Neither joined nor requested -> blocked
    res = await verify_membership(fake_bot, user_id, force_refresh=True)
    assert not res.is_allowed
    assert len(res.unjoined_chats) == 2

    # 2. User sends join request for Channel A only -> still missing Channel B
    cjr_a = SimpleNamespace(
        chat_join_request=SimpleNamespace(
            chat=SimpleNamespace(id=-100111, username=None),
            from_user=SimpleNamespace(id=user_id, is_bot=False),
        )
    )
    await handle_chat_join_request(cjr_a, ctx)
    res = await verify_membership(fake_bot, user_id, force_refresh=True)
    assert not res.is_allowed
    assert [c["chat_id"] for c in res.unjoined_chats] == [-100222]

    # /start shows ⏳ for Channel A (requested) and ❌ for Channel B (missing)
    u_partial = make_update(user_id, text="/start")
    await start.start(u_partial, ctx)
    partial_text = u_partial.message.reply_text.call_args.args[0]
    assert "⏳" in partial_text and "Channel A" in partial_text
    assert "❌" in partial_text and "Channel B" in partial_text

    # 3. User sends join request for Channel B -> allowed even while getChatMember returns "left"
    cjr_b = SimpleNamespace(
        chat_join_request=SimpleNamespace(
            chat=SimpleNamespace(id=-100222, username=None),
            from_user=SimpleNamespace(id=user_id, is_bot=False),
        )
    )
    await handle_chat_join_request(cjr_b, ctx)

    # Clear memory cache to confirm DB persistence across restarts
    clear_membership_cache(user_id)
    res = await verify_membership(fake_bot, user_id, force_refresh=True)
    assert res.is_allowed

    # 4. /start grants access
    u_start = make_update(user_id, text="/start")
    await start.start(u_start, ctx)
    assert "Swagat hai" in u_start.message.reply_text.call_args.args[0]

    # 5. Admin approves user in Channel A, then user leaves Channel A -> access revoked
    await handle_chat_member_update(
        SimpleNamespace(
            chat_member=SimpleNamespace(
                chat=SimpleNamespace(id=-100111, username=None),
                new_chat_member=_member("member", user_id=user_id),
            )
        ),
        ctx,
    )
    await handle_chat_member_update(
        SimpleNamespace(
            chat_member=SimpleNamespace(
                chat=SimpleNamespace(id=-100111, username=None),
                new_chat_member=_member("left", user_id=user_id),
            )
        ),
        ctx,
    )
    res = await verify_membership(fake_bot, user_id, force_refresh=True)
    assert not res.is_allowed
    assert [c["chat_id"] for c in res.unjoined_chats] == [-100111]

    # 6. If user with pending join_requested in Channel B gets kicked -> access revoked
    fake_bot.get_chat_member = AsyncMock(return_value=_member("kicked", user_id=user_id))
    res = await verify_membership(fake_bot, user_id, force_refresh=True)
    assert not res.is_allowed
    assert [c["chat_id"] for c in res.unjoined_chats] == [-100111, -100222]


@pytest.mark.asyncio
async def test_admin_dismiss_and_rerequest_and_ttl_expiry(db_env, fake_bot, monkeypatch):
    user_id = 405
    ctx = make_context(fake_bot)
    fake_bot.get_chat_member = AsyncMock(return_value=_member("left", user_id=user_id))

    # User sends join requests to both channels -> admins notified with Approve/Dismiss buttons
    for cid in (-100111, -100222):
        await handle_chat_join_request(
            SimpleNamespace(
                chat_join_request=SimpleNamespace(
                    chat=SimpleNamespace(id=cid, username=None),
                    from_user=SimpleNamespace(id=user_id, username="req_user", first_name="Req", is_bot=False),
                )
            ),
            ctx,
        )
    assert (await verify_membership(fake_bot, user_id, force_refresh=False)).is_allowed

    # Admin clicks ❌ Dismiss on Channel A -> access immediately revoked
    u_dismiss = make_update(999, callback_data=f"jr_dismiss:-100111:{user_id}")
    await admin_commands.join_request_decision_callback(u_dismiss, ctx)
    fake_bot.decline_chat_join_request.assert_awaited_once_with(chat_id=-100111, user_id=user_id)
    res_after_dismiss = await verify_membership(fake_bot, user_id, force_refresh=False)
    assert not res_after_dismiss.is_allowed
    assert [c["chat_id"] for c in res_after_dismiss.unjoined_chats] == [-100111]

    # User re-sends join request to Channel A -> eligibility restored
    await handle_chat_join_request(
        SimpleNamespace(
            chat_join_request=SimpleNamespace(
                chat=SimpleNamespace(id=-100111, username=None),
                from_user=SimpleNamespace(id=user_id, username="req_user", first_name="Req", is_bot=False),
            )
        ),
        ctx,
    )
    assert (await verify_membership(fake_bot, user_id, force_refresh=True)).is_allowed

    # Admin clicks ✅ Approve on Channel A -> DB records real member status
    u_approve = make_update(999, callback_data=f"jr_approve:-100111:{user_id}")
    await admin_commands.join_request_decision_callback(u_approve, ctx)
    fake_bot.approve_chat_join_request.assert_awaited_once_with(chat_id=-100111, user_id=user_id)
    db_map = await crud.get_user_membership_map(user_id)
    assert db_map["-100111"].is_member is True
    assert db_map["-100111"].status == "member"

    # Simulate Channel B join_requested aging past JOIN_REQUEST_TTL -> expires back to missing
    monkeypatch.setattr(config, "JOIN_REQUEST_TTL", 60)
    old_req_dt = datetime.now(timezone.utc) - timedelta(seconds=120)
    await crud.upsert_user_membership(
        user_id, -100222, "join_requested", False, verified_at=old_req_dt, changed=True
    )
    clear_membership_cache(user_id)

    # Channel A is member, Channel B is still "left" and its join_requested expired
    async def check_ab(chat_id, user_id):
        return _member("member" if chat_id == -100111 else "left", user_id=user_id)

    fake_bot.get_chat_member = AsyncMock(side_effect=check_ab)
    res_expired = await verify_membership(fake_bot, user_id, force_refresh=True)
    assert not res_expired.is_allowed
    assert [c["chat_id"] for c in res_expired.unjoined_chats] == [-100222]
    db_map_after = await crud.get_user_membership_map(user_id)
    assert db_map_after["-100222"].status == "left"


