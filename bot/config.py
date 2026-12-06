"""
Central configuration module.

Purpose
-------
Loads all runtime configuration from environment variables (.env file in
development, real environment variables in production/Docker/Render). No secrets
or deployment-specific values are hardcoded anywhere else in the codebase.

Security Notes
---------------
- BOT_TOKEN, DATABASE_URL, and WEBHOOK_SECRET_TOKEN must never be committed
  to version control or printed in logs/alerts.
- Use `sanitize_secrets()` before logging or sending external error messages.
- `validate_config()` checks required variables at application startup.
"""

from __future__ import annotations

import json
import os
import re
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv()

APP_NAME = "Telegram Membership Bot"


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    return int(value.strip())


def _parse_float(value: str | None, default: float) -> float:
    if value is None or not value.strip():
        return default
    return float(value.strip())


# --- Core credentials -------------------------------------------------------
BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()
DATABASE_URL: str = os.getenv("DATABASE_URL", "").strip()

# --- Admins -----------------------------------------------------------------
OWNER_ID: int = _parse_int(os.getenv("OWNER_ID"), 0)

_admin_env = os.getenv("ADMIN_IDS", "")
ADMIN_IDS: list[int] = [int(x.strip()) for x in _admin_env.split(",") if x.strip().lstrip("-").isdigit()]
if OWNER_ID and OWNER_ID not in ADMIN_IDS:
    ADMIN_IDS.append(OWNER_ID)

# --- Logging group ----------------------------------------------------------
_log_group_env = os.getenv("LOG_GROUP_ID", "").strip()
LOG_GROUP_ID: int | None = int(_log_group_env) if _log_group_env.lstrip("-").isdigit() else None

# --- Force-join targets -----------------------------------------------------
FORCE_JOIN_CHATS: list[dict] = []
_FORCE_JOIN_JSON_ERROR: str | None = None

_fj_env = os.getenv("FORCE_JOIN_CHATS_JSON", "")
if _fj_env.strip():
    try:
        parsed_fj = json.loads(_fj_env)
        if not isinstance(parsed_fj, list):
            _FORCE_JOIN_JSON_ERROR = "FORCE_JOIN_CHATS_JSON must be a JSON array."
        else:
            FORCE_JOIN_CHATS = parsed_fj
    except json.JSONDecodeError as exc:
        _FORCE_JOIN_JSON_ERROR = f"FORCE_JOIN_CHATS_JSON is not valid JSON: {exc}"

# --- Deployment mode --------------------------------------------------------
BOT_MODE: str = os.getenv("BOT_MODE", "polling").strip().lower() or "polling"
WEBHOOK_URL: str = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
WEBHOOK_SECRET_TOKEN: str = os.getenv("WEBHOOK_SECRET_TOKEN", "").strip()
WEBHOOK_PATH: str = os.getenv("WEBHOOK_PATH", "/webhook").strip() or "/webhook"
if not WEBHOOK_PATH.startswith("/"):
    WEBHOOK_PATH = f"/{WEBHOOK_PATH}"
HOST: str = os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0"
PORT: int = _parse_int(os.getenv("PORT"), 8080)

# --- Monitoring & Health Check ---------------------------------------------
ADMIN_ALERTS_ENABLED: bool = _parse_bool(os.getenv("ADMIN_ALERTS_ENABLED"), True)
ADMIN_ALERT_COOLDOWN: int = max(1, _parse_int(os.getenv("ADMIN_ALERT_COOLDOWN"), 300))
ADMIN_ALERT_MAX_PER_HOUR: int = max(1, _parse_int(os.getenv("ADMIN_ALERT_MAX_PER_HOUR"), 20))
HEALTH_CHECK_ENABLED: bool = _parse_bool(os.getenv("HEALTH_CHECK_ENABLED"), True)

