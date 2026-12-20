"""Basic cache-backed rate limiting for graph mutation endpoints."""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse

DEFAULT_RATE_LIMIT = 30
DEFAULT_RATE_WINDOW = 60
RATE_LIMIT_SETTING = "RELATIONSHIP_MUTATION_RATE_LIMIT"
RATE_WINDOW_SETTING = "RELATIONSHIP_MUTATION_RATE_WINDOW"
RATE_LIMIT_MESSAGE = "Too many relationship actions. Please try again later."


def throttle_key(view_name: str, user_pk: Any) -> str:
    """Return the deterministic, PII-free cache key for a user and endpoint."""
    return f"graph:throttle:{view_name}:{user_pk}"


def _consume_quota(key: str, *, limit: int, window: int) -> bool:
    if cache.add(key, 1, timeout=window):
        return 1 <= limit
    try:
        count = cache.incr(key)
    except ValueError:
        # Key expired between add() and incr() — retry once; if it fails again,
        # treat as over-limit (fail-closed) rather than silently resetting.
        if not cache.add(key, 1, timeout=window):
            return False
        count = 1
    return count <= limit


def relationship_mutation_throttle(
    view_func: Callable[..., HttpResponse],
) -> Callable[..., HttpResponse]:
    """Throttle authenticated POST requests per user and view name."""
    view_name = view_func.__name__

    @wraps(view_func)
    def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        user = request.user
        if not user.is_authenticated or request.method != "POST":
            return view_func(request, *args, **kwargs)

        try:
            limit = int(getattr(settings, RATE_LIMIT_SETTING, DEFAULT_RATE_LIMIT))
        except (TypeError, ValueError):
            limit = DEFAULT_RATE_LIMIT
        try:
            window = int(getattr(settings, RATE_WINDOW_SETTING, DEFAULT_RATE_WINDOW))
        except (TypeError, ValueError):
            window = DEFAULT_RATE_WINDOW
        key = throttle_key(view_name, user.pk)

        if not _consume_quota(key, limit=limit, window=window):
            response = HttpResponse(RATE_LIMIT_MESSAGE, status=429)
            response["Retry-After"] = str(window)
            return response

        return view_func(request, *args, **kwargs)

    return wrapped
