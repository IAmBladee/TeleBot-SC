"""
Dedicated private-group event logger.

Purpose
-------
Sends structured, admin-only event notifications (new users, support
messages, broadcasts, bans) to LOG_GROUP_ID. Never exposed to regular users.
"""

from __future__ import annotations

import logging

from telegram import Bot
from telegram.constants import ParseMode

from bot import config

logger = logging.getLogger(__name__)


async def log_event(bot: Bot, text: str) -> None:
    if not config.LOG_GROUP_ID:
        return
    try:
        await bot.send_message(
            chat_id=config.LOG_GROUP_ID,
            text=config.sanitize_secrets(text)[:4000],
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        logger.warning(
            "Failed to deliver log event to LOG_GROUP_ID: %s",
            config.sanitize_secrets(str(exc)),
        )
