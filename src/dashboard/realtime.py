"""Per-user realtime event bus for notification SSE streams.

Two backends are supported:

* ``redis`` (default): publish/subscribe JSON events on
  ``nexopia:notifications:user:{user_id}`` using redis-py's asyncio client.
* ``memory`` (tests): in-process registry of asyncio queues so synchronous
  publish calls reach async subscribers deterministically without Redis.

``publish_user_event`` never raises: serialization and transport failures are
logged with numeric user ids so callers never fail because realtime delivery is
unavailable. ``subscribe_user_events`` yields live events only; replaying missed
notifications from the database for ``Last-Event-ID`` is the SSE view's job.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import AsyncIterator
from typing import Any, cast

import redis
import redis.asyncio as redis_asyncio
from django.conf import settings

logger = logging.getLogger(__name__)

__all__ = [
    "CHANNEL_PREFIX",
    "MEMORY_BACKEND",
    "REDIS_BACKEND",
    "publish_user_event",
    "subscribe_user_events",
    "user_channel",
]

CHANNEL_PREFIX = "nexopia:notifications:user:"
MEMORY_BACKEND = "memory"
REDIS_BACKEND = "redis"

_memory_lock = threading.Lock()
_MemoryEntry = tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]
_memory_subscribers: dict[int, set[_MemoryEntry]] = {}

_sync_redis_lock = threading.Lock()
_sync_redis_clients: dict[str, redis.Redis] = {}


def user_channel(user_id: int) -> str:
    """Return the Redis channel name for one user's notification events."""
    return f"{CHANNEL_PREFIX}{user_id}"


def _coerce_user_id(user_id: object) -> int | None:
    if isinstance(user_id, bool) or user_id is None:
        return None
    if isinstance(user_id, int):
        return user_id if user_id > 0 else None
    if isinstance(user_id, str):
        stripped = user_id.strip()
        if not stripped.isdigit():
            return None
        parsed = int(stripped)
        return parsed if parsed > 0 else None
    return None


def _backend_name() -> str:
    return str(getattr(settings, "REALTIME_BACKEND", REDIS_BACKEND)).strip().lower()


def _redis_url() -> str:
    configured = str(getattr(settings, "REALTIME_REDIS_URL", "") or "").strip()
    if configured:
        return configured
    for name in ("REDIS_URL", "CELERY_BROKER_URL"):
        value = str(getattr(settings, name, "") or "").strip()
        if value:
            return value
    return ""


def _get_sync_redis(url: str) -> redis.Redis:
    with _sync_redis_lock:
        client = _sync_redis_clients.get(url)
        if client is not None:
            return client
        client = redis.Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
        )
        _sync_redis_clients[url] = client
        return client


def _publish_memory(user_id: int, payload: str) -> None:
    try:
        decoded = json.loads(payload)
    except (TypeError, ValueError) as exc:
        logger.warning(
            "dashboard.realtime.memory_decode_failed",
            extra={"user_id": user_id, "error_type": type(exc).__name__},
        )
        return
    if not isinstance(decoded, dict):
        logger.warning(
            "dashboard.realtime.memory_payload_not_object",
            extra={"user_id": user_id},
        )
        return

    with _memory_lock:
        entries = list(_memory_subscribers.get(user_id, ()))
    try:
        running_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        running_loop = None

    for loop, queue in entries:
        if loop.is_closed():
            continue
        try:
            if loop is running_loop:
                queue.put_nowait(decoded)
            else:
                loop.call_soon_threadsafe(queue.put_nowait, decoded)
        except RuntimeError as exc:
            logger.debug(
                "dashboard.realtime.memory_delivery_dropped",
                extra={"user_id": user_id, "error_type": type(exc).__name__},
            )


def _publish_redis(user_id: int, payload: str) -> None:
    url = _redis_url()
    if not url:
        logger.warning(
            "dashboard.realtime.redis_url_missing",
            extra={"user_id": user_id},
        )
        return
    try:
        client = _get_sync_redis(url)
        subscriber_count = client.publish(user_channel(user_id), payload)
    except Exception as exc:
        logger.warning(
            "dashboard.realtime.publish_failed",
            extra={"user_id": user_id, "error_type": type(exc).__name__},
        )
        return
    logger.debug(
        "dashboard.realtime.published",
        extra={"user_id": user_id, "subscriber_count": subscriber_count},
    )


def publish_user_event(user_id: int, event: dict[str, Any]) -> None:
    """Publish ``event`` as JSON to ``user_id``'s channel; never raises."""
    resolved_user_id = _coerce_user_id(user_id)
    if resolved_user_id is None:
        logger.warning(
            "dashboard.realtime.publish_invalid_user",
            extra={"reason": "invalid_user_id"},
        )
        return
    if not isinstance(cast(object, event), dict):
        logger.warning(
            "dashboard.realtime.publish_invalid_event",
            extra={"user_id": resolved_user_id, "reason": "event_not_object"},
        )
        return
    try:
        payload = json.dumps(
            event,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError, OverflowError) as exc:
        logger.warning(
            "dashboard.realtime.publish_serialization_failed",
            extra={"user_id": resolved_user_id, "error_type": type(exc).__name__},
        )
        return

    backend = _backend_name()
    if backend == MEMORY_BACKEND:
        _publish_memory(resolved_user_id, payload)
        return
    if backend == REDIS_BACKEND:
        _publish_redis(resolved_user_id, payload)
        return
    logger.warning(
        "dashboard.realtime.unknown_backend",
        extra={"user_id": resolved_user_id, "backend": backend},
    )


