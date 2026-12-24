from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from identity.access import (
    issue_email_verification_token,
    validate_email_verification_token,
)
from identity.forms import ProfileSetupForm
from identity.models import (
    EmailVerificationToken,
    Invitation,
    InvitationStatus,
    User,
)

pytestmark = pytest.mark.django_db

INVITE_CODE = "invitecode12"
INVITE_EMAIL = "invitee@example.com"
NEW_PASSWORD = "N3xopia!Sunrise#42"  # nosec B105
REGISTRATION_PAYLOAD: dict[str, str] = {
    "username": "newmember",
    "email": "newmember@example.com",
    "bio": "Hello from registration",
    "password1": NEW_PASSWORD,
    "password2": NEW_PASSWORD,
}


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


def _make_user(
    *,
    email: str = "member@example.com",
    username: str = "member",
    onboarding_step: str = User.OnboardingStep.VERIFY_EMAIL,
    email_verified_at: Any = None,
) -> User:
    user = User.objects.create_user(
        username=username,
        email=email,
        password="password123",  # nosec B106
    )
    user.onboarding_step = onboarding_step
    user.email_verified_at = email_verified_at
    user.save(update_fields=["onboarding_step", "email_verified_at"])
    return user


def _make_invitation(**overrides: Any) -> Invitation:
    defaults: dict[str, Any] = {
        "code": INVITE_CODE,
        "recipient_email": INVITE_EMAIL,
        "status": InvitationStatus.PENDING,
        "expires_at": timezone.now() + timedelta(hours=1),
    }
    defaults.update(overrides)
    return Invitation.objects.create(**defaults)


def _registration_payload(**overrides: Any) -> dict[str, str]:
    payload = dict(REGISTRATION_PAYLOAD)
    payload.update(overrides)
    return payload


