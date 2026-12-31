"""Authenticated Server-Sent Events stream for per-user notifications.

``notification_events`` is the async Django view registered at
``/events/notifications/``. It streams named ``notification`` events for the
authenticated user only, replays recent missed rows for ``Last-Event-ID``
before live delivery, and emits a comment heartbeat while idle.

Replay resolves each target URL at stream time through
``dashboard.notifications.notification_url`` so deleted or inaccessible targets
produce ``url: None``. Live events arrive on the user's realtime channel; the
view waits for the subscription to become active before querying replay rows and
tracks duplicate ids so a notification created during handoff is never sent
twice. Replay is capped to the most recent ``SSE_REPLAY_LIMIT`` rows; older rows
remain available on the paginated notifications page.

ASGI requests stream the async iterator directly; WSGI requests (such as
``manage.py runserver``) get a synchronous bridge that pumps the same async
generator in a background thread. Log records contain numeric ids only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import suppress
from typing import Any

from asgiref.sync import sync_to_async
from dashboard import notifications, realtime
from dashboard.models import Notification
from django.db import connections
from django.http import HttpRequest, HttpResponse, JsonResponse, StreamingHttpResponse
from identity.models import User

logger = logging.getLogger(__name__)

__all__ = [
    "NOTIFICATION_EVENTS_PATH",
    "SSE_EVENT_NAME",
    "SSE_HEARTBEAT_INTERVAL",
    "SSE_REPLAY_LIMIT",
    "notification_events",
]

NOTIFICATION_EVENTS_PATH = "/events/notifications/"
SSE_EVENT_NAME = "notification"
SSE_HEARTBEAT_INTERVAL = 15.0
SSE_REPLAY_LIMIT = 200

_HEARTBEAT_CHUNK = ": heartbeat\n\n"
_STREAM_END = object()
_MAX_LAST_EVENT_ID = 2**63 - 1


class _SSEStreamingResponse(StreamingHttpResponse):
    """Close the async event iterator when the HTTP response iterator closes.

    Django's default ``StreamingHttpResponse`` wrapper chain does not propagate
    ``aclose()`` back to the source async generator, which would leave the live
    subscription and heartbeat task running after a client disconnect.
    """

    def __init__(
        self,
        streaming_content: AsyncIterator[str] | Iterator[bytes],
        *args: Any,
        **kwargs: Any,
    ) -> None:
        super().__init__(streaming_content, *args, **kwargs)
        self._iterator: Any = streaming_content

    async def __aiter__(self) -> AsyncIterator[bytes]:
        if not self.is_async:
            async for part in super().__aiter__():
                yield part
            return

        iterator: Any = self._iterator
        try:
            async for part in iterator:
                yield self.make_bytes(part)
        finally:
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                await aclose()


def _sync_sse_stream(stream: AsyncIterator[str]) -> Iterator[bytes]:
    """Serve an async SSE generator synchronously for WSGI servers."""
    chunks: queue.Queue[bytes | BaseException | None] = queue.Queue()
    task_holder: list[asyncio.Task[None] | None] = [None]

    def _pump() -> None:
        async def _consume() -> None:
            task_holder[0] = asyncio.current_task()
            try:
                async for part in stream:
                    chunks.put(
                        part.encode("utf-8") if isinstance(part, str) else bytes(part)
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                chunks.put(exc)
            else:
                chunks.put(None)

        try:
            asyncio.run(_consume())
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            chunks.put(exc)

    thread = threading.Thread(target=_pump, daemon=True, name="sse-wsgi-pump")
    thread.start()
    try:
        while True:
            chunk = chunks.get()
            if chunk is None:
                return
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk
    finally:
        task = task_holder[0]
        if task is not None and not task.done():
            task.get_loop().call_soon_threadsafe(task.cancel)
        thread.join(timeout=2.0)


def _sse_response(
    stream: AsyncIterator[str],
    *,
    is_asgi: bool = True,
) -> StreamingHttpResponse:
    content: AsyncIterator[str] | Iterator[bytes] = (
        stream if is_asgi else _sync_sse_stream(stream)
    )
    response = _SSEStreamingResponse(
        content,
        content_type="text/event-stream; charset=utf-8",
    )
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


async def _close_db_connections() -> None:
    """Release DB connections opened on the request thread before streaming."""
    await sync_to_async(connections.close_all, thread_sensitive=True)()


def _resolve_authenticated_user(request: HttpRequest) -> User | None:
    """Resolve ``request.user`` in a sync thread and require a saved user."""
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    if not isinstance(user, User):
        return None
    pk = getattr(user, "pk", None)
    if isinstance(pk, bool) or not isinstance(pk, int) or pk <= 0:
        return None
    return user


def _parse_last_event_id(raw_header: str | None, *, user_id: int) -> int | None:
    if raw_header is None:
        return None
    stripped = raw_header.strip()
    if not stripped:
        logger.warning(
            "dashboard.sse.last_event_id_invalid",
            extra={
                "user_id": user_id,
                "reason": "empty",
                "header_length": len(raw_header),
            },
        )
        return None
    if not (stripped.isascii() and stripped.isdigit()):
        logger.warning(
            "dashboard.sse.last_event_id_invalid",
            extra={
                "user_id": user_id,
                "reason": "not_non_negative_integer",
                "header_length": len(raw_header),
            },
        )
        return None
    try:
        parsed = int(stripped)
    except ValueError:
        logger.warning(
            "dashboard.sse.last_event_id_invalid",
            extra={
                "user_id": user_id,
                "reason": "conversion_failed",
                "header_length": len(raw_header),
            },
        )
        return None
    if parsed > _MAX_LAST_EVENT_ID:
        logger.warning(
            "dashboard.sse.last_event_id_invalid",
            extra={
                "user_id": user_id,
                "reason": "out_of_range",
                "header_length": len(raw_header),
            },
        )
        return None
    return parsed


def _load_replay_payloads(
    user: User,
    user_id: int,
    last_event_id: int,
) -> list[dict[str, Any]]:
    """Load and serialize recent notifications newer than ``last_event_id``."""
    queryset = (
        Notification.objects.filter(recipient_id=user_id, pk__gt=last_event_id)
        .select_related("actor", "content_type")
        .order_by("-pk")
    )
    limit = SSE_REPLAY_LIMIT
    recent = list(queryset[: limit + 1])
    if len(recent) > limit:
        recent = recent[:limit]
        logger.info(
            "dashboard.sse.replay_truncated",
            extra={
                "user_id": user_id,
                "last_event_id": last_event_id,
                "replay_limit": limit,
            },
        )
    context = notifications.NotificationAccessContext.for_notifications(recent, user)
    payloads: list[dict[str, Any]] = []
    for notification in reversed(recent):
        notification_id = notification.pk
        if (
            isinstance(notification_id, bool)
            or not isinstance(notification_id, int)
            or notification_id <= 0
        ):
            logger.error(
                "dashboard.sse.serialize_failed",
                extra={
                    "user_id": user_id,
                    "notification_id": 0,
                    "error_type": "InvalidNotificationId",
                },
            )
            continue
        try:
            payload: dict[str, Any] = {
                "id": notification_id,
                "verb": notification.verb,
                "url": notifications.notification_url(
                    notification, user, context=context
                ),
                "created_at": notification.created_at.isoformat(),
            }
        except Exception as exc:
            logger.error(
                "dashboard.sse.serialize_failed",
                extra={
                    "user_id": user_id,
                    "notification_id": notification_id,
                    "error_type": type(exc).__name__,
                },
            )
            continue
        payloads.append(payload)
    return payloads


def _prepare_live_event(event: object, *, user_id: int) -> dict[str, Any] | None:
    """Validate a published event and keep only the SSE payload keys."""
    if not isinstance(event, dict):
        logger.warning(
            "dashboard.sse.live_event_invalid",
            extra={"user_id": user_id, "reason": "not_object"},
        )
        return None

    raw_id = event.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
        logger.warning(
            "dashboard.sse.live_event_invalid",
            extra={"user_id": user_id, "reason": "invalid_id"},
        )
        return None

    verb = event.get("verb")
    if not isinstance(verb, str) or verb not in Notification.Verb.values:
        logger.warning(
            "dashboard.sse.live_event_invalid",
            extra={
                "user_id": user_id,
                "notification_id": raw_id,
                "reason": "invalid_verb",
            },
        )
        return None

    url = event.get("url")
    if url is not None and not isinstance(url, str):
        logger.warning(
            "dashboard.sse.live_event_invalid",
            extra={
                "user_id": user_id,
                "notification_id": raw_id,
                "reason": "invalid_url",
            },
        )
        return None

    created_at = event.get("created_at")
    if not isinstance(created_at, str) or not created_at:
        logger.warning(
            "dashboard.sse.live_event_invalid",
            extra={
                "user_id": user_id,
                "notification_id": raw_id,
                "reason": "invalid_created_at",
            },
        )
        return None

    return {
        "id": raw_id,
        "verb": verb,
        "url": url,
        "created_at": created_at,
    }


def _format_sse_event(payload: dict[str, Any]) -> str:
    data = json.dumps(
        payload,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return f"event: {SSE_EVENT_NAME}\nid: {payload['id']}\ndata: {data}\n\n"


async def _pump_live_events(
    user_id: int,
    queue: asyncio.Queue[dict[str, Any] | object],
    ready: asyncio.Event,
) -> None:
    subscription = None
    try:
        subscription = realtime.subscribe_user_events(user_id, ready=ready)
        async for event in subscription:
            await queue.put(event)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error(
            "dashboard.sse.live_pump_failed",
            extra={"user_id": user_id, "error_type": type(exc).__name__},
        )
    finally:
        ready.set()
        try:
            aclose = getattr(subscription, "aclose", None)
            if aclose is not None:
                with suppress(asyncio.CancelledError):
                    await aclose()
        except Exception as exc:
            logger.warning(
                "dashboard.sse.subscription_close_failed",
                extra={"user_id": user_id, "error_type": type(exc).__name__},
            )
        finally:
            queue.put_nowait(_STREAM_END)


async def _notification_event_stream(
    user: User,
    user_id: int,
    last_event_id: int | None,
) -> AsyncIterator[str]:
    live_queue: asyncio.Queue[dict[str, Any] | object] = asyncio.Queue()
    ready = asyncio.Event()
    live_task = asyncio.create_task(_pump_live_events(user_id, live_queue, ready))
    get_task: asyncio.Task[dict[str, Any] | object] | None = None
    sent_ids: set[int] = set()
    replayed_count = 0
    sent_count = 0
    close_reason = "completed"

    logger.info(
        "dashboard.sse.stream_opened",
        extra={"user_id": user_id, "last_event_id": last_event_id},
    )
    try:
        # Wait until the backend subscription is active before the replay query
        # so a notification created during handoff lands in replay or live.
        await ready.wait()

        if last_event_id is not None:
            try:
                payloads = await sync_to_async(
                    _load_replay_payloads,
                    thread_sensitive=True,
                )(user, user_id, last_event_id)
            finally:
                await _close_db_connections()
            for payload in payloads:
                event_id = payload["id"]
                if event_id <= last_event_id or event_id in sent_ids:
                    continue
                sent_ids.add(event_id)
                replayed_count += 1
                sent_count += 1
                yield _format_sse_event(payload)
            logger.info(
                "dashboard.sse.replay_completed",
                extra={
                    "user_id": user_id,
                    "last_event_id": last_event_id,
                    "replayed_count": replayed_count,
                },
            )

        loop = asyncio.get_running_loop()
        next_heartbeat = loop.time() + SSE_HEARTBEAT_INTERVAL
        while True:
            if get_task is None:
                get_task = asyncio.create_task(live_queue.get())
            timeout = next_heartbeat - loop.time()
            if timeout <= 0:
                yield _HEARTBEAT_CHUNK
                next_heartbeat = loop.time() + SSE_HEARTBEAT_INTERVAL
                continue

            done, _ = await asyncio.wait({get_task}, timeout=timeout)
            if not done:
                yield _HEARTBEAT_CHUNK
                next_heartbeat = loop.time() + SSE_HEARTBEAT_INTERVAL
                continue

            event = get_task.result()
            get_task = None
            if event is _STREAM_END:
                close_reason = "live_stream_ended"
                logger.info(
                    "dashboard.sse.live_stream_ended",
                    extra={"user_id": user_id, "sent_count": sent_count},
                )
                break

            live_payload = _prepare_live_event(event, user_id=user_id)
            if live_payload is None:
                continue
            event_id = live_payload["id"]
            if event_id in sent_ids:
                continue
            if last_event_id is not None and event_id <= last_event_id:
                continue
            sent_ids.add(event_id)
            sent_count += 1
            yield _format_sse_event(live_payload)
    except asyncio.CancelledError:
        close_reason = "client_disconnected"
        raise
    except GeneratorExit:
        close_reason = "client_disconnected"
        raise
    except Exception as exc:
        close_reason = "error"
        logger.error(
            "dashboard.sse.stream_failed",
            extra={"user_id": user_id, "error_type": type(exc).__name__},
        )
        raise
    finally:
        if get_task is not None and not get_task.done():
            get_task.cancel()
            with suppress(asyncio.CancelledError):
                await get_task
        if not live_task.done():
            live_task.cancel()
        with suppress(asyncio.CancelledError):
            await live_task
        logger.info(
            "dashboard.sse.stream_closed",
            extra={
                "user_id": user_id,
                "reason": close_reason,
                "replayed_count": replayed_count,
                "sent_count": sent_count,
            },
        )


async def notification_events(
    request: HttpRequest,
) -> HttpResponse | StreamingHttpResponse:
    """Stream authenticated notifications for ``request.user`` as SSE."""
    try:
        user = await sync_to_async(
            _resolve_authenticated_user,
            thread_sensitive=True,
        )(request)
    finally:
        await _close_db_connections()
    if user is None:
        logger.warning(
            "dashboard.sse.auth_required",
            extra={"method": request.method},
        )
        return JsonResponse({"error": "authentication_required"}, status=401)

    if request.method != "GET":
        logger.warning(
            "dashboard.sse.method_not_allowed",
            extra={"user_id": user.pk, "method": request.method},
        )
        response = JsonResponse({"error": "method_not_allowed"}, status=405)
        response["Allow"] = "GET"
        return response

    user_id = user.pk
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        logger.warning(
            "dashboard.sse.auth_required",
            extra={"method": request.method},
        )
        return JsonResponse({"error": "authentication_required"}, status=401)

    last_event_id = _parse_last_event_id(
        request.headers.get("Last-Event-ID"),
        user_id=user_id,
    )
    stream = _notification_event_stream(
        user=user,
        user_id=user_id,
        last_event_id=last_event_id,
    )
    return _sse_response(stream, is_asgi=hasattr(request, "scope"))
