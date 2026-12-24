"""Tests for the per-user notification realtime event bus."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import suppress
from typing import Any, cast

import pytest
from dashboard import realtime


@pytest.fixture(autouse=True)
def _clear_memory_subscribers() -> Iterator[None]:
    with realtime._memory_lock:
        realtime._memory_subscribers.clear()
    yield
    with realtime._memory_lock:
        realtime._memory_subscribers.clear()


async def _wait_until_subscribed(user_id: int) -> None:
    for _ in range(100):
        with realtime._memory_lock:
            if realtime._memory_subscribers.get(user_id):
                return
        await asyncio.sleep(0)
    raise AssertionError("subscriber did not register")


async def _cleanup_subscriber(
    agen: AsyncIterator[dict[str, Any]],
    task: asyncio.Task[dict[str, Any]],
) -> None:
    if not task.done():
        task.cancel()
    with suppress(asyncio.CancelledError, StopAsyncIteration):
        await task
    await agen.aclose()


def _extra(record: logging.LogRecord, key: str) -> Any:
    return vars(record).get(key)


def test_user_channel_scopes_by_user_id() -> None:
    assert realtime.user_channel(42) == "nexopia:notifications:user:42"
    assert realtime.CHANNEL_PREFIX == "nexopia:notifications:user:"


def test_publish_memory_round_trip_to_async_subscriber() -> None:
    event = {
        "id": 7,
        "verb": "reply",
        "url": "/forums/general/threads/3/",
        "created_at": "2026-01-01T00:00:00+00:00",
    }

    async def scenario() -> dict[str, Any]:
        agen = realtime.subscribe_user_events(42)
        task = asyncio.create_task(agen.__anext__())
        try:
            await _wait_until_subscribed(42)
            realtime.publish_user_event(42, event)
            return await asyncio.wait_for(task, timeout=1)
        finally:
            await _cleanup_subscriber(agen, task)

    received = asyncio.run(scenario())

    assert received == event
    with realtime._memory_lock:
        assert realtime._memory_subscribers == {}


def test_publish_from_sync_thread_reaches_async_subscriber() -> None:
    event = {"id": 1, "verb": "mention", "url": None}

    async def scenario() -> dict[str, Any]:
        agen = realtime.subscribe_user_events(5)
        task = asyncio.create_task(agen.__anext__())
        try:
            await _wait_until_subscribed(5)
            publisher = threading.Thread(
                target=realtime.publish_user_event,
                args=(5, event),
                daemon=True,
            )
            publisher.start()
            received = await asyncio.wait_for(task, timeout=1)
            publisher.join(timeout=1)
            return received
        finally:
            await _cleanup_subscriber(agen, task)

    assert asyncio.run(scenario()) == event


def test_subscribe_accepts_last_event_id_and_yields_live_events() -> None:
    event = {"id": 12, "verb": "connection_request", "url": "/notifications/"}

    async def scenario() -> dict[str, Any]:
        agen = realtime.subscribe_user_events(3, last_event_id=99)
        task = asyncio.create_task(agen.__anext__())
        try:
            await _wait_until_subscribed(3)
            realtime.publish_user_event(3, event)
            return await asyncio.wait_for(task, timeout=1)
        finally:
            await _cleanup_subscriber(agen, task)

    assert asyncio.run(scenario()) == event


def test_cross_user_isolation() -> None:
    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        agen_a = realtime.subscribe_user_events(1)
        task_a = asyncio.create_task(agen_a.__anext__())
        agen_b = realtime.subscribe_user_events(2)
        task_b = asyncio.create_task(agen_b.__anext__())
        try:
            await _wait_until_subscribed(1)
            await _wait_until_subscribed(2)

            event_a = {"id": 10, "verb": "reply"}
            realtime.publish_user_event(1, event_a)
            received_a = await asyncio.wait_for(task_a, timeout=1)

            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(task_b), timeout=0.05)

            event_b = {"id": 20, "verb": "mention"}
            realtime.publish_user_event(2, event_b)
            received_b = await asyncio.wait_for(task_b, timeout=1)
            return received_a, received_b
        finally:
            await _cleanup_subscriber(agen_a, task_a)
            await _cleanup_subscriber(agen_b, task_b)

    assert asyncio.run(scenario()) == (
        {"id": 10, "verb": "reply"},
        {"id": 20, "verb": "mention"},
    )


def test_multiple_subscribers_for_same_user_each_receive_event() -> None:
    event = {"id": 15, "verb": "profile_post"}

    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        agen_one = realtime.subscribe_user_events(9)
        task_one = asyncio.create_task(agen_one.__anext__())
        agen_two = realtime.subscribe_user_events(9)
        task_two = asyncio.create_task(agen_two.__anext__())
        try:
            await _wait_until_subscribed(9)
            realtime.publish_user_event(9, event)
            first = await asyncio.wait_for(task_one, timeout=1)
            second = await asyncio.wait_for(task_two, timeout=1)
            return first, second
        finally:
            await _cleanup_subscriber(agen_one, task_one)
            await _cleanup_subscriber(agen_two, task_two)

    assert asyncio.run(scenario()) == (event, event)


def test_closing_subscription_removes_registry_entry() -> None:
    async def scenario() -> None:
        agen = realtime.subscribe_user_events(21)
        task = asyncio.create_task(agen.__anext__())
        await _wait_until_subscribed(21)
        await _cleanup_subscriber(agen, task)
        with realtime._memory_lock:
            assert 21 not in realtime._memory_subscribers

    asyncio.run(scenario())
    realtime.publish_user_event(21, {"id": 1, "verb": "reply"})


@pytest.mark.parametrize(
    "invalid_event",
    [
        {"id": 1, "bad": object()},
        {"id": 1, "bad": float("nan")},
        {"id": 1, "bad": float("inf")},
    ],
)
def test_publish_serialization_failure_logs_and_does_not_raise(
    invalid_event: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="dashboard.realtime"):
        realtime.publish_user_event(12, invalid_event)

    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.realtime.publish_serialization_failed"
    ]
    assert len(records) == 1
    assert _extra(records[0], "user_id") == 12
    assert _extra(records[0], "error_type") in {"TypeError", "ValueError"}


def test_publish_does_not_raise_when_redis_backend_unavailable(
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings.REALTIME_BACKEND = "redis"
    settings.REALTIME_REDIS_URL = "redis://127.0.0.1:6390/0"

    class _BrokenRedis:
        def publish(self, *args: Any, **kwargs: Any) -> int:
            raise ConnectionError("redis unavailable")

    monkeypatch.setattr(realtime, "_get_sync_redis", lambda url: _BrokenRedis())
    with caplog.at_level(logging.WARNING, logger="dashboard.realtime"):
        realtime.publish_user_event(11, {"id": 1, "verb": "reply"})

    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.realtime.publish_failed"
    ]
    assert len(records) == 1
    assert _extra(records[0], "user_id") == 11
    assert _extra(records[0], "error_type") == "ConnectionError"


def test_publish_rejects_invalid_user_and_non_dict_event(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="dashboard.realtime"):
        realtime.publish_user_event(0, {"id": 1})
        realtime.publish_user_event(5, cast(Any, ["not", "a", "dict"]))

    invalid_user = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.realtime.publish_invalid_user"
    ]
    invalid_event = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.realtime.publish_invalid_event"
    ]
    assert len(invalid_user) == 1
    assert len(invalid_event) == 1
    assert _extra(invalid_event[0], "user_id") == 5


def test_unknown_backend_logs_and_subscribe_yields_nothing(
    settings: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings.REALTIME_BACKEND = "bogus"

    with caplog.at_level(logging.WARNING, logger="dashboard.realtime"):
        realtime.publish_user_event(7, {"id": 1, "verb": "reply"})

        async def scenario() -> list[dict[str, Any]]:
            events: list[dict[str, Any]] = []
            async for event in realtime.subscribe_user_events(7):
                events.append(event)
            return events

        assert asyncio.run(scenario()) == []

    publish_records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.realtime.unknown_backend"
    ]
    subscribe_records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.realtime.subscribe_unknown_backend"
    ]
    assert len(publish_records) == 1
    assert len(subscribe_records) == 1
    assert _extra(publish_records[0], "backend") == "bogus"


def test_memory_subscription_signals_ready_after_registration() -> None:
    async def scenario() -> None:
        ready = asyncio.Event()
        agen = realtime.subscribe_user_events(31, ready=ready)
        task = asyncio.create_task(agen.__anext__())
        try:
            await asyncio.wait_for(ready.wait(), timeout=1)
            with realtime._memory_lock:
                assert realtime._memory_subscribers.get(31)
        finally:
            await _cleanup_subscriber(agen, task)

    asyncio.run(scenario())


def test_subscription_signals_ready_when_backend_cannot_subscribe(
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.REALTIME_BACKEND = "bogus"

    async def scenario_unknown() -> None:
        ready = asyncio.Event()
        events = [
            event async for event in realtime.subscribe_user_events(8, ready=ready)
        ]
        assert events == []
        assert ready.is_set()

    asyncio.run(scenario_unknown())

    settings.REALTIME_BACKEND = "redis"
    monkeypatch.setattr(realtime, "_redis_url", lambda: "")

    async def scenario_missing_url() -> None:
        ready = asyncio.Event()
        events = [
            event async for event in realtime.subscribe_user_events(9, ready=ready)
        ]
        assert events == []
        assert ready.is_set()

    asyncio.run(scenario_missing_url())


def test_redis_subscription_signals_ready_after_subscribe(
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.REALTIME_BACKEND = "redis"
    settings.REALTIME_REDIS_URL = "redis://example.invalid:6379/0"

    class _FakePubSub:
        async def subscribe(self, channel: str) -> None:
            del channel

        async def get_message(self, **kwargs: Any) -> None:
            del kwargs
            await asyncio.sleep(3600)

        async def unsubscribe(self, channel: str) -> None:
            del channel

        async def aclose(self) -> None:
            return None

    class _FakeClient:
        def pubsub(self) -> _FakePubSub:
            return _FakePubSub()

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        realtime.redis_asyncio.Redis,
        "from_url",
        classmethod(lambda cls, url, **kwargs: _FakeClient()),
    )

    async def scenario() -> None:
        ready = asyncio.Event()
        agen = realtime.subscribe_user_events(33, ready=ready)
        task = asyncio.create_task(agen.__anext__())
        try:
            await asyncio.wait_for(ready.wait(), timeout=1)
        finally:
            await _cleanup_subscriber(agen, task)

    asyncio.run(scenario())
