"""
Shared authorization and access-control helpers for handlers.

Purpose
-------
Centralizes:
- `is_admin(user_id)` and `@admin_only` (for both message and callback handlers).
- `ensure_user_access()` which enforces maintenance mode, ban status, and
  continuous mandatory channel membership across all user-facing handlers.
"""

from __future__ import annotations

import logging
from functools import wraps

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from bot import config
from bot.database import crud
from bot.services.membership import build_join_keyboard, verify_membership

logger = logging.getLogger(__name__)

FORCE_JOIN_TEXT = (
    "🔒 <b>Access Restricted</b>\n\n"
    "To use this bot, please join (or send a join request to) all required group(s)/channel(s) below.\n"
    "Once done, tap <b>Verify</b>."
)


def is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id in config.ADMIN_IDS


def admin_only(func):
    """Restrict a command or callback handler to configured ADMIN_IDS / OWNER_ID."""

    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        user = update.effective_user
        if not is_admin(user.id if user else None):
            if update.callback_query is not None:
                await update.callback_query.answer("⛔ Administrators only.", show_alert=True)
            elif update.message is not None:
                await update.message.reply_text("⛔ This command is for administrators only.")
            return
        return await func(update, context, *args, **kwargs)

    return wrapper


async def ensure_user_access(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    force_membership_refresh: bool = False,
    silent_if_banned: bool = False,
) -> bool:
    """
    Centralized gate for user-facing handlers.
    Returns True if the user is allowed to proceed, False if blocked (with
    appropriate user feedback already sent when applicable).
    """
    user = update.effective_user
    if user is None:
        return False

    # Administrators bypass maintenance mode and force-join requirements.
    if is_admin(user.id):
        return True

    query = update.callback_query
    message = update.message

    # 1. Maintenance mode check
    try:
        maintenance_on, maintenance_msg = await crud.get_maintenance_status()
    except Exception as exc:
        logger.warning("DB unavailable during maintenance check: %s", config.sanitize_secrets(str(exc)))
        if query is not None:
            await query.answer("⚠️ Service temporarily unavailable. Please try again.", show_alert=True)
        elif message is not None:
            await message.reply_text("⚠️ Service is temporarily unavailable. Please try again shortly.")
        return False

    if maintenance_on:
        if query is not None:
            await query.answer("🛠️ Bot is currently under maintenance. Try again later.", show_alert=True)
        elif message is not None:
            await message.reply_text(maintenance_msg, parse_mode=ParseMode.HTML)
        return False

    # 2. Ban check (banned users cannot regain access via /start or any other handler)
    try:
        banned = await crud.is_banned(user.id)
    except Exception as exc:
        logger.warning("DB unavailable during ban check: %s", config.sanitize_secrets(str(exc)))
        if query is not None:
            await query.answer("⚠️ Service temporarily unavailable. Please try again.", show_alert=True)
        elif message is not None:
            await message.reply_text("⚠️ Service is temporarily unavailable. Please try again shortly.")
        return False

    if banned:
        if not silent_if_banned:
            if query is not None:
                await query.answer("🚫 You do not have access to this bot.", show_alert=True)
            elif message is not None:
                await message.reply_text("🚫 You do not have access to this bot.")
        return False

    # 3. Continuous membership verification
    check = await verify_membership(
        context.bot,
        user.id,
        force_refresh=force_membership_refresh,
    )
    if check.is_allowed:
        return True

    if check.unjoined_chats:
        keyboard = build_join_keyboard(check.unjoined_chats)
        if query is not None:
            await query.answer("⚠️ You haven't joined all required chats yet.", show_alert=True)
            try:
                await query.edit_message_reply_markup(reply_markup=keyboard)
            except BadRequest:
                pass
        elif message is not None:
            await message.reply_text(
                FORCE_JOIN_TEXT,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML,
            )
        return False

    # Temporary Telegram API failure — fail closed without falsely marking user as left
    err_text = check.error_message or (
        "⚠️ Unable to verify membership right now. Please try again in a moment."
    )
    if query is not None:
        await query.answer(err_text[:200], show_alert=True)
    elif message is not None:
        await message.reply_text(err_text)
    return False
