"""Tests for OnboardingMiddleware route gating and safe redirects."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.auth.models import AnonymousUser
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory
from django.urls import reverse
from identity.middleware import OnboardingMiddleware
from identity.models import User

# Routes an incomplete account must still be able to reach.
ALLOWED_GET_PATHS = [
    "/onboarding",
    "/onboarding/",
    "/onboarding/step/",
    "/verify-email/",
    "/verify-email/resend/",
    "/verify-email/token-123/",
    "/logout/",
    "/static/css/output.css",
    "/media/profile.png",
    "/health/",
    "/health/db/",
    "/admin/",
    "/admin/login/",
    "/api/",
    "/api/something",
    "/login/",
    "/request-access/",
    "/request_access",
    "/request_access/",
    "/verify/abc123/",
    "/password-reset/",
    "/password-reset/done/",
    "/reset/uidb64/token/",
    "/favicon.ico",
]

# App routes that must redirect until onboarding is completed.
BLOCKED_GET_PATHS = [
    "/",
    "/feed/",
    "/forums/",
    "/forums/search/",
    "/u/alice/",
    "/u/alice/edit/",
    "/settings/privacy/",
    "/settings/profile/",
    "/settings/subscriptions/",
    "/subscriptions/toggle/",
    "/mutes/toggle/",
    "/graph/",
    "/like/1/2/",
]

# Lookalike paths verify prefix matching respects route boundaries.
BLOCKED_BOUNDARY_PATHS = [
    "/healthevil",
    "/healthevil/",
    "/onboarding-evil",
    "/onboarding-evil/",
    "/request_access_evil",
    "/request-attaclevil/",
    "/admin-evil/",
    "/administrator/",
    "/static-evil/app.css",
    "/mediaevil/file",
    "/apievil/things",
    "/api",
    "/login-evil/",
    "/logout-evil/",
    "/verify-evil/abc/",
    "/verify-emailevil/",
    "/password-reset-evil/",
    "/reset-evil/",
    "/favicon.iconevil",
]


def _make_user(
    *,
    username: str = "alice",
    onboarding_step: str = User.OnboardingStep.VERIFY_EMAIL,
    is_staff: bool = False,
    is_superuser: bool = False,
) -> User:
    return User(
        username=username,
        email=f"{username}@example.com",
        onboarding_step=onboarding_step,
        is_staff=is_staff,
        is_superuser=is_superuser,
    )


def _request(
    factory: RequestFactory,
    path: str,
    *,
    method: str = "get",
    user: Any = None,
) -> HttpRequest:
    request = getattr(factory, method)(path)
    if user is not None:
        request.user = user
    return request


def _assert_onboarding_redirect(
    response: HttpResponse,
    *,
    expected_next: str | None = None,
) -> None:
    assert response.status_code == 302
    parsed = urlsplit(response["Location"])
    assert parsed.path == reverse("onboarding")
    query = parse_qs(parsed.query)
    if expected_next is None:
        assert "next" not in query
    else:
        assert query == {"next": [expected_next]}


@pytest.fixture
def calls() -> list[HttpRequest]:
    return []


@pytest.fixture
def middleware(calls: list[HttpRequest]) -> OnboardingMiddleware:
    def get_response(request: HttpRequest) -> HttpResponse:
        calls.append(request)
        return HttpResponse("app")

    return OnboardingMiddleware(get_response)


@pytest.fixture
def request_factory() -> RequestFactory:
    return RequestFactory()


class TestOnboardingMiddlewareExemptions:
    def test_unauthenticated_request_passes(
        self,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        response = middleware(
            _request(request_factory, "/forums/", user=AnonymousUser())
        )

        assert response.status_code == 200
        assert len(calls) == 1

    def test_request_without_user_attribute_passes(
        self,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        response = middleware(request_factory.get("/forums/"))

        assert response.status_code == 200
        assert len(calls) == 1

    def test_non_authenticated_user_object_passes(
        self,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = SimpleNamespace(is_authenticated=False)

        response = middleware(_request(request_factory, "/forums/", user=user))

        assert response.status_code == 200
        assert len(calls) == 1

    @pytest.mark.parametrize(
        "path",
        [
            "/",
            "/forums/",
            "/u/alice/",
            "/settings/privacy/",
            "/settings/profile/",
            "/settings/subscriptions/",
        ],
    )
    def test_completed_user_passes_app_routes(
        self,
        path: str,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = _make_user(onboarding_step=User.OnboardingStep.COMPLETED)

        response = middleware(_request(request_factory, path, user=user))

        assert response.status_code == 200
        assert len(calls) == 1

    @pytest.mark.parametrize("path", ALLOWED_GET_PATHS)
    def test_completed_user_passes_allowed_paths(
        self,
        path: str,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = _make_user(onboarding_step=User.OnboardingStep.COMPLETED)

        response = middleware(_request(request_factory, path, user=user))

        assert response.status_code == 200
        assert len(calls) == 1

    @pytest.mark.parametrize(
        "path", ["/", "/forums/", "/u/alice/", "/settings/privacy/"]
    )
    def test_staff_non_completed_user_passes_everywhere(
        self,
        path: str,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = _make_user(is_staff=True)

        response = middleware(_request(request_factory, path, user=user))

        assert response.status_code == 200
        assert len(calls) == 1

    @pytest.mark.parametrize(
        "path", ["/", "/forums/", "/u/alice/", "/settings/privacy/"]
    )
    def test_superuser_non_completed_user_passes_everywhere(
        self,
        path: str,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = _make_user(is_superuser=True)

        response = middleware(_request(request_factory, path, user=user))

        assert response.status_code == 200
        assert len(calls) == 1


class TestOnboardingMiddlewareGating:
    @pytest.mark.parametrize(
        "step",
        [User.OnboardingStep.VERIFY_EMAIL, User.OnboardingStep.PROFILE_SETUP],
    )
    @pytest.mark.parametrize("path", BLOCKED_GET_PATHS)
    def test_incomplete_user_blocked_from_app_routes(
        self,
        step: str,
        path: str,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = _make_user(onboarding_step=step)

        response = middleware(_request(request_factory, path, user=user))

        _assert_onboarding_redirect(response, expected_next=path)
        assert calls == []

    @pytest.mark.parametrize("path", ALLOWED_GET_PATHS)
    def test_incomplete_user_allowed_on_required_routes(
        self,
        path: str,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = _make_user()

        response = middleware(_request(request_factory, path, user=user))

        assert response.status_code == 200
        assert len(calls) == 1

    @pytest.mark.parametrize("path", BLOCKED_BOUNDARY_PATHS)
    def test_lookalike_paths_are_not_allowed(
        self,
        path: str,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = _make_user()

        response = middleware(_request(request_factory, path, user=user))

        _assert_onboarding_redirect(response, expected_next=path)
        assert calls == []

    def test_user_missing_optional_attributes_is_gated(
        self,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = SimpleNamespace(is_authenticated=True)

        response = middleware(_request(request_factory, "/forums/", user=user))

        _assert_onboarding_redirect(response, expected_next="/forums/")
        assert calls == []

    @pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
    def test_non_get_requests_to_blocked_routes_redirect_without_next(
        self,
        method: str,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = _make_user()

        response = middleware(
            _request(request_factory, "/forums/?page=2", method=method, user=user)
        )

        _assert_onboarding_redirect(response)
        assert calls == []

    def test_post_to_allowed_route_passes(
        self,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = _make_user()

        response = middleware(
            _request(request_factory, "/verify-email/", method="post", user=user)
        )

        assert response.status_code == 200
        assert len(calls) == 1


class TestOnboardingMiddlewareNextRedirect:
    def test_safe_local_get_next_is_preserved_and_url_encoded(
        self,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = _make_user()
        original = "/forums/?page=2&sort=new"

        response = middleware(_request(request_factory, original, user=user))

        _assert_onboarding_redirect(response, expected_next=original)
        assert (
            response["Location"]
            == f"{reverse('onboarding')}?next=%2Fforums%2F%3Fpage%3D2%26sort%3Dnew"
        )
        assert calls == []

    @pytest.mark.parametrize(
        "unsafe_path",
        [
            "https://evil.example/steal",
            "http://evil.example/steal",
            "//evil.example/steal",
        ],
    )
    def test_unsafe_next_is_dropped(
        self,
        unsafe_path: str,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = _make_user()
        request = _request(request_factory, "/forums/", user=user)
        request.path = unsafe_path

        response = middleware(request)

        _assert_onboarding_redirect(response)
        assert calls == []

    def test_redirect_to_onboarding_does_not_loop(
        self,
        middleware: OnboardingMiddleware,
        calls: list[HttpRequest],
        request_factory: RequestFactory,
    ) -> None:
        user = _make_user()
        blocked = middleware(_request(request_factory, "/forums/?page=2", user=user))

        assert blocked.status_code == 302
        location = blocked["Location"]
        assert urlsplit(location).path == reverse("onboarding")

        follow_up = middleware(_request(request_factory, location, user=user))

        assert follow_up.status_code == 200
        assert follow_up.content == b"app"
        assert len(calls) == 1
