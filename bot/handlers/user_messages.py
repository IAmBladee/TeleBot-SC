"""
User -> Admin communication: /admin command and generic content relay.

Purpose
-------
Forwards text, photos, videos, documents, audio, voice notes, and stickers from
verified, non-banned users to all configured administrators while persisting
reply-routing mappings in PostgreSQL so admin replies survive restarts.
"""

from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timezone

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError
from telegram.ext import ContextTypes

from bot import config
from bot.database import crud
from bot.handlers.decorators import ensure_user_access
from bot.utils.antispam import is_rate_limited
from bot.utils.logging_group import log_event

logger = logging.getLogger(__name__)

CONTENT_TYPE_MAP = {
    "text": "text",
    "photo": "photo",
    "video": "video",
    "voice": "voice",
    "audio": "audio",
    "document": "document",
    "sticker": "sticker",
}


def detect_content_type(message) -> str:
    for attr, label in CONTENT_TYPE_MAP.items():
        if getattr(message, attr, None):
            return label
    return "unknown"


def extract_file_id_and_reference(message, content_type: str) -> tuple[str | None, str | None]:
    """
    Extract Telegram file_id (for media) and minimal metadata reference without
    storing full message bodies unnecessarily.
    """
    if content_type == "text":
        preview = (message.text[:160] + "...") if message.text and len(message.text) > 160 else message.text
        return None, preview
    if content_type == "photo" and message.photo:
        fid = message.photo[-1].file_id
        return fid, fid
    file_obj = getattr(message, content_type, None)
    if file_obj is not None and hasattr(file_obj, "file_id"):
        return file_obj.file_id, file_obj.file_id
    return None, None


async def _relay_to_admins(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    override_text: str | None = None,
) -> None:
    user = update.effective_user
    message = update.message
    if user is None or message is None:
        return

    if not config.ADMIN_IDS:
        await message.reply_text("⚠️ Abhi koi admin configured nahi hai bhai.")
        return

    # Enforce maintenance mode, ban status, and continuous channel membership
    allowed = await ensure_user_access(
        update,
        context,
        force_membership_refresh=False,
        silent_if_banned=True,
    )
    if not allowed:
        return

    try:
        registered = await crud.is_user_registered(user.id)
    except Exception as exc:
        logger.warning("DB unavailable fetching user %s: %s", user.id, config.sanitize_secrets(str(exc)))
        await message.reply_text("⚠️ Server abhi busy hai bhai, thodi der mein phir try karo!")
        return

    if not registered:
        await message.reply_text("Arre bhai, pehle /start dabao aur channel join verify kar lo! 😉")
        return

    if is_rate_limited(user.id):
        await message.reply_text(
            "⚠️ Arre thoda break le bhai! Bahut fast message bhej rahe ho, kuch seconds ruk ke try karo. 😅"
        )
        return

    content_type = "text" if override_text else detect_content_type(message)
    if override_text:
        file_id = None
        content_reference = (
            override_text[:160] + "..." if len(override_text) > 160 else override_text
        )
    else:
        file_id, content_reference = extract_file_id_and_reference(message, content_type)

    now_str = datetime.now(timezone.utc).strftime("%H:%M UTC")
    safe_username = html.escape(user.username) if user.username else "N/A"
    safe_name = html.escape(user.first_name or "User")
    header = (
        "📩 <b>New Support Message</b>\n\n"
        f"👤 Name: {safe_name} (@{safe_username})\n"
        f"🆔 User ID: <code>{user.id}</code>\n"
        f"🕒 Time: {now_str}"
    )

    async def _send_to_admin(admin_id: int) -> list[dict]:
        try:
            header_msg = await context.bot.send_message(
                chat_id=admin_id, text=header, parse_mode=ParseMode.HTML
            )
            if override_text:
                sent = await context.bot.send_message(chat_id=admin_id, text=override_text)
            else:
                sent = await context.bot.copy_message(
                    chat_id=admin_id,
                    from_chat_id=message.chat_id,
                    message_id=message.message_id,
                )
            return [
                {
                    "admin_id": admin_id,
                    "admin_message_id": header_msg.message_id,
                    "user_id": user.id,
                    "user_chat_id": message.chat_id,
                    "user_message_id": message.message_id,
                },
                {
                    "admin_id": admin_id,
                    "admin_message_id": sent.message_id,
                    "user_id": user.id,
                    "user_chat_id": message.chat_id,
                    "user_message_id": message.message_id,
                },
            ]
        except Forbidden:
            logger.warning("Admin %s has not started or blocked the bot.", admin_id)
        except TelegramError as exc:
            logger.warning(
                "Failed to relay support message to admin %s: %s",
                admin_id,
                config.sanitize_secrets(str(exc)),
            )
        return []

    # Deliver to all admins concurrently (and touch_user is zero-DB unless interval elapsed)
    admin_results = await asyncio.gather(*(_send_to_admin(aid) for aid in config.ADMIN_IDS))
    mappings_to_save = [m for batch in admin_results for m in batch]

    if not mappings_to_save:
        await message.reply_text(
            "⚠️ Abhi admin team tak message nahi pahunch pa raha bhai, thodi der baad try karna!"
        )
        return

    async def _persist() -> None:
        try:
            await crud.touch_user(user.id)
            await crud.save_support_mappings_and_log_message(
                mappings_to_save,
                sender_id=user.id,
                receiver_id=0,
                content_type=content_type,
                content_reference=content_reference,
                file_id=file_id,
                telegram_message_id=message.message_id,
            )
        except Exception as exc:
            logger.warning(
                "Failed to persist support mapping/message log for user %s: %s",
                user.id,
                config.sanitize_secrets(str(exc)),
            )

    # Reply to user, persist mapping/log, and notify LOG_GROUP_ID concurrently
    await asyncio.gather(
        message.reply_text("✅ Bhej diya bhai! Tumhara message admin team tak pahunch gaya hai — jaldi reply aayega. 🚀"),
        _persist(),
        log_event(
            context.bot,
            f"📩 <b>Support Request</b>\n\nFrom: @{safe_username} (<code>{user.id}</code>)\n"
            f"Type: {html.escape(content_type)}",
        ),
    )


async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles `/admin <message>`."""
    message = update.message
    if message is None:
        return
    text = message.text.split(None, 1)[1].strip() if message.text and len(message.text.split(None, 1)) > 1 else ""
    if not text:
        await message.reply_text("Aise likho bhai: /admin <tumhara message>\nExample: /admin Hello Admin")
        return
    await _relay_to_admins(update, context, override_text=text)


async def relay_user_content(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Catches any non-command message from a regular (non-admin) user."""
    await _relay_to_admins(update, context)
