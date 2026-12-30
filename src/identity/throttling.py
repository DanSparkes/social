"""Cache-backed rate limiting for identity access endpoints."""

from __future__ import annotations

import hashlib
import math

from django.core.cache import cache
from django.http import HttpRequest
from django.utils import timezone

_RATE_LIMIT_KEY_PREFIX = "identity:ratelimit"


def _seconds_until_reset(reset_key: str, window: int) -> float:
    reset_at = cache.get(reset_key)
    now = timezone.now().timestamp()
    if isinstance(reset_at, (int, float)):
        return max(0.0, float(reset_at) - now)
    return float(window)


def _retry_after_seconds(reset_key: str, window: int) -> int:
    return max(1, math.ceil(_seconds_until_reset(reset_key, window)))


def check_rate_limit(key: str, *, limit: int, window: int) -> tuple[bool, int]:
    """Increment the counter at ``key`` and report whether it is within limit.

    Returns ``(allowed, retry_after_seconds)``. When over the limit,
    ``retry_after_seconds`` is the remaining window TTL (at least 1). Cache
    failures near expiry fail closed instead of silently resetting the quota.
    """
    effective_window = max(1, int(window))
    if limit <= 0:
        return False, effective_window
    reset_key = f"{key}:reset"
    reset_at = timezone.now().timestamp() + effective_window
    if cache.add(key, 1, timeout=effective_window):
        cache.set(reset_key, reset_at, timeout=effective_window)
        count = 1
    else:
        try:
            count = cache.incr(key)
        except ValueError:
            # Key expired between add() and incr(): establish a fresh window,
            # or fail closed if the cache cannot create the counter.
            if not cache.add(key, 1, timeout=effective_window):
                return False, _retry_after_seconds(reset_key, effective_window)
            cache.set(reset_key, reset_at, timeout=effective_window)
            count = 1
    if count <= limit:
        return True, 0
    return False, _retry_after_seconds(reset_key, effective_window)


def rate_limit_key(
    request: HttpRequest, scope: str, identifier: str | None = None
) -> str:
    """Build a deterministic, hashed cache key from request IP and scope.

    ``identifier`` is normalized and hashed as well, so raw emails or other
    sensitive values never appear in cache keys or logs.
    """
    ip = str(request.META.get("REMOTE_ADDR", "") or "").strip()
    parts = [scope, ip]
    if identifier is not None:
        parts.append(identifier.strip().lower())
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()
    return ":".join((_RATE_LIMIT_KEY_PREFIX, scope, digest))
