"""
Migration runner helper with Telegram CRITICAL alert notification on failure.

Called by docker-entrypoint.sh (or Render startCommand) before starting the bot.
Never exposes DATABASE_URL or passwords in logs or Telegram alerts.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys

from telegram import Bot

from bot import config
from bot.services.monitoring import Severity, monitor

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


async def _alert_migration_failure(error_output: str) -> None:
    if not config.BOT_TOKEN or not (config.ADMIN_IDS or config.LOG_GROUP_ID):
        return
    bot = Bot(token=config.BOT_TOKEN)
    async with bot:
        monitor.set_bot(bot)
        await monitor.report(
            Severity.CRITICAL,
            component="Alembic Migrations",
            error_type="migration_failed",
            error=error_output or "alembic upgrade head exited non-zero",
            title="DATABASE MIGRATION FAILED",
            impact="Application startup aborted to protect schema integrity.",
            action="Inspect deployment logs and run `alembic current` / `alembic upgrade head`.",
            deduplicate_while_active=False,
        )


def main() -> int:
    logger.info("Running database migrations (alembic upgrade head)...")
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        capture_output=True,
        text=True,
    )
    if proc.stdout:
        print(config.sanitize_secrets(proc.stdout), end="")
    if proc.stderr:
        print(config.sanitize_secrets(proc.stderr), file=sys.stderr, end="")

    if proc.returncode != 0:
        raw_err = config.sanitize_secrets((proc.stderr or proc.stdout or "").strip())
        # Keep the tail of tracebacks so the actual exception message is visible in alerts
        err_text = raw_err[-450:] if len(raw_err) > 450 else raw_err
        logger.error("Alembic migration failed with exit code %d", proc.returncode)
        try:
            asyncio.run(_alert_migration_failure(err_text))
        except Exception:
            logger.warning("Could not deliver migration failure alert", exc_info=True)
        return proc.returncode

    logger.info("Database migrations complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
