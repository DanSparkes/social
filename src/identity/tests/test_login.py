from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.conf import settings as django_settings
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from identity.models import User

pytestmark = pytest.mark.django_db

PASSWORD = "password123"  # nosec B105


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


def _make_user(
    *,
    username: str = "alice",
    email: str = "alice@example.com",
    onboarding_step: str = User.OnboardingStep.COMPLETED,
    email_verified_at: Any = "set",
) -> User:
    user = User.objects.create_user(
        username=username,
        email=email,
        password=PASSWORD,
    )
    user.onboarding_step = onboarding_step
    user.email_verified_at = (
        timezone.now() if email_verified_at == "set" else email_verified_at
    )
    user.save(update_fields=["onboarding_step", "email_verified_at"])
    return user


def _response_messages(response: Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _login_payload(
    username: str = "alice", password: str = PASSWORD, **extra: str
) -> dict[str, str]:
    payload = {"username": username, "password": password}
    payload.update(extra)
    return payload


class TestLoginSuccess:
    def test_valid_credentials_log_in_and_redirect_home(self, client: Client) -> None:
        user = _make_user()

        response = client.post(reverse("login"), _login_payload())

        assert response.status_code == 302
        assert response.url == reverse("home")
        assert client.session.get("_auth_user_id") == str(user.pk)
        assert response.wsgi_request.user.is_authenticated is True
        user.refresh_from_db()
        assert user.last_login is not None

    def test_valid_credentials_with_safe_local_next_redirect_to_next(
        self, client: Client
    ) -> None:
        _make_user()

        response = client.post(
            reverse("login"),
            _login_payload(next="/forums/"),
        )

        assert response.status_code == 302
        assert response.url == "/forums/"

    def test_valid_credentials_with_onboarding_next(self, client: Client) -> None:
        _make_user()

        response = client.post(
            reverse("login"),
            _login_payload(next=reverse("onboarding")),
        )

        assert response.status_code == 302
        assert response.url == reverse("onboarding")

    def test_post_next_preferred_over_query_next(self, client: Client) -> None:
        _make_user()

        response = client.post(
            f"{reverse('login')}?next=%2Fforums%2F",
            _login_payload(next="/settings/privacy/"),
        )

        assert response.status_code == 302
        assert response.url == "/settings/privacy/"


class TestLoginFailure:
    def test_wrong_password_and_unknown_user_get_identical_generic_response(
        self, client: Client, caplog: Any
    ) -> None:
        user = _make_user()

        with caplog.at_level(logging.INFO):
            wrong_password = client.post(
                reverse("login"),
                _login_payload(username=user.username, password="wrong-password"),
            )
            unknown_user = client.post(
                reverse("login"),
                _login_payload(username="no-such-user", password=PASSWORD),
            )

        for response in (wrong_password, unknown_user):
            assert response.status_code == 200
            assert "dashboard/login.html" in [
                template.name for template in response.templates
            ]
            messages = _response_messages(response)
            assert messages == ["Invalid username or password"]
            content = response.content.decode()
            assert "Invalid username or password" in content
            assert "no-such-user" not in content
        assert client.session.get("_auth_user_id") is None
        assert _response_messages(wrong_password) == _response_messages(unknown_user)
        rendered = " ".join(
            record.getMessage() + " " + repr(vars(record)) for record in caplog.records
        )
        assert "wrong-password" not in rendered
        assert "no-such-user" not in rendered
        assert user.username not in rendered

    def test_failed_login_does_not_authenticate_session(self, client: Client) -> None:
        _make_user()

        response = client.post(
            reverse("login"),
            _login_payload(password="wrong-password"),
        )

        assert response.status_code == 200
        assert "_auth_user_id" not in client.session


class TestLoginNextSanitization:
    @pytest.mark.parametrize(
        "unsafe_next",
        [
            "https://evil.example/steal",
            "http://evil.example/steal",
            "//evil.example/steal",
        ],
    )
    def test_unsafe_next_is_dropped_on_post_and_redirects_home(
        self, client: Client, unsafe_next: str
    ) -> None:
        _make_user()

        response = client.post(reverse("login"), _login_payload(next=unsafe_next))

        assert response.status_code == 302
        assert response.url == reverse("home")

    @pytest.mark.parametrize(
        "unsafe_next",
        [
            "https://evil.example/steal",
            "//evil.example/steal",
        ],
    )
    def test_unsafe_next_is_not_rendered_in_hidden_input(
        self, client: Client, unsafe_next: str
    ) -> None:
        response = client.get(reverse("login"), {"next": unsafe_next})

        assert response.status_code == 200
        assert response.context["next"] == ""
        content = response.content.decode()
        assert "evil.example" not in content
        assert 'name="next"' not in content

    @pytest.mark.parametrize(
        "safe_next", ["/forums/", reverse("onboarding"), "/forums/?page=2"]
    )
    def test_safe_local_next_is_preserved_in_get_form(
        self, client: Client, safe_next: str
    ) -> None:
        response = client.get(reverse("login"), {"next": safe_next})

        assert response.status_code == 200
        assert response.context["next"] == safe_next
        content = response.content.decode()
        assert 'name="next"' in content
        assert f'value="{safe_next}"' in content


class TestAuthenticatedLoginView:
    def test_authenticated_get_redirects_home(self, client: Client) -> None:
        user = _make_user()
        client.force_login(user)

        response = client.get(reverse("login"))

        assert response.status_code == 302
        assert response.url == reverse("home")

    def test_authenticated_get_honors_safe_next(self, client: Client) -> None:
        user = _make_user()
        client.force_login(user)

        response = client.get(reverse("login"), {"next": "/forums/"})

        assert response.status_code == 302
        assert response.url == "/forums/"

    def test_authenticated_get_drops_unsafe_next(self, client: Client) -> None:
        user = _make_user()
        client.force_login(user)

        response = client.get(reverse("login"), {"next": "https://evil.example/steal"})

        assert response.status_code == 302
        assert response.url == reverse("home")

    def test_authenticated_post_redirects_consistently(self, client: Client) -> None:
        user = _make_user()
        client.force_login(user)

        home_response = client.post(reverse("login"), _login_payload())
        next_response = client.post(reverse("login"), _login_payload(next="/forums/"))
        unsafe_response = client.post(
            reverse("login"),
            _login_payload(next="https://evil.example/steal"),
        )

        assert home_response.status_code == 302
        assert home_response.url == reverse("home")
        assert next_response.status_code == 302
        assert next_response.url == "/forums/"
        assert unsafe_response.status_code == 302
        assert unsafe_response.url == reverse("home")


class TestUnverifiedLoginFlow:
    def test_unverified_login_flows_to_verify_pending_without_loop(
        self, client: Client
    ) -> None:
        user = _make_user(
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
            email_verified_at=None,
        )

        response = client.post(
            reverse("login"), _login_payload(username=user.username), follow=True
        )

        assert response.status_code == 200
        assert "identity/verify_email_pending.html" in [
            template.name for template in response.templates
        ]
        assert client.session.get("_auth_user_id") == str(user.pk)
        paths = [urlsplit(url).path for url, _ in response.redirect_chain]
        assert paths == [
            reverse("home"),
            reverse("onboarding"),
            reverse("verify_email"),
        ]
        assert len(paths) == len(set(paths))

    def test_unverified_login_with_onboarding_next_reaches_pending(
        self, client: Client
    ) -> None:
        user = _make_user(
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
            email_verified_at=None,
        )

        response = client.post(
            reverse("login"),
            _login_payload(username=user.username, next=reverse("onboarding")),
            follow=True,
        )

        assert response.status_code == 200
        assert "identity/verify_email_pending.html" in [
            template.name for template in response.templates
        ]
        paths = [urlsplit(url).path for url, _ in response.redirect_chain]
        assert paths == [reverse("onboarding"), reverse("verify_email")]


class TestLoginTemplateLinks:
    def test_login_page_renders_with_real_urls(self, client: Client) -> None:
        response = client.get(reverse("login"))

        assert response.status_code == 200
        assert "dashboard/login.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert "Forgot password?" in content
        assert f'href="{reverse("password_reset")}"' in content
        assert f'href="{reverse("request_access")}"' in content
        assert "Request access" in content

    def test_login_page_action_is_login_url(self, client: Client) -> None:
        response = client.get(reverse("login"))

        assert f'action="{reverse("login")}"' in response.content.decode()


class TestAxesConfiguration:
    def test_axes_backend_and_middleware_remain_enabled(self) -> None:
        assert (
            "axes.backends.AxesStandaloneBackend"
            in django_settings.AUTHENTICATION_BACKENDS
        )
        assert "axes.middleware.AxesMiddleware" in django_settings.MIDDLEWARE
        assert django_settings.AXES_ENABLED is True
        assert django_settings.AXES_FAILURE_LIMIT == 5

    def test_login_failure_is_counted_by_axes(self, client: Client) -> None:
        from axes.models import AccessAttempt

        _make_user()

        response = client.post(
            reverse("login"), _login_payload(password="wrong-password")
        )

        assert response.status_code == 200
        attempts = AccessAttempt.objects.filter(
            username="alice", failures_since_start__gte=1
        )
        assert attempts.exists()
        assert parse_qs(urlsplit(response.request["PATH_INFO"]).query) == {}
