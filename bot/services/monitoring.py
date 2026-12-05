"""
Centralized error monitoring, deduplication, and Telegram admin alert service.

Purpose
-------
Detects and reports critical application, database, Telegram API, webhook,
broadcast, and membership verification failures to administrators on Telegram
while preventing alert storms and notification loops.
"""

from __future__ import annotations

import contextvars
import html
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum

from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import Forbidden, TelegramError

from bot import config

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
_in_alert_delivery: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_in_alert_delivery", default=False
)


class Severity(str, Enum):
    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"
    RECOVERED = "RECOVERED"


@dataclass
class ActiveIncident:
    incident_key: str
    severity: Severity
    component: str
    error_type: str
    last_message: str
    occurrence_count: int = 1
    first_seen_monotonic: float = field(default_factory=time.monotonic)
    last_seen_monotonic: float = field(default_factory=time.monotonic)
    last_notified_monotonic: float | None = None
    is_active: bool = True


def format_ist_timestamp(dt: datetime | None = None) -> str:
    now = dt or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S IST")


def _truncate(text: str, limit: int = 450) -> str:
    cleaned = config.sanitize_secrets(text).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3] + "..."


class ErrorMonitor:
    """Thread/async-safe alert deduplicator, rate limiter, and Telegram notifier."""

    def __init__(self) -> None:
        self._bot: Bot | None = None
        self._incidents: dict[str, ActiveIncident] = {}
        self._sent_timestamps: deque[float] = deque()

    def set_bot(self, bot: Bot | None) -> None:
        self._bot = bot

    def reset(self) -> None:
        """Reset internal state (primarily for unit tests)."""
        self._incidents.clear()
        self._sent_timestamps.clear()

    def get_active_incidents(self) -> dict[str, ActiveIncident]:
        return {k: v for k, v in self._incidents.items() if v.is_active}

    def _within_hourly_budget(self, now: float) -> bool:
        while self._sent_timestamps and now - self._sent_timestamps[0] > 3600:
            self._sent_timestamps.popleft()
        return len(self._sent_timestamps) < config.ADMIN_ALERT_MAX_PER_HOUR

    def _should_send(
        self,
        incident: ActiveIncident,
        now: float,
        *,
        deduplicate_while_active: bool,
    ) -> bool:
        if not config.ADMIN_ALERTS_ENABLED:
            return False
        if incident.last_notified_monotonic is None:
            return self._within_hourly_budget(now)
        if deduplicate_while_active:
            return False
        if now - incident.last_notified_monotonic >= config.ADMIN_ALERT_COOLDOWN:
            return self._within_hourly_budget(now)
        return False

    def _build_alert_html(
        self,
        *,
        severity: Severity,
        title: str,
        component: str,
        error_text: str | None = None,
        impact: str | None = None,
        action: str | None = None,
        extra_fields: dict[str, str | int] | None = None,
        occurrence_count: int = 1,
    ) -> str:
        icon = {
            Severity.INFO: "ℹ️",
            Severity.WARNING: "⚠️",
            Severity.CRITICAL: "🚨",
            Severity.RECOVERED: "✅",
        }[severity]

        lines = [
            f"{icon} <b>{html.escape(severity.value)}: {html.escape(title)}</b>",
            "",
            f"<b>Application:</b> {html.escape(config.APP_NAME)}",
            f"<b>Component:</b> {html.escape(component)}",
        ]
        if extra_fields:
            for k, v in extra_fields.items():
                lines.append(f"<b>{html.escape(str(k))}:</b> {html.escape(_truncate(str(v), 200))}")
        if error_text:
            lines.append(f"<b>Error:</b> <code>{html.escape(_truncate(error_text))}</code>")
        if occurrence_count > 1:
            lines.append(f"<b>Occurrences:</b> {occurrence_count}")
        if impact:
            lines.append(f"<b>Impact:</b> {html.escape(_truncate(impact, 300))}")
        lines.append(f"<b>Time:</b> {html.escape(format_ist_timestamp())}")
        if action:
            lines.append(f"<b>Action:</b> {html.escape(_truncate(action, 300))}")
        return "\n".join(lines)

    async def _persist_incident_safe(
        self,
        incident: ActiveIncident,
        *,
        notified: bool,
        resolved: bool = False,
    ) -> None:
        # Never hit DB while reporting a DB outage
        if "database" in incident.component.lower() or "supabase" in incident.component.lower():
            return
        try:
            from bot.database import crud, session

            if session.is_db_down() or session.engine is None:
                return
            if resolved:
                await crud.resolve_incident(incident.incident_key)
            else:
                await crud.upsert_incident(
                    incident_key=incident.incident_key,
                    severity=incident.severity.value,
                    component=incident.component,
                    error_type=incident.error_type,
                    message=incident.last_message,
                    notified=notified,
                )
        except Exception:
            logger.debug("Skipping incident DB persistence", exc_info=True)

    async def _deliver_telegram(self, text: str, severity: Severity) -> bool:
        """
        Send a Telegram alert without ever triggering recursive error alerts.
        Returns True if delivered to at least one destination.
        """
        if self._bot is None:
            return False
        if _in_alert_delivery.get():
            return False

        targets: list[int] = []
        if config.LOG_GROUP_ID:
            targets.append(config.LOG_GROUP_ID)

        # CRITICAL and RECOVERED go to admins directly as well (or all alerts if no LOG_GROUP_ID)
        if severity in (Severity.CRITICAL, Severity.RECOVERED) or not config.LOG_GROUP_ID:
            for admin_id in config.ADMIN_IDS:
                if admin_id not in targets:
                    targets.append(admin_id)

        if not targets:
            return False

        token = _in_alert_delivery.set(True)
        delivered = False
        try:
            for chat_id in targets:
                try:
                    await self._bot.send_message(
                        chat_id=chat_id,
                        text=text[:4000],
                        parse_mode=ParseMode.HTML,
                    )
                    delivered = True
                except Forbidden:
                    logger.warning("Cannot deliver admin alert to %s (bot blocked or not started)", chat_id)
                except TelegramError as exc:
                    logger.warning(
                        "Failed to deliver admin alert to %s: %s",
                        chat_id,
                        config.sanitize_secrets(str(exc)),
                    )
                except Exception as exc:
                    logger.warning(
                        "Unexpected error delivering admin alert to %s: %s",
                        chat_id,
                        config.sanitize_secrets(str(exc)),
                    )
        finally:
            _in_alert_delivery.reset(token)

        return delivered

    async def report(
        self,
        severity: Severity,
        component: str,
        error_type: str,
        error: Exception | str,
        *,
        title: str | None = None,
        impact: str = "",
        action: str = "",
        extra_fields: dict[str, str | int] | None = None,
        incident_key: str | None = None,
        deduplicate_while_active: bool = False,
        notify: bool = True,
    ) -> bool:
        """
        Record an error or warning and send a deduplicated Telegram notification if eligible.
        Returns True if a Telegram notification was sent.
        """
        if _in_alert_delivery.get():
            return False

        raw_msg = f"{type(error).__name__}: {error}" if isinstance(error, Exception) else str(error)
        sanitized_msg = _truncate(raw_msg)
        key = (incident_key or f"{component}:{error_type}").lower()
        now = time.monotonic()

        log_level = {
            Severity.INFO: logging.INFO,
            Severity.WARNING: logging.WARNING,
            Severity.CRITICAL: logging.ERROR,
            Severity.RECOVERED: logging.INFO,
        }[severity]
        logger.log(
            log_level,
            "[%s] %s (%s): %s",
            severity.value,
            component,
            error_type,
            sanitized_msg,
        )

        existing = self._incidents.get(key)
        if existing is None or not existing.is_active:
            incident = ActiveIncident(
                incident_key=key,
                severity=severity,
                component=component,
                error_type=error_type,
                last_message=sanitized_msg,
                occurrence_count=1,
                first_seen_monotonic=now,
                last_seen_monotonic=now,
                is_active=True,
            )
            self._incidents[key] = incident
        else:
            incident = existing
            incident.occurrence_count += 1
            incident.last_seen_monotonic = now
            incident.last_message = sanitized_msg
            incident.severity = severity

        sent = False
        if notify and self._should_send(
            incident, now, deduplicate_while_active=deduplicate_while_active
        ):
            alert_text = self._build_alert_html(
                severity=severity,
                title=title or error_type.replace("_", " ").upper(),
                component=component,
                error_text=sanitized_msg,
                impact=impact,
                action=action,
                extra_fields=extra_fields,
                occurrence_count=incident.occurrence_count,
            )
            sent = await self._deliver_telegram(alert_text, severity)
            if sent:
                incident.last_notified_monotonic = now
                self._sent_timestamps.append(now)

        await self._persist_incident_safe(incident, notified=sent, resolved=False)
        return sent

    async def resolve(
        self,
        component: str,
        error_type: str,
        *,
        title: str | None = None,
        impact: str = "Service connectivity has been restored.",
        action: str = "Normal operations resumed.",
        incident_key: str | None = None,
    ) -> bool:
        """Mark an active incident resolved and send a RECOVERED notification if one was alerted."""
        key = (incident_key or f"{component}:{error_type}").lower()
        incident = self._incidents.get(key)
        if incident is None or not incident.is_active:
            return False

        incident.is_active = False
        logger.info(
            "[RECOVERED] %s (%s) after %d occurrence(s)",
            component,
            error_type,
            incident.occurrence_count,
        )

        sent = False
        if config.ADMIN_ALERTS_ENABLED and incident.last_notified_monotonic is not None:
            now = time.monotonic()
            if self._within_hourly_budget(now):
                alert_text = self._build_alert_html(
                    severity=Severity.RECOVERED,
                    title=title or f"{component.upper()} RECOVERED",
                    component=component,
                    impact=impact,
                    action=action,
                    occurrence_count=incident.occurrence_count,
                )
                sent = await self._deliver_telegram(alert_text, Severity.RECOVERED)
                if sent:
                    self._sent_timestamps.append(now)

        await self._persist_incident_safe(incident, notified=sent, resolved=True)
        return sent

    async def notify_info(
        self,
        title: str,
        component: str,
        details: str,
        *,
        action: str = "No action required.",
        extra_fields: dict[str, str | int] | None = None,
    ) -> bool:
        """Send an immediate INFO lifecycle notification (startup, recovery, admin event)."""
        logger.info("[INFO] %s (%s): %s", title, component, config.sanitize_secrets(details))
        if not config.ADMIN_ALERTS_ENABLED:
            return False
        now = time.monotonic()
        if not self._within_hourly_budget(now):
            return False

        text = self._build_alert_html(
            severity=Severity.INFO,
            title=title,
            component=component,
            impact=details,
            action=action,
            extra_fields=extra_fields,
        )
        sent = await self._deliver_telegram(text, Severity.INFO)
        if sent:
            self._sent_timestamps.append(now)
        return sent


monitor = ErrorMonitor()


async def on_db_failure_hook(exc: Exception, operation: str) -> None:
    await monitor.report(
        Severity.CRITICAL,
        component="Supabase PostgreSQL",
        error_type="database_connection_failed",
        error=exc,
        title="DATABASE CONNECTION FAILED",
        impact="Database-backed operations (registration, support, broadcasts) may be unavailable.",
        action=f"Automatic retry with backoff initiated during {operation}.",
        incident_key="database:supabase:unavailable",
        deduplicate_while_active=True,
    )


async def on_db_recovery_hook() -> None:
    await monitor.resolve(
        component="Supabase PostgreSQL",
        error_type="database_connection_failed",
        title="DATABASE CONNECTION RECOVERED",
        impact="Database connectivity has been restored.",
        action="Normal database operations resumed.",
        incident_key="database:supabase:unavailable",
    )
