"""
/start, /help, force-join gate, registration, and welcome flow.

Purpose
-------
Implements the mandatory entry flow:
1. Enforce maintenance mode, ban check, and fresh membership verification.
2. Show Join buttons + Verify button for any missing required chats.
3. On Verify, perform a fresh getChatMember verification and grant access
   only when all required memberships are valid.
4. Register/update the user atomically and send the dynamic welcome message.
"""

from __future__ import annotations

import asyncio
import html
import logging

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import ContextTypes

from bot import config
from bot.database import crud
from bot.handlers.decorators import ensure_user_access, is_admin
from bot.utils.logging_group import log_event

logger = logging.getLogger(__name__)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user is None or update.message is None:
        return

    allowed = await ensure_user_access(
        update,
        context,
        force_membership_refresh=True,
        silent_if_banned=False,
    )
    if not allowed:
        return

    await _grant_access(context, user, reply_target=update.message)


async def verify_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = update.effective_user
    if query is None or user is None:
        return

    allowed = await ensure_user_access(
        update,
        context,
        force_membership_refresh=True,
        silent_if_banned=False,
    )
    if not allowed:
        return

    await query.answer("🎉 Wah! Verification ho gaya, swagat hai!")
    try:
        if query.message is not None:
            await query.message.delete()
    except Exception:
        pass

    await _grant_access(context, user, reply_target=None, chat_id=user.id)


async def _grant_access(
    context: ContextTypes.DEFAULT_TYPE,
    user,
    reply_target=None,
    chat_id: int | None = None,
) -> None:
    try:
        _, created = await crud.get_or_create_user(user.id, user.username, user.first_name)
        welcome_message = await crud.get_welcome_message()
    except Exception as exc:
        logger.warning("Failed to grant access due to DB error: %s", config.sanitize_secrets(str(exc)))
        err_msg = "⚠️ Server abhi thoda busy hai bhai, ek minute baad phir try karo!"
        if reply_target is not None:
            await reply_target.reply_text(err_msg)
        elif chat_id is not None:
            await context.bot.send_message(chat_id=chat_id, text=err_msg)
        return

    tasks = []
    if reply_target is not None:
        tasks.append(reply_target.reply_text(welcome_message))
    elif chat_id is not None:
        tasks.append(context.bot.send_message(chat_id=chat_id, text=welcome_message))

    if created:
        safe_username = html.escape(user.username) if user.username else "N/A"
        tasks.append(
            log_event(
                context.bot,
                f"🆕 <b>New User</b>\n\nUsername: @{safe_username}\nID: <code>{user.id}</code>",
            )
        )
    if tasks:
        await asyncio.gather(*tasks)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if update.message is None or user is None:
        return

    if not await ensure_user_access(update, context, force_membership_refresh=False):
        return

    text = (
        "ℹ️ <b>Madad Chahiye? Yeh Lo Guide!</b>\n\n"
        "/start - Bot start aur membership check karne ke liye\n"
        "/help - Yeh guide dubara dekhne ke liye\n"
        "/admin &lt;message&gt; - Seedha admin ko message bhejne ke liye\n\n"
        "💡 <b>Pro Tip:</b> Koi command likhna zaroori nahi hai! "
        "Tum seedha text, photo, video, voice note, audio, sticker ya file yahan bhej sakte ho — "
        "sab seedha admin team tak pahunch jayega! 🚀"
    )
    if is_admin(user.id):
        text += (
            "\n\n<b>Admin Commands:</b>\n"
            "/users - Total user count\n"
            "/stats - Bot analytics\n"
            "/ban &lt;user_id&gt; - Ban a user\n"
            "/unban &lt;user_id&gt; - Unban a user\n"
            "/message &lt;user_id&gt; &lt;text&gt; - Direct message a user\n"
            "/setwelcome &lt;text&gt; - Update welcome message\n"
            "/all &lt;text&gt; - Broadcast (or reply to media)\n"
            "/maintenance [on|off] - Toggle maintenance mode"
        )

    await update.message.reply_text(text, parse_mode=ParseMode.HTML)
