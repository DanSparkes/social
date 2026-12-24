from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from datetime import timezone as dt_timezone
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.core.cache.backends import base as cache_base
from django.core.cache.backends import locmem
from django.test import RequestFactory
from identity import throttling
from identity.throttling import check_rate_limit, rate_limit_key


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

    def test_limit_zero_denies_immediately(self):
        assert check_rate_limit("identity:test:zero", limit=0, window=45) == (
            False,
            45,
        )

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
            return datetime.fromtimestamp(fake_ts[0], tz=dt_timezone.utc)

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
