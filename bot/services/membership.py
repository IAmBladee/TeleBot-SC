"""
Continuous membership verification service.

Purpose
-------
Centralizes all mandatory channel/group membership verification using:
1. Real-time `chat_member` updates (`handle_chat_member_update`).
2. Real-time `chat_join_request` updates (`handle_chat_join_request`) for
   private channels/groups that require admin approval.
3. Fresh `getChatMember` API checks (`verify_membership`) executed in parallel
   with zero-DB fast path when short-lived cache is valid.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from telegram import Bot, ChatMember, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import ContextTypes

from bot import config
from bot.database import crud
from bot.services.monitoring import Severity, monitor

logger = logging.getLogger(__name__)

JOIN_REQUESTED_STATUS = "join_requested"

# In-memory short-lived cache:
# (user_id, normalized_chat_id) -> (is_eligible, status, cached_monotonic, request_dt)
_membership_cache: dict[tuple[int, str], tuple[bool, str, float, datetime | None]] = {}


@dataclass
class MembershipCheckResult:
    is_allowed: bool
    unjoined_chats: list[dict] = field(default_factory=list)
    channel_statuses: list[dict] = field(default_factory=list)
    api_unavailable: bool = False
    error_message: str | None = None


def clear_membership_cache(user_id: int | None = None) -> None:
    if user_id is None:
        _membership_cache.clear()
        return
    keys = [k for k in _membership_cache if k[0] == user_id]
    for k in keys:
        _membership_cache.pop(k, None)


def set_membership_cache_entry(
    user_id: int,
    chat_id: int | str,
    is_eligible: bool,
    status: str,
    *,
    request_dt: datetime | None = None,
) -> None:
    chat_key = crud.normalize_chat_id(chat_id)
    _membership_cache[(user_id, chat_key)] = (is_eligible, status, time.monotonic(), request_dt)


def _is_request_expired(ref_dt: datetime | None, now_dt: datetime) -> bool:
    if config.JOIN_REQUEST_TTL <= 0 or ref_dt is None:
        return False
    if ref_dt.tzinfo is None:
        ref_dt = ref_dt.replace(tzinfo=timezone.utc)
    return (now_dt - ref_dt).total_seconds() > config.JOIN_REQUEST_TTL


def is_valid_member_status(member: ChatMember) -> tuple[bool, str]:
    """
    Evaluate a Telegram ChatMember object into (is_member, status_str).
    Handles creator, administrator, member, restricted, left, and kicked.
    """
    status = str(member.status).lower()
    if status in ("creator", "administrator", "member"):
        return True, status
    if status == "restricted":
        is_member = bool(getattr(member, "is_member", False))
        return is_member, status
    if status in ("left", "kicked"):
        return False, status
    return False, status


def _is_row_eligible(is_member: bool, status: str | None) -> bool:
    if is_member:
        return True
    return bool(config.ALLOW_JOIN_REQUESTS and status == JOIN_REQUESTED_STATUS)


def _match_force_join_chat(chat_id: int, username: str | None) -> dict | None:
    target_id = str(chat_id)
    target_username = f"@{username.lower()}" if username else None
    for chat in config.FORCE_JOIN_CHATS:
        cfg_id = crud.normalize_chat_id(chat["chat_id"])
        if cfg_id == target_id:
            return chat
        if target_username and cfg_id.lower() == target_username:
            return chat
    return None


def _is_non_member_bad_request(exc: BadRequest) -> bool:
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "user not found",
            "participant_id_invalid",
            "member not found",
            "user_not_participant",
        )
    )


async def handle_chat_member_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle `chat_member` updates for mandatory channels/groups.
    Immediately persists status changes and updates cached eligibility.
    """
    cmu = update.chat_member
    if cmu is None:
        return

    matched_chat = _match_force_join_chat(cmu.chat.id, getattr(cmu.chat, "username", None))
    if matched_chat is None:
        return

    target_user = cmu.new_chat_member.user
    if target_user is None or target_user.is_bot:
        return

    is_member, status = is_valid_member_status(cmu.new_chat_member)
    now_dt = datetime.now(timezone.utc)
    chat_key = crud.normalize_chat_id(matched_chat["chat_id"])

    _membership_cache[(target_user.id, chat_key)] = (is_member, status, time.monotonic(), None)

    try:
        await crud.upsert_user_membership(
            user_id=target_user.id,
            chat_id=chat_key,
            status=status,
            is_member=is_member,
            verified_at=now_dt,
            changed=True,
        )
        logger.info(
            "chat_member update: user=%s chat=%s status=%s is_member=%s",
            target_user.id,
            chat_key,
            status,
            is_member,
        )
    except Exception as exc:
        logger.warning(
            "Failed to persist chat_member update for user=%s chat=%s: %s",
            target_user.id,
            chat_key,
            config.sanitize_secrets(str(exc)),
        )


