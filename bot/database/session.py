"""
Async SQLAlchemy engine/session factory with connection resilience.

Purpose
-------
Single shared async engine with conservative connection pooling tuned for one
small bot instance on Render + Supabase PostgreSQL, plus transient failure
detection, exponential backoff retries, and health checking.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, TimeoutError as SATimeoutError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from bot import config

logger = logging.getLogger(__name__)

T = TypeVar("T")

engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None

# Optional callback hooks set by monitoring service to avoid circular imports
_on_db_failure: Callable[[Exception, str], Awaitable[None]] | None = None
_on_db_recovery: Callable[[], Awaitable[None]] | None = None
_db_currently_down: bool = False


class DatabaseUnavailableError(RuntimeError):
    """Raised when the database cannot be reached after retries."""


def register_db_monitoring_hooks(
    on_failure: Callable[[Exception, str], Awaitable[None]] | None,
    on_recovery: Callable[[], Awaitable[None]] | None,
) -> None:
    global _on_db_failure, _on_db_recovery
    _on_db_failure = on_failure
    _on_db_recovery = on_recovery


def init_engine(database_url: str | None = None) -> AsyncEngine:
    """Create (or replace) the global SQLAlchemy async engine and session factory."""
    global engine, _session_factory

    url = (database_url or config.DATABASE_URL).strip()
    if not url:
        raise RuntimeError("DATABASE_URL is not configured.")

    if url.startswith("sqlite+aiosqlite"):
        engine = create_async_engine(url, pool_pre_ping=True)
    else:
        engine = create_async_engine(
            url,
            pool_size=config.DB_POOL_SIZE,
            max_overflow=config.DB_MAX_OVERFLOW,
            pool_timeout=config.DB_POOL_TIMEOUT,
            pool_pre_ping=True,
            pool_recycle=config.DB_POOL_RECYCLE,
            connect_args={
                "timeout": 10,
                "command_timeout": config.DB_COMMAND_TIMEOUT,
            },
        )

    _session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    return engine


def get_engine() -> AsyncEngine:
    global engine
    if engine is None:
        return init_engine()
    return engine


def async_session() -> AsyncSession:
    """Return a new AsyncSession bound to the active engine."""
    global _session_factory
    if _session_factory is None:
        init_engine()
    assert _session_factory is not None
    return _session_factory()


async def dispose_engine() -> None:
    """Dispose the global SQLAlchemy engine cleanly on shutdown."""
    global engine, _session_factory
    if engine is not None:
        await engine.dispose()
        engine = None
        _session_factory = None


def is_transient_db_error(exc: Exception) -> bool:
    """Identify connection, timeout, and pool exhaustion errors."""
    if isinstance(exc, (OperationalError, InterfaceError, SATimeoutError, asyncio.TimeoutError, TimeoutError, OSError)):
        return True
    if isinstance(exc, DBAPIError):
        if exc.connection_invalidated:
            return True
        msg = str(exc).lower()
        return any(
            token in msg
            for token in (
                "connection",
                "timeout",
                "timed out",
                "pool",
                "closed",
                "reset",
                "refused",
                "broken pipe",
                "too many clients",
            )
        )
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "connection refused",
            "connection was closed",
            "connection reset",
            "timeout",
            "timed out",
            "too many connections",
        )
    )


async def run_with_db_retry(
    fn: Callable[[], Awaitable[T]],
    *,
    max_attempts: int = 3,
    base_delay: float = 0.5,
    operation: str = "database operation",
) -> T:
    """
    Execute an async DB operation with bounded exponential backoff and jitter.
    Notifies monitoring hooks on failure and subsequent recovery.
    """
    global _db_currently_down

    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            result = await fn()
            if _db_currently_down:
                _db_currently_down = False
                if _on_db_recovery is not None:
                    try:
                        await _on_db_recovery()
                    except Exception:
                        logger.debug("DB recovery hook failed", exc_info=True)
            return result
        except Exception as exc:
            last_exc = exc
            if not is_transient_db_error(exc) or attempt >= max_attempts:
                if is_transient_db_error(exc):
                    _db_currently_down = True
                    if _on_db_failure is not None:
                        try:
                            await _on_db_failure(exc, operation)
                        except Exception:
                            logger.debug("DB failure hook failed", exc_info=True)
                raise

            jitter = random.uniform(0.0, 0.25 * base_delay)
            delay = min(10.0, base_delay * (2 ** (attempt - 1)) + jitter)
            logger.warning(
                "Transient DB error during %s (attempt %d/%d): %s; retrying in %.2fs",
                operation,
                attempt,
                max_attempts,
                config.sanitize_secrets(str(exc)),
                delay,
            )
            await asyncio.sleep(delay)

    assert last_exc is not None
    raise last_exc


async def check_db_connection() -> tuple[bool, str | None]:
    """Run a lightweight SELECT 1 check and update DB availability state."""
    global _db_currently_down
    try:
        async def _ping() -> None:
            async with async_session() as session:
                await session.execute(text("SELECT 1"))

        await _ping()
        if _db_currently_down:
            _db_currently_down = False
            if _on_db_recovery is not None:
                try:
                    await _on_db_recovery()
                except Exception:
                    logger.debug("DB recovery hook failed", exc_info=True)
        return True, None
    except Exception as exc:
        _db_currently_down = True
        sanitized = config.sanitize_secrets(str(exc))
        if _on_db_failure is not None:
            try:
                await _on_db_failure(exc, "health check")
            except Exception:
                logger.debug("DB failure hook failed", exc_info=True)
        return False, sanitized


def is_db_down() -> bool:
    return _db_currently_down


def reset_db_state() -> None:
    global _db_currently_down
    _db_currently_down = False
