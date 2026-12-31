"""Tests for the authenticated notification SSE endpoint."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Iterator
from contextlib import suppress
from typing import Any, cast
from wsgiref.handlers import BaseHandler

import pytest
from asgiref.sync import sync_to_async
from dashboard import notifications, realtime, sse
from dashboard.models import Notification
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.db import connections
from django.http import HttpRequest, HttpResponse
from django.test import (
    AsyncClient,
    AsyncRequestFactory,
    RequestFactory,
    override_settings,
)
from django.urls import path, reverse
from graph.models import Block
from identity.models import User


def _onboarding_stub(request: HttpRequest) -> HttpResponse:
    del request
    return HttpResponse("onboarding")


urlpatterns = [
    path("onboarding", _onboarding_stub, name="onboarding"),
    path(
        sse.NOTIFICATION_EVENTS_PATH.lstrip("/"),
        sse.notification_events,
        name="notification_events",
    ),
]


@pytest.fixture(autouse=True)
def _clean_state() -> Iterator[None]:
    with realtime._memory_lock:
        realtime._memory_subscribers.clear()
    yield
    with realtime._memory_lock:
        realtime._memory_subscribers.clear()

    async def _close_async_thread_connections() -> None:
        await sync_to_async(connections.close_all, thread_sensitive=True)()

    asyncio.run(_close_async_thread_connections())


def _extra(record: logging.LogRecord, key: str) -> Any:
    return vars(record).get(key)


def _make_user(username: str) -> User:
    return User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
    )


def _make_unsaved_user(user_id: int) -> User:
    return User(id=user_id, username="streamer", email="streamer@example.com")


def _create_notification(
    recipient: User,
    verb: str = Notification.Verb.REPLY,
    *,
    actor: User | None = None,
    target: User | None = None,
) -> Notification:
    content_type = (
        ContentType.objects.get_for_model(target) if target is not None else None
    )
    object_id = target.pk if target is not None else None
    return Notification.objects.create(
        recipient=recipient,
        actor=actor,
        verb=verb,
        content_type=content_type,
        object_id=object_id,
    )


def _make_request(
    user: object,
    *,
    headers: dict[str, str] | None = None,
    method: str = "get",
) -> Any:
    factory = AsyncRequestFactory()
    request = getattr(factory, method)(
        sse.NOTIFICATION_EVENTS_PATH,
        headers=headers or {},
    )
    request.user = user
    return request


async def _wait_until_subscribed(user_id: int) -> None:
    for _ in range(100):
        with realtime._memory_lock:
            if realtime._memory_subscribers.get(user_id):
                return
        await asyncio.sleep(0)
    raise AssertionError("subscriber did not register")


async def _wait_until_unsubscribed(user_id: int) -> None:
    for _ in range(100):
        with realtime._memory_lock:
            if not realtime._memory_subscribers.get(user_id):
                return
        await asyncio.sleep(0)
    raise AssertionError("subscriber did not unregister")


def _decode_chunk(chunk: bytes | str) -> str:
    if isinstance(chunk, bytes):
        return chunk.decode("utf-8")
    return chunk


def _parse_event_chunk(chunk: bytes | str) -> tuple[int, dict[str, Any]]:
    text = _decode_chunk(chunk)
    assert text.endswith("\n\n")
    lines = text.rstrip("\n").split("\n")
    assert lines[0] == "event: notification"
    assert lines[1].startswith("id: ")
    assert lines[2].startswith("data: ")
    event_id = int(lines[1].removeprefix("id: "))
    payload = json.loads(lines[2].removeprefix("data: "))
    assert set(payload) == {"id", "verb", "url", "created_at"}
    assert payload["id"] == event_id
    return event_id, payload


async def _read_chunks(response: Any, count: int) -> list[bytes]:
    iterator = aiter(response)
    chunks: list[bytes] = []
    try:
        for _ in range(count):
            chunks.append(await asyncio.wait_for(anext(iterator), timeout=2.0))
    finally:
        await iterator.aclose()
    return chunks


def test_anonymous_request_returns_401_json(
    caplog: pytest.LogCaptureFixture,
) -> None:
    request = _make_request(AnonymousUser())

    with caplog.at_level(logging.WARNING, logger="dashboard.sse"):
        response = asyncio.run(sse.notification_events(request))

    assert response.status_code in {401, 403}
    assert response["Content-Type"].startswith("application/json")
    assert "Location" not in response
    assert json.loads(response.content) == {"error": "authentication_required"}
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.sse.auth_required"
    ]
    assert len(records) == 1
    assert _extra(records[0], "method") == "GET"


@override_settings(ROOT_URLCONF=__name__)
def test_anonymous_urlconf_request_is_not_redirected() -> None:
    async def scenario() -> Any:
        client = AsyncClient()
        return await client.get(sse.NOTIFICATION_EVENTS_PATH)

    response = asyncio.run(scenario())

    assert response.status_code == 401
    assert response["Content-Type"].startswith("application/json")
    assert "Location" not in response
    assert json.loads(response.content) == {"error": "authentication_required"}


def test_authenticated_response_has_sse_headers() -> None:
    user = _make_unsaved_user(7)

    response = asyncio.run(sse.notification_events(_make_request(user)))

    assert response.status_code == 200
    assert response.streaming is True
    assert response["Content-Type"] == "text/event-stream; charset=utf-8"
    assert response["Cache-Control"] == "no-cache"
    assert response["X-Accel-Buffering"] == "no"
    assert "Connection" not in response
    assert "Keep-Alive" not in response
    assert "Transfer-Encoding" not in response
    handler = BaseHandler()
    handler.start_response("200 OK", list(response.items()))
    assert handler.headers["Content-Type"] == "text/event-stream; charset=utf-8"
    assert handler.headers["Cache-Control"] == "no-cache"
    assert handler.headers["X-Accel-Buffering"] == "no"


def test_wsgi_request_produces_sync_stream_that_emits_heartbeats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sse, "SSE_HEARTBEAT_INTERVAL", 0.01)
    user = _make_unsaved_user(99)
    request = RequestFactory().get(sse.NOTIFICATION_EVENTS_PATH)
    request.user = user

    response = asyncio.run(sse.notification_events(request))

    assert response.status_code == 200
    assert response.streaming is True
    assert response.is_async is False
    iterator = iter(response)
    chunks: list[bytes] = []
    try:
        chunks.append(next(iterator))
        chunks.append(next(iterator))
    finally:
        response.close()
    assert chunks == [b": heartbeat\n\n", b": heartbeat\n\n"]
    asyncio.run(_wait_until_unsubscribed(user.pk))


def _count_open_connections() -> int:
    return sum(
        1
        for connection in connections.all(initialized_only=True)
        if connection.connection is not None
    )


async def _open_db_connection_count() -> int:
    return await sync_to_async(_count_open_connections, thread_sensitive=True)()


@pytest.mark.django_db(transaction=True)
def test_sse_view_releases_db_connection_opened_during_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    viewer = _make_user("viewer")

    def _resolve_with_db(request: HttpRequest) -> User:
        del request
        return User.objects.get(pk=viewer.pk)

    monkeypatch.setattr(sse, "_resolve_authenticated_user", _resolve_with_db)

    async def scenario() -> int:
        response = await sse.notification_events(_make_request(viewer))
        assert response.status_code == 200
        return await _open_db_connection_count()

    assert asyncio.run(scenario()) == 0


@pytest.mark.django_db(transaction=True)
def test_replay_releases_db_connection_before_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sse, "SSE_HEARTBEAT_INTERVAL", 0.05)
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    notification = _create_notification(viewer, Notification.Verb.MENTION, actor=actor)

    async def scenario() -> int:
        response = await sse.notification_events(
            _make_request(
                viewer,
                headers={"Last-Event-ID": str(notification.pk - 1)},
            )
        )
        iterator = aiter(response)
        try:
            chunk = await asyncio.wait_for(anext(iterator), timeout=2.0)
            assert _parse_event_chunk(chunk)[0] == notification.pk
            return await _open_db_connection_count()
        finally:
            await iterator.aclose()
            await _wait_until_unsubscribed(viewer.pk)

    assert asyncio.run(scenario()) == 0


def test_authenticated_non_get_returns_405_json(
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = _make_unsaved_user(9)
    request = _make_request(user, method="post")

    with caplog.at_level(logging.WARNING, logger="dashboard.sse"):
        response = asyncio.run(sse.notification_events(request))

    assert response.status_code == 405
    assert response["Content-Type"].startswith("application/json")
    assert response["Allow"] == "GET"
    assert json.loads(response.content) == {"error": "method_not_allowed"}
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.sse.method_not_allowed"
    ]
    assert len(records) == 1
    assert _extra(records[0], "user_id") == 9


@pytest.mark.django_db(transaction=True)
def test_last_event_id_replays_only_users_newer_notifications_in_order(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(sse, "SSE_HEARTBEAT_INTERVAL", 0.01)
    viewer = _make_user("viewer")
    other = _make_user("other")
    actor = _make_user("actor")
    visible_owner = _make_user("visible_owner")
    deleted_owner = _make_user("deleted_owner")
    blocked_owner = _make_user("blocked_owner")

    n_old = _create_notification(viewer, actor=actor)
    n_other = _create_notification(other, Notification.Verb.MENTION, actor=actor)
    n_mid = _create_notification(
        viewer,
        Notification.Verb.CONNECTION_REQUEST,
        actor=visible_owner,
        target=visible_owner,
    )
    n_deleted = _create_notification(
        viewer,
        Notification.Verb.PROFILE_POST,
        actor=deleted_owner,
        target=deleted_owner,
    )
    n_blocked = _create_notification(
        viewer,
        Notification.Verb.REPLY,
        actor=blocked_owner,
        target=blocked_owner,
    )
    n_new = _create_notification(viewer, Notification.Verb.MENTION, actor=actor)

    deleted_owner.delete()
    Block.objects.create(blocker=viewer, blocked=blocked_owner)

    expected = (
        (
            n_mid.pk,
            "connection_request",
            reverse("profile", args=[visible_owner.username]),
        ),
        (n_deleted.pk, "profile_post", None),
        (n_blocked.pk, "reply", None),
        (n_new.pk, "mention", notifications.NOTIFICATIONS_FALLBACK_URL),
    )
    expected_created = {
        n_mid.pk: n_mid.created_at.isoformat(),
        n_deleted.pk: n_deleted.created_at.isoformat(),
        n_blocked.pk: n_blocked.created_at.isoformat(),
        n_new.pk: n_new.created_at.isoformat(),
    }
    header_cases = (
        ("Last-Event-ID", str(n_old.pk)),
        ("last-event-id", str(n_other.pk)),
    )

    async def scenario() -> list[tuple[list[tuple[int, dict[str, Any]]], bytes]]:
        results: list[tuple[list[tuple[int, dict[str, Any]]], bytes]] = []
        for header_name, header_value in header_cases:
            request = _make_request(
                viewer,
                headers={header_name: header_value},
            )
            response = await sse.notification_events(request)
            chunks = await _read_chunks(response, len(expected) + 1)
            parsed = [_parse_event_chunk(chunk) for chunk in chunks[:-1]]
            results.append((parsed, chunks[-1]))
        return results

    with caplog.at_level(logging.INFO, logger="dashboard.sse"):
        results = asyncio.run(scenario())

    assert len(results) == len(header_cases)
    for parsed, trailing_chunk in results:
        assert _decode_chunk(trailing_chunk) == ": heartbeat\n\n"
        assert [event_id for event_id, _ in parsed] == [item[0] for item in expected]
        for (event_id, payload), (_, verb, url) in zip(
            parsed,
            expected,
            strict=True,
        ):
            assert payload == {
                "id": event_id,
                "verb": verb,
                "url": url,
                "created_at": expected_created[event_id],
            }

    replay_records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.sse.replay_completed"
    ]
    assert len(replay_records) == len(header_cases)
    for record in replay_records:
        assert _extra(record, "user_id") == viewer.pk
        assert _extra(record, "replayed_count") == len(expected)

    with realtime._memory_lock:
        assert viewer.pk not in realtime._memory_subscribers


@pytest.mark.parametrize(
    ("raw_header", "reason"),
    [
        ("abc", "not_non_negative_integer"),
        ("-5", "not_non_negative_integer"),
        ("", "empty"),
        ("1.5", "not_non_negative_integer"),
        ("0x10", "not_non_negative_integer"),
        ("1" * 5000, "conversion_failed"),
        (str(2**63), "out_of_range"),
    ],
)
def test_invalid_last_event_id_is_ignored_and_logged(
    raw_header: str,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(sse, "SSE_HEARTBEAT_INTERVAL", 0.01)
    user = _make_unsaved_user(42)

    async def scenario() -> bytes:
        request = _make_request(user, headers={"Last-Event-ID": raw_header})
        response = await sse.notification_events(request)
        iterator = aiter(response)
        try:
            return await asyncio.wait_for(anext(iterator), timeout=1.0)
        finally:
            await iterator.aclose()

    with caplog.at_level(logging.WARNING, logger="dashboard.sse"):
        chunk = asyncio.run(scenario())

    assert _decode_chunk(chunk) == ": heartbeat\n\n"
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.sse.last_event_id_invalid"
    ]
    assert len(records) == 1
    assert _extra(records[0], "user_id") == 42
    assert _extra(records[0], "reason") == reason


def test_heartbeat_emitted_while_idle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert sse.SSE_HEARTBEAT_INTERVAL == 15.0
    monkeypatch.setattr(sse, "SSE_HEARTBEAT_INTERVAL", 0.01)
    user = _make_unsaved_user(55)

    async def scenario() -> list[str]:
        response = await sse.notification_events(_make_request(user))
        iterator = aiter(response)
        chunks: list[str] = []
        try:
            chunks.append(_decode_chunk(await asyncio.wait_for(anext(iterator), 1.0)))
            chunks.append(_decode_chunk(await asyncio.wait_for(anext(iterator), 1.0)))
        finally:
            await iterator.aclose()
        await _wait_until_unsubscribed(user.pk)
        return chunks

    assert asyncio.run(scenario()) == [": heartbeat\n\n", ": heartbeat\n\n"]


def test_live_publish_delivers_event_and_cleans_up_on_close(
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = _make_unsaved_user(77)
    event = {
        "id": 77,
        "verb": "reply",
        "url": "/forums/general/threads/3/",
        "created_at": "2026-01-01T00:00:00+00:00",
    }

    async def scenario() -> bytes:
        response = await sse.notification_events(_make_request(user))
        iterator = aiter(response)
        next_chunk = asyncio.create_task(anext(iterator))
        chunk: bytes | None = None
        try:
            await _wait_until_subscribed(user.pk)
            realtime.publish_user_event(user.pk, event)
            chunk = await asyncio.wait_for(next_chunk, timeout=2.0)
        finally:
            if not next_chunk.done():
                next_chunk.cancel()
                with suppress(asyncio.CancelledError):
                    await next_chunk
            await iterator.aclose()
        await _wait_until_unsubscribed(user.pk)
        assert chunk is not None
        return chunk

    with caplog.at_level(logging.INFO, logger="dashboard.sse"):
        chunk = asyncio.run(scenario())

    assert _parse_event_chunk(chunk) == (77, event)
    with realtime._memory_lock:
        assert user.pk not in realtime._memory_subscribers
    closed_records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.sse.stream_closed"
    ]
    assert len(closed_records) == 1
    assert _extra(closed_records[0], "user_id") == 77
    assert _extra(closed_records[0], "reason") == "client_disconnected"
    assert _extra(closed_records[0], "sent_count") == 1
    for record in caplog.records:
        rendered = " ".join(str(value) for value in vars(record).values())
        assert "streamer" not in rendered
        assert "streamer@example.com" not in rendered


@pytest.mark.django_db(transaction=True)
def test_notify_publishes_live_event_without_replaying_snapshot() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    old_notification = _create_notification(
        viewer,
        Notification.Verb.MENTION,
        actor=actor,
    )

    async def scenario() -> tuple[int, dict[str, Any], Notification]:
        response = await sse.notification_events(_make_request(viewer))
        iterator = aiter(response)
        next_chunk = asyncio.create_task(anext(iterator))
        try:
            await _wait_until_subscribed(viewer.pk)
            created = await sync_to_async(
                notifications.notify,
                thread_sensitive=True,
            )(
                viewer,
                Notification.Verb.REPLY,
                actor=actor,
            )
            assert created is not None
            chunk = await asyncio.wait_for(next_chunk, timeout=2.0)
        finally:
            if not next_chunk.done():
                next_chunk.cancel()
                with suppress(asyncio.CancelledError):
                    await next_chunk
            await iterator.aclose()
        event_id, payload = _parse_event_chunk(chunk)
        return event_id, payload, created

    event_id, payload, created = asyncio.run(scenario())

    assert event_id == created.pk
    assert event_id != old_notification.pk
    assert payload == {
        "id": created.pk,
        "verb": "reply",
        "url": notifications.NOTIFICATIONS_FALLBACK_URL,
        "created_at": created.created_at.isoformat(),
    }


def test_live_malformed_events_are_skipped_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = _make_unsaved_user(88)
    malformed: list[Any] = [
        {"id": True, "verb": "reply", "url": "/x", "created_at": "2026-01-01"},
        {"id": 5, "verb": "bogus", "url": "/x", "created_at": "2026-01-01"},
        {"id": 6, "verb": "reply", "url": 123, "created_at": "2026-01-01"},
        {"id": 7, "verb": "reply", "url": "/x", "created_at": ""},
    ]
    valid = {
        "id": 8,
        "verb": "mention",
        "url": None,
        "created_at": "2026-02-02T00:00:00+00:00",
    }

    async def scenario() -> bytes:
        response = await sse.notification_events(_make_request(user))
        iterator = aiter(response)
        next_chunk = asyncio.create_task(anext(iterator))
        try:
            await _wait_until_subscribed(user.pk)
            for event in malformed:
                realtime.publish_user_event(user.pk, cast(Any, event))
            realtime.publish_user_event(user.pk, valid)
            return await asyncio.wait_for(next_chunk, timeout=2.0)
        finally:
            if not next_chunk.done():
                next_chunk.cancel()
                with suppress(asyncio.CancelledError):
                    await next_chunk
            await iterator.aclose()

    with caplog.at_level(logging.WARNING, logger="dashboard.sse"):
        chunk = asyncio.run(scenario())

    assert _parse_event_chunk(chunk) == (8, valid)
    reasons = {
        _extra(record, "reason")
        for record in caplog.records
        if record.getMessage() == "dashboard.sse.live_event_invalid"
    }
    assert reasons == {
        "invalid_id",
        "invalid_verb",
        "invalid_url",
        "invalid_created_at",
    }


def test_prepare_live_event_rejects_non_object(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="dashboard.sse"):
        result = sse._prepare_live_event(cast(Any, "not-a-dict"), user_id=88)

    assert result is None
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.sse.live_event_invalid"
    ]
    assert len(records) == 1
    assert _extra(records[0], "reason") == "not_object"


def test_cross_user_live_isolation() -> None:
    user_a = _make_unsaved_user(201)
    user_b = _make_unsaved_user(202)
    event_a = {
        "id": 6,
        "verb": "reply",
        "url": "/notifications/",
        "created_at": "2026-01-02T00:00:00+00:00",
    }
    event_b = {
        "id": 5,
        "verb": "mention",
        "url": "/notifications/",
        "created_at": "2026-01-01T00:00:00+00:00",
    }

    async def scenario() -> bytes:
        response = await sse.notification_events(_make_request(user_a))
        iterator = aiter(response)
        next_chunk = asyncio.create_task(anext(iterator))
        try:
            await _wait_until_subscribed(user_a.pk)
            realtime.publish_user_event(user_b.pk, event_b)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(next_chunk), timeout=0.05)
            realtime.publish_user_event(user_a.pk, event_a)
            return await asyncio.wait_for(next_chunk, timeout=2.0)
        finally:
            if not next_chunk.done():
                next_chunk.cancel()
                with suppress(asyncio.CancelledError):
                    await next_chunk
            await iterator.aclose()

    assert _parse_event_chunk(asyncio.run(scenario())) == (6, event_a)


def test_disconnect_cancellation_unsubscribes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = _make_unsaved_user(66)

    async def scenario() -> None:
        response = await sse.notification_events(_make_request(user))
        iterator = aiter(response)
        waiter = asyncio.create_task(anext(iterator))
        await _wait_until_subscribed(user.pk)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await iterator.aclose()
        await _wait_until_unsubscribed(user.pk)

    with caplog.at_level(logging.INFO, logger="dashboard.sse"):
        asyncio.run(scenario())

    closed_records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.sse.stream_closed"
    ]
    assert len(closed_records) == 1
    assert _extra(closed_records[0], "reason") == "client_disconnected"
    assert _extra(closed_records[0], "sent_count") == 0
    with realtime._memory_lock:
        assert user.pk not in realtime._memory_subscribers


@pytest.mark.django_db(transaction=True)
def test_replay_live_duplicate_and_stale_ids_are_not_resent(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    n_old = _create_notification(viewer, Notification.Verb.MENTION, actor=actor)
    n_new = _create_notification(viewer, Notification.Verb.REPLY, actor=actor)
    monkeypatch.setattr(sse, "SSE_HEARTBEAT_INTERVAL", 0.05)
    duplicate_event = {
        "id": n_new.pk,
        "verb": "reply",
        "url": notifications.NOTIFICATIONS_FALLBACK_URL,
        "created_at": n_new.created_at.isoformat(),
    }
    stale_event = {
        "id": n_old.pk,
        "verb": "mention",
        "url": notifications.NOTIFICATIONS_FALLBACK_URL,
        "created_at": n_old.created_at.isoformat(),
    }

    async def scenario() -> list[bytes]:
        response = await sse.notification_events(
            _make_request(
                viewer,
                headers={"Last-Event-ID": str(n_old.pk)},
            )
        )
        iterator = aiter(response)
        chunks: list[bytes] = []
        try:
            chunks.append(await asyncio.wait_for(anext(iterator), timeout=2.0))
            await _wait_until_subscribed(viewer.pk)
            realtime.publish_user_event(viewer.pk, duplicate_event)
            realtime.publish_user_event(viewer.pk, stale_event)
            chunks.append(await asyncio.wait_for(anext(iterator), timeout=2.0))
        finally:
            await iterator.aclose()
        await _wait_until_unsubscribed(viewer.pk)
        return chunks

    with caplog.at_level(logging.INFO, logger="dashboard.sse"):
        chunks = asyncio.run(scenario())

    assert _parse_event_chunk(chunks[0])[0] == n_new.pk
    assert _decode_chunk(chunks[1]) == ": heartbeat\n\n"
    closed_records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.sse.stream_closed"
    ]
    assert len(closed_records) == 1
    assert _extra(closed_records[0], "replayed_count") == 1
    assert _extra(closed_records[0], "sent_count") == 1


@pytest.mark.django_db(transaction=True)
def test_replay_serialization_failure_logs_and_skips_notification(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    failing = _create_notification(viewer, Notification.Verb.REPLY, actor=actor)
    working = _create_notification(viewer, Notification.Verb.MENTION, actor=actor)
    original_notification_url = notifications.notification_url

    def _fake_notification_url(
        notification: Notification,
        user: User,
        *,
        context: notifications.NotificationAccessContext | None = None,
    ) -> str | None:
        if notification.pk == failing.pk:
            raise RuntimeError("target lookup exploded")
        return original_notification_url(notification, user, context=context)

    monkeypatch.setattr(
        notifications,
        "notification_url",
        _fake_notification_url,
    )

    async def scenario() -> bytes:
        response = await sse.notification_events(
            _make_request(
                viewer,
                headers={"Last-Event-ID": str(failing.pk - 1)},
            )
        )
        chunks = await _read_chunks(response, 1)
        await _wait_until_unsubscribed(viewer.pk)
        return chunks[0]

    with caplog.at_level(logging.INFO, logger="dashboard.sse"):
        chunk = asyncio.run(scenario())

    event_id, payload = _parse_event_chunk(chunk)
    assert event_id == working.pk
    assert payload["id"] == working.pk
    assert payload["url"] == notifications.NOTIFICATIONS_FALLBACK_URL
    error_records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.sse.serialize_failed"
    ]
    assert len(error_records) == 1
    record = error_records[0]
    assert _extra(record, "user_id") == viewer.pk
    assert _extra(record, "notification_id") == failing.pk
    assert _extra(record, "error_type") == "RuntimeError"
    rendered = " ".join(str(value) for value in vars(record).values())
    assert "viewer" not in rendered
    assert "viewer@example.com" not in rendered
    assert "actor" not in rendered
    assert "actor@example.com" not in rendered


@pytest.mark.django_db(transaction=True)
def test_replay_is_capped_to_most_recent_notifications(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    monkeypatch.setattr(sse, "SSE_REPLAY_LIMIT", 2)
    monkeypatch.setattr(sse, "SSE_HEARTBEAT_INTERVAL", 0.01)
    created = [
        _create_notification(viewer, Notification.Verb.REPLY, actor=actor)
        for _ in range(3)
    ]

    async def scenario() -> list[bytes]:
        response = await sse.notification_events(
            _make_request(viewer, headers={"Last-Event-ID": "0"})
        )
        return await _read_chunks(response, 3)

    with caplog.at_level(logging.INFO, logger="dashboard.sse"):
        chunks = asyncio.run(scenario())

    parsed = [_parse_event_chunk(chunk) for chunk in chunks[:-1]]
    assert [event_id for event_id, _ in parsed] == [created[1].pk, created[2].pk]
    assert _decode_chunk(chunks[-1]) == ": heartbeat\n\n"
    truncated_records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.sse.replay_truncated"
    ]
    assert len(truncated_records) == 1
    assert _extra(truncated_records[0], "user_id") == viewer.pk
    assert _extra(truncated_records[0], "replay_limit") == 2


@pytest.mark.django_db(transaction=True)
def test_stream_waits_for_subscription_ready_before_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    notification = _create_notification(viewer, Notification.Verb.MENTION, actor=actor)

    async def scenario() -> bytes:
        entered = asyncio.Event()
        release = asyncio.Event()
        replay_calls: list[int] = []

        async def _fake_subscribe(
            user_id: int,
            *,
            last_event_id: int | None = None,
            ready: asyncio.Event | None = None,
        ) -> AsyncIterator[dict[str, Any]]:
            del last_event_id
            assert user_id == viewer.pk
            entered.set()
            await release.wait()
            if ready is not None:
                ready.set()
            if ready is None:
                yield {}

        def _fake_load_replay(
            user: User,
            user_id: int,
            last_event_id: int,
        ) -> list[dict[str, Any]]:
            assert user.pk == viewer.pk
            assert user_id == viewer.pk
            replay_calls.append(last_event_id)
            return [
                {
                    "id": notification.pk,
                    "verb": notification.verb,
                    "url": notifications.NOTIFICATIONS_FALLBACK_URL,
                    "created_at": notification.created_at.isoformat(),
                }
            ]

        monkeypatch.setattr(realtime, "subscribe_user_events", _fake_subscribe)
        monkeypatch.setattr(sse, "_load_replay_payloads", _fake_load_replay)
        response = await sse.notification_events(
            _make_request(
                viewer,
                headers={"Last-Event-ID": str(notification.pk - 1)},
            )
        )
        iterator = aiter(response)
        next_chunk = asyncio.create_task(anext(iterator))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1.0)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert replay_calls == []
            release.set()
            return await asyncio.wait_for(next_chunk, timeout=2.0)
        finally:
            if not next_chunk.done():
                next_chunk.cancel()
                with suppress(asyncio.CancelledError, StopAsyncIteration):
                    await next_chunk
            await iterator.aclose()

    chunk = asyncio.run(scenario())

    assert _parse_event_chunk(chunk)[0] == notification.pk
