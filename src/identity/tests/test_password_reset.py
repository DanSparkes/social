from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings as django_settings
from django.contrib.auth.forms import SetPasswordForm
from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, override_settings
from django.urls import include, path, reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from identity.models import User
from identity.password_reset import (
    password_reset_complete,
    password_reset_confirm,
    password_reset_done,
    password_reset_request,
)

pytestmark = pytest.mark.django_db


def _stub_view(request: HttpRequest) -> HttpResponse:
    return HttpResponse("ok")


def _login_page_view(request: HttpRequest) -> HttpResponse:
    return render(request, "dashboard/login.html", {"next": None})


_graph_urlpatterns = [
    path("settings/relationships/", _stub_view, name="relationship_settings"),
]

urlpatterns = [
    path("", _stub_view, name="home"),
    path("onboarding", _stub_view, name="onboarding"),
    path("forums/", _stub_view, name="forums"),
    path("search/", _stub_view, name="search"),
    path("explore/", _stub_view, name="explore"),
    path("people/", _stub_view, name="people_directory"),
    path("u/<str:username>/", _stub_view, name="profile"),
    path("settings/privacy/", _stub_view, name="privacy_settings"),
    path("logout/", _stub_view, name="logout"),
    path("login/", _login_page_view, name="login"),
    path("request_access/", _stub_view, name="request_access"),
    path("verify-email/", _stub_view, name="verify_email"),
    path("verify-email/resend/", _stub_view, name="verify_email_resend"),
    path("password-reset/", password_reset_request, name="password_reset"),
    path("password-reset/done/", password_reset_done, name="password_reset_done"),
    path(
        "reset/<str:uidb64>/<str:token>/",
        password_reset_confirm,
        name="password_reset_confirm",
    ),
    path("reset/done/", password_reset_complete, name="password_reset_complete"),
    path("graph/", include((_graph_urlpatterns, "graph"), namespace="graph")),
]


@pytest.fixture(autouse=True)
def _isolated_urlconf(settings: Any) -> None:
    settings.ROOT_URLCONF = __name__


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def client() -> Client:
    return Client()


@pytest.fixture
def reset_delay() -> Iterator[MagicMock]:
    with patch("identity.password_reset.send_password_reset_email.delay") as delay_mock:
        yield delay_mock


def _make_user(
    *,
    email: str = "member@example.com",
    username: str = "member",
    is_active: bool = True,
    usable_password: bool = True,
) -> User:
    password = "password123" if usable_password else None  # nosec B106
    user = User.objects.create_user(
        username=username,
        email=email,
        password=password,
    )
    if not is_active:
        user.is_active = False
        user.save(update_fields=["is_active"])
    return user


def _reset_credentials(user: User) -> tuple[str, str]:
    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    return uidb64, token


def _confirm_url(uidb64: str, token: str) -> str:
    return reverse(
        "password_reset_confirm",
        kwargs={"uidb64": uidb64, "token": token},
    )


def _render_navbar(user: User | None) -> str:
    request = RequestFactory().get("/")
    request.user = user if user is not None else AnonymousUser()
    return render_to_string("partials/navbar.html", request=request)


def _identity_reset_logs(
    caplog: pytest.LogCaptureFixture,
) -> list[logging.LogRecord]:
    return [
        record for record in caplog.records if record.name == "identity.password_reset"
    ]


def _rendered_logs(caplog: pytest.LogCaptureFixture) -> str:
    return " ".join(
        record.getMessage() + " " + repr(vars(record)) for record in caplog.records
    )


