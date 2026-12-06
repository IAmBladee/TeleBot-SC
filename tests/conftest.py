"""Shared pytest fixtures for isolated async DB, mock Telegram Bot, and test config."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from bot import config
from bot.database import crud, models, session
from bot.services.membership import clear_membership_cache
from bot.services.monitoring import monitor, on_db_failure_hook, on_db_recovery_hook
from bot.utils.antispam import reset_rate_limiter


@pytest_asyncio.fixture
async def db_env(tmp_path, monkeypatch):
    """Initialize a fresh SQLite async database and clean test config for each test."""
    db_file = tmp_path / "test_bot.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    monkeypatch.setenv("BOT_TOKEN", "123456:TEST_TOKEN_ABCDEF1234567890")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("OWNER_ID", "999")
    monkeypatch.setenv("ADMIN_IDS", "999,888")
    monkeypatch.setenv("LOG_GROUP_ID", "-1009999999999")
    monkeypatch.setenv(
        "FORCE_JOIN_CHATS_JSON",
        '[{"chat_id": -100111, "invite_link": "https://t.me/+chanA", "title": "Channel A"}, '
        '{"chat_id": -100222, "invite_link": "https://t.me/+chanB", "title": "Channel B"}]',
    )
    monkeypatch.setenv("BOT_MODE", "polling")
    monkeypatch.setenv("ADMIN_ALERTS_ENABLED", "true")
    monkeypatch.setenv("ADMIN_ALERT_COOLDOWN", "300")
    monkeypatch.setenv("MEMBERSHIP_CACHE_TTL", "60")
    monkeypatch.setenv("LAST_ACTIVE_UPDATE_INTERVAL", "600")
    monkeypatch.setenv("BROADCAST_THROTTLE_SECONDS", "0")
    monkeypatch.setenv("ANTI_SPAM_LIMIT", "10")
    monkeypatch.setenv("ANTI_SPAM_WINDOW", "60")

    config.reload_config()
    crud.clear_crud_caches()
    clear_membership_cache()
    reset_rate_limiter()
    monitor.reset()
    session.reset_db_state()
    session.register_db_monitoring_hooks(on_db_failure_hook, on_db_recovery_hook)

    engine = session.init_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(models.Base.metadata.create_all)

    yield engine

    await session.dispose_engine()
    monitor.set_bot(None)
    monitor.reset()
    crud.clear_crud_caches()
    clear_membership_cache()
    reset_rate_limiter()
    session.reset_db_state()


@pytest.fixture
def fake_bot():
    """Create a realistic AsyncMock Telegram Bot with auto-incrementing message_ids."""
    bot = MagicMock()
    counter = {"id": 1000}

    async def _send_message(chat_id, text, **kwargs):
        counter["id"] += 1
        return SimpleNamespace(message_id=counter["id"], chat_id=chat_id, text=text)

    async def _copy_message(chat_id, from_chat_id, message_id, **kwargs):
        counter["id"] += 1
        return SimpleNamespace(message_id=counter["id"], chat_id=chat_id)

    bot.send_message = AsyncMock(side_effect=_send_message)
    bot.copy_message = AsyncMock(side_effect=_copy_message)
    bot.get_chat_member = AsyncMock()
    bot.approve_chat_join_request = AsyncMock(return_value=True)
    bot.decline_chat_join_request = AsyncMock(return_value=True)
    bot.set_webhook = AsyncMock()
    bot.delete_webhook = AsyncMock()
    return bot


def make_message(
    user_id: int,
    text: str | None = None,
    *,
    message_id: int = 10,
    username: str = "testuser",
    first_name: str = "Test",
    photo=None,
    document=None,
    video=None,
    voice=None,
    audio=None,
    sticker=None,
    reply_to_message=None,
):
    msg = MagicMock()
    msg.message_id = message_id
    msg.chat_id = user_id
    msg.text = text
    msg.photo = photo
    msg.document = document
    msg.video = video
    msg.voice = voice
    msg.audio = audio
    msg.sticker = sticker
    msg.reply_to_message = reply_to_message
    msg.reply_text = AsyncMock(return_value=SimpleNamespace(message_id=message_id + 100))
    return msg


def make_update(
    user_id: int,
    *,
    text: str | None = None,
    username: str = "testuser",
    first_name: str = "Test",
    message=None,
    callback_data: str | None = None,
):
    user = SimpleNamespace(id=user_id, username=username, first_name=first_name, is_bot=False)
    update = MagicMock()
    update.effective_user = user
    update.callback_query = None
    update.message = message

    if callback_data is not None:
        query = MagicMock()
        query.data = callback_data
        query.message = MagicMock()
        query.message.delete = AsyncMock()
        query.answer = AsyncMock()
        query.edit_message_text = AsyncMock()
        query.edit_message_reply_markup = AsyncMock()
        update.callback_query = query
        update.message = None
    elif message is None:
        update.message = make_message(user_id, text=text, username=username, first_name=first_name)

    return update


def make_context(bot, args: list[str] | None = None):
    ctx = MagicMock()
    ctx.bot = bot
    ctx.args = args or []
    ctx.bot_data = {}
    return ctx