# --- Anti-spam & Retention -------------------------------------------------
ANTI_SPAM_LIMIT: int = max(1, _parse_int(os.getenv("ANTI_SPAM_LIMIT"), 10))
ANTI_SPAM_WINDOW: int = max(1, _parse_int(os.getenv("ANTI_SPAM_WINDOW"), 60))
MESSAGE_RETENTION_DAYS: int = max(1, _parse_int(os.getenv("MESSAGE_RETENTION_DAYS"), 30))
LAST_ACTIVE_UPDATE_INTERVAL: int = max(0, _parse_int(os.getenv("LAST_ACTIVE_UPDATE_INTERVAL"), 600))
MEMBERSHIP_CACHE_TTL: int = max(0, _parse_int(os.getenv("MEMBERSHIP_CACHE_TTL"), 60))
ALLOW_JOIN_REQUESTS: bool = _parse_bool(os.getenv("ALLOW_JOIN_REQUESTS"), True)
JOIN_REQUEST_TTL: int = max(0, _parse_int(os.getenv("JOIN_REQUEST_TTL"), 86400))

# --- Broadcast & DB Pool Tuning --------------------------------------------
BROADCAST_CONCURRENCY: int = max(1, min(20, _parse_int(os.getenv("BROADCAST_CONCURRENCY"), 5)))
BROADCAST_THROTTLE_SECONDS: float = max(0.0, _parse_float(os.getenv("BROADCAST_THROTTLE_SECONDS"), 0.05))
DB_POOL_SIZE: int = max(1, _parse_int(os.getenv("DB_POOL_SIZE"), 5))
DB_MAX_OVERFLOW: int = max(0, _parse_int(os.getenv("DB_MAX_OVERFLOW"), 5))
DB_POOL_TIMEOUT: int = max(1, _parse_int(os.getenv("DB_POOL_TIMEOUT"), 15))
DB_COMMAND_TIMEOUT: int = max(1, _parse_int(os.getenv("DB_COMMAND_TIMEOUT"), 15))
DB_POOL_RECYCLE: int = max(60, _parse_int(os.getenv("DB_POOL_RECYCLE"), 1800))
DB_HEALTH_CHECK_INTERVAL: int = max(15, _parse_int(os.getenv("DB_HEALTH_CHECK_INTERVAL"), 120))

# --- Default messages -------------------------------------------------------
DEFAULT_WELCOME_MESSAGE: str = (
    "🎉 Swagat hai bhai!\n\n"
    "Sabhi required channels verify ho gaye hain — ab tum bot ko full use kar sakte ho! 😎\n\n"
    "📩 Koi video, audio, photo, file request karni ho ya kuch poochna ho?\n"
    "Seedha yahan message ya media bhej do, ya /admin <message> likho — seedha admin tak pahunch jayega! 🚀"
)

DEFAULT_MAINTENANCE_MESSAGE: str = (
    "🛠️ <b>Maintenance Chal Raha Hai Bhai!</b>\n\n"
    "Bot abhi thoda upgrade/repair ho raha hai.\n"
    "Thodi der baad try karna, jaldi wapas aate hain! 🙏"
)