class TestPasswordResetRequest:
    def test_get_renders_form(self, client: Client) -> None:
        response = client.get(reverse("password_reset"))

        assert response.status_code == 200
        html = response.content.decode()
        assert 'name="email"' in html
        assert f'action="{reverse("password_reset")}"' in html
        assert "csrfmiddlewaretoken" in html
        assert f'href="{reverse("login")}"' in html

    def test_post_existing_active_user_enqueues_reset_and_redirects(
        self, client: Client, reset_delay: MagicMock
    ) -> None:
        user = _make_user(email="member@example.com")

        response = client.post(
            reverse("password_reset"), {"email": "Member@Example.com"}
        )

        assert response.status_code == 302
        assert response.url == reverse("password_reset_done")
        reset_delay.assert_called_once()
        user_id, uidb64, token = reset_delay.call_args.args
        assert user_id == user.pk
        assert urlsafe_base64_decode(uidb64).decode("utf-8") == str(user.pk)
        assert default_token_generator.check_token(user, token) is True

    @override_settings(PASSWORD_RESET_RATE_LIMIT=10, PASSWORD_RESET_RATE_WINDOW=3600)
    def test_known_and_unknown_addresses_get_the_same_response(
        self, client: Client, reset_delay: MagicMock
    ) -> None:
        _make_user(email="member@example.com")

        known = client.post(reverse("password_reset"), {"email": "member@example.com"})
        unknown = client.post(
            reverse("password_reset"), {"email": "nobody@example.com"}
        )

        assert known.status_code == unknown.status_code == 302
        assert known.url == unknown.url == reverse("password_reset_done")
        reset_delay.assert_called_once()

    @pytest.mark.parametrize(
        ("case", "email"),
        [
            ("unknown", "nobody@example.com"),
            ("inactive", "inactive@example.com"),
            ("unusable", "unusable@example.com"),
        ],
    )
    def test_ineligible_addresses_get_neutral_redirect_without_enqueue(
        self,
        client: Client,
        reset_delay: MagicMock,
        case: str,
        email: str,
    ) -> None:
        if case == "inactive":
            _make_user(email=email, username="inactive", is_active=False)
        elif case == "unusable":
            _make_user(email=email, username="unusable", usable_password=False)

        response = client.post(reverse("password_reset"), {"email": email})

        assert response.status_code == 302
        assert response.url == reverse("password_reset_done")
        reset_delay.assert_not_called()
        done = client.get(response.url)
        assert done.status_code == 200
        html = done.content.decode()
        assert "If an account matches that email address" in html
        assert "not found" not in html.lower()

    def test_invalid_email_shows_error_and_does_not_enqueue(
        self, client: Client, reset_delay: MagicMock
    ) -> None:
        response = client.post(reverse("password_reset"), {"email": "not-an-email"})

        assert response.status_code == 200
        reset_delay.assert_not_called()
        assert "Enter a valid email address" in response.content.decode()

    @override_settings(PASSWORD_RESET_RATE_LIMIT=2, PASSWORD_RESET_RATE_WINDOW=3600)
    def test_rate_limit_returns_429_with_retry_after_and_no_email(
        self,
        client: Client,
        reset_delay: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _make_user(email="member@example.com")
        for _ in range(2):
            response = client.post(
                reverse("password_reset"), {"email": "member@example.com"}
            )
            assert response.status_code == 302
        assert reset_delay.call_count == 2

        with caplog.at_level(logging.WARNING, logger="identity.password_reset"):
            limited = client.post(
                reverse("password_reset"), {"email": "member@example.com"}
            )

        assert limited.status_code == 429
        assert limited["Retry-After"].isdigit()
        assert 1 <= int(limited["Retry-After"]) <= 3600
        assert reset_delay.call_count == 2
        messages = [record.getMessage() for record in _identity_reset_logs(caplog)]
        assert "identity.password_reset.rate_limited" in messages
        assert "member@example.com" not in _rendered_logs(caplog)

    @override_settings(PASSWORD_RESET_RATE_LIMIT=1, PASSWORD_RESET_RATE_WINDOW=3600)
    def test_rate_limit_applies_to_unknown_addresses_too(
        self, client: Client, reset_delay: MagicMock
    ) -> None:
        first = client.post(reverse("password_reset"), {"email": "nobody@example.com"})
        second = client.post(reverse("password_reset"), {"email": "nobody@example.com"})

        assert first.status_code == 302
        assert second.status_code == 429
        assert second["Retry-After"]
        reset_delay.assert_not_called()

    @override_settings(PASSWORD_RESET_RATE_LIMIT=1, PASSWORD_RESET_RATE_WINDOW=3600)
    def test_rate_limit_is_keyed_per_client_ip(
        self, client: Client, reset_delay: MagicMock
    ) -> None:
        first = client.post(
            reverse("password_reset"),
            {"email": "nobody@example.com"},
            REMOTE_ADDR="203.0.113.10",
        )
        second = client.post(
            reverse("password_reset"),
            {"email": "nobody@example.com"},
            REMOTE_ADDR="203.0.113.10",
        )
        other = client.post(
            reverse("password_reset"),
            {"email": "nobody@example.com"},
            REMOTE_ADDR="203.0.113.11",
        )

        assert first.status_code == 302
        assert second.status_code == 429
        assert other.status_code == 302
        reset_delay.assert_not_called()

    @override_settings(PASSWORD_RESET_RATE_LIMIT=1, PASSWORD_RESET_RATE_WINDOW=3600)
    def test_get_requests_do_not_consume_rate_limit(
        self, client: Client, reset_delay: MagicMock
    ) -> None:
        for _ in range(3):
            assert client.get(reverse("password_reset")).status_code == 200

        response = client.post(
            reverse("password_reset"), {"email": "nobody@example.com"}
        )

        assert response.status_code == 302
        reset_delay.assert_not_called()

    @override_settings(PASSWORD_RESET_RATE_LIMIT=1, PASSWORD_RESET_RATE_WINDOW=1)
    def test_rate_limit_fails_closed_when_checker_raises(
        self,
        client: Client,
        reset_delay: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with (
            patch(
                "identity.password_reset.check_rate_limit",
                side_effect=RuntimeError("cache unavailable"),
            ),
            caplog.at_level(logging.ERROR, logger="identity.password_reset"),
        ):
            response = client.post(
                reverse("password_reset"), {"email": "member@example.com"}
            )

        assert response.status_code == 429
        assert response["Retry-After"] == "1"
        reset_delay.assert_not_called()
        messages = [record.getMessage() for record in _identity_reset_logs(caplog)]
        assert "identity.password_reset.rate_limit_unavailable" in messages

    def test_enqueue_log_includes_user_id_without_email_token_or_uid(
        self,
        client: Client,
        reset_delay: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        user = _make_user(email="secret-member@example.com")
        with caplog.at_level(logging.INFO, logger="identity.password_reset"):
            response = client.post(
                reverse("password_reset"),
                {"email": "secret-member@example.com"},
            )

        assert response.status_code == 302
        user_id, uidb64, token = reset_delay.call_args.args
        assert user_id == user.pk
        enqueued = [
            record
            for record in _identity_reset_logs(caplog)
            if record.getMessage() == "identity.password_reset.enqueued"
        ]
        assert len(enqueued) == 1
        assert vars(enqueued[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert "secret-member@example.com" not in rendered
        assert uidb64 not in rendered
        assert token not in rendered

    def test_skipped_log_omits_email(
        self,
        client: Client,
        reset_delay: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.INFO, logger="identity.password_reset"):
            client.post(reverse("password_reset"), {"email": "nobody@example.com"})

        messages = [record.getMessage() for record in _identity_reset_logs(caplog)]
        assert "identity.password_reset.skipped_no_eligible_user" in messages
        rendered = _rendered_logs(caplog)
        assert "nobody@example.com" not in rendered
        reset_delay.assert_not_called()

    def test_post_requires_csrf_token(self, reset_delay: MagicMock) -> None:
        csrf_client = Client(enforce_csrf_checks=True)

        response = csrf_client.post(
            reverse("password_reset"), {"email": "member@example.com"}
        )

        assert response.status_code == 403
        reset_delay.assert_not_called()


class TestPasswordResetConfirm:
    def test_valid_get_renders_set_password_form(self, client: Client) -> None:
        user = _make_user()
        uidb64, token = _reset_credentials(user)
        url = _confirm_url(uidb64, token)

        response = client.get(url)

        assert response.status_code == 200
        assert response.context["validlink"] is True
        assert isinstance(response.context["form"], SetPasswordForm)
        html = response.content.decode()
        assert f'action="{url}"' in html
        assert 'name="new_password1"' in html
        assert 'name="new_password2"' in html
        assert "csrfmiddlewaretoken" in html

    def test_valid_post_changes_password_redirects_and_logs_user_id(
        self, client: Client, caplog: pytest.LogCaptureFixture
    ) -> None:
        user = _make_user()
        uidb64, token = _reset_credentials(user)
        url = _confirm_url(uidb64, token)
        new_password = "VeryStrongPassw0rd!42"

        with caplog.at_level(logging.INFO, logger="identity.password_reset"):
            response = client.post(
                url,
                {"new_password1": new_password, "new_password2": new_password},
            )

        assert response.status_code == 302
        assert response.url == reverse("password_reset_complete")
        user.refresh_from_db()
        assert user.check_password(new_password) is True
        assert user.check_password("password123") is False
        completed = [
            record
            for record in _identity_reset_logs(caplog)
            if record.getMessage() == "identity.password_reset.completed"
        ]
        assert len(completed) == 1
        assert vars(completed[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert user.email not in rendered
        assert uidb64 not in rendered
        assert token not in rendered
        assert new_password not in rendered
        assert client.session.get("_auth_user_id") is None

    def test_used_token_is_rejected_after_password_change(self, client: Client) -> None:
        user = _make_user()
        uidb64, token = _reset_credentials(user)
        url = _confirm_url(uidb64, token)
        first_password = "VeryStrongPassw0rd!42"
        first = client.post(
            url, {"new_password1": first_password, "new_password2": first_password}
        )
        assert first.status_code == 302
        user.refresh_from_db()
        password_hash = user.password
        assert default_token_generator.check_token(user, token) is False

        get_response = client.get(url)

        assert get_response.status_code == 200
        assert get_response.context["validlink"] is False
        assert f'href="{reverse("password_reset")}"' in get_response.content.decode()

        second_password = "AnotherStrongPassw0rd!99"
        post_response = client.post(
            url,
            {
                "new_password1": second_password,
                "new_password2": second_password,
            },
        )

        assert post_response.status_code == 200
        assert post_response.context["validlink"] is False
        user.refresh_from_db()
        assert user.password == password_hash
        assert user.check_password(first_password) is True

    @pytest.mark.parametrize("bad_token", ["invalid-token", "000000-deadbeef"])
    def test_invalid_token_shows_invalid_link_page(
        self,
        client: Client,
        caplog: pytest.LogCaptureFixture,
        bad_token: str,
    ) -> None:
        user = _make_user()
        uidb64, _ = _reset_credentials(user)
        url = _confirm_url(uidb64, bad_token)

        with caplog.at_level(logging.INFO, logger="identity.password_reset"):
            response = client.get(url)

        assert response.status_code == 200
        assert response.context["validlink"] is False
        assert f'href="{reverse("password_reset")}"' in response.content.decode()
        rendered = _rendered_logs(caplog)
        assert user.email not in rendered
        assert bad_token not in rendered

        post_response = client.post(
            url,
            {
                "new_password1": "VeryStrongPassw0rd!42",
                "new_password2": "VeryStrongPassw0rd!42",
            },
        )

        assert post_response.status_code == 200
        assert post_response.context["validlink"] is False
        user.refresh_from_db()
        assert user.check_password("password123") is True

    def test_token_for_another_user_is_rejected(self, client: Client) -> None:
        user = _make_user(email="one@example.com", username="one")
        other = _make_user(email="two@example.com", username="two")
        uidb64, _ = _reset_credentials(user)
        _, other_token = _reset_credentials(other)
        url = _confirm_url(uidb64, other_token)

        response = client.get(url)

        assert response.status_code == 200
        assert response.context["validlink"] is False

    @pytest.mark.parametrize(
        "bad_uidb64",
        [
            "not-base64",
            "!!!!",
            urlsafe_base64_encode(force_bytes(999999)),
            urlsafe_base64_encode(force_bytes(10**30)),
        ],
    )
    def test_invalid_or_unknown_uidb64_is_handled_gracefully(
        self, client: Client, bad_uidb64: str
    ) -> None:
        user = _make_user()
        _, token = _reset_credentials(user)
        url = _confirm_url(bad_uidb64, token)

        response = client.get(url)

        assert response.status_code == 200
        assert response.context["validlink"] is False

    def test_expired_token_is_rejected(self, client: Client) -> None:
        user = _make_user()
        uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
        token_time = timezone.now().replace(tzinfo=None) - timedelta(
            seconds=int(django_settings.PASSWORD_RESET_TIMEOUT) + 60
        )
        with patch.object(default_token_generator, "_now", return_value=token_time):
            expired_token = default_token_generator.make_token(user)
        url = _confirm_url(uidb64, expired_token)

        response = client.get(url)

        assert response.status_code == 200
        assert response.context["validlink"] is False

        post_response = client.post(
            url,
            {
                "new_password1": "VeryStrongPassw0rd!42",
                "new_password2": "VeryStrongPassw0rd!42",
            },
        )

        assert post_response.status_code == 200
        assert post_response.context["validlink"] is False
        user.refresh_from_db()
        assert user.check_password("password123") is True

    def test_weak_password_rerenders_form_with_errors(self, client: Client) -> None:
        user = _make_user()
        uidb64, token = _reset_credentials(user)
        url = _confirm_url(uidb64, token)

        response = client.post(url, {"new_password1": "123", "new_password2": "123"})

        assert response.status_code == 200
        assert response.context["validlink"] is True
        form = response.context["form"]
        assert form.is_bound is True
        assert "new_password2" in form.errors
        user.refresh_from_db()
        assert user.check_password("password123") is True
        assert user.check_password("123") is False

    def test_mismatched_passwords_rerenders_form_with_errors(
        self, client: Client
    ) -> None:
        user = _make_user()
        uidb64, token = _reset_credentials(user)
        url = _confirm_url(uidb64, token)

        response = client.post(
            url,
            {
                "new_password1": "VeryStrongPassw0rd!42",
                "new_password2": "DifferentStrongPassw0rd!43",
            },
        )

        assert response.status_code == 200
        form = response.context["form"]
        assert "new_password2" in form.errors
        user.refresh_from_db()
        assert user.check_password("password123") is True

    def test_post_requires_csrf_token(self) -> None:
        user = _make_user()
        uidb64, token = _reset_credentials(user)
        url = _confirm_url(uidb64, token)
        csrf_client = Client(enforce_csrf_checks=True)

        response = csrf_client.post(
            url,
            {
                "new_password1": "VeryStrongPassw0rd!42",
                "new_password2": "VeryStrongPassw0rd!42",
            },
        )

        assert response.status_code == 403
        user.refresh_from_db()
        assert user.check_password("password123") is True


class TestPasswordResetDoneAndComplete:
    def test_done_renders_neutral_message_and_login_link(self, client: Client) -> None:
        response = client.get(reverse("password_reset_done"))

        assert response.status_code == 200
        html = response.content.decode()
        assert "If an account matches that email address" in html
        assert f'href="{reverse("login")}"' in html
        assert "not found" not in html.lower()

    def test_complete_renders_login_link(self, client: Client) -> None:
        response = client.get(reverse("password_reset_complete"))

        assert response.status_code == 200
        html = response.content.decode()
        assert "Password reset complete" in html
        assert f'href="{reverse("login")}"' in html

    @pytest.mark.parametrize(
        "url_name", ["password_reset_done", "password_reset_complete"]
    )
    def test_get_only_views_reject_post(self, client: Client, url_name: str) -> None:
        response = client.post(reverse(url_name))

        assert response.status_code == 405


class TestPasswordResetUi:
    def test_login_page_links_to_password_reset(self, client: Client) -> None:
        response = client.get(reverse("login"))

        assert response.status_code == 200
        html = response.content.decode()
        assert "Forgot password?" in html
        assert f'href="{reverse("password_reset")}"' in html

    def test_navbar_shows_verify_prompt_for_unverified_user(self) -> None:
        user = _make_user()
        assert user.email_verified_at is None

        html = _render_navbar(user)

        assert f'href="{reverse("verify_email")}"' in html
        assert "verify your email" in html.lower()

    def test_navbar_hides_verify_prompt_for_verified_user(self) -> None:
        user = _make_user()
        user.email_verified_at = timezone.now()
        user.save(update_fields=["email_verified_at"])

        html = _render_navbar(user)

        assert f'href="{reverse("verify_email")}"' not in html

    def test_navbar_hides_verify_prompt_for_anonymous_user(self) -> None:
        html = _render_navbar(None)

        assert f'href="{reverse("verify_email")}"' not in html

    def test_navbar_keeps_existing_links_and_logout_form(self) -> None:
        user = _make_user()

        html = _render_navbar(user)

        assert f'href="{reverse("home")}"' in html
        assert f'href="{reverse("forums")}"' in html
        assert (
            f'href="{reverse("profile", kwargs={"username": user.username})}"' in html
        )
        assert f'href="{reverse("graph:relationship_settings")}"' in html
        assert f'href="{reverse("privacy_settings")}"' in html
        assert f'action="{reverse("logout")}"' in html
        assert "Sign out" in html
        assert "csrfmiddlewaretoken" in html
