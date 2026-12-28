from __future__ import annotations

import hashlib
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.core.cache.backends import base as cache_base
from django.core.cache.backends import locmem
from django.test import RequestFactory
from identity import throttling
from identity.throttling import (
    _retry_after_seconds,
    _seconds_until_reset,
    check_rate_limit,
    rate_limit_key,
)


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


class TestCheckRateLimit:
    def test_allows_up_to_limit_then_denies_with_retry_after(self):
        key = "identity:test:allow-deny"

        assert check_rate_limit(key, limit=2, window=60) == (True, 0)
        assert check_rate_limit(key, limit=2, window=60) == (True, 0)

        allowed, retry_after = check_rate_limit(key, limit=2, window=60)

        assert allowed is False
        assert 1 <= retry_after <= 60

    def test_denied_requests_remain_denied(self):
        key = "identity:test:stay-denied"
        check_rate_limit(key, limit=1, window=30)

        first = check_rate_limit(key, limit=1, window=30)
        second = check_rate_limit(key, limit=1, window=30)

        assert first[0] is False
        assert second[0] is False
        assert first[1] >= 1
        assert second[1] >= 1

    def test_independent_keys_do_not_share_quota(self):
        assert check_rate_limit("identity:test:key-a", limit=1, window=60) == (
            True,
            0,
        )
        assert check_rate_limit("identity:test:key-a", limit=1, window=60)[0] is False
        assert check_rate_limit("identity:test:key-b", limit=1, window=60) == (
            True,
            0,
        )

    @pytest.mark.parametrize("limit", [0, -1])
    def test_non_positive_limit_denies_without_touching_cache(self, limit: int):
        key = "identity:test:non-positive"

        assert check_rate_limit(key, limit=limit, window=45) == (False, 45)
        assert check_rate_limit(key, limit=limit, window=45) == (False, 45)
        assert cache.get(key) is None
        assert cache.get(f"{key}:reset") is None

    def test_race_expiry_and_failed_recreate_uses_reset_key_ttl(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        fake_ts = [1_000_000.0]
        key = "identity:test:race"
        reset_key = f"{key}:reset"
        reset_at = fake_ts[0] + 7.0

        def fake_now() -> datetime:
            return datetime.fromtimestamp(fake_ts[0], tz=UTC)

        class RacingCache:
            def add(self, cache_key: str, value: int, timeout: int) -> bool:
                return False

            def incr(self, cache_key: str) -> int:
                raise ValueError("key expired")

            def get(self, cache_key: str) -> float | None:
                return reset_at if cache_key == reset_key else None

            def set(self, cache_key: str, value: float, timeout: int) -> None:
                return None

        monkeypatch.setattr(throttling.timezone, "now", fake_now)
        monkeypatch.setattr(throttling, "cache", RacingCache())

        assert check_rate_limit(key, limit=1, window=60) == (False, 7)

    def test_race_expiry_recreates_counter_and_reset_marker(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        fake_ts = [1_000_000.0]
        key = "identity:test:race-recover"
        reset_key = f"{key}:reset"
        reset_at = fake_ts[0] + 60.0
        set_calls: list[tuple[str, float, int]] = []
        incr_calls = 0
        add_calls = 0

        def fake_now() -> datetime:
            return datetime.fromtimestamp(fake_ts[0], tz=UTC)

        class RacingCache:
            def add(self, cache_key: str, value: int, timeout: int) -> bool:
                nonlocal add_calls
                add_calls += 1
                return add_calls == 2

            def incr(self, cache_key: str) -> int:
                nonlocal incr_calls
                incr_calls += 1
                raise ValueError("key expired")

            def set(self, cache_key: str, value: float, timeout: int) -> None:
                set_calls.append((cache_key, value, timeout))

        monkeypatch.setattr(throttling.timezone, "now", fake_now)
        monkeypatch.setattr(throttling, "cache", RacingCache())

        assert check_rate_limit(key, limit=1, window=60) == (True, 0)
        assert set_calls == [(reset_key, reset_at, 60)]

    def test_reset_after_counter_removed_allows_again(self):
        key = "identity:test:reset"
        check_rate_limit(key, limit=1, window=60)
        assert check_rate_limit(key, limit=1, window=60)[0] is False

        cache.delete(key)

        assert check_rate_limit(key, limit=1, window=60) == (True, 0)

    def test_window_expiry_resets_counter_and_retry_after_tracks_remaining_ttl(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        fake_ts = [1_000_000.0]

        def fake_time() -> float:
            return fake_ts[0]

        def fake_now() -> datetime:
            return datetime.fromtimestamp(fake_ts[0], tz=UTC)

        fake_time_module = SimpleNamespace(time=fake_time)
        monkeypatch.setattr(cache_base, "time", fake_time_module)
        monkeypatch.setattr(locmem, "time", fake_time_module)
        monkeypatch.setattr(throttling.timezone, "now", fake_now)

        key = "identity:test:window"
        assert check_rate_limit(key, limit=1, window=10) == (True, 0)

        allowed, retry_after = check_rate_limit(key, limit=1, window=10)
        assert allowed is False
        assert retry_after == 10

        fake_ts[0] += 4.5
        allowed, retry_after = check_rate_limit(key, limit=1, window=10)
        assert allowed is False
        assert retry_after == 6

        fake_ts[0] += 6.0
        assert check_rate_limit(key, limit=1, window=10) == (True, 0)


class TestRateLimitKey:
    def test_key_is_deterministic_and_hashes_identifier_and_ip(self):
        request = RequestFactory().get("/", REMOTE_ADDR="203.0.113.9")

        key = rate_limit_key(request, "request_access", "User@Example.com")
        same = rate_limit_key(request, "request_access", " user@example.com ")

        assert key == same
        assert key == rate_limit_key(request, "request_access", "user@example.com")
        assert "user@example.com" not in key
        assert "User@Example.com" not in key
        assert "203.0.113.9" not in key
        expected_digest = hashlib.sha256(
            b"request_access\x1f203.0.113.9\x1fuser@example.com"
        ).hexdigest()
        assert key == f"identity:ratelimit:request_access:{expected_digest}"

    def test_scope_ip_and_identifier_change_the_key(self):
        request = RequestFactory().get("/", REMOTE_ADDR="203.0.113.9")
        other_ip_request = RequestFactory().get("/", REMOTE_ADDR="203.0.113.10")

        base = rate_limit_key(request, "request_access", "user@example.com")

        assert base != rate_limit_key(request, "password_reset", "user@example.com")
        assert base != rate_limit_key(
            other_ip_request, "request_access", "user@example.com"
        )
        assert base != rate_limit_key(request, "request_access", "other@example.com")
        assert base != rate_limit_key(request, "request_access")

    def test_forwarded_for_header_does_not_change_key(self):
        request = RequestFactory().get("/", REMOTE_ADDR="203.0.113.9")
        spoofed = RequestFactory().get(
            "/",
            REMOTE_ADDR="203.0.113.9",
            HTTP_X_FORWARDED_FOR="198.51.100.7",
        )

        assert rate_limit_key(request, "request_access") == rate_limit_key(
            spoofed, "request_access"
        )

    def test_missing_remote_addr_hashes_empty_ip(self):
        request = RequestFactory().get("/")
        request.META.pop("REMOTE_ADDR")

        key = rate_limit_key(request, "request_access", "user@example.com")

        expected_digest = hashlib.sha256(
            b"request_access\x1f\x1fuser@example.com"
        ).hexdigest()
        assert key == f"identity:ratelimit:request_access:{expected_digest}"


class TestSecondsUntilReset:
    def test_expired_reset_marker_clamps_to_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        monkeypatch.setattr(throttling.timezone, "now", lambda: now)
        cache.set("identity:test:expired:reset", now.timestamp() - 5.0)

        assert _seconds_until_reset("identity:test:expired:reset", 60) == 0.0
        assert _retry_after_seconds("identity:test:expired:reset", 60) == 1

    def test_missing_reset_marker_uses_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        monkeypatch.setattr(throttling.timezone, "now", lambda: now)

        assert _seconds_until_reset("identity:test:missing:reset", 37) == 37.0
        assert _retry_after_seconds("identity:test:missing:reset", 37) == 37

    def test_future_reset_marker_returns_remaining_seconds(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        monkeypatch.setattr(throttling.timezone, "now", lambda: now)
        cache.set("identity:test:future:reset", now.timestamp() + 12.5)

        assert _seconds_until_reset("identity:test:future:reset", 60) == pytest.approx(
            12.5
        )
        assert _retry_after_seconds("identity:test:future:reset", 60) == 13