def _signal_ready(ready: asyncio.Event | None) -> None:
    if ready is not None:
        ready.set()


async def _subscribe_memory(
    user_id: int,
    *,
    ready: asyncio.Event | None = None,
) -> AsyncIterator[dict[str, Any]]:
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    entry: _MemoryEntry = (loop, queue)
    with _memory_lock:
        _memory_subscribers.setdefault(user_id, set()).add(entry)
    _signal_ready(ready)
    try:
        while True:
            yield await queue.get()
    finally:
        with _memory_lock:
            entries = _memory_subscribers.get(user_id)
            if entries is not None:
                entries.discard(entry)
                if not entries:
                    _memory_subscribers.pop(user_id, None)


async def _subscribe_redis(
    user_id: int,
    *,
    ready: asyncio.Event | None = None,
) -> AsyncIterator[dict[str, Any]]:
    url = _redis_url()
    if not url:
        logger.warning(
            "dashboard.realtime.redis_url_missing",
            extra={"user_id": user_id},
        )
        _signal_ready(ready)
        return

    channel = user_channel(user_id)
    client: Any = None
    pubsub: Any = None
    try:
        client = redis_asyncio.Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
        )
        pubsub = client.pubsub()
        await pubsub.subscribe(channel)
        _signal_ready(ready)
        while True:
            message = await pubsub.get_message(
                ignore_subscribe_messages=True,
                timeout=1.0,
            )
            if not message or message.get("type") != "message":
                continue
            data = message.get("data")
            if isinstance(data, bytes):
                data = data.decode("utf-8", errors="replace")
            if not isinstance(data, str):
                logger.warning(
                    "dashboard.realtime.redis_payload_invalid",
                    extra={"user_id": user_id, "reason": "non_text_payload"},
                )
                continue
            try:
                event = json.loads(data)
            except (TypeError, ValueError) as exc:
                logger.warning(
                    "dashboard.realtime.redis_decode_failed",
                    extra={"user_id": user_id, "error_type": type(exc).__name__},
                )
                continue
            if not isinstance(event, dict):
                logger.warning(
                    "dashboard.realtime.redis_payload_invalid",
                    extra={"user_id": user_id, "reason": "payload_not_object"},
                )
                continue
            yield event
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "dashboard.realtime.subscribe_failed",
            extra={"user_id": user_id, "error_type": type(exc).__name__},
        )
        return
    finally:
        _signal_ready(ready)
        if pubsub is not None:
            try:
                await pubsub.unsubscribe(channel)
            except Exception as exc:
                logger.debug(
                    "dashboard.realtime.unsubscribe_failed",
                    extra={"user_id": user_id, "error_type": type(exc).__name__},
                )
            try:
                await pubsub.aclose()
            except Exception as exc:
                logger.debug(
                    "dashboard.realtime.pubsub_close_failed",
                    extra={"user_id": user_id, "error_type": type(exc).__name__},
                )
        if client is not None:
            try:
                await client.aclose()
            except Exception as exc:
                logger.debug(
                    "dashboard.realtime.redis_close_failed",
                    extra={"user_id": user_id, "error_type": type(exc).__name__},
                )


async def subscribe_user_events(
    user_id: int,
    *,
    last_event_id: int | None = None,
    ready: asyncio.Event | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield live event dicts for ``user_id`` only until closed or cancelled.

    ``last_event_id`` is accepted for SSE reconnect plumbing but not replayed
    here; missed notifications are loaded from the database by the SSE view.
    When supplied, ``ready`` is set once the backend subscription is active (or
    immediately if subscribing is not possible), so callers can safely query
    the database for replay without missing events published in between.
    """
    del last_event_id
    resolved_user_id = _coerce_user_id(user_id)
    if resolved_user_id is None:
        logger.warning(
            "dashboard.realtime.subscribe_invalid_user",
            extra={"reason": "invalid_user_id"},
        )
        _signal_ready(ready)
        return
    backend = _backend_name()
    if backend == MEMORY_BACKEND:
        async for event in _subscribe_memory(resolved_user_id, ready=ready):
            yield event
        return
    if backend == REDIS_BACKEND:
        async for event in _subscribe_redis(resolved_user_id, ready=ready):
            yield event
        return
    logger.warning(
        "dashboard.realtime.subscribe_unknown_backend",
        extra={"user_id": resolved_user_id, "backend": backend},
    )
    _signal_ready(ready)
