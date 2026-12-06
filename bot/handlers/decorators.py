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

import html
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
    "🔒 <b>Arre bhai, pehle join toh kar! 😅</b>\n\n"
    "Bot use karne ke liye neeche diye gaye sabhi channels join karna (ya join request bhejna) zaroori hai.\n"
    "Join/request karne ke baad <b>Verify</b> dabao! 👇"
)


def build_force_join_text(channel_statuses: list[dict] | None = None) -> str:
    if not channel_statuses:
        return FORCE_JOIN_TEXT

    lines = [
        "🔒 <b>Arre bhai, pehle join toh kar! 😅</b>",
        "",
        "Bot se baat karne ke liye saare required channels join (ya join request) hona zaroori hai:",
        "",
    ]
    for item in channel_statuses:
        title = html.escape(str(item["chat"].get("title", "Channel")))
        state = item.get("state")
        if state == "joined":
            lines.append(f"✅ <b>{title}</b> — Joined")
        elif state == "requested":
            if config.ALLOW_JOIN_REQUESTS:
                lines.append(f"⏳ <b>{title}</b> — Request bheji hui hai")
            else:
                lines.append(f"⏳ <b>{title}</b> — Request bheji hai (admin approval pending)")
        elif state == "error":
            lines.append(f"⚠️ <b>{title}</b> — Abhi check nahi ho paaya")
        else:
            lines.append(f"❌ <b>{title}</b> — Abhi join nahi kiya")

    lines.extend(["", "Join ya request bhejne ke baad neeche <b>Verify</b> dabao! 👇"])
    return "\n".join(lines)


def is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id in config.ADMIN_IDS


def admin_only(func):
    """Restrict a command or callback handler to configured ADMIN_IDS / OWNER_ID."""

    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE, *args, **kwargs):
        user = update.effective_user
        if not is_admin(user.id if user else None):
            if update.callback_query is not None:
                await update.callback_query.answer("⛔ Sirf admins ke liye hai bhai.", show_alert=True)
            elif update.message is not None:
                await update.message.reply_text("⛔ Yeh command sirf admins ke liye hai bhai.")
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
            await query.answer("⚠️ Server abhi busy hai bhai, thodi der mein try karo!", show_alert=True)
        elif message is not None:
            await message.reply_text("⚠️ Server abhi thoda busy hai bhai, thodi der baad try karo!")
        return False

    if maintenance_on:
        if query is not None:
            await query.answer("🛠️ Bot abhi maintenance mein hai bhai, thodi der baad try karo!", show_alert=True)
        elif message is not None:
            await message.reply_text(maintenance_msg, parse_mode=ParseMode.HTML)
        return False

    # 2. Ban check (banned users cannot regain access via /start or any other handler)
    try:
        banned = await crud.is_banned(user.id)
    except Exception as exc:
        logger.warning("DB unavailable during ban check: %s", config.sanitize_secrets(str(exc)))
        if query is not None:
            await query.answer("⚠️ Server abhi busy hai bhai, thodi der mein try karo!", show_alert=True)
        elif message is not None:
            await message.reply_text("⚠️ Server abhi thoda busy hai bhai, thodi der baad try karo!")
        return False

    if banned:
        if not silent_if_banned:
            if query is not None:
                await query.answer("🚫 Sorry bhai, tum is bot se banned ho.", show_alert=True)
            elif message is not None:
                await message.reply_text("🚫 Sorry bhai, tum is bot se banned ho.")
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
        prompt_text = build_force_join_text(check.channel_statuses)
        if query is not None:
            await query.answer("⚠️ Arre bhai, pehle baaki channel bhi join/request toh kar!", show_alert=True)
            try:
                await query.edit_message_text(
                    prompt_text,
                    reply_markup=keyboard,
                    parse_mode=ParseMode.HTML,
                )
            except BadRequest:
                pass
        elif message is not None:
            await message.reply_text(
                prompt_text,
                reply_markup=keyboard,
                parse_mode=ParseMode.HTML,
            )
        return False

    # Temporary Telegram API failure — fail closed without falsely marking user as left
    err_text = check.error_message or (
        "⚠️ Telegram se abhi verify nahi ho pa raha bhai, ek minute baad phir try karo!"
    )
    if query is not None:
        await query.answer(err_text[:200], show_alert=True)
    elif message is not None:
        await message.reply_text(err_text)
    return False
