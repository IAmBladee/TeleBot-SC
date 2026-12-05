"""
Persistent, rate-limit-aware broadcast execution service.

Purpose
-------
Runs confirmed broadcasts asynchronously with controlled concurrency,
RetryAfter handling, per-recipient persistence for restart recovery without
duplicate deliveries, safe cancellation, and failure reporting.
"""

from __future__ import annotations

import asyncio
import html
import logging

from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut

from bot import config
from bot.database import crud
from bot.database.models import BroadcastLog
from bot.services.monitoring import Severity, monitor
from bot.utils.logging_group import log_event

logger = logging.getLogger(__name__)

_active_tasks: dict[int, asyncio.Task] = {}
_cancel_flags: set[int] = set()
_rate_limit_pause_until: float = 0.0
_rate_limit_lock = asyncio.Lock()


def is_broadcast_running(broadcast_id: int) -> bool:
    task = _active_tasks.get(broadcast_id)
    return task is not None and not task.done()


def request_broadcast_cancel(broadcast_id: int) -> None:
    _cancel_flags.add(broadcast_id)


async def stop_broadcast_tasks_on_shutdown() -> None:
    """
    Cancel running asyncio tasks on graceful shutdown while keeping their DB
    status as `in_progress` so they resume cleanly on next startup.
    """
    tasks = [t for t in _active_tasks.values() if not t.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _active_tasks.clear()


async def _respect_global_pause() -> None:
    global _rate_limit_pause_until
    loop = asyncio.get_running_loop()
    now = loop.time()
    if _rate_limit_pause_until > now:
        await asyncio.sleep(_rate_limit_pause_until - now)


async def _set_global_pause(seconds: float) -> None:
    global _rate_limit_pause_until
    async with _rate_limit_lock:
        loop = asyncio.get_running_loop()
        target = loop.time() + seconds
        if target > _rate_limit_pause_until:
            _rate_limit_pause_until = target


async def _send_to_recipient(
    bot: Bot,
    broadcast: BroadcastLog,
    user_id: int,
    *,
    max_retries: int = 3,
) -> tuple[str, str | None]:
    """
    Deliver a single broadcast message with RetryAfter and transient error handling.
    Returns (status, error_message) where status is 'sent' or 'failed'.
    """
    for attempt in range(1, max_retries + 1):
        if broadcast.id in _cancel_flags:
            return "skipped", "cancelled"

        await _respect_global_pause()

        try:
            if broadcast.source_message_id and broadcast.source_chat_id:
                await bot.copy_message(
                    chat_id=user_id,
                    from_chat_id=broadcast.source_chat_id,
                    message_id=broadcast.source_message_id,
                )
            else:
                await bot.send_message(
                    chat_id=user_id,
                    text=broadcast.message_text or "",
                )
            return "sent", None

        except RetryAfter as exc:
            raw_retry = exc.retry_after
            retry_secs = (
                raw_retry.total_seconds()
                if hasattr(raw_retry, "total_seconds")
                else float(raw_retry)
            )
            wait_seconds = retry_secs + 0.5
            await _set_global_pause(wait_seconds)
            await monitor.report(
                Severity.WARNING,
                component="Broadcast Service",
                error_type="broadcast_rate_limit",
                error=f"Telegram RetryAfter {exc.retry_after}s on broadcast #{broadcast.id}",
                title="BROADCAST RATE LIMIT HIT",
                impact="Broadcast delivery paused briefly to respect Telegram rate limits.",
                action=f"Sleeping {wait_seconds:.1f}s and retrying eligible deliveries.",
                extra_fields={"Broadcast ID": broadcast.id},
                deduplicate_while_active=False,
            )
            if attempt >= max_retries:
                return "failed", f"RetryAfter exceeded ({exc.retry_after}s)"
            await asyncio.sleep(wait_seconds)

        except Forbidden as exc:
            # User blocked the bot or account deactivated — permanent failure
            return "failed", f"Forbidden: {exc}"

        except BadRequest as exc:
            # Chat not found, deleted source message, etc.
            return "failed", f"BadRequest: {exc}"

        except (TimedOut, NetworkError) as exc:
            if attempt >= max_retries:
                return "failed", f"Network timeout: {exc}"
            await asyncio.sleep(1.0 * attempt)

        except TelegramError as exc:
            return "failed", f"TelegramError: {exc}"

    return "failed", "Max retries exceeded"


async def run_broadcast(bot: Bot, broadcast_id: int) -> BroadcastLog | None:
    """
    Execute (or resume) a broadcast job to completion or cancellation.
    Safe against duplicate deliveries on restart.
    """
    broadcast = await crud.get_broadcast(broadcast_id)
    if broadcast is None:
        return None
    if broadcast.status in ("completed", "cancelled", "failed"):
        return broadcast

    try:
        pending_user_ids = await crud.get_pending_broadcast_user_ids(broadcast_id)
        semaphore = asyncio.Semaphore(config.BROADCAST_CONCURRENCY)
        error_reasons: list[str] = []

        async def _worker(uid: int) -> None:
            if broadcast_id in _cancel_flags:
                return
            async with semaphore:
                if broadcast_id in _cancel_flags:
                    return
                status, err = await _send_to_recipient(bot, broadcast, uid)
                if status == "skipped":
                    return
                await crud.mark_broadcast_delivery(
                    broadcast_id,
                    uid,
                    status,
                    error=err,
                )
                if err and len(error_reasons) < 5:
                    error_reasons.append(err)
                if config.BROADCAST_THROTTLE_SECONDS > 0:
                    await asyncio.sleep(config.BROADCAST_THROTTLE_SECONDS)

        # Process in bounded batches so cancellation checks happen promptly
        batch_size = max(config.BROADCAST_CONCURRENCY * 4, 20)
        for idx in range(0, len(pending_user_ids), batch_size):
            if broadcast_id in _cancel_flags:
                break
            # Check DB cancellation flag periodically too
            latest = await crud.get_broadcast(broadcast_id)
            if latest is None or latest.status == "cancelled":
                _cancel_flags.add(broadcast_id)
                break

            batch = pending_user_ids[idx : idx + batch_size]
            await asyncio.gather(*(_worker(uid) for uid in batch))

        was_cancelled = broadcast_id in _cancel_flags
        summary = "; ".join(dict.fromkeys(error_reasons))[:500] if error_reasons else None
        final_status = "cancelled" if was_cancelled else "completed"
        final_broadcast = await crud.finalize_broadcast(
            broadcast_id,
            status=final_status,
            error_summary=summary,
        )

        if final_broadcast is not None:
            total = final_broadcast.total_users
            success = final_broadcast.success_count
            failed = final_broadcast.failed_count

            if failed > 0:
                await monitor.report(
                    Severity.WARNING,
                    component="Broadcast Service",
                    error_type="broadcast_partial_failure",
                    error=summary or f"{failed} delivery failures",
                    title="BROADCAST DELIVERY FAILURE",
                    impact=f"{failed} of {total} broadcast messages failed to deliver.",
                    action="Check failed count; blocked/unreachable users were skipped.",
                    extra_fields={
                        "Broadcast ID": broadcast_id,
                        "Total recipients": total,
                        "Successful": success,
                        "Failed": failed,
                    },
                    deduplicate_while_active=False,
                )

            status_label = "Cancelled" if final_broadcast.status == "cancelled" else "Complete"
            report_text = (
                f"📢 <b>Broadcast #{broadcast_id} {status_label}</b>\n\n"
                f"Recipients: {total}\n"
                f"Success: {success}\n"
                f"Failed: {failed}"
            )
            if summary:
                report_text += f"\nSample errors: <code>{html.escape(summary[:200])}</code>"

            await log_event(bot, report_text)
            if final_broadcast.admin_id:
                try:
                    await bot.send_message(
                        chat_id=final_broadcast.admin_id,
                        text=report_text,
                        parse_mode=ParseMode.HTML,
                    )
                except TelegramError as exc:
                    logger.warning(
                        "Failed to send broadcast completion message to admin %s: %s",
                        final_broadcast.admin_id,
                        config.sanitize_secrets(str(exc)),
                    )

        return final_broadcast

    except asyncio.CancelledError:
        logger.info("Broadcast #%d paused due to application shutdown", broadcast_id)
        raise
    except Exception as exc:
        logger.exception("Broadcast #%d failed unexpectedly", broadcast_id)
        await monitor.report(
            Severity.CRITICAL,
            component="Broadcast Service",
            error_type="broadcast_crash",
            error=exc,
            title="BROADCAST EXECUTION FAILED",
            impact=f"Broadcast #{broadcast_id} terminated unexpectedly.",
            action="Inspect logs; eligible pending recipients remain saved for inspection.",
            extra_fields={"Broadcast ID": broadcast_id},
        )
        await crud.finalize_broadcast(
            broadcast_id,
            status="failed",
            error_summary=config.sanitize_secrets(str(exc))[:500],
        )
        return None
    finally:
        _cancel_flags.discard(broadcast_id)
        _active_tasks.pop(broadcast_id, None)


def spawn_broadcast_task(bot: Bot, broadcast_id: int) -> asyncio.Task:
    existing = _active_tasks.get(broadcast_id)
    if existing is not None and not existing.done():
        return existing
    task = asyncio.create_task(run_broadcast(bot, broadcast_id), name=f"broadcast-{broadcast_id}")
    _active_tasks[broadcast_id] = task
    return task


async def resume_pending_broadcasts(bot: Bot) -> int:
    """Resume any broadcasts left `in_progress` by an unexpected restart."""
    resumable = await crud.get_resumable_broadcasts()
    resumed = 0
    for broadcast in resumable:
        if not is_broadcast_running(broadcast.id):
            logger.info("Resuming interrupted broadcast #%d", broadcast.id)
            spawn_broadcast_task(bot, broadcast.id)
            resumed += 1
    if resumed:
        await monitor.notify_info(
            "INTERRUPTED BROADCASTS RESUMED",
            component="Broadcast Service",
            details=f"Resumed {resumed} in-progress broadcast(s) after startup.",
            action="Continuing delivery only to remaining pending recipients.",
        )
    return resumed