def reload_config() -> None:
    """Reload configuration globals from current environment variables."""
    global BOT_TOKEN, DATABASE_URL, OWNER_ID, ADMIN_IDS, LOG_GROUP_ID
    global FORCE_JOIN_CHATS, _FORCE_JOIN_JSON_ERROR
    global BOT_MODE, WEBHOOK_URL, WEBHOOK_SECRET_TOKEN, WEBHOOK_PATH, HOST, PORT
    global ADMIN_ALERTS_ENABLED, ADMIN_ALERT_COOLDOWN, ADMIN_ALERT_MAX_PER_HOUR, HEALTH_CHECK_ENABLED
    global ANTI_SPAM_LIMIT, ANTI_SPAM_WINDOW, MESSAGE_RETENTION_DAYS
    global LAST_ACTIVE_UPDATE_INTERVAL, MEMBERSHIP_CACHE_TTL, ALLOW_JOIN_REQUESTS, JOIN_REQUEST_TTL
    global BROADCAST_CONCURRENCY, BROADCAST_THROTTLE_SECONDS
    global DB_POOL_SIZE, DB_MAX_OVERFLOW, DB_POOL_TIMEOUT, DB_COMMAND_TIMEOUT, DB_POOL_RECYCLE
    global DB_HEALTH_CHECK_INTERVAL

    BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
    DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
    OWNER_ID = _parse_int(os.getenv("OWNER_ID"), 0)

    admin_env = os.getenv("ADMIN_IDS", "")
    ADMIN_IDS = [int(x.strip()) for x in admin_env.split(",") if x.strip().lstrip("-").isdigit()]
    if OWNER_ID and OWNER_ID not in ADMIN_IDS:
        ADMIN_IDS.append(OWNER_ID)

    log_group_env = os.getenv("LOG_GROUP_ID", "").strip()
    LOG_GROUP_ID = int(log_group_env) if log_group_env.lstrip("-").isdigit() else None

    FORCE_JOIN_CHATS = []
    _FORCE_JOIN_JSON_ERROR = None
    fj_env = os.getenv("FORCE_JOIN_CHATS_JSON", "")
    if fj_env.strip():
        try:
            parsed = json.loads(fj_env)
            if not isinstance(parsed, list):
                _FORCE_JOIN_JSON_ERROR = "FORCE_JOIN_CHATS_JSON must be a JSON array."
            else:
                FORCE_JOIN_CHATS = parsed
        except json.JSONDecodeError as exc:
            _FORCE_JOIN_JSON_ERROR = f"FORCE_JOIN_CHATS_JSON is not valid JSON: {exc}"

    BOT_MODE = os.getenv("BOT_MODE", "polling").strip().lower() or "polling"
    WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
    WEBHOOK_SECRET_TOKEN = os.getenv("WEBHOOK_SECRET_TOKEN", "").strip()
    WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/webhook").strip() or "/webhook"
    if not WEBHOOK_PATH.startswith("/"):
        WEBHOOK_PATH = f"/{WEBHOOK_PATH}"
    HOST = os.getenv("HOST", "0.0.0.0").strip() or "0.0.0.0"
    PORT = _parse_int(os.getenv("PORT"), 8080)

    ADMIN_ALERTS_ENABLED = _parse_bool(os.getenv("ADMIN_ALERTS_ENABLED"), True)
    ADMIN_ALERT_COOLDOWN = max(1, _parse_int(os.getenv("ADMIN_ALERT_COOLDOWN"), 300))
    ADMIN_ALERT_MAX_PER_HOUR = max(1, _parse_int(os.getenv("ADMIN_ALERT_MAX_PER_HOUR"), 20))
    HEALTH_CHECK_ENABLED = _parse_bool(os.getenv("HEALTH_CHECK_ENABLED"), True)

    ANTI_SPAM_LIMIT = max(1, _parse_int(os.getenv("ANTI_SPAM_LIMIT"), 10))
    ANTI_SPAM_WINDOW = max(1, _parse_int(os.getenv("ANTI_SPAM_WINDOW"), 60))
    MESSAGE_RETENTION_DAYS = max(1, _parse_int(os.getenv("MESSAGE_RETENTION_DAYS"), 30))
    LAST_ACTIVE_UPDATE_INTERVAL = max(0, _parse_int(os.getenv("LAST_ACTIVE_UPDATE_INTERVAL"), 600))
    MEMBERSHIP_CACHE_TTL = max(0, _parse_int(os.getenv("MEMBERSHIP_CACHE_TTL"), 60))
    ALLOW_JOIN_REQUESTS = _parse_bool(os.getenv("ALLOW_JOIN_REQUESTS"), True)
    JOIN_REQUEST_TTL = max(0, _parse_int(os.getenv("JOIN_REQUEST_TTL"), 86400))

    BROADCAST_CONCURRENCY = max(1, min(20, _parse_int(os.getenv("BROADCAST_CONCURRENCY"), 5)))
    BROADCAST_THROTTLE_SECONDS = max(0.0, _parse_float(os.getenv("BROADCAST_THROTTLE_SECONDS"), 0.05))
    DB_POOL_SIZE = max(1, _parse_int(os.getenv("DB_POOL_SIZE"), 5))
    DB_MAX_OVERFLOW = max(0, _parse_int(os.getenv("DB_MAX_OVERFLOW"), 5))
    DB_POOL_TIMEOUT = max(1, _parse_int(os.getenv("DB_POOL_TIMEOUT"), 15))
    DB_COMMAND_TIMEOUT = max(1, _parse_int(os.getenv("DB_COMMAND_TIMEOUT"), 15))
    DB_POOL_RECYCLE = max(60, _parse_int(os.getenv("DB_POOL_RECYCLE"), 1800))
    DB_HEALTH_CHECK_INTERVAL = max(15, _parse_int(os.getenv("DB_HEALTH_CHECK_INTERVAL"), 120))


