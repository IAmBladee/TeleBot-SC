"""
Application entrypoint.

Purpose
-------
Wires handlers, initializes database and monitoring, starts either:
- Webhook mode + HTTP health server (recommended for Render Web Service), OR
- Polling mode (+ optional HTTP health server for local/Render),
and handles graceful startup, recovery, and shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal

from aiohttp import web
from telegram import Update
from telegram.error import NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    ChatMemberHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from bot import config
from bot.database import crud, session
from bot.handlers import admin_commands, admin_reply, start, user_messages
from bot.services.broadcast import resume_pending_broadcasts, stop_broadcast_tasks_on_shutdown
from bot.services.membership import handle_chat_join_request, handle_chat_member_update
from bot.services.monitoring import (
    Severity,
    monitor,
    on_db_failure_hook,
    on_db_recovery_hook,
)
from bot.web import create_web_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

ALLOWED_UPDATES = [
    Update.MESSAGE,
    Update.CALLBACK_QUERY,
    Update.CHAT_MEMBER,
    Update.CHAT_JOIN_REQUEST,
]


async def error_handler(update: object, context) -> None:
    err = getattr(context, "error", None)
    if err is None:
        return

    if isinstance(err, (TimedOut, NetworkError, RetryAfter)):
        await monitor.report(
            Severity.WARNING,
            component="Telegram API",
            error_type="telegram_network_error",
            error=err,
            title="TELEGRAM API TEMPORARY ERROR",
            impact="A Telegram request encountered a network or rate-limit delay.",
            action="Logged warning; bot remains operational.",
        )
        return

    if isinstance(err, TelegramError):
        await monitor.report(
            Severity.WARNING,
            component="Telegram Bot Handler",
            error_type=type(err).__name__,
            error=err,
            title="TELEGRAM API HANDLER ERROR",
            impact="An update handler received a Telegram API error.",
            action="Error logged and administrator notified.",
        )
        return

    logger.error("Unhandled exception while handling an update", exc_info=err)
    await monitor.report(
        Severity.CRITICAL,
        component="Application Handler",
        error_type=type(err).__name__,
        error=err,
        title="UNHANDLED APPLICATION EXCEPTION",
        impact="One user interaction failed unexpectedly.",
        action="Error logged and administrator notified.",
    )


def build_application() -> Application:
    app = (
        ApplicationBuilder()
        .token(config.BOT_TOKEN)
        .concurrent_updates(32)
        .connection_pool_size(32)
        .build()
    )

    # --- User commands ---
    app.add_handler(CommandHandler("start", start.start))
    app.add_handler(CommandHandler("help", start.help_command))
    app.add_handler(CommandHandler("admin", user_messages.admin_command))

    # --- Admin commands ---
    app.add_handler(CommandHandler("message", admin_commands.message_user_command))
    app.add_handler(CommandHandler("all", admin_commands.broadcast_command))
    app.add_handler(CommandHandler("users", admin_commands.users_command))
    app.add_handler(CommandHandler("stats", admin_commands.stats_command))
    app.add_handler(CommandHandler("ban", admin_commands.ban_command))
    app.add_handler(CommandHandler("unban", admin_commands.unban_command))
    app.add_handler(CommandHandler("setwelcome", admin_commands.set_welcome_command))
    app.add_handler(CommandHandler("maintenance", admin_commands.maintenance_command))

    # --- Callback queries ---
    app.add_handler(CallbackQueryHandler(start.verify_callback, pattern=r"^verify_join$"))
    app.add_handler(
        CallbackQueryHandler(
            admin_commands.broadcast_confirm_callback,
            pattern=r"^broadcast_confirm(?::\d+)?$",
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            admin_commands.broadcast_cancel_callback,
            pattern=r"^broadcast_cancel(?::\d+)?$",
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            admin_commands.broadcast_abort_callback,
            pattern=r"^broadcast_abort:\d+$",
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            admin_commands.join_request_decision_callback,
            pattern=r"^jr_(approve|dismiss):[^:]+:\d+$",
        )
    )

    # --- Continuous membership & join-request events ---
    app.add_handler(
        ChatMemberHandler(handle_chat_member_update, ChatMemberHandler.CHAT_MEMBER)
    )
    app.add_handler(ChatJoinRequestHandler(handle_chat_join_request))

    # --- Admin replies (group=0) ---
    if config.ADMIN_IDS:
        app.add_handler(
            MessageHandler(
                filters.ChatType.PRIVATE & filters.REPLY & filters.User(user_id=config.ADMIN_IDS),
                admin_reply.handle_admin_reply,
            ),
            group=0,
        )

    # --- Generic user content relay (group=1) ---
    user_filter = filters.ChatType.PRIVATE & ~filters.COMMAND
    if config.ADMIN_IDS:
        user_filter &= ~filters.User(user_id=config.ADMIN_IDS)
    app.add_handler(MessageHandler(user_filter, user_messages.relay_user_content), group=1)

    app.add_error_handler(error_handler)
    return app


async def _db_monitor_loop(stop_event: asyncio.Event) -> None:
    """Periodically probe DB connectivity so outages and recoveries are detected."""
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=config.DB_HEALTH_CHECK_INTERVAL)
            break
        except asyncio.TimeoutError:
            await session.check_db_connection()


async def _retention_cleanup_loop(stop_event: asyncio.Event) -> None:
    """Periodically enforce MESSAGE_RETENTION_DAYS cleanup on old message logs."""
    while not stop_event.is_set():
        try:
            deleted_msgs = await crud.cleanup_old_messages()
            deleted_maps = await crud.cleanup_old_support_mappings()
            if deleted_msgs or deleted_maps:
                logger.info(
                    "Retention cleanup removed %d message log(s) and %d old support mapping(s).",
                    deleted_msgs,
                    deleted_maps,
                )
        except Exception as exc:
            logger.warning(
                "Retention cleanup skipped due to error: %s",
                config.sanitize_secrets(str(exc)),
            )

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=86400)
            break
        except asyncio.TimeoutError:
            continue


async def run_async() -> None:
    config_errors = config.validate_config()
    if config_errors:
        joined = "; ".join(config_errors)
        logger.error("Configuration validation failed: %s", config.sanitize_secrets(joined))
        raise RuntimeError(f"Invalid configuration: {joined}")

    session.register_db_monitoring_hooks(on_db_failure_hook, on_db_recovery_hook)
    session.init_engine()

    ptb_app = build_application()
    await ptb_app.initialize()
    monitor.set_bot(ptb_app.bot)

    # Check DB connectivity with bounded exponential backoff before accepting updates
    db_ok = False
    last_db_err: str | None = None
    for attempt in range(1, 4):
        db_ok, last_db_err = await session.check_db_connection()
        if db_ok:
            break
        if attempt < 3:
            await asyncio.sleep(2 ** attempt)

    if not db_ok:
        await monitor.report(
            Severity.CRITICAL,
            component="Startup / Supabase PostgreSQL",
            error_type="startup_db_connection_failed",
            error=last_db_err or "Database unreachable on startup",
            title="APPLICATION STARTUP DATABASE FAILURE",
            impact="Bot could not connect to PostgreSQL during initialization.",
            action="Shutting down startup so process manager can retry.",
            incident_key="database:supabase:unavailable",
            deduplicate_while_active=True,
        )
        await ptb_app.shutdown()
        await session.dispose_engine()
        raise RuntimeError(f"Database unreachable on startup: {last_db_err}")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass  # Windows event loop does not implement add_signal_handler

    runner: web.AppRunner | None = None
    bg_tasks: list[asyncio.Task] = []

    try:
        await ptb_app.start()

        if config.BOT_MODE == "webhook":
            webhook_url = f"{config.WEBHOOK_URL}{config.WEBHOOK_PATH}"
            try:
                await ptb_app.bot.set_webhook(
                    url=webhook_url,
                    secret_token=config.WEBHOOK_SECRET_TOKEN,
                    allowed_updates=ALLOWED_UPDATES,
                )
                logger.info("Webhook registered at %s", webhook_url)
            except Exception as exc:
                await monitor.report(
                    Severity.CRITICAL,
                    component="Webhook Registration",
                    error_type="webhook_registration_failed",
                    error=exc,
                    title="WEBHOOK REGISTRATION FAILED",
                    impact="Telegram cannot deliver updates to the bot.",
                    action="Verify WEBHOOK_URL, HTTPS reachability, and BOT_TOKEN.",
                )
                raise
        else:
            await ptb_app.bot.delete_webhook(drop_pending_updates=False)
            assert ptb_app.updater is not None
            await ptb_app.updater.start_polling(allowed_updates=ALLOWED_UPDATES)
            logger.info("Bot polling started (allowed_updates=%s)", ALLOWED_UPDATES)

        # Start HTTP server (for webhook ingestion and/or /health endpoint)
        if config.BOT_MODE == "webhook" or config.HEALTH_CHECK_ENABLED:
            web_app = create_web_app(
                ptb_app,
                include_webhook=(config.BOT_MODE == "webhook"),
            )
            runner = web.AppRunner(web_app, access_log=None)
            await runner.setup()
            site = web.TCPSite(runner, config.HOST, config.PORT)
            await site.start()
            logger.info(
                "HTTP server listening on %s:%s (mode=%s)",
                config.HOST,
                config.PORT,
                config.BOT_MODE,
            )

        await resume_pending_broadcasts(ptb_app.bot)

        bg_tasks.append(asyncio.create_task(_db_monitor_loop(stop_event), name="db-monitor"))
        bg_tasks.append(asyncio.create_task(_retention_cleanup_loop(stop_event), name="retention-cleanup"))

        await monitor.notify_info(
            "APPLICATION STARTED",
            component="Application Lifecycle",
            details=f"Bot initialized successfully in {config.BOT_MODE} mode.",
            extra_fields={
                "Mode": config.BOT_MODE,
                "Force-Join Chats": len(config.FORCE_JOIN_CHATS),
            },
        )

        await stop_event.wait()

    finally:
        logger.info("Initiating graceful shutdown...")
        stop_event.set()

        for task in bg_tasks:
            task.cancel()
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)

        await stop_broadcast_tasks_on_shutdown()

        if runner is not None:
            with contextlib.suppress(Exception):
                await runner.cleanup()

        if config.BOT_MODE == "polling" and ptb_app.updater is not None and ptb_app.updater.running:
            with contextlib.suppress(Exception):
                await ptb_app.updater.stop()

        with contextlib.suppress(Exception):
            await ptb_app.stop()
        with contextlib.suppress(Exception):
            await ptb_app.shutdown()
        with contextlib.suppress(Exception):
            await session.dispose_engine()

        logger.info("Shutdown complete.")


def main() -> None:
    try:
        asyncio.run(run_async())
    except KeyboardInterrupt:
        logger.info("Interrupted by user.")


if __name__ == "__main__":
    main()
