"""
Admin -> User reply system backed by persistent PostgreSQL support mappings.

Purpose
-------
Lets an admin reply natively in Telegram to a forwarded support message (or its
header) and routes the reply back to the exact original user — surviving bot
restarts and Render redeployments.
"""

from __future__ import annotations

import html
import logging

from telegram import Update
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from bot import config
from bot.database import crud
from bot.handlers.decorators import is_admin
from bot.handlers.user_messages import detect_content_type, extract_file_id_and_reference

logger = logging.getLogger(__name__)


async def handle_admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    user = update.effective_user
    if message is None or user is None or message.reply_to_message is None:
        return

    if not is_admin(user.id):
        return

    replied_msg_id = message.reply_to_message.message_id
    try:
        mapping = await crud.get_support_target(user.id, replied_msg_id)
    except Exception as exc:
        logger.warning(
            "Database unavailable looking up support mapping (%s, %s): %s",
            user.id,
            replied_msg_id,
            config.sanitize_secrets(str(exc)),
        )
        await message.reply_text("⚠️ Database temporarily unavailable. Please retry or use /message <user_id> <text>.")
        return

    if mapping is None:
        return  # admin replied to an untracked message — ignore silently

    target_user_id = mapping.user_id

    try:
        await context.bot.copy_message(
            chat_id=target_user_id,
            from_chat_id=message.chat_id,
            message_id=message.message_id,
        )
        await message.reply_text(f"✅ Reply sent to user <code>{target_user_id}</code>.", parse_mode="HTML")

        content_type = detect_content_type(message)
        file_id, content_ref = extract_file_id_and_reference(message, content_type)
        try:
            await crud.log_message(
                sender_id=user.id,
                receiver_id=target_user_id,
                content_type=f"reply:{content_type}",
                content_reference=content_ref,
                file_id=file_id,
                telegram_message_id=message.message_id,
            )
        except Exception:
            logger.debug("Non-fatal error logging admin reply", exc_info=True)

    except Forbidden:
        await message.reply_text(
            f"❌ Could not deliver reply: user <code>{target_user_id}</code> blocked the bot or deactivated their account.",
            parse_mode="HTML",
        )
    except BadRequest as exc:
        await message.reply_text(
            f"❌ Could not deliver reply (unavailable message or chat): <code>{html.escape(str(exc))}</code>",
            parse_mode="HTML",
        )
    except TelegramError as exc:
        await message.reply_text(
            f"❌ Failed to deliver reply: <code>{html.escape(config.sanitize_secrets(str(exc)))}</code>",
            parse_mode="HTML",
        )
