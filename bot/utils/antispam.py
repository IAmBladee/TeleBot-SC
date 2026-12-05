"""
Sliding-window rate limiter for user support messages.

Purpose
-------
Caps regular users at ANTI_SPAM_LIMIT messages per ANTI_SPAM_WINDOW
seconds to protect admins and the log group from flooding. Admins are exempt.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque

from bot import config

_history: dict[int, deque[float]] = defaultdict(deque)
_last_gc: float = 0.0


def reset_rate_limiter() -> None:
    _history.clear()


def is_rate_limited(user_id: int) -> bool:
    global _last_gc

    if user_id in config.ADMIN_IDS:
        return False

    now = time.monotonic()
    window = config.ANTI_SPAM_WINDOW
    limit = config.ANTI_SPAM_LIMIT

    # Periodically prune stale user buckets so memory stays bounded.
    if now - _last_gc > max(window * 5, 300):
        stale = [uid for uid, bucket in _history.items() if not bucket or (now - bucket[-1]) > window]
        for uid in stale:
            _history.pop(uid, None)
        _last_gc = now

    dq = _history[user_id]
    while dq and now - dq[0] > window:
        dq.popleft()

    if len(dq) >= limit:
        return True

    dq.append(now)
    return False
