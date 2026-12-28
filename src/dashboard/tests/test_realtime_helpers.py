from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest
from dashboard import realtime


@pytest.fixture(autouse=True)
def _clear_memory() -> Any:
    with realtime._memory_lock:
        realtime._memory_subscribers.clear()
        realtime._sync_redis_clients.clear()
    yield
    with realtime._memory_lock:
        realtime._memory_subscribers.clear()
        realtime._sync_redis_clients.clear()


def _extra(record: logging.LogRecord, key: str) -> Any:
    return vars(record).get(key)


def test_coerce_user_id() -> None:
    assert realtime._coerce_user_id(1) == 1
    assert realtime._coerce_user_id(" 2 ") == 2
    assert realtime._coerce_user_id(0) is None
    assert realtime._coerce_user_id(-1) is None
    assert realtime._coerce_user_id("0") is None
    assert realtime._coerce_user_id("x") is None
    assert realtime._coerce_user_id(True) is None
    assert realtime._coerce_user_id(None) is None


def test_redis_url_prefers_realtime_then_fallbacks(settings: Any) -> None:
    settings.REALTIME_REDIS_URL = " redis://realtime "
    settings.REDIS_URL = "redis://cache"
    settings.CELERY_BROKER_URL = "redis://broker"
    assert realtime._redis_url() == "redis://realtime"

    settings.REALTIME_REDIS_URL = ""
    settings.REDIS_URL = " redis://cache "
    assert realtime._redis_url() == "redis://cache"

    settings.REDIS_URL = ""
    settings.CELERY_BROKER_URL = " redis://broker "
    assert realtime._redis_url() == "redis://broker"

    settings.CELERY_BROKER_URL = ""
    assert realtime._redis_url() == ""


def test_get_sync_redis_caches_by_url(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class _Client:
        pass

    def fake_from_url(url: str, **kwargs: Any) -> _Client:
        calls.append(url)
        return _Client()

    monkeypatch.setattr(realtime.redis.Redis, "from_url", staticmethod(fake_from_url))
    a = realtime._get_sync_redis("redis://one")
    b = realtime._get_sync_redis("redis://one")
    c = realtime._get_sync_redis("redis://two")
    assert a is b
    assert a is not c
    assert calls == ["redis://one", "redis://two"]


def test_publish_memory_invalid_payloads_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="dashboard.realtime"):
        realtime._publish_memory(1, "{not json")
        realtime._publish_memory(2, json.dumps(["not", "a", "dict"]))

    messages = [r.getMessage() for r in caplog.records]
    assert "dashboard.realtime.memory_decode_failed" in messages
    assert "dashboard.realtime.memory_payload_not_object" in messages


def test_publish_redis_missing_url_logs(
    settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    settings.REALTIME_BACKEND = "redis"
    settings.REALTIME_REDIS_URL = ""
    settings.REDIS_URL = ""
    settings.CELERY_BROKER_URL = ""

    with caplog.at_level(logging.WARNING, logger="dashboard.realtime"):
        realtime._publish_redis(9, '{"id":1}')

    records = [
        r
        for r in caplog.records
        if r.getMessage() == "dashboard.realtime.redis_url_missing"
    ]
    assert len(records) == 1
    assert _extra(records[0], "user_id") == 9


def test_publish_redis_success(
    settings: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings.REALTIME_REDIS_URL = "redis://example"

    class _Client:
        def publish(self, channel: str, payload: str) -> int:
            assert channel == realtime.user_channel(3)
            assert payload == '{"id":1}'
            return 2

    monkeypatch.setattr(realtime, "_get_sync_redis", lambda url: _Client())
    with caplog.at_level(logging.DEBUG, logger="dashboard.realtime"):
        realtime._publish_redis(3, '{"id":1}')

    records = [
        r for r in caplog.records if r.getMessage() == "dashboard.realtime.published"
    ]
    assert len(records) == 1
    assert _extra(records[0], "subscriber_count") == 2


def test_publish_redis_failure_logs(
    settings: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    settings.REALTIME_REDIS_URL = "redis://example"

    class _Client:
        def publish(self, channel: str, payload: str) -> int:
            raise RuntimeError("boom")

    monkeypatch.setattr(realtime, "_get_sync_redis", lambda url: _Client())
    with caplog.at_level(logging.WARNING, logger="dashboard.realtime"):
        realtime._publish_redis(4, '{"id":1}')

    records = [
        r
        for r in caplog.records
        if r.getMessage() == "dashboard.realtime.publish_failed"
    ]
    assert len(records) == 1
    assert _extra(records[0], "error_type") == "RuntimeError"


def test_publish_user_event_dispatches_redis_backend(
    settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.REALTIME_BACKEND = "redis"
    called: list[tuple[int, str]] = []
    monkeypatch.setattr(
        realtime,
        "_publish_redis",
        lambda user_id, payload: called.append((user_id, payload)),
    )
    realtime.publish_user_event(7, {"id": 1})
    assert called and called[0][0] == 7


def test_subscribe_redis_missing_url_signals_ready(
    settings: Any, caplog: pytest.LogCaptureFixture
) -> None:
    settings.REALTIME_BACKEND = "redis"
    settings.REALTIME_REDIS_URL = ""
    settings.REDIS_URL = ""
    settings.CELERY_BROKER_URL = ""

    async def scenario() -> None:
        ready = asyncio.Event()
        events = [e async for e in realtime.subscribe_user_events(1, ready=ready)]
        assert events == []
        assert ready.is_set()

    with caplog.at_level(logging.WARNING, logger="dashboard.realtime"):
        asyncio.run(scenario())
    assert any(
        r.getMessage() == "dashboard.realtime.redis_url_missing" for r in caplog.records
    )
