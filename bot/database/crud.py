"""
Repository layer (CRUD helpers).

Purpose
-------
All database access goes through these functions — handlers and services
never touch SQLAlchemy sessions directly.

Optimizations
-------------
- Atomic upserts for users and membership records (avoiding duplicate rows).
- Throttled `touch_user` updates so `last_active_at` is written at most once
  per `LAST_ACTIVE_UPDATE_INTERVAL` (default 10 minutes) instead of every message.
- Configurable message/mapping retention cleanup (`MESSAGE_RETENTION_DAYS`).
- Persistent broadcast state + per-recipient delivery rows for restart recovery.
- Transient DB connection retry wrapper via `run_with_db_retry`.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from bot import config
from bot.database.models import (
    BroadcastDelivery,
    BroadcastLog,
    IncidentState,
    Message,
    Settings,
    SupportMapping,
    User,
    UserMembership,
)
from bot.database.session import async_session, get_engine, run_with_db_retry


def _is_sqlite() -> bool:
    return get_engine().dialect.name == "sqlite"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def normalize_chat_id(chat_id: int | str) -> str:
    return str(chat_id).strip()


# Short-lived write-through caches for single-instance speed optimization
_SETTINGS_CACHE_TTL = 60.0
_USER_CACHE_TTL = 60.0
_settings_cache: dict | None = None
_user_state_cache: dict[int, tuple[bool, bool, float]] = {}  # user_id -> (exists, is_banned, ts)
_last_touched_cache: dict[int, float] = {}


def clear_crud_caches() -> None:
    global _settings_cache
    _settings_cache = None
    _user_state_cache.clear()
    _last_touched_cache.clear()


def _set_user_cache(telegram_id: int, exists: bool, banned: bool) -> None:
    if len(_user_state_cache) > 10000:
        _user_state_cache.clear()
    _user_state_cache[telegram_id] = (exists, banned, time.monotonic())


# ---------------------------------------------------------------------------
# Users
# ---------------------------------------------------------------------------


async def get_or_create_user(
    telegram_id: int, username: str | None, first_name: str | None
) -> tuple[User, bool]:
    """Atomically upsert a user by telegram_id. Returns (user, created)."""

    async def _op() -> tuple[User, bool]:
        now = _now_utc()
        async with async_session() as session:
            existing = (
                await session.execute(select(User).where(User.telegram_id == telegram_id))
            ).scalar_one_or_none()

            if existing is None:
                insert_fn = sqlite_insert if _is_sqlite() else pg_insert
                stmt = (
                    insert_fn(User)
                    .values(
                        telegram_id=telegram_id,
                        username=username,
                        first_name=first_name,
                        joined_at=now,
                        last_active_at=now,
                        is_banned=False,
                        is_admin=telegram_id in config.ADMIN_IDS,
                    )
                    .on_conflict_do_update(
                        index_elements=["telegram_id"],
                        set_={
                            "username": username,
                            "first_name": first_name,
                            "last_active_at": now,
                        },
                    )
                )
                await session.execute(stmt)
                await session.commit()
                user = (
                    await session.execute(select(User).where(User.telegram_id == telegram_id))
                ).scalar_one()
                _set_user_cache(telegram_id, True, bool(user.is_banned))
                _last_touched_cache[telegram_id] = time.monotonic()
                return user, True

            changed = False
            if existing.username != username:
                existing.username = username
                changed = True
            if existing.first_name != first_name:
                existing.first_name = first_name
                changed = True
            interval = timedelta(seconds=config.LAST_ACTIVE_UPDATE_INTERVAL)
            last_active = existing.last_active_at
            if last_active is None:
                existing.last_active_at = now
                changed = True
            else:
                if last_active.tzinfo is None:
                    last_active = last_active.replace(tzinfo=timezone.utc)
                if now - last_active >= interval:
                    existing.last_active_at = now
                    changed = True

            if changed:
                await session.commit()
                await session.refresh(existing)
            _set_user_cache(telegram_id, True, bool(existing.is_banned))
            _last_touched_cache[telegram_id] = time.monotonic()
            return existing, False

    return await run_with_db_retry(_op, operation="get_or_create_user")


async def touch_user(telegram_id: int) -> None:
    """Update last_active_at only if the configured interval has elapsed."""
    now_mono = time.monotonic()
    last_mono = _last_touched_cache.get(telegram_id)
    if last_mono is not None and (now_mono - last_mono) < config.LAST_ACTIVE_UPDATE_INTERVAL:
        return

    async def _op() -> None:
        now = _now_utc()
        cutoff = now - timedelta(seconds=config.LAST_ACTIVE_UPDATE_INTERVAL)
        async with async_session() as session:
            stmt = (
                update(User)
                .where(
                    User.telegram_id == telegram_id,
                    or_(User.last_active_at.is_(None), User.last_active_at <= cutoff),
                )
                .values(last_active_at=now)
            )
            await session.execute(stmt)
            await session.commit()
        _last_touched_cache[telegram_id] = time.monotonic()

    await run_with_db_retry(_op, operation="touch_user")


async def get_user(telegram_id: int) -> User | None:
    async def _op() -> User | None:
        async with async_session() as session:
            result = await session.execute(select(User).where(User.telegram_id == telegram_id))
            user = result.scalar_one_or_none()
            _set_user_cache(telegram_id, user is not None, bool(user and user.is_banned))
            return user

    return await run_with_db_retry(_op, operation="get_user")


async def is_user_registered(telegram_id: int) -> bool:
    cached = _user_state_cache.get(telegram_id)
    if cached is not None and (time.monotonic() - cached[2]) < _USER_CACHE_TTL and cached[0]:
        return True
    return (await get_user(telegram_id)) is not None


async def ban_user(telegram_id: int) -> bool:
    async def _op() -> bool:
        async with async_session() as session:
            result = await session.execute(select(User).where(User.telegram_id == telegram_id))
            user = result.scalar_one_or_none()
            if not user:
                return False
            user.is_banned = True
            await session.commit()
            _set_user_cache(telegram_id, True, True)
            return True

    return await run_with_db_retry(_op, operation="ban_user")


async def unban_user(telegram_id: int) -> bool:
    async def _op() -> bool:
        async with async_session() as session:
            result = await session.execute(select(User).where(User.telegram_id == telegram_id))
            user = result.scalar_one_or_none()
            if not user:
                return False
            user.is_banned = False
            await session.commit()
            _set_user_cache(telegram_id, True, False)
            return True

    return await run_with_db_retry(_op, operation="unban_user")


async def is_banned(telegram_id: int) -> bool:
    cached = _user_state_cache.get(telegram_id)
    if cached is not None and (time.monotonic() - cached[2]) < _USER_CACHE_TTL:
        return cached[1]
    user = await get_user(telegram_id)
    return bool(user and user.is_banned)


async def get_all_active_user_ids() -> list[int]:
    """Return all non-banned user Telegram IDs."""

    async def _op() -> list[int]:
        async with async_session() as session:
            result = await session.execute(
                select(User.telegram_id).where(User.is_banned.is_(False)).order_by(User.id.asc())
            )
            return [row[0] for row in result.all()]

    return await run_with_db_retry(_op, operation="get_all_active_user_ids")


async def get_stats() -> dict:
    async def _op() -> dict:
        async with async_session() as session:
            now = _now_utc()
            today_start = now - timedelta(hours=24)
            week_start = now - timedelta(days=7)

            user_row = (
                await session.execute(
                    select(
                        func.count().label("total_users"),
                        func.coalesce(
                            func.sum(case((User.last_active_at >= today_start, 1), else_=0)), 0
                        ).label("active_today"),
                        func.coalesce(
                            func.sum(case((User.last_active_at >= week_start, 1), else_=0)), 0
                        ).label("active_week"),
                        func.coalesce(
                            func.sum(case((User.is_banned.is_(True), 1), else_=0)), 0
                        ).label("banned_users"),
                    ).select_from(User)
                )
            ).one()
            total_messages = (await session.execute(select(func.count()).select_from(Message))).scalar_one()
            total_broadcasts = (
                await session.execute(select(func.count()).select_from(BroadcastLog))
            ).scalar_one()

            return {
                "total_users": int(user_row.total_users or 0),
                "active_today": int(user_row.active_today or 0),
                "active_week": int(user_row.active_week or 0),
                "banned_users": int(user_row.banned_users or 0),
                "total_messages": int(total_messages or 0),
                "total_broadcasts": int(total_broadcasts or 0),
            }

    return await run_with_db_retry(_op, operation="get_stats")


# ---------------------------------------------------------------------------
# Memberships
# ---------------------------------------------------------------------------


async def upsert_user_membership(
    user_id: int,
    chat_id: int | str,
    status: str,
    is_member: bool,
    *,
    verified_at: datetime | None = None,
    changed: bool = False,
) -> None:
    """Persist or update a user's membership status for a mandatory chat."""

    async def _op() -> None:
        now = verified_at or _now_utc()
        chat_key = normalize_chat_id(chat_id)
        async with async_session() as session:
            existing = (
                await session.execute(
                    select(UserMembership).where(
                        UserMembership.user_id == user_id,
                        UserMembership.chat_id == chat_key,
                    )
                )
            ).scalar_one_or_none()

            if existing is None:
                insert_fn = sqlite_insert if _is_sqlite() else pg_insert
                stmt = (
                    insert_fn(UserMembership)
                    .values(
                        user_id=user_id,
                        chat_id=chat_key,
                        status=status,
                        is_member=is_member,
                        last_verified_at=now if verified_at is not None else None,
                        last_changed_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=["user_id", "chat_id"],
                        set_={
                            "status": status,
                            "is_member": is_member,
                            "last_verified_at": now if verified_at is not None else UserMembership.last_verified_at,
                            "last_changed_at": now,
                        },
                    )
                )
                await session.execute(stmt)
            else:
                status_changed = existing.status != status or existing.is_member != is_member
                existing.status = status
                existing.is_member = is_member
                if verified_at is not None:
                    existing.last_verified_at = verified_at
                if changed or status_changed:
                    existing.last_changed_at = now
            await session.commit()

    await run_with_db_retry(_op, operation="upsert_user_membership")