def _response_messages(response: Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _rendered_logs(caplog: Any, logger_name: str | None = None) -> str:
    records = caplog.records
    if logger_name is not None:
        records = [record for record in records if record.name == logger_name]
    return " ".join(
        record.getMessage() + " " + repr(vars(record)) for record in records
    )


def _token_hash(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _register_url(code: str = INVITE_CODE) -> str:
    return reverse("register", kwargs={"invite_code": code})


class TestRegistrationGet:
    def test_valid_invite_renders_prefilled_form(self, client: Client) -> None:
        invitation = _make_invitation(recipient_email=INVITE_EMAIL)

        response = client.get(_register_url(invitation.code))

        assert response.status_code == 200
        assert "identity/register.html" in [t.name for t in response.templates]
        form = response.context["form"]
        assert isinstance(form, ProfileSetupForm)
        assert response.context["invite_code"] == invitation.code
        assert form.initial["email"] == INVITE_EMAIL
        content = response.content.decode()
        assert f'action="{_register_url(invitation.code)}"' in content
        assert 'name="csrfmiddlewaretoken"' in content
        for field_name in ("email", "username", "bio", "password1", "password2"):
            assert f'name="{field_name}"' in content
        assert f'value="{INVITE_EMAIL}"' in content

    def test_valid_invite_without_recipient_email_has_blank_initial(
        self, client: Client
    ) -> None:
        invitation = _make_invitation(recipient_email=None)

        response = client.get(_register_url(invitation.code))

        assert response.status_code == 200
        assert response.context["form"].initial["email"] == ""

    @pytest.mark.parametrize(
        "overrides",
        [
            {"status": InvitationStatus.ACCEPTED},
            {"status": InvitationStatus.EXPIRED},
            {"status": InvitationStatus.REVOKED},
            {"used_at": timezone.now()},
            {"expires_at": timezone.now() - timedelta(seconds=1)},
        ],
    )
    def test_unavailable_invite_redirects_neutrally_without_form(
        self,
        client: Client,
        caplog: Any,
        overrides: dict[str, Any],
    ) -> None:
        invitation = _make_invitation(**overrides)

        with caplog.at_level(logging.INFO):
            response = client.get(_register_url(invitation.code))

        assert response.status_code == 302
        assert response.url == reverse("request_access")
        assert "identity/register.html" not in [t.name for t in response.templates]
        messages = _response_messages(response)
        assert len(messages) == 1
        assert "no longer available" in messages[0].lower()
        rendered = _rendered_logs(caplog)
        assert invitation.code not in rendered
        assert INVITE_EMAIL not in rendered
        assert "already been used" not in rendered

    def test_expired_timestamp_invitation_is_marked_expired(
        self, client: Client
    ) -> None:
        invitation = _make_invitation(expires_at=timezone.now() - timedelta(seconds=1))

        response = client.get(_register_url(invitation.code))

        assert response.status_code == 302
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.EXPIRED

    def test_unknown_invite_code_redirects_neutrally(
        self, client: Client, caplog: Any
    ) -> None:
        with caplog.at_level(logging.INFO):
            response = client.get(_register_url("unknowncode"))

        assert response.status_code == 302
        assert response.url == reverse("request_access")
        rendered = _rendered_logs(caplog)
        assert "unknowncode" not in rendered
        assert "Invitation not found" not in rendered


class TestRegistrationPost:
    def test_valid_post_creates_unverified_user_and_schedules_after_commit(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        invitation = _make_invitation()
        before = timezone.now()

        with (
            patch("identity.views.send_email_verification.delay") as send_mock,
            patch("identity.views.track_signup.delay") as track_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            caplog.at_level(logging.INFO),
        ):
            response = client.post(_register_url(invitation.code), REGISTRATION_PAYLOAD)

        assert response.status_code == 302
        assert response.url == reverse("verify_email")
        assert client.session.get("_auth_user_id") is None
        assert response.wsgi_request.user.is_anonymous
        messages = _response_messages(response)
        assert any("check your email" in message.lower() for message in messages)

        user = User.objects.get(username="newmember")
        assert user.email == "newmember@example.com"
        assert user.bio == "Hello from registration"
        assert user.check_password(NEW_PASSWORD) is True
        assert user.password != NEW_PASSWORD
        assert user.onboarding_step == User.OnboardingStep.VERIFY_EMAIL
        assert user.email_verified_at is None

        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.ACCEPTED
        assert invitation.used_by_id == user.pk
        assert invitation.used_at is not None
        assert invitation.used_at >= before
        assert invitation.last_sent_at is None

        token = EmailVerificationToken.objects.get(user=user)
        assert token.consumed_at is None
        assert token.expires_at > timezone.now()
        assert len(callbacks) == 1
        send_mock.assert_called_once()
        user_id, raw_token = send_mock.call_args.args
        assert user_id == user.pk
        assert raw_token
        assert token.token_hash == _token_hash(raw_token)
        assert validate_email_verification_token(raw_token) is not None
        track_mock.assert_called_once_with(user.pk, source="invite")

        completed_records = [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.registration.completed"
        ]
        assert len(completed_records) == 1
        record = completed_records[0]
        assert vars(record).get("user_id") == user.pk
        assert vars(record).get("invitation_id") == invitation.pk
        rendered = _rendered_logs(caplog)
        for secret in (
            invitation.code,
            user.email,
            user.username,
            NEW_PASSWORD,
            raw_token,
        ):
            assert secret not in rendered

    def test_verification_email_is_not_scheduled_before_commit(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        invitation = _make_invitation()

        with (
            patch("identity.views.send_email_verification.delay") as send_mock,
            patch("identity.views.track_signup.delay") as track_mock,
            django_capture_on_commit_callbacks(execute=False) as callbacks,
        ):
            response = client.post(_register_url(invitation.code), REGISTRATION_PAYLOAD)

            assert response.status_code == 302
            assert response.url == reverse("verify_email")
            send_mock.assert_not_called()
            track_mock.assert_not_called()

        assert len(callbacks) == 1
        with (
            patch("identity.views.send_email_verification.delay") as send_mock,
            patch("identity.views.track_signup.delay") as track_mock,
        ):
            for callback in callbacks:
                callback()

            send_mock.assert_called_once()
            track_mock.assert_called_once()

    def test_duplicate_username_rerenders_errors_and_creates_nothing(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        invitation = _make_invitation()
        _make_user(email="existing@example.com", username="newmember")

        with (
            patch("identity.views.send_email_verification.delay") as send_mock,
            patch("identity.views.track_signup.delay") as track_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            response = client.post(_register_url(invitation.code), REGISTRATION_PAYLOAD)

        assert response.status_code == 200
        assert "identity/register.html" in [t.name for t in response.templates]
        assert "username" in response.context["form"].errors
        assert User.objects.filter(username="newmember").count() == 1
        assert len(callbacks) == 0
        send_mock.assert_not_called()
        track_mock.assert_not_called()
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.PENDING
        assert EmailVerificationToken.objects.count() == 0

    def test_duplicate_email_rerenders_errors_and_creates_nothing(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        invitation = _make_invitation()
        _make_user(email="newmember@example.com", username="existinguser")

        with (
            patch("identity.views.send_email_verification.delay") as send_mock,
            patch("identity.views.track_signup.delay") as track_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            response = client.post(_register_url(invitation.code), REGISTRATION_PAYLOAD)

        assert response.status_code == 200
        assert "email" in response.context["form"].errors
        assert User.objects.count() == 1
        assert len(callbacks) == 0
        send_mock.assert_not_called()
        track_mock.assert_not_called()
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.PENDING

    def test_email_is_normalized_to_lowercase(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        invitation = _make_invitation()

        with (
            patch("identity.views.send_email_verification.delay"),
            patch("identity.views.track_signup.delay"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = client.post(
                _register_url(invitation.code),
                _registration_payload(email="  NewMember@Example.COM  "),
            )

        assert response.status_code == 302
        user = User.objects.get(username="newmember")
        assert user.email == "newmember@example.com"

    @pytest.mark.parametrize(
        ("field", "overrides"),
        [
            ("email", {"email": "not-an-email"}),
            ("email", {"email": ""}),
            ("username", {"username": ""}),
            ("bio", {"bio": "x" * 501}),
            ("password2", {"password2": "DifferentStrong#99"}),
            ("password2", {"password1": "Tiny!1", "password2": "Tiny!1"}),
        ],
    )
    def test_invalid_fields_rerender_errors(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
        field: str,
        overrides: dict[str, str],
    ) -> None:
        invitation = _make_invitation()

        with (
            patch("identity.views.send_email_verification.delay") as send_mock,
            patch("identity.views.track_signup.delay") as track_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            caplog.at_level(logging.INFO),
        ):
            response = client.post(
                _register_url(invitation.code),
                _registration_payload(**overrides),
            )

        assert response.status_code == 200
        assert field in response.context["form"].errors
        assert EmailVerificationToken.objects.count() == 0
        assert len(callbacks) == 0
        send_mock.assert_not_called()
        track_mock.assert_not_called()
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.PENDING
        assert User.objects.count() == 0
        rendered = _rendered_logs(caplog)
        password_value = overrides.get("password1", NEW_PASSWORD)
        if password_value:
            assert password_value not in rendered
        email_value = overrides.get("email", INVITE_EMAIL)
        if email_value:
            assert email_value not in rendered

    def test_second_registration_with_same_invite_is_rejected(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        invitation = _make_invitation()

        with (
            patch("identity.views.send_email_verification.delay"),
            patch("identity.views.track_signup.delay"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            first = client.post(_register_url(invitation.code), REGISTRATION_PAYLOAD)

        assert first.status_code == 302
        first_user = User.objects.get(username="newmember")

        second_payload = _registration_payload(
            username="secondmember", email="second@example.com"
        )
        with (
            patch("identity.views.send_email_verification.delay") as send_mock,
            patch("identity.views.track_signup.delay") as track_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            second = client.post(_register_url(invitation.code), second_payload)

        assert second.status_code == 302
        assert second.url == reverse("request_access")
        assert User.objects.count() == 1
        assert EmailVerificationToken.objects.count() == 1
        assert len(callbacks) == 0
        send_mock.assert_not_called()
        track_mock.assert_not_called()
        invitation.refresh_from_db()
        assert invitation.used_by_id == first_user.pk

    def test_accept_invitation_failure_rolls_back_user_creation(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        invitation = _make_invitation()

        with (
            patch(
                "identity.views.accept_invitation",
                side_effect=ValueError("Invitation has already been used."),
            ),
            patch("identity.views.send_email_verification.delay") as send_mock,
            patch("identity.views.track_signup.delay") as track_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            caplog.at_level(logging.INFO),
        ):
            response = client.post(_register_url(invitation.code), REGISTRATION_PAYLOAD)

        assert response.status_code == 302
        assert response.url == reverse("request_access")
        assert User.objects.count() == 0
        assert EmailVerificationToken.objects.count() == 0
        assert len(callbacks) == 0
        send_mock.assert_not_called()
        track_mock.assert_not_called()
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.PENDING
        assert invitation.used_by_id is None
        rendered = _rendered_logs(caplog)
        rendered += " ".join(_response_messages(response))
        assert invitation.code not in rendered
        assert "newmember@example.com" not in rendered
        assert NEW_PASSWORD not in rendered

    def test_scheduling_failure_still_completes_registration(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        invitation = _make_invitation()

        with (
            patch(
                "identity.views.send_email_verification.delay",
                side_effect=RuntimeError("broker unavailable"),
            ) as send_mock,
            patch("identity.views.track_signup.delay") as track_mock,
            django_capture_on_commit_callbacks(execute=True),
            caplog.at_level(logging.ERROR),
        ):
            response = client.post(_register_url(invitation.code), REGISTRATION_PAYLOAD)

        assert response.status_code == 302
        assert response.url == reverse("verify_email")
        user = User.objects.get(username="newmember")
        assert EmailVerificationToken.objects.filter(user=user).count() == 1
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.ACCEPTED
        assert invitation.used_by_id == user.pk
        send_mock.assert_called_once()
        track_mock.assert_called_once()
        records = [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.email_verification.enqueue_failed"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        assert vars(records[0]).get("error_type") == "RuntimeError"
        raw_token = send_mock.call_args.args[1]
        rendered = _rendered_logs(caplog)
        assert user.email not in rendered
        assert raw_token not in rendered
        assert NEW_PASSWORD not in rendered


class TestVerifyEmailPending:
    def test_requires_login(self, client: Client) -> None:
        response = client.get(reverse("verify_email"))

        assert response.status_code == 302
        assert response.url.startswith(reverse("login"))

    def test_unverified_user_renders_pending_template(self, client: Client) -> None:
        user = _make_user()
        client.force_login(user)

        response = client.get(reverse("verify_email"))

        assert response.status_code == 200
        assert "identity/verify_email_pending.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert "check your inbox" in content.lower()
        assert f'action="{reverse("verify_email_resend")}"' in content
        assert f'action="{reverse("logout")}"' in content
        assert 'name="csrfmiddlewaretoken"' in content
        assert "verification_token" not in content

    def test_verified_user_redirects_home(self, client: Client) -> None:
        user = _make_user(
            onboarding_step=User.OnboardingStep.PROFILE_SETUP,
            email_verified_at=timezone.now(),
        )
        client.force_login(user)

        response = client.get(reverse("verify_email"))

        assert response.status_code == 302
        assert response.url == reverse("home")


class TestVerifyEmailToken:
    def _token_for(self, user: User) -> str:
        _, raw_token = issue_email_verification_token(user)
        return raw_token

    def test_anonymous_valid_token_verifies_and_redirects_to_login_next_onboarding(
        self, client: Client, caplog: Any
    ) -> None:
        user = _make_user()
        raw_token = self._token_for(user)
        url = reverse("verify_email_token", kwargs={"token": raw_token})

        with caplog.at_level(logging.INFO):
            response = client.get(url)

        assert response.status_code == 302
        parsed = urlsplit(response.url)
        assert parsed.path == reverse("login")
        assert parse_qs(parsed.query) == {"next": [reverse("onboarding")]}
        assert client.session.get("_auth_user_id") is None
        user.refresh_from_db()
        assert user.email_verified_at is not None
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP
        token = EmailVerificationToken.objects.get(user=user)
        assert token.consumed_at is not None
        records = [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.email_verification.verified"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert raw_token not in rendered
        assert user.email not in rendered

    def test_authenticated_same_user_redirects_to_onboarding(
        self, client: Client
    ) -> None:
        user = _make_user()
        raw_token = self._token_for(user)
        client.force_login(user)

        response = client.get(
            reverse("verify_email_token", kwargs={"token": raw_token})
        )

        assert response.status_code == 302
        assert response.url == reverse("onboarding")
        user.refresh_from_db()
        assert user.email_verified_at is not None
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP

    def test_reused_token_renders_invalid_page_without_second_effect(
        self, client: Client
    ) -> None:
        user = _make_user()
        raw_token = self._token_for(user)
        url = reverse("verify_email_token", kwargs={"token": raw_token})

        first = client.get(url)
        assert first.status_code == 302
        user.refresh_from_db()
        verified_at = user.email_verified_at
        assert verified_at is not None

        second = client.get(url)

        assert second.status_code == 200
        assert "identity/verify_email_invalid.html" in [
            template.name for template in second.templates
        ]
        content = second.content.decode()
        assert raw_token not in content
        assert f'href="{reverse("login")}"' in content
        assert f'href="{reverse("request_access")}"' in content
        user.refresh_from_db()
        assert user.email_verified_at == verified_at
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP

    @pytest.mark.parametrize(
        "token",
        ["unknown-token", "token-with-spaces", "bad_token.123"],
    )
    def test_invalid_or_unknown_token_renders_generic_invalid_page(
        self, client: Client, caplog: Any, token: str
    ) -> None:
        with caplog.at_level(logging.INFO):
            response = client.get(
                reverse("verify_email_token", kwargs={"token": token})
            )

        assert response.status_code == 200
        assert "identity/verify_email_invalid.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert "isn’t valid" in content
        assert "expired or already been used" in content
        if token:
            assert token not in content
            assert token not in _rendered_logs(caplog)
        assert response.context["is_authenticated"] is False

    def test_expired_token_renders_invalid_page_and_leaves_user_unverified(
        self, client: Client
    ) -> None:
        user = _make_user()
        raw_token = self._token_for(user)
        EmailVerificationToken.objects.filter(user=user).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        response = client.get(
            reverse("verify_email_token", kwargs={"token": raw_token})
        )

        assert response.status_code == 200
        assert "identity/verify_email_invalid.html" in [
            template.name for template in response.templates
        ]
        assert raw_token not in response.content.decode()
        user.refresh_from_db()
        token = EmailVerificationToken.objects.get(user=user)
        assert user.email_verified_at is None
        assert user.onboarding_step == User.OnboardingStep.VERIFY_EMAIL
        assert token.consumed_at is None

    def test_authenticated_unverified_invalid_page_offers_resend(
        self, client: Client
    ) -> None:
        user = _make_user()
        client.force_login(user)

        response = client.get(
            reverse("verify_email_token", kwargs={"token": "unknown-token"})
        )

        assert response.status_code == 200
        assert response.context["is_authenticated"] is True
        assert response.context["is_verified"] is False
        content = response.content.decode()
        assert f'href="{reverse("verify_email")}"' in content
        assert f'action="{reverse("verify_email_resend")}"' in content

    def test_authenticated_verified_user_with_invalid_token_gets_graceful_page(
        self, client: Client
    ) -> None:
        user = _make_user(
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        client.force_login(user)

        response = client.get(
            reverse("verify_email_token", kwargs={"token": "unknown-token"})
        )

        assert response.status_code == 200
        assert response.context["is_verified"] is True
        content = response.content.decode()
        assert f'href="{reverse("home")}"' in content

    def test_verified_completed_user_consuming_valid_token_keeps_completed(
        self, client: Client
    ) -> None:
        verified_at = timezone.now() - timedelta(days=1)
        user = _make_user(
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=verified_at,
        )
        raw_token = self._token_for(user)
        client.force_login(user)

        response = client.get(
            reverse("verify_email_token", kwargs={"token": raw_token})
        )

        assert response.status_code == 302
        assert response.url == reverse("onboarding")
        user.refresh_from_db()
        assert user.onboarding_step == User.OnboardingStep.COMPLETED
        assert user.email_verified_at == verified_at


class TestVerifyEmailResend:
    def test_requires_login_for_get_and_post(self, client: Client) -> None:
        for method in ("get", "post"):
            response = getattr(client, method)(reverse("verify_email_resend"))
            assert response.status_code == 302
            assert response.url.startswith(reverse("login"))

    def test_get_unverified_renders_resend_template(self, client: Client) -> None:
        user = _make_user()
        client.force_login(user)

        response = client.get(reverse("verify_email_resend"))

        assert response.status_code == 200
        assert "identity/verify_email_resend.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert f'action="{reverse("verify_email_resend")}"' in content
        assert 'name="csrfmiddlewaretoken"' in content
        assert EmailVerificationToken.objects.count() == 0

    def test_post_issues_new_token_invalidates_old_and_schedules_after_commit(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        user = _make_user()
        old_token, old_raw = issue_email_verification_token(user)
        client.force_login(user)

        with (
            patch("identity.views.send_email_verification.delay") as send_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            caplog.at_level(logging.INFO),
        ):
            response = client.post(reverse("verify_email_resend"))

        assert response.status_code == 302
        assert response.url == reverse("verify_email")
        messages = _response_messages(response)
        assert any("new verification email" in message.lower() for message in messages)
        old_token.refresh_from_db()
        assert old_token.consumed_at is not None
        assert validate_email_verification_token(old_raw) is None
        new_token = EmailVerificationToken.objects.get(
            user=user, consumed_at__isnull=True
        )
        assert new_token.pk != old_token.pk
        assert len(callbacks) == 1
        send_mock.assert_called_once()
        user_id, new_raw = send_mock.call_args.args
        assert user_id == user.pk
        assert new_raw != old_raw
        assert new_token.token_hash == _token_hash(new_raw)
        validated = validate_email_verification_token(new_raw)
        assert validated is not None
        assert validated.pk == new_token.pk
        records = [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.email_verification.resent"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        for secret in (user.email, old_raw, new_raw):
            assert secret not in rendered

    def test_scheduling_failure_still_redirects_with_new_token(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        user = _make_user()
        client.force_login(user)

        with (
            patch(
                "identity.views.send_email_verification.delay",
                side_effect=RuntimeError("broker unavailable"),
            ) as send_mock,
            django_capture_on_commit_callbacks(execute=True),
            caplog.at_level(logging.ERROR),
        ):
            response = client.post(reverse("verify_email_resend"))

        assert response.status_code == 302
        assert response.url == reverse("verify_email")
        assert (
            EmailVerificationToken.objects.filter(
                user=user, consumed_at__isnull=True
            ).count()
            == 1
        )
        send_mock.assert_called_once()
        records = [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.email_verification.enqueue_failed"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        assert vars(records[0]).get("error_type") == "RuntimeError"
        raw_token = send_mock.call_args.args[1]
        rendered = _rendered_logs(caplog)
        assert user.email not in rendered
        assert raw_token not in rendered

    @override_settings(
        VERIFY_EMAIL_RESEND_RATE_LIMIT=2, VERIFY_EMAIL_RESEND_RATE_WINDOW=60
    )
    def test_rate_limit_allows_quota_then_returns_429_without_new_token(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        user = _make_user()
        client.force_login(user)

        with (
            patch("identity.views.send_email_verification.delay") as send_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            caplog.at_level(logging.INFO),
        ):
            responses = [client.post(reverse("verify_email_resend")) for _ in range(3)]

        assert [response.status_code for response in responses] == [302, 302, 429]
        limited = responses[2]
        retry_after = int(limited["Retry-After"])
        assert 1 <= retry_after <= 60
        assert (
            "too many verification email requests" in limited.content.decode().lower()
        )
        assert send_mock.call_count == 2
        assert len(callbacks) == 2
        assert EmailVerificationToken.objects.filter(user=user).count() == 2
        assert (
            EmailVerificationToken.objects.filter(
                user=user, consumed_at__isnull=True
            ).count()
            == 1
        )
        limited_records = [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.email_verification.resend_rate_limited"
        ]
        assert len(limited_records) == 1
        assert vars(limited_records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert user.email not in rendered
        assert send_mock.call_args.args[1] not in rendered

    @override_settings(
        VERIFY_EMAIL_RESEND_RATE_LIMIT=2, VERIFY_EMAIL_RESEND_RATE_WINDOW=60
    )
    def test_rate_limit_failure_fails_closed(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        user = _make_user()
        client.force_login(user)

        with (
            patch(
                "identity.views.check_rate_limit",
                side_effect=RuntimeError("cache unavailable"),
            ),
            patch("identity.views.send_email_verification.delay") as send_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            caplog.at_level(logging.ERROR),
        ):
            response = client.post(reverse("verify_email_resend"))

        assert response.status_code == 429
        assert 1 <= int(response["Retry-After"]) <= 60
        assert EmailVerificationToken.objects.filter(user=user).count() == 0
        assert len(callbacks) == 0
        send_mock.assert_not_called()
        records = [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage()
            == "identity.email_verification.resend_rate_limit_unavailable"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        assert vars(records[0]).get("error_type") == "RuntimeError"
        assert user.email not in _rendered_logs(caplog)

    def test_verified_user_is_noop_for_get_and_post(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        user = _make_user(
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        client.force_login(user)

        with (
            patch("identity.views.send_email_verification.delay") as send_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            get_response = client.get(reverse("verify_email_resend"))
            post_response = client.post(reverse("verify_email_resend"))

        assert get_response.status_code == 302
        assert get_response.url == reverse("home")
        assert post_response.status_code == 302
        assert post_response.url == reverse("home")
        assert EmailVerificationToken.objects.filter(user=user).count() == 0
        assert len(callbacks) == 0
        send_mock.assert_not_called()
        messages = _response_messages(post_response)
        assert any("already verified" in message.lower() for message in messages)


class TestVerificationUrlWiring:
    def test_reverse_paths(self) -> None:
        assert reverse("verify_email") == "/verify-email/"
        assert reverse("verify_email_resend") == "/verify-email/resend/"
        assert (
            reverse("verify_email_token", kwargs={"token": "tok123"})
            == "/verify-email/tok123/"
        )

    def test_resend_route_is_not_swallowed_by_token_route(self, client: Client) -> None:
        user = _make_user()
        client.force_login(user)

        resend_response = client.get("/verify-email/resend/")
        token_response = client.get("/verify-email/unknown-token/")

        assert resend_response.status_code == 200
        assert "identity/verify_email_resend.html" in [
            template.name for template in resend_response.templates
        ]
        assert token_response.status_code == 200
        assert "identity/verify_email_invalid.html" in [
            template.name for template in token_response.templates
        ]

    def test_registration_and_request_access_paths(self, client: Client) -> None:
        invitation = _make_invitation()
        register_response = client.get(f"/verify/{invitation.code}/")
        legacy_access_response = client.get("/request_access")
        canonical_access_response = client.get("/request-access/")

        assert register_response.status_code == 200
        assert legacy_access_response.status_code == 200
        assert canonical_access_response.status_code == 200
        assert reverse("request_access") == "/request-access/"