async def handle_chat_join_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Handle `chat_join_request` updates when a user requests to join a private
    mandatory channel/group that requires admin approval.
    """
    cjr = update.chat_join_request
    if cjr is None:
        return

    matched_chat = _match_force_join_chat(cjr.chat.id, getattr(cjr.chat, "username", None))
    if matched_chat is None:
        return

    target_user = cjr.from_user
    if target_user is None or target_user.is_bot:
        return

    now_dt = datetime.now(timezone.utc)
    chat_key = crud.normalize_chat_id(matched_chat["chat_id"])

    _membership_cache[(target_user.id, chat_key)] = (
        bool(config.ALLOW_JOIN_REQUESTS),
        JOIN_REQUESTED_STATUS,
        time.monotonic(),
        now_dt,
    )

    try:
        await crud.upsert_user_membership(
            user_id=target_user.id,
            chat_id=chat_key,
            status=JOIN_REQUESTED_STATUS,
            is_member=False,
            verified_at=now_dt,
            changed=True,
        )
        logger.info(
            "chat_join_request recorded: user=%s chat=%s",
            target_user.id,
            chat_key,
        )
    except Exception as exc:
        logger.warning(
            "Failed to persist chat_join_request for user=%s chat=%s: %s",
            target_user.id,
            chat_key,
            config.sanitize_secrets(str(exc)),
        )

    # Notify admins with Approve / Dismiss buttons so decisions immediately sync with bot DB
    if config.ADMIN_IDS and context.bot is not None:
        safe_title = html.escape(str(matched_chat.get("title", chat_key)))
        safe_name = html.escape(getattr(target_user, "first_name", None) or "User")
        username = getattr(target_user, "username", None)
        safe_username = f"@{html.escape(username)}" if username else "N/A"
        text = (
            "📥 <b>New Join Request</b>\n\n"
            f"📢 Channel: <b>{safe_title}</b>\n"
            f"👤 User: {safe_name} ({safe_username})\n"
            f"🆔 User ID: <code>{target_user.id}</code>"
        )
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ Approve",
                        callback_data=f"jr_approve:{chat_key}:{target_user.id}",
                    ),
                    InlineKeyboardButton(
                        "❌ Dismiss",
                        callback_data=f"jr_dismiss:{chat_key}:{target_user.id}",
                    ),
                ]
            ]
        )

        async def _notify_admin(admin_id: int) -> None:
            try:
                await context.bot.send_message(
                    chat_id=admin_id,
                    text=text,
                    reply_markup=keyboard,
                    parse_mode=ParseMode.HTML,
                )
            except (Forbidden, TelegramError) as exc:
                logger.debug(
                    "Could not send join request prompt to admin %s: %s",
                    admin_id,
                    config.sanitize_secrets(str(exc)),
                )

        await asyncio.gather(*(_notify_admin(aid) for aid in config.ADMIN_IDS))


async def verify_membership(
    bot: Bot,
    user_id: int,
    *,
    force_refresh: bool = False,
) -> MembershipCheckResult:
    """
    Verify that `user_id` has joined (or sent a join request when
    ALLOW_JOIN_REQUESTS is enabled) for every FORCE_JOIN_CHATS entry.
    """
    if user_id in config.ADMIN_IDS:
        return MembershipCheckResult(is_allowed=True)

    chats = config.FORCE_JOIN_CHATS
    if not chats:
        return MembershipCheckResult(is_allowed=True)

    ttl = config.MEMBERSHIP_CACHE_TTL
    now_mono = time.monotonic()
    now_dt = datetime.now(timezone.utc)

    # Fast path: zero DB queries and zero API calls if in-memory cache is warm and valid
    if not force_refresh and ttl > 0:
        all_cached_valid = True
        for chat in chats:
            chat_key = crud.normalize_chat_id(chat["chat_id"])
            cached = _membership_cache.get((user_id, chat_key))
            if cached is None or not cached[0] or (now_mono - cached[2]) > ttl:
                all_cached_valid = False
                break
            if cached[1] == JOIN_REQUESTED_STATUS and _is_request_expired(cached[3], now_dt):
                all_cached_valid = False
                break
        if all_cached_valid:
            return MembershipCheckResult(is_allowed=True)

    # Read persisted DB memberships once (needed for restart fallback and join_requested checks)
    db_map: dict = {}
    try:
        db_map = await crud.get_user_membership_map(user_id)
    except Exception as exc:
        logger.warning(
            "Could not read DB memberships for user=%s: %s",
            user_id,
            config.sanitize_secrets(str(exc)),
        )

    if not force_refresh and ttl > 0 and db_map:
        db_all_valid = True
        for chat in chats:
            chat_key = crud.normalize_chat_id(chat["chat_id"])
            row = db_map.get(chat_key)
            if (
                row is None
                or not _is_row_eligible(row.is_member, row.status)
                or row.last_verified_at is None
            ):
                db_all_valid = False
                break
            if row.status == JOIN_REQUESTED_STATUS and _is_request_expired(
                row.last_changed_at or row.last_verified_at, now_dt
            ):
                db_all_valid = False
                break
            verified_at = row.last_verified_at
            if verified_at.tzinfo is None:
                verified_at = verified_at.replace(tzinfo=timezone.utc)
            if (now_dt - verified_at).total_seconds() > ttl:
                db_all_valid = False
                break
        if db_all_valid:
            for chat in chats:
                chat_key = crud.normalize_chat_id(chat["chat_id"])
                row = db_map[chat_key]
                req_dt = (
                    (row.last_changed_at or row.last_verified_at)
                    if row.status == JOIN_REQUESTED_STATUS
                    else None
                )
                _membership_cache[(user_id, chat_key)] = (True, row.status, now_mono, req_dt)
            return MembershipCheckResult(is_allowed=True)

    # Parallel fresh verification via Telegram getChatMember API
    now_dt = datetime.now(timezone.utc)

    async def _check_one(chat: dict):
        try:
            member = await bot.get_chat_member(chat_id=chat["chat_id"], user_id=user_id)
            return chat, member, None
        except Exception as exc:
            return chat, None, exc

    results = await asyncio.gather(*(_check_one(chat) for chat in chats))

    unjoined: list[dict] = []
    channel_statuses: list[dict] = []
    api_unavailable = False
    any_api_success = False
    db_updates: list[dict] = []

    for chat, member, exc in results:
        chat_key = crud.normalize_chat_id(chat["chat_id"])
        existing_row = db_map.get(chat_key)
        cached_entry = _membership_cache.get((user_id, chat_key))

        req_dt: datetime | None = None
        has_pending_request = False
        if existing_row is not None and existing_row.status == JOIN_REQUESTED_STATUS:
            req_dt = existing_row.last_changed_at or existing_row.last_verified_at
            has_pending_request = not _is_request_expired(req_dt, now_dt)
        elif cached_entry is not None and cached_entry[1] == JOIN_REQUESTED_STATUS:
            req_dt = cached_entry[3]
            has_pending_request = not _is_request_expired(req_dt, now_dt)

        if exc is None and member is not None:
            any_api_success = True
            is_member, status = is_valid_member_status(member)

            if not is_member and status == "left" and has_pending_request:
                _membership_cache[(user_id, chat_key)] = (
                    bool(config.ALLOW_JOIN_REQUESTS),
                    JOIN_REQUESTED_STATUS,
                    time.monotonic(),
                    req_dt,
                )
                db_updates.append(
                    {
                        "user_id": user_id,
                        "chat_id": chat_key,
                        "status": JOIN_REQUESTED_STATUS,
                        "is_member": False,
                        "verified_at": now_dt,
                    }
                )
                channel_statuses.append({"chat": chat, "state": "requested"})
                if not config.ALLOW_JOIN_REQUESTS:
                    unjoined.append(chat)
                continue

            _membership_cache[(user_id, chat_key)] = (is_member, status, time.monotonic(), None)
            db_updates.append(
                {
                    "user_id": user_id,
                    "chat_id": chat_key,
                    "status": status,
                    "is_member": is_member,
                    "verified_at": now_dt,
                    "changed": bool(
                        existing_row is not None and existing_row.status == JOIN_REQUESTED_STATUS and not is_member
                    ),
                }
            )
            if is_member:
                channel_statuses.append({"chat": chat, "state": "joined"})
            else:
                channel_statuses.append({"chat": chat, "state": "missing"})
                unjoined.append(chat)
            continue

        if isinstance(exc, BadRequest):
            if _is_non_member_bad_request(exc):
                any_api_success = True
                if has_pending_request:
                    _membership_cache[(user_id, chat_key)] = (
                        bool(config.ALLOW_JOIN_REQUESTS),
                        JOIN_REQUESTED_STATUS,
                        time.monotonic(),
                        req_dt,
                    )
                    channel_statuses.append({"chat": chat, "state": "requested"})
                    if not config.ALLOW_JOIN_REQUESTS:
                        unjoined.append(chat)
                    continue
                _membership_cache[(user_id, chat_key)] = (False, "left", time.monotonic(), None)
                db_updates.append(
                    {
                        "user_id": user_id,
                        "chat_id": chat_key,
                        "status": "left",
                        "is_member": False,
                        "verified_at": now_dt,
                    }
                )
                channel_statuses.append({"chat": chat, "state": "missing"})
                unjoined.append(chat)
            else:
                api_unavailable = True
                channel_statuses.append({"chat": chat, "state": "error"})
                await monitor.report(
                    Severity.CRITICAL,
                    component="Membership Verification",
                    error_type="chat_configuration_error",
                    error=exc,
                    title="FORCE-JOIN CHAT CONFIGURATION ERROR",
                    impact=f"Cannot verify membership for chat {chat_key}.",
                    action="Verify FORCE_JOIN_CHATS_JSON chat_id and bot admin permissions.",
                    extra_fields={"Chat": chat_key},
                    deduplicate_while_active=False,
                )
        elif isinstance(exc, Forbidden):
            api_unavailable = True
            channel_statuses.append({"chat": chat, "state": "error"})
            await monitor.report(
                Severity.CRITICAL,
                component="Membership Verification",
                error_type="bot_not_admin_in_force_join_chat",
                error=exc,
                title="BOT LACKS ADMIN RIGHTS IN REQUIRED CHAT",
                impact=f"Membership verification failed for chat {chat_key}.",
                action="Re-add the bot as an administrator in the required channel/group.",
                extra_fields={"Chat": chat_key},
                deduplicate_while_active=False,
            )
        elif isinstance(exc, (TimedOut, NetworkError, RetryAfter)):
            api_unavailable = True
            channel_statuses.append({"chat": chat, "state": "error"})
            await monitor.report(
                Severity.WARNING,
                component="Telegram API",
                error_type="telegram_api_unavailable",
                error=exc,
                title="TELEGRAM API TEMPORARILY UNAVAILABLE",
                impact="Some membership checks cannot reach Telegram temporarily.",
                action="Retrying on next request; stored user memberships preserved.",
                incident_key="telegram:api:get_chat_member",
                deduplicate_while_active=True,
            )
        elif isinstance(exc, TelegramError):
            api_unavailable = True
            channel_statuses.append({"chat": chat, "state": "error"})
            await monitor.report(
                Severity.WARNING,
                component="Membership Verification",
                error_type="telegram_api_error",
                error=exc,
                title="MEMBERSHIP VERIFICATION API ERROR",
                impact="Temporary failure verifying channel membership.",
                action="Preserving stored membership status; user asked to retry.",
            )

    if db_updates:
        try:
            await crud.upsert_user_memberships_batch(db_updates)
        except Exception as db_exc:
            logger.warning(
                "Failed to persist membership verification batch for user=%s: %s",
                user_id,
                config.sanitize_secrets(str(db_exc)),
            )

    if any_api_success and not api_unavailable:
        await monitor.resolve(
            component="Telegram API",
            error_type="telegram_api_unavailable",
            title="TELEGRAM API RECOVERED",
            impact="Membership verification API calls are succeeding again.",
            incident_key="telegram:api:get_chat_member",
        )

    if unjoined:
        return MembershipCheckResult(
            is_allowed=False,
            unjoined_chats=unjoined,
            channel_statuses=channel_statuses,
            api_unavailable=api_unavailable,
        )

    if api_unavailable:
        return MembershipCheckResult(
            is_allowed=False,
            unjoined_chats=[],
            channel_statuses=channel_statuses,
            api_unavailable=True,
            error_message=(
                "⚠️ Telegram abhi thoda slow/unavailable lag raha hai bhai — membership check nahi ho paayi. "
                "Thodi der baad dobara try karo!"
            ),
        )

    return MembershipCheckResult(is_allowed=True, channel_statuses=channel_statuses)


def build_join_keyboard(unjoined_chats: list[dict]) -> InlineKeyboardMarkup:
    buttons = [
        [InlineKeyboardButton(f"➡️ Join {chat['title']}", url=chat["invite_link"])]
        for chat in unjoined_chats
    ]
    buttons.append([InlineKeyboardButton("✅ Verify", callback_data="verify_join")])
    return InlineKeyboardMarkup(buttons)
