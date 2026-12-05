"""
Force-join compatibility helpers (delegating to bot.services.membership).

Preserves existing imports (`get_unjoined_chats`, `build_join_keyboard`) while
routing all verification logic through the centralized membership service.
"""

from __future__ import annotations

from telegram import Bot

from bot.services.membership import build_join_keyboard, verify_membership


async def get_unjoined_chats(bot: Bot, user_id: int) -> list[dict]:
    """Return the subset of FORCE_JOIN_CHATS the user has NOT joined (fresh check)."""
    result = await verify_membership(bot, user_id, force_refresh=True)
    return result.unjoined_chats


__all__ = ["get_unjoined_chats", "build_join_keyboard"]