def validate_config() -> list[str]:
    """
    Validate runtime configuration and return a list of fatal error messages.
    Raises RuntimeError if critical configuration is invalid when called by startup.
    """
    errors: list[str] = []

    if not BOT_TOKEN:
        errors.append("BOT_TOKEN is not set.")
    if not DATABASE_URL:
        errors.append("DATABASE_URL is not set.")
    elif not (
        DATABASE_URL.startswith("postgresql+asyncpg://")
        or DATABASE_URL.startswith("sqlite+aiosqlite://")
    ):
        errors.append(
            "DATABASE_URL must use the 'postgresql+asyncpg://' scheme for async PostgreSQL."
        )

    if BOT_MODE not in {"polling", "webhook"}:
        errors.append(f"BOT_MODE must be 'polling' or 'webhook', got {BOT_MODE!r}.")

    if BOT_MODE == "webhook":
        if not WEBHOOK_URL:
            errors.append("WEBHOOK_URL is required when BOT_MODE=webhook.")
        else:
            parsed = urlparse(WEBHOOK_URL)
            if parsed.scheme != "https" or not parsed.netloc:
                errors.append("WEBHOOK_URL must be a valid https:// URL.")
        if not WEBHOOK_SECRET_TOKEN:
            errors.append("WEBHOOK_SECRET_TOKEN is required when BOT_MODE=webhook.")
        elif not re.fullmatch(r"[A-Za-z0-9_-]{8,256}", WEBHOOK_SECRET_TOKEN):
            errors.append(
                "WEBHOOK_SECRET_TOKEN must be 8-256 characters of A-Z, a-z, 0-9, '_' or '-'."
            )

    if _FORCE_JOIN_JSON_ERROR:
        errors.append(_FORCE_JOIN_JSON_ERROR)
    else:
        for idx, item in enumerate(FORCE_JOIN_CHATS):
            if not isinstance(item, dict):
                errors.append(f"FORCE_JOIN_CHATS_JSON[{idx}] must be an object.")
                continue
            for key in ("chat_id", "invite_link", "title"):
                if key not in item or item[key] in (None, ""):
                    errors.append(f"FORCE_JOIN_CHATS_JSON[{idx}] is missing '{key}'.")

    if not ADMIN_IDS:
        errors.append("At least one admin ID must be configured in OWNER_ID or ADMIN_IDS.")

    return errors


_PG_CRED_RE = re.compile(r"(postgresql(?:\+\w+)?://[^:\s]+:)([^@\s]+)(@)")
_BOT_TOKEN_RE = re.compile(r"\b\d{6,15}:[A-Za-z0-9_-]{20,}\b")


def sanitize_secrets(text: str) -> str:
    """Redact credentials, tokens, and connection passwords from logs or alerts."""
    if not text:
        return text
    result = text
    for secret in (BOT_TOKEN, DATABASE_URL, WEBHOOK_SECRET_TOKEN):
        if secret:
            result = result.replace(secret, "[REDACTED]")
    result = _PG_CRED_RE.sub(r"\1[REDACTED]\3", result)
    result = _BOT_TOKEN_RE.sub("[REDACTED_TOKEN]", result)
    return result