async def upsert_user_memberships_batch(items: list[dict]) -> None:
    """Persist multiple membership updates in a single DB session/transaction."""
    if not items:
        return

    async def _op() -> None:
        insert_fn = sqlite_insert if _is_sqlite() else pg_insert
        async with async_session() as session:
            for item in items:
                now = item.get("verified_at") or _now_utc()
                chat_key = normalize_chat_id(item["chat_id"])
                user_id = item["user_id"]
                status = item["status"]
                is_member = item["is_member"]
                existing = (
                    await session.execute(
                        select(UserMembership).where(
                            UserMembership.user_id == user_id,
                            UserMembership.chat_id == chat_key,
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    stmt = (
                        insert_fn(UserMembership)
                        .values(
                            user_id=user_id,
                            chat_id=chat_key,
                            status=status,
                            is_member=is_member,
                            last_verified_at=now if item.get("verified_at") is not None else None,
                            last_changed_at=now,
                        )
                        .on_conflict_do_update(
                            index_elements=["user_id", "chat_id"],
                            set_={
                                "status": status,
                                "is_member": is_member,
                                "last_verified_at": now if item.get("verified_at") is not None else UserMembership.last_verified_at,
                                "last_changed_at": now,
                            },
                        )
                    )
                    await session.execute(stmt)
                else:
                    status_changed = existing.status != status or existing.is_member != is_member
                    existing.status = status
                    existing.is_member = is_member
                    if item.get("verified_at") is not None:
                        existing.last_verified_at = item["verified_at"]
                    if item.get("changed") or status_changed:
                        existing.last_changed_at = now
            await session.commit()

    await run_with_db_retry(_op, operation="upsert_user_memberships_batch")


async def get_user_membership_map(user_id: int) -> dict[str, UserMembership]:
    """Return {normalized_chat_id: UserMembership} for a given user."""

    async def _op() -> dict[str, UserMembership]:
        async with async_session() as session:
            result = await session.execute(
                select(UserMembership).where(UserMembership.user_id == user_id)
            )
            return {row.chat_id: row for row in result.scalars().all()}

    return await run_with_db_retry(_op, operation="get_user_membership_map")


# ---------------------------------------------------------------------------
# Messages & Support Mappings
# ---------------------------------------------------------------------------


async def log_message(
    sender_id: int,
    receiver_id: int,
    content_type: str,
    content_reference: str | None = None,
    *,
    file_id: str | None = None,
    telegram_message_id: int | None = None,
) -> None:
    async def _op() -> None:
        async with async_session() as session:
            session.add(
                Message(
                    sender_id=sender_id,
                    receiver_id=receiver_id,
                    content_type=content_type,
                    content_reference=content_reference,
                    file_id=file_id,
                    telegram_message_id=telegram_message_id,
                )
            )
            await session.commit()

    await run_with_db_retry(_op, operation="log_message")


async def save_support_mappings(
    mappings: list[dict],
) -> None:
    """Persist [(admin_id, admin_message_id) -> user] reply routing rows."""
    if not mappings:
        return

    async def _op() -> None:
        now = _now_utc()
        insert_fn = sqlite_insert if _is_sqlite() else pg_insert
        async with async_session() as session:
            for item in mappings:
                stmt = (
                    insert_fn(SupportMapping)
                    .values(
                        admin_id=item["admin_id"],
                        admin_message_id=item["admin_message_id"],
                        user_id=item["user_id"],
                        user_chat_id=item["user_chat_id"],
                        user_message_id=item.get("user_message_id"),
                        created_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=["admin_id", "admin_message_id"],
                        set_={
                            "user_id": item["user_id"],
                            "user_chat_id": item["user_chat_id"],
                            "user_message_id": item.get("user_message_id"),
                        },
                    )
                )
                await session.execute(stmt)
            await session.commit()

    await run_with_db_retry(_op, operation="save_support_mappings")


async def save_support_mappings_and_log_message(
    mappings: list[dict],
    *,
    sender_id: int,
    receiver_id: int,
    content_type: str,
    content_reference: str | None = None,
    file_id: str | None = None,
    telegram_message_id: int | None = None,
) -> None:
    """Persist support reply mappings and message log in a single DB transaction."""

    async def _op() -> None:
        now = _now_utc()
        insert_fn = sqlite_insert if _is_sqlite() else pg_insert
        async with async_session() as session:
            for item in mappings:
                stmt = (
                    insert_fn(SupportMapping)
                    .values(
                        admin_id=item["admin_id"],
                        admin_message_id=item["admin_message_id"],
                        user_id=item["user_id"],
                        user_chat_id=item["user_chat_id"],
                        user_message_id=item.get("user_message_id"),
                        created_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=["admin_id", "admin_message_id"],
                        set_={
                            "user_id": item["user_id"],
                            "user_chat_id": item["user_chat_id"],
                            "user_message_id": item.get("user_message_id"),
                        },
                    )
                )
                await session.execute(stmt)
            session.add(
                Message(
                    sender_id=sender_id,
                    receiver_id=receiver_id,
                    content_type=content_type,
                    content_reference=content_reference,
                    file_id=file_id,
                    telegram_message_id=telegram_message_id,
                )
            )
            await session.commit()

    await run_with_db_retry(_op, operation="save_support_mappings_and_log_message")


async def get_support_target(admin_id: int, admin_message_id: int) -> SupportMapping | None:
    async def _op() -> SupportMapping | None:
        async with async_session() as session:
            result = await session.execute(
                select(SupportMapping).where(
                    SupportMapping.admin_id == admin_id,
                    SupportMapping.admin_message_id == admin_message_id,
                )
            )
            return result.scalar_one_or_none()

    return await run_with_db_retry(_op, operation="get_support_target")


async def cleanup_old_messages(retention_days: int | None = None) -> int:
    """Delete message logs older than retention_days. Returns deleted row count."""
    days = retention_days if retention_days is not None else config.MESSAGE_RETENTION_DAYS
    cutoff = _now_utc() - timedelta(days=days)

    async def _op() -> int:
        async with async_session() as session:
            res = await session.execute(delete(Message).where(Message.created_at < cutoff))
            await session.commit()
            return int(res.rowcount or 0)

    return await run_with_db_retry(_op, operation="cleanup_old_messages")


async def cleanup_old_support_mappings(retention_days: int | None = None) -> int:
    """Delete support mappings older than retention_days (default max(retention, 90))."""
    days = retention_days if retention_days is not None else max(config.MESSAGE_RETENTION_DAYS, 90)
    cutoff = _now_utc() - timedelta(days=days)

    async def _op() -> int:
        async with async_session() as session:
            res = await session.execute(
                delete(SupportMapping).where(SupportMapping.created_at < cutoff)
            )
            await session.commit()
            return int(res.rowcount or 0)

    return await run_with_db_retry(_op, operation="cleanup_old_support_mappings")


# ---------------------------------------------------------------------------
# Settings (Welcome Message & Maintenance Mode)
# ---------------------------------------------------------------------------


async def _ensure_settings_row(session) -> Settings:
    settings = (await session.execute(select(Settings).order_by(Settings.id.asc()).limit(1))).scalar_one_or_none()
    if settings is None:
        settings = Settings(
            welcome_message=config.DEFAULT_WELCOME_MESSAGE,
            maintenance_mode=False,
            maintenance_message=None,
        )
        session.add(settings)
        await session.flush()
    return settings


def _update_settings_cache(settings: Settings) -> dict:
    global _settings_cache
    _settings_cache = {
        "welcome_message": settings.welcome_message,
        "maintenance_mode": bool(settings.maintenance_mode),
        "maintenance_message": settings.maintenance_message or config.DEFAULT_MAINTENANCE_MESSAGE,
        "ts": time.monotonic(),
    }
    return _settings_cache


async def _get_cached_settings() -> dict:
    if _settings_cache is not None and (time.monotonic() - _settings_cache["ts"]) < _SETTINGS_CACHE_TTL:
        return _settings_cache

    async def _op() -> dict:
        async with async_session() as session:
            settings = await _ensure_settings_row(session)
            await session.commit()
            return _update_settings_cache(settings)

    return await run_with_db_retry(_op, operation="get_settings")


async def get_welcome_message() -> str:
    data = await _get_cached_settings()
    return data["welcome_message"]


async def set_welcome_message(new_message: str) -> None:
    async def _op() -> None:
        async with async_session() as session:
            settings = await _ensure_settings_row(session)
            settings.welcome_message = new_message
            await session.commit()
            _update_settings_cache(settings)

    await run_with_db_retry(_op, operation="set_welcome_message")


async def is_maintenance_mode() -> bool:
    data = await _get_cached_settings()
    return bool(data["maintenance_mode"])


async def set_maintenance_mode(enabled: bool, message: str | None = None) -> None:
    async def _op() -> None:
        async with async_session() as session:
            settings = await _ensure_settings_row(session)
            settings.maintenance_mode = enabled
            if message is not None:
                settings.maintenance_message = message
            await session.commit()
            _update_settings_cache(settings)

    await run_with_db_retry(_op, operation="set_maintenance_mode")


async def get_maintenance_status() -> tuple[bool, str]:
    data = await _get_cached_settings()
    return bool(data["maintenance_mode"]), data["maintenance_message"]


# ---------------------------------------------------------------------------
# Broadcasts
# ---------------------------------------------------------------------------


async def create_pending_broadcast(
    admin_id: int,
    user_ids: list[int],
    *,
    message_text: str | None = None,
    source_chat_id: int | None = None,
    source_message_id: int | None = None,
) -> BroadcastLog:
    """Create a pending broadcast with per-recipient delivery rows."""

    async def _op() -> BroadcastLog:
        now = _now_utc()
        async with async_session() as session:
            # Deduplicate while preserving order
            unique_ids = list(dict.fromkeys(user_ids))
            broadcast = BroadcastLog(
                admin_id=admin_id,
                status="pending",
                message_text=message_text,
                source_chat_id=source_chat_id,
                source_message_id=source_message_id,
                total_users=len(unique_ids),
                success_count=0,
                failed_count=0,
                created_at=now,
                updated_at=now,
            )
            session.add(broadcast)
            await session.flush()

            if unique_ids:
                session.add_all(
                    [
                        BroadcastDelivery(
                            broadcast_id=broadcast.id,
                            user_id=uid,
                            status="pending",
                            attempts=0,
                            updated_at=now,
                        )
                        for uid in unique_ids
                    ]
                )
            await session.commit()
            await session.refresh(broadcast)
            return broadcast

    return await run_with_db_retry(_op, operation="create_pending_broadcast")


async def get_broadcast(broadcast_id: int) -> BroadcastLog | None:
    async def _op() -> BroadcastLog | None:
        async with async_session() as session:
            result = await session.execute(
                select(BroadcastLog).where(BroadcastLog.id == broadcast_id)
            )
            return result.scalar_one_or_none()

    return await run_with_db_retry(_op, operation="get_broadcast")


async def start_broadcast_job(broadcast_id: int) -> BroadcastLog | None:
    """Transition a pending broadcast to in_progress atomically."""

    async def _op() -> BroadcastLog | None:
        now = _now_utc()
        async with async_session() as session:
            broadcast = (
                await session.execute(select(BroadcastLog).where(BroadcastLog.id == broadcast_id))
            ).scalar_one_or_none()
            if broadcast is None or broadcast.status != "pending":
                return None
            broadcast.status = "in_progress"
            broadcast.started_at = now
            broadcast.updated_at = now
            await session.commit()
            await session.refresh(broadcast)
            return broadcast

    return await run_with_db_retry(_op, operation="start_broadcast_job")


async def cancel_broadcast(broadcast_id: int) -> bool:
    """Cancel a pending or in-progress broadcast."""

    async def _op() -> bool:
        now = _now_utc()
        async with async_session() as session:
            broadcast = (
                await session.execute(select(BroadcastLog).where(BroadcastLog.id == broadcast_id))
            ).scalar_one_or_none()
            if broadcast is None or broadcast.status in ("completed", "cancelled", "failed"):
                return False
            broadcast.status = "cancelled"
            broadcast.completed_at = now
            broadcast.updated_at = now
            await session.commit()
            return True

    return await run_with_db_retry(_op, operation="cancel_broadcast")


async def get_pending_broadcast_user_ids(broadcast_id: int) -> list[int]:
    async def _op() -> list[int]:
        async with async_session() as session:
            result = await session.execute(
                select(BroadcastDelivery.user_id)
                .where(
                    BroadcastDelivery.broadcast_id == broadcast_id,
                    BroadcastDelivery.status == "pending",
                )
                .order_by(BroadcastDelivery.id.asc())
            )
            return [row[0] for row in result.all()]

    return await run_with_db_retry(_op, operation="get_pending_broadcast_user_ids")


async def mark_broadcast_delivery(
    broadcast_id: int,
    user_id: int,
    status: str,
    *,
    error: str | None = None,
) -> None:
    """Update a single recipient's delivery status and increment broadcast counters atomically."""

    async def _op() -> None:
        now = _now_utc()
        async with async_session() as session:
            delivery = (
                await session.execute(
                    select(BroadcastDelivery).where(
                        BroadcastDelivery.broadcast_id == broadcast_id,
                        BroadcastDelivery.user_id == user_id,
                    )
                )
            ).scalar_one_or_none()
            if delivery is None or delivery.status != "pending":
                return

            delivery.status = status
            delivery.attempts = (delivery.attempts or 0) + 1
            delivery.last_error = error[:250] if error else None
            delivery.updated_at = now

            if status == "sent":
                await session.execute(
                    update(BroadcastLog)
                    .where(BroadcastLog.id == broadcast_id)
                    .values(
                        success_count=BroadcastLog.success_count + 1,
                        updated_at=now,
                    )
                )
            elif status == "failed":
                await session.execute(
                    update(BroadcastLog)
                    .where(BroadcastLog.id == broadcast_id)
                    .values(
                        failed_count=BroadcastLog.failed_count + 1,
                        updated_at=now,
                    )
                )
            await session.commit()

    await run_with_db_retry(_op, operation="mark_broadcast_delivery")


async def finalize_broadcast(
    broadcast_id: int,
    status: str = "completed",
    error_summary: str | None = None,
) -> BroadcastLog | None:
    async def _op() -> BroadcastLog | None:
        now = _now_utc()
        async with async_session() as session:
            broadcast = (
                await session.execute(select(BroadcastLog).where(BroadcastLog.id == broadcast_id))
            ).scalar_one_or_none()
            if broadcast is None:
                return None
            # Keep cancelled status if already cancelled mid-flight
            if broadcast.status != "cancelled":
                broadcast.status = status
            broadcast.completed_at = now
            broadcast.updated_at = now
            if error_summary:
                broadcast.error_summary = error_summary
            await session.commit()
            await session.refresh(broadcast)
            return broadcast

    return await run_with_db_retry(_op, operation="finalize_broadcast")


async def get_resumable_broadcasts() -> list[BroadcastLog]:
    """Return broadcasts that were in_progress when the process exited."""

    async def _op() -> list[BroadcastLog]:
        async with async_session() as session:
            result = await session.execute(
                select(BroadcastLog)
                .where(BroadcastLog.status == "in_progress")
                .order_by(BroadcastLog.id.asc())
            )
            return list(result.scalars().all())

    return await run_with_db_retry(_op, operation="get_resumable_broadcasts")


async def log_broadcast(total: int, success: int, failed: int, admin_id: int | None = None) -> None:
    """Backward-compatible helper to insert a completed BroadcastLog entry."""

    async def _op() -> None:
        now = _now_utc()
        async with async_session() as session:
            session.add(
                BroadcastLog(
                    admin_id=admin_id,
                    status="completed",
                    total_users=total,
                    success_count=success,
                    failed_count=failed,
                    started_at=now,
                    completed_at=now,
                    updated_at=now,
                )
            )
            await session.commit()

    await run_with_db_retry(_op, operation="log_broadcast")


# ---------------------------------------------------------------------------
# Incident State (Alert Deduplication)
# ---------------------------------------------------------------------------


async def upsert_incident(
    incident_key: str,
    severity: str,
    component: str,
    error_type: str,
    message: str,
    *,
    notified: bool = False,
) -> None:
    async def _op() -> None:
        now = _now_utc()
        async with async_session() as session:
            existing = (
                await session.execute(
                    select(IncidentState).where(IncidentState.incident_key == incident_key)
                )
            ).scalar_one_or_none()
            if existing is None:
                session.add(
                    IncidentState(
                        incident_key=incident_key,
                        severity=severity,
                        component=component,
                        error_type=error_type,
                        occurrence_count=1,
                        is_active=True,
                        last_message=message[:1000],
                        first_seen_at=now,
                        last_seen_at=now,
                        last_notified_at=now if notified else None,
                    )
                )
            else:
                if not existing.is_active:
                    existing.first_seen_at = now
                    existing.occurrence_count = 1
                    existing.resolved_at = None
                else:
                    existing.occurrence_count += 1
                existing.is_active = True
                existing.severity = severity
                existing.last_message = message[:1000]
                existing.last_seen_at = now
                if notified:
                    existing.last_notified_at = now
            await session.commit()

    await run_with_db_retry(_op, max_attempts=1, operation="upsert_incident")


async def resolve_incident(incident_key: str) -> None:
    async def _op() -> None:
        now = _now_utc()
        async with async_session() as session:
            await session.execute(
                update(IncidentState)
                .where(IncidentState.incident_key == incident_key, IncidentState.is_active.is_(True))
                .values(is_active=False, resolved_at=now)
            )
            await session.commit()

    await run_with_db_retry(_op, max_attempts=1, operation="resolve_incident")
