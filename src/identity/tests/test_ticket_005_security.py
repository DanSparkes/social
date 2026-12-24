"""Adversarial security tests for ticket 005 against the real URLconf."""

from __future__ import annotations

import hashlib
import importlib
import logging
import re
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from celery import signals as celery_signals
from celery.app.trace import LOG_FAILURE, LOG_RECEIVED, LOG_SUCCESS
from django.conf import settings as django_settings
from django.contrib import admin
from django.contrib.admin import helpers
from django.contrib.auth.tokens import default_token_generator
from django.contrib.messages import get_messages
from django.core import mail
from django.core.cache import cache
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from identity.access import (
    issue_email_verification_token,
    validate_email_verification_token,
)
from identity.admin import EmailVerificationTokenAdmin
from identity.models import (
    EmailVerificationToken,
    Invitation,
    InvitationStatus,
    User,
    UserPrivacySettings,
)
from nexopia.celery import app as celery_app
from nexopia.logging_filters import RedactCeleryTaskArgsFilter

pytestmark = pytest.mark.django_db

PASSWORD = "N3xopia!Sunrise#42"  # nosec B105
NEW_PASSWORD = "N3xopia!Sunset#99"  # nosec B105
SITE_URL = "http://testserver"
INVITE_CODE = "invitecode12"
INVITE_EMAIL = "invitee@example.com"
REGISTRATION_PAYLOAD: dict[str, str] = {
    "username": "newmember",
    "email": "newmember@example.com",
    "bio": "Hello from registration",
    "password1": PASSWORD,
    "password2": PASSWORD,
}
_CSRF_INPUT_RE = re.compile(
    r'(<input[^>]*name="csrfmiddlewaretoken"[^>]*value=")[^"]*(")'
)


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _clear_mail_outbox() -> Iterator[None]:
    mail.outbox = []
    yield
    mail.outbox = []


@pytest.fixture(autouse=True)
def _disable_celery_eager_result_storage() -> Iterator[None]:
    # Eager result storage would contact the Redis result backend even though
    # eager execution runs the task inline and delivers mail to locmem.
    saved: list[tuple[Any, bool]] = []
    importlib.import_module("identity.tasks")
    for task in celery_app.tasks.values():
        if task.name.startswith("identity.tasks.") and hasattr(
            task, "store_eager_result"
        ):
            saved.append((task, task.store_eager_result))
            task.store_eager_result = False
    yield
    for task, previous in saved:
        task.store_eager_result = previous


def _make_user(
    *,
    username: str = "member",
    email: str = "member@example.com",
    onboarding_step: str = User.OnboardingStep.VERIFY_EMAIL,
    email_verified_at: Any = None,
    password: str = PASSWORD,
    **overrides: Any,
) -> User:
    user = User.objects.create_user(
        username=username,
        email=email,
        password=password,
        **overrides,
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


def _make_superuser(
    username: str = "siteadmin", email: str = "siteadmin@example.com"
) -> User:
    return User.objects.create_superuser(
        username=username,
        email=email,
        password=PASSWORD,
    )


def _registration_payload(**overrides: Any) -> dict[str, str]:
    payload = dict(REGISTRATION_PAYLOAD)
    payload.update(overrides)
    return payload


def _register_url(code: str = INVITE_CODE) -> str:
    return reverse("register", kwargs={"invite_code": code})


def _run_admin_action(client: Client, action: str, invitation_ids: list[int]) -> Any:
    return client.post(
        reverse("admin:identity_invitation_changelist"),
        {
            "action": action,
            helpers.ACTION_CHECKBOX_NAME: [str(pk) for pk in invitation_ids],
            "index": "0",
            "select_across": "0",
        },
        follow=True,
    )


def _response_messages(response: Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _rendered_logs(caplog: Any) -> str:
    return " ".join(
        record.getMessage() + " " + repr(vars(record)) for record in caplog.records
    )


def _url_path_from_mail(message: Any, path_prefix: str) -> str:
    pattern = re.compile(rf"{re.escape(SITE_URL)}({re.escape(path_prefix)}\S+)")
    match = pattern.search(message.body)
    assert match is not None, message.body
    return match.group(1)


def _raw_token_from_verify_path(path: str) -> str:
    return path.strip("/").split("/")[-1]


def _strip_csrf(html: str) -> str:
    return _CSRF_INPUT_RE.sub(r"\1TOKEN\2", html)


def _login_html(response: Any) -> str:
    return _strip_csrf(response.content.decode())


def _reset_credentials(user: User) -> tuple[str, str]:
    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    token = default_token_generator.make_token(user)
    return uidb64, token


def _path_from_url(url: str) -> str:
    return urlsplit(url).path


class TestEmailVerificationTokenSecurity:
    def test_verification_token_is_stored_only_as_hash(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        invitation = _make_invitation()
        with (
            django_capture_on_commit_callbacks(execute=True),
            caplog.at_level(logging.INFO),
        ):
            response = client.post(_register_url(), REGISTRATION_PAYLOAD)

        assert response.status_code == 302
        user = User.objects.get(username="newmember")
        token = EmailVerificationToken.objects.get(user=user)
        assert len(mail.outbox) == 2
        verification_mail = next(
            message for message in mail.outbox if message.to == [user.email]
        )
        verify_path = _url_path_from_mail(verification_mail, "/verify-email/")
        raw_token = _raw_token_from_verify_path(verify_path)
        assert raw_token
        assert token.token_hash == hashlib.sha256(raw_token.encode()).hexdigest()
        assert token.token_hash != raw_token
        assert raw_token not in str(token)
        assert raw_token not in repr(token.__dict__)
        stored_hashes = list(
            EmailVerificationToken.objects.values_list("token_hash", flat=True)
        )
        assert stored_hashes == [token.token_hash]
        assert raw_token not in stored_hashes

        rendered = _rendered_logs(caplog)
        for secret in (
            raw_token,
            token.token_hash,
            user.email,
            PASSWORD,
            invitation.code,
        ):
            assert secret not in rendered

    @override_settings(EMAIL_VERIFICATION_TOKEN_TIMEOUT=120)
    def test_expired_token_is_rejected_and_expiry_honors_setting(
        self, client: Client
    ) -> None:
        user = _make_user()
        before = timezone.now()
        token, raw_token = issue_email_verification_token(user)
        after = timezone.now()
        assert before + timedelta(seconds=120) <= token.expires_at
        assert token.expires_at <= after + timedelta(seconds=120)

        EmailVerificationToken.objects.filter(pk=token.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        verify_path = reverse("verify_email_token", kwargs={"token": raw_token})

        response = client.get(verify_path)

        assert response.status_code == 200
        assert "identity/verify_email_invalid.html" in [
            template.name for template in response.templates
        ]
        assert raw_token not in response.content.decode()
        user.refresh_from_db()
        token.refresh_from_db()
        assert user.email_verified_at is None
        assert user.onboarding_step == User.OnboardingStep.VERIFY_EMAIL
        assert token.consumed_at is None

    @pytest.mark.parametrize(
        "token",
        [
            "unknown-token-123",
            "A" * 200,
            "token with spaces",
            "<script>alert(1)<script>",
            "bad_token.123",
            "..token..traversal",
        ],
    )
    def test_unknown_or_malformed_tokens_show_generic_page_without_echo(
        self, client: Client, caplog: Any, token: str
    ) -> None:
        path = f"/verify-email/{quote(token, safe='')}/"

        with caplog.at_level(logging.INFO):
            response = client.get(path)

        assert response.status_code == 200
        assert "identity/verify_email_invalid.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert "isn’t valid" in content
        assert token not in content
        assert quote(token, safe="") not in content
        assert "token_hash" not in content
        rendered = _rendered_logs(caplog)
        assert token not in rendered
        assert quote(token, safe="") not in rendered

    def test_reused_token_is_rejected_without_state_change(
        self, client: Client
    ) -> None:
        user = _make_user()
        token, raw_token = issue_email_verification_token(user)
        verify_path = reverse("verify_email_token", kwargs={"token": raw_token})

        first = client.get(verify_path)
        assert first.status_code == 302
        user.refresh_from_db()
        token.refresh_from_db()
        verified_at = user.email_verified_at
        consumed_at = token.consumed_at
        assert verified_at is not None
        assert consumed_at is not None
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP

        second = client.get(verify_path)

        assert second.status_code == 200
        assert "identity/verify_email_invalid.html" in [
            template.name for template in second.templates
        ]
        assert raw_token not in second.content.decode()
        user.refresh_from_db()
        token.refresh_from_db()
        assert user.email_verified_at == verified_at
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP
        assert token.consumed_at == consumed_at

    def test_already_verified_user_invalid_token_page_and_fresh_token_safety(
        self, client: Client
    ) -> None:
        verified_at = timezone.now() - timedelta(days=2)
        user = _make_user(
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=verified_at,
        )
        client.force_login(user)
        bad_token = "definitely-not-a-real-token"

        invalid_response = client.get(
            reverse("verify_email_token", kwargs={"token": bad_token})
        )

        assert invalid_response.status_code == 200
        assert "identity/verify_email_invalid.html" in [
            template.name for template in invalid_response.templates
        ]
        assert invalid_response.context["is_authenticated"] is True
        assert invalid_response.context["is_verified"] is True
        content = invalid_response.content.decode()
        assert bad_token not in content
        assert f'href="{reverse("home")}"' in content

        token, raw_token = issue_email_verification_token(user)
        fresh_response = client.get(
            reverse("verify_email_token", kwargs={"token": raw_token})
        )

        assert fresh_response.status_code == 302
        assert fresh_response.url == reverse("onboarding")
        user.refresh_from_db()
        token.refresh_from_db()
        assert user.email_verified_at == verified_at
        assert user.onboarding_step == User.OnboardingStep.COMPLETED
        assert token.consumed_at is not None

    def test_reissued_token_invalidates_previous_token(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        user = _make_user()
        old_token, old_raw = issue_email_verification_token(user)
        client.force_login(user)

        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(reverse("verify_email_resend"))

        assert response.status_code == 302
        assert response.url == reverse("verify_email")
        assert len(mail.outbox) == 1
        new_path = _url_path_from_mail(mail.outbox[0], "/verify-email/")
        new_raw = _raw_token_from_verify_path(new_path)
        assert new_raw != old_raw
        old_token.refresh_from_db()
        assert old_token.consumed_at is not None
        assert validate_email_verification_token(old_raw) is None
        new_token = EmailVerificationToken.objects.get(
            user=user, consumed_at__isnull=True
        )
        assert new_token.pk != old_token.pk
        assert new_token.token_hash == hashlib.sha256(new_raw.encode()).hexdigest()

        old_response = client.get(
            reverse("verify_email_token", kwargs={"token": old_raw})
        )
        assert old_response.status_code == 200
        assert "identity/verify_email_invalid.html" in [
            template.name for template in old_response.templates
        ]
        assert old_raw not in old_response.content.decode()

        new_response = client.get(new_path, follow=True)
        assert new_response.status_code == 200
        assert "identity/onboarding/profile_setup.html" in [
            template.name for template in new_response.templates
        ]
        user.refresh_from_db()
        assert user.email_verified_at is not None
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP


class TestInvitationSecurity:
    @pytest.mark.parametrize(
        "case",
        [
            "unknown",
            "accepted",
            "revoked",
            "expired_status",
            "used_at",
            "past_expiry",
            "tampered",
        ],
    )
    def test_unavailable_invitation_redirects_neutrally_without_side_effects(
        self,
        case: str,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        request_code = "missingcode"
        invitation: Invitation | None = None
        expected_status: str | None = None
        expected_used_at: Any = None
        if case == "accepted":
            invitation = _make_invitation(status=InvitationStatus.ACCEPTED)
            request_code = invitation.code
            expected_status = InvitationStatus.ACCEPTED
        elif case == "revoked":
            invitation = _make_invitation(status=InvitationStatus.REVOKED)
            request_code = invitation.code
            expected_status = InvitationStatus.REVOKED
        elif case == "expired_status":
            invitation = _make_invitation(status=InvitationStatus.EXPIRED)
            request_code = invitation.code
            expected_status = InvitationStatus.EXPIRED
        elif case == "used_at":
            expected_used_at = timezone.now()
            invitation = _make_invitation(
                status=InvitationStatus.PENDING, used_at=expected_used_at
            )
            request_code = invitation.code
            expected_status = InvitationStatus.PENDING
        elif case == "past_expiry":
            invitation = _make_invitation(
                status=InvitationStatus.PENDING,
                expires_at=timezone.now() - timedelta(seconds=1),
            )
            request_code = invitation.code
            expected_status = InvitationStatus.EXPIRED
        elif case == "tampered":
            invitation = _make_invitation(
                code="validcode12", recipient_email="tampered@example.com"
            )
            request_code = "validcode13"
            expected_status = InvitationStatus.PENDING

        baseline_client = Client()
        baseline_get = baseline_client.get(_register_url("missingcode"))
        baseline_get_messages = _response_messages(baseline_get)
        baseline_post = baseline_client.post(
            _register_url("missingcode"), REGISTRATION_PAYLOAD
        )
        baseline_post_messages = _response_messages(baseline_post)
        assert baseline_get.status_code == 302
        assert baseline_post.status_code == 302

        case_client = Client()
        get_response = case_client.get(_register_url(request_code))
        get_messages = _response_messages(get_response)
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            post_response = case_client.post(
                _register_url(request_code), REGISTRATION_PAYLOAD
            )
        post_messages = _response_messages(post_response)

        for response, baseline in (
            (get_response, baseline_get),
            (post_response, baseline_post),
        ):
            assert response.status_code == baseline.status_code == 302
            assert response.url == baseline.url == reverse("request_access")
            assert response.content == baseline.content
        assert get_messages == baseline_get_messages
        assert post_messages == baseline_post_messages
        assert "no longer available" in baseline_get_messages[0].lower()
        assert request_code not in get_response.content.decode()
        assert request_code not in post_response.content.decode()
        assert INVITE_EMAIL not in get_response.content.decode()
        assert INVITE_EMAIL not in post_response.content.decode()

        assert len(callbacks) == 0
        assert mail.outbox == []
        assert User.objects.count() == 0
        assert EmailVerificationToken.objects.count() == 0
        if invitation is not None:
            invitation.refresh_from_db()
            assert invitation.used_by_id is None
            assert invitation.used_at == expected_used_at
            assert invitation.status == expected_status

    def test_single_use_invitation_cannot_register_twice(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        invitation = _make_invitation()

        with django_capture_on_commit_callbacks(execute=True):
            first = client.post(_register_url(), REGISTRATION_PAYLOAD)

        assert first.status_code == 302
        assert first.url == reverse("verify_email")
        first_user = User.objects.get(username="newmember")
        token = EmailVerificationToken.objects.get(user=first_user)
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.ACCEPTED
        assert invitation.used_by_id == first_user.pk
        assert len(mail.outbox) == 2
        mail.outbox.clear()

        second_client = Client()
        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            second = second_client.post(
                _register_url(),
                _registration_payload(
                    username="secondmember", email="second@example.com"
                ),
            )

        assert second.status_code == 302
        assert second.url == reverse("request_access")
        assert len(callbacks) == 0
        assert mail.outbox == []
        assert User.objects.count() == 1
        assert EmailVerificationToken.objects.count() == 1
        token.refresh_from_db()
        assert token.consumed_at is None
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.ACCEPTED
        assert invitation.used_by_id == first_user.pk

        get_after_use = second_client.get(_register_url())
        assert get_after_use.status_code == 302
        assert get_after_use.url == reverse("request_access")
        assert User.objects.count() == 1
        assert mail.outbox == []

    def test_registration_rolls_back_when_invitation_acceptance_fails(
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
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            caplog.at_level(logging.INFO),
        ):
            response = client.post(_register_url(), REGISTRATION_PAYLOAD)

        assert response.status_code == 302
        assert response.url == reverse("request_access")
        assert len(callbacks) == 0
        assert User.objects.count() == 0
        assert EmailVerificationToken.objects.count() == 0
        assert mail.outbox == []
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.PENDING
        assert invitation.used_by_id is None
        assert invitation.used_at is None
        messages = _response_messages(response)
        assert messages == [
            "This invitation link is no longer available. You can request access to join."
        ]
        assert "already been used" not in " ".join(messages)
        rendered = _rendered_logs(caplog)
        assert invitation.code not in rendered
        assert "newmember@example.com" not in rendered
        assert PASSWORD not in rendered
        assert "already been used" not in rendered

    def test_registration_does_not_auto_login(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        _make_invitation()
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(_register_url(), REGISTRATION_PAYLOAD)

        assert response.status_code == 302
        assert response.url == reverse("verify_email")
        assert response.wsgi_request.user.is_anonymous
        assert client.session.get("_auth_user_id") is None
        for path in ("/", reverse("privacy_settings"), reverse("verify_email")):
            protected = client.get(path)
            assert protected.status_code == 302
            assert _path_from_url(protected.url) == reverse("login")

    @pytest.mark.parametrize(
        ("conflict", "error_field"),
        [("username", "username"), ("email", "email")],
    )
    def test_conflicting_registration_keeps_invitation_pending_for_retry(
        self,
        conflict: str,
        error_field: str,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        if conflict == "username":
            _make_user(
                username="existingname",
                email="existing@example.com",
                onboarding_step=User.OnboardingStep.COMPLETED,
                email_verified_at=timezone.now(),
            )
            bad_payload = _registration_payload(
                username="existingname", email="invitee-retry@example.com"
            )
            retry_username = "newmember"
            retry_email = "InviteeRetry@Example.COM"
        else:
            _make_user(
                username="existingname",
                email="Existing@Example.com",
                onboarding_step=User.OnboardingStep.COMPLETED,
                email_verified_at=timezone.now(),
            )
            bad_payload = _registration_payload(
                username="newmember", email="EXISTING@example.com"
            )
            retry_username = "newmember"
            retry_email = "FreshMember@Example.COM"
        invitation = _make_invitation()

        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            bad_response = client.post(_register_url(), bad_payload)

        assert bad_response.status_code == 200
        assert "identity/register.html" in [
            template.name for template in bad_response.templates
        ]
        assert error_field in bad_response.context["form"].errors
        assert len(callbacks) == 0
        assert mail.outbox == []
        assert User.objects.count() == 1
        assert EmailVerificationToken.objects.count() == 0
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.PENDING
        assert invitation.used_by_id is None
        assert invitation.used_at is None

        retry_payload = _registration_payload(
            username=retry_username, email=retry_email
        )
        with django_capture_on_commit_callbacks(execute=True) as retry_callbacks:
            retry_response = client.post(_register_url(), retry_payload)

        assert retry_response.status_code == 302
        assert retry_response.url == reverse("verify_email")
        assert len(retry_callbacks) == 1
        user = User.objects.get(username=retry_username)
        assert user.email == retry_email.lower()
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.ACCEPTED
        assert invitation.used_by_id == user.pk
        assert EmailVerificationToken.objects.filter(user=user).count() == 1
        assert len(mail.outbox) == 2

    @pytest.mark.parametrize("weak_password", ["123", "password", "short"])
    def test_invalid_passwords_are_rejected_without_side_effects(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        weak_password: str,
    ) -> None:
        invitation = _make_invitation()
        payload = _registration_payload(
            password1=weak_password, password2=weak_password
        )

        with django_capture_on_commit_callbacks(execute=True) as callbacks:
            response = client.post(_register_url(), payload)

        assert response.status_code == 200
        assert "identity/register.html" in [
            template.name for template in response.templates
        ]
        form = response.context["form"]
        assert "password2" in form.errors or "password1" in form.errors
        assert len(callbacks) == 0
        assert mail.outbox == []
        assert User.objects.count() == 0
        assert EmailVerificationToken.objects.count() == 0
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.PENDING
        assert invitation.used_by_id is None

    def test_registration_mass_assignment_fields_are_ignored(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        _make_invitation()
        payload = _registration_payload(
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at="2020-01-01T00:00:00Z",
            is_staff="true",
            is_superuser="true",
            is_active="false",
        )

        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(_register_url(), payload)

        assert response.status_code == 302
        user = User.objects.get(username="newmember")
        assert user.onboarding_step == User.OnboardingStep.VERIFY_EMAIL
        assert user.email_verified_at is None
        assert user.is_staff is False
        assert user.is_superuser is False
        assert user.is_active is True


class TestEnumerationSecurity:
    def test_request_access_responses_identical_for_existing_and_new_email(
        self,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        existing = _make_user(
            username="existingaccount",
            email="existingaccount@example.com",
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        existing_client = Client()
        new_client = Client()

        with django_capture_on_commit_callbacks(execute=True):
            existing_response = existing_client.post(
                reverse("request_access"), {"email": existing.email}
            )
            new_response = new_client.post(
                reverse("request_access"), {"email": "brand-new@example.com"}
            )

        assert existing_response.status_code == new_response.status_code == 302
        assert existing_response.url == new_response.url == reverse("login")
        assert _response_messages(existing_response) == _response_messages(new_response)
        assert existing_response.content == new_response.content
        followed_existing = Client().get(existing_response.url)
        followed_new = Client().get(new_response.url)
        assert _login_html(followed_existing) == _login_html(followed_new)
        assert existing.email not in existing_response.content.decode()
        assert "brand-new@example.com" not in new_response.content.decode()
        assert existing.email not in _login_html(followed_existing)
        assert "brand-new@example.com" not in _login_html(followed_new)

        invitations = list(Invitation.objects.order_by("recipient_email"))
        assert [item.recipient_email for item in invitations] == [
            "brand-new@example.com",
            existing.email,
        ]
        assert all(item.status == InvitationStatus.PENDING for item in invitations)
        assert User.objects.count() == 1
        assert len(mail.outbox) == 4
        acks = [
            message
            for message in mail.outbox
            if message.to in ([existing.email], ["brand-new@example.com"])
        ]
        assert len(acks) == 2
        assert acks[0].subject == acks[1].subject
        assert acks[0].body == acks[1].body

    def test_password_reset_known_unknown_and_inactive_responses_identical(
        self,
    ) -> None:
        known = _make_user(
            username="knownactive",
            email="known-active@example.com",
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        inactive = _make_user(
            username="knowninactive",
            email="known-inactive@example.com",
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        unknown_email = "nobody-here@example.com"

        results: dict[str, tuple[Any, str]] = {}
        for label, email in (
            ("known", known.email),
            ("inactive", inactive.email),
            ("unknown", unknown_email),
        ):
            reset_client = Client()
            response = reset_client.post(reverse("password_reset"), {"email": email})
            assert response.status_code == 302
            done_page = reset_client.get(response.url)
            assert done_page.status_code == 200
            results[label] = (response, _strip_csrf(done_page.content.decode()))

        baseline_response, baseline_done = results["known"]
        for label in ("inactive", "unknown"):
            response, done = results[label]
            assert response.status_code == baseline_response.status_code
            assert response.url == baseline_response.url
            assert response.content == baseline_response.content
            assert done == baseline_done
        assert "not found" not in baseline_done.lower()

        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == [known.email]
        assert "reset" in mail.outbox[0].subject.lower()

    def test_login_failures_are_identical_for_wrong_password_and_unknown_user(
        self, client: Client, caplog: Any
    ) -> None:
        user = _make_user(
            username="alice",
            email="alice@example.com",
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        wrong_password_value = "definitely-wrong-password"
        unknown_username = "no-such-user"

        with caplog.at_level(logging.INFO):
            wrong_password = client.post(
                reverse("login"),
                {"username": user.username, "password": wrong_password_value},
            )
            unknown_user = client.post(
                reverse("login"),
                {"username": unknown_username, "password": PASSWORD},
            )

        for response in (wrong_password, unknown_user):
            assert response.status_code == 200
            assert "dashboard/login.html" in [
                template.name for template in response.templates
            ]
            assert _response_messages(response) == ["Invalid username or password"]
            content = response.content.decode()
            assert "Invalid username or password" in content
            assert wrong_password_value not in content
            assert unknown_username not in content
            assert user.username not in content
        assert _login_html(wrong_password) == _login_html(unknown_user)
        assert _response_messages(wrong_password) == _response_messages(unknown_user)
        assert client.session.get("_auth_user_id") is None
        rendered = _rendered_logs(caplog)
        assert wrong_password_value not in rendered
        assert unknown_username not in rendered
        assert user.username not in rendered
        assert user.email not in rendered


class TestRateLimitingSecurity:
    def test_resend_default_rate_limit_is_three_per_hour_per_ip(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        user = _make_user()
        client.force_login(user)
        statuses: list[int] = []
        callback_counts: list[int] = []
        limited_response: Any = None

        with caplog.at_level(logging.INFO):
            for _ in range(4):
                with django_capture_on_commit_callbacks(execute=True) as callbacks:
                    response = client.post(reverse("verify_email_resend"))
                statuses.append(response.status_code)
                callback_counts.append(len(callbacks))
                if response.status_code == 429:
                    limited_response = response

        assert statuses == [302, 302, 302, 429]
        assert callback_counts == [1, 1, 1, 0]
        assert limited_response is not None
        assert 1 <= int(limited_response["Retry-After"]) <= 3600
        assert (
            "too many verification email requests"
            in limited_response.content.decode().lower()
        )

        assert len(mail.outbox) == 3
        assert all(message.to == [user.email] for message in mail.outbox)
        raw_tokens = [
            _raw_token_from_verify_path(_url_path_from_mail(message, "/verify-email/"))
            for message in mail.outbox
        ]
        assert len(set(raw_tokens)) == 3
        assert EmailVerificationToken.objects.filter(user=user).count() == 3
        unconsumed = EmailVerificationToken.objects.get(
            user=user, consumed_at__isnull=True
        )
        assert unconsumed.consumed_at is None
        assert (
            unconsumed.token_hash == hashlib.sha256(raw_tokens[-1].encode()).hexdigest()
        )
        rendered = _rendered_logs(caplog)
        assert user.email not in rendered
        for raw_token in raw_tokens:
            assert raw_token not in rendered

    def test_password_reset_default_rate_limit_is_five_per_hour_per_ip(
        self, client: Client, caplog: Any
    ) -> None:
        user = _make_user(
            username="resetlimit",
            email="reset-limit@example.com",
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        original_hash = user.password
        statuses: list[int] = []
        limited_response: Any = None
        with caplog.at_level(logging.INFO):
            for _ in range(6):
                response = client.post(reverse("password_reset"), {"email": user.email})
                statuses.append(response.status_code)
                if response.status_code == 429:
                    limited_response = response

        assert statuses == [302, 302, 302, 302, 302, 429]
        assert limited_response is not None
        assert 1 <= int(limited_response["Retry-After"]) <= 3600
        assert (
            "too many password reset requests"
            in limited_response.content.decode().lower()
        )
        assert len(mail.outbox) == 5
        assert all(message.to == [user.email] for message in mail.outbox)
        for message in mail.outbox:
            assert "/reset/" in message.body
        user.refresh_from_db()
        assert user.password == original_hash
        rendered = _rendered_logs(caplog)
        assert user.email not in rendered

    def test_request_access_default_rate_limit_is_five_per_hour_per_ip(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        statuses: list[int] = []
        callback_counts: list[int] = []
        limited_response: Any = None
        emails = [f"rate-limit-{index}@example.com" for index in range(6)]
        with caplog.at_level(logging.INFO):
            for email in emails:
                with django_capture_on_commit_callbacks(execute=True) as callbacks:
                    response = client.post(reverse("request_access"), {"email": email})
                statuses.append(response.status_code)
                callback_counts.append(len(callbacks))
                if response.status_code == 429:
                    limited_response = response

        assert statuses == [302, 302, 302, 302, 302, 429]
        assert callback_counts == [1, 1, 1, 1, 1, 0]
        assert limited_response is not None
        assert 1 <= int(limited_response["Retry-After"]) <= 3600
        assert "too many access requests" in limited_response.content.decode().lower()
        invitations = list(Invitation.objects.order_by("recipient_email"))
        assert [item.recipient_email for item in invitations] == sorted(emails[:5])
        assert len(mail.outbox) == 10
        rendered = _rendered_logs(caplog)
        for email in emails:
            assert email not in rendered

    @override_settings(REQUEST_ACCESS_RATE_LIMIT=1, REQUEST_ACCESS_RATE_WINDOW=3600)
    def test_forwarded_for_does_not_bypass_bucket_and_other_ip_is_independent(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        with (
            patch(
                "identity.request_access.send_request_access_emails.delay"
            ) as delay_mock,
            django_capture_on_commit_callbacks(execute=True),
        ):
            first = client.post(
                reverse("request_access"),
                {"email": "bucket-one@example.com"},
                REMOTE_ADDR="203.0.113.10",
                HTTP_X_FORWARDED_FOR="198.51.100.1",
            )
            spoofed_second = client.post(
                reverse("request_access"),
                {"email": "bucket-two@example.com"},
                REMOTE_ADDR="203.0.113.10",
                HTTP_X_FORWARDED_FOR="198.51.100.2",
            )
            spoofed_again = client.post(
                reverse("request_access"),
                {"email": "bucket-three@example.com"},
                REMOTE_ADDR="203.0.113.10",
                HTTP_X_FORWARDED_FOR="198.51.100.1",
            )
            other_ip = client.post(
                reverse("request_access"),
                {"email": "bucket-four@example.com"},
                REMOTE_ADDR="203.0.113.11",
                HTTP_X_FORWARDED_FOR="198.51.100.2",
            )

        assert first.status_code == 302
        assert spoofed_second.status_code == 429
        assert spoofed_again.status_code == 429
        assert other_ip.status_code == 302
        assert Invitation.objects.count() == 2
        assert delay_mock.call_count == 2

    @override_settings(
        VERIFY_EMAIL_RESEND_RATE_LIMIT=1, VERIFY_EMAIL_RESEND_RATE_WINDOW=3600
    )
    def test_forwarded_for_does_not_bypass_resend_bucket(
        self,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        user = _make_user()
        client = Client()
        client.force_login(user)

        with (
            patch("identity.views.send_email_verification.delay") as send_mock,
            django_capture_on_commit_callbacks(execute=True),
        ):
            first = client.post(
                reverse("verify_email_resend"),
                REMOTE_ADDR="203.0.113.20",
                HTTP_X_FORWARDED_FOR="198.51.100.10",
            )
            spoofed = client.post(
                reverse("verify_email_resend"),
                REMOTE_ADDR="203.0.113.20",
                HTTP_X_FORWARDED_FOR="198.51.100.11",
            )
            other_ip = client.post(
                reverse("verify_email_resend"),
                REMOTE_ADDR="203.0.113.21",
                HTTP_X_FORWARDED_FOR="198.51.100.11",
            )

        assert first.status_code == 302
        assert spoofed.status_code == 429
        assert other_ip.status_code == 302
        assert send_mock.call_count == 2
        assert EmailVerificationToken.objects.filter(user=user).count() == 2
        assert (
            EmailVerificationToken.objects.filter(
                user=user, consumed_at__isnull=True
            ).count()
            == 1
        )

    def test_verified_user_resend_is_noop_with_limiter_ordering_observation(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        user = _make_user(
            username="verifiednoop",
            email="verified-noop@example.com",
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        client.force_login(user)
        statuses: list[int] = []
        for _ in range(4):
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                response = client.post(reverse("verify_email_resend"))
            assert len(callbacks) == 0
            statuses.append(response.status_code)

        # The limiter runs before the verified no-op check; this is an
        # observation of current fail-closed ordering, not an email.
        assert statuses == [302, 302, 302, 429]
        assert mail.outbox == []
        assert EmailVerificationToken.objects.filter(user=user).count() == 0
        assert client.session.get("_auth_user_id") == str(user.pk)

    def test_request_access_fails_closed_when_cache_is_unavailable(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        with (
            patch(
                "identity.throttling.cache.add",
                side_effect=RuntimeError("cache unavailable"),
            ),
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            caplog.at_level(logging.ERROR),
        ):
            response = client.post(
                reverse("request_access"), {"email": "fail-closed@example.com"}
            )

        assert response.status_code == 429
        assert 1 <= int(response["Retry-After"]) <= 3600
        assert "too many access requests" in response.content.decode().lower()
        assert len(callbacks) == 0
        assert Invitation.objects.count() == 0
        assert mail.outbox == []
        rendered = _rendered_logs(caplog)
        assert "identity.request_access.rate_limit_unavailable" in rendered
        assert "fail-closed@example.com" not in rendered

    def test_password_reset_fails_closed_when_cache_is_unavailable(
        self, client: Client, caplog: Any
    ) -> None:
        user = _make_user(
            username="resetfailclosed",
            email="reset-fail-closed@example.com",
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        original_hash = user.password

        with (
            patch(
                "identity.throttling.cache.add",
                side_effect=RuntimeError("cache unavailable"),
            ),
            caplog.at_level(logging.ERROR),
        ):
            response = client.post(reverse("password_reset"), {"email": user.email})

        assert response.status_code == 429
        assert 1 <= int(response["Retry-After"]) <= 3600
        assert "too many password reset requests" in response.content.decode().lower()
        assert mail.outbox == []
        user.refresh_from_db()
        assert user.password == original_hash
        rendered = _rendered_logs(caplog)
        assert "identity.password_reset.rate_limit_unavailable" in rendered
        assert user.email not in rendered

    def test_resend_fails_closed_when_cache_is_unavailable(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        user = _make_user()
        client.force_login(user)

        with (
            patch(
                "identity.throttling.cache.add",
                side_effect=RuntimeError("cache unavailable"),
            ),
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            caplog.at_level(logging.ERROR),
        ):
            response = client.post(reverse("verify_email_resend"))

        assert response.status_code == 429
        assert 1 <= int(response["Retry-After"]) <= 3600
        assert (
            "too many verification email requests" in response.content.decode().lower()
        )
        assert len(callbacks) == 0
        assert EmailVerificationToken.objects.filter(user=user).count() == 0
        assert mail.outbox == []
        rendered = _rendered_logs(caplog)
        assert "identity.email_verification.resend_rate_limit_unavailable" in rendered
        assert user.email not in rendered


class TestMiddlewareSecurity:
    def test_unverified_user_blocked_with_encoded_safe_next(
        self, client: Client
    ) -> None:
        user = _make_user()
        client.force_login(user)
        paths = [
            "/",
            "/forums/",
            "/settings/privacy/",
            "/settings/profile/",
            f"/u/{user.username}/",
            "/forums/?page=2&sort=new",
        ]

        for path in paths:
            response = client.get(path)
            assert response.status_code == 302
            assert urlsplit(response.url).path == reverse("onboarding")
            assert parse_qs(urlsplit(response.url).query) == {"next": [path]}
        query_block = client.get("/forums/?page=2&sort=new")
        assert query_block.url == (
            f"{reverse('onboarding')}?next=%2Fforums%2F%3Fpage%3D2%26sort%3Dnew"
        )

        followed = client.get("/settings/privacy/", follow=True)
        assert followed.status_code == 200
        reached = [_path_from_url(url) for url, _ in followed.redirect_chain]
        assert reached == [
            reverse("onboarding"),
            reverse("verify_email"),
        ]
        assert len(reached) == len(set(reached))
        assert "identity/verify_email_pending.html" in [
            template.name for template in followed.templates
        ]

    def test_blocked_post_is_not_performed_and_omits_next(self, client: Client) -> None:
        user = _make_user()
        client.force_login(user)
        privacy, _ = UserPrivacySettings.objects.get_or_create(user=user)
        original_visibility = privacy.profile_visibility
        original_activity = privacy.show_activity

        response = client.post(
            reverse("privacy_settings"),
            {
                "profile_visibility": "private",
                "profile_posts_visibility": "private",
                "who_can_post_on_profile": "no_one",
                "who_can_reply_to_my_threads": "no_one",
                "who_can_mention_me": "no_one",
                "show_activity": "on",
            },
        )

        assert response.status_code == 302
        assert response.url == reverse("onboarding")
        assert "next=" not in response.url
        privacy.refresh_from_db()
        assert privacy.profile_visibility == original_visibility
        assert privacy.show_activity == original_activity

    def test_staff_and_superuser_bypass_onboarding_gate(self) -> None:
        staff = _make_user(
            username="staffuser",
            email="staffuser@example.com",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
            email_verified_at=None,
            is_staff=True,
        )
        staff_client = Client()
        staff_client.force_login(staff)
        for path in ("/", "/settings/privacy/", "/forums/"):
            assert staff_client.get(path).status_code == 200

        superuser = _make_superuser(username="rootuser", email="rootuser@example.com")
        assert superuser.onboarding_step == User.OnboardingStep.VERIFY_EMAIL
        root_client = Client()
        root_client.force_login(superuser)
        for path in ("/", "/settings/privacy/", "/forums/"):
            assert root_client.get(path).status_code == 200

    @pytest.mark.parametrize(
        "unsafe_next",
        [
            "https://evil.example/steal",
            "http://evil.example/steal",
            "//evil.example/steal",
            "\\\\evil.example/steal",
            "/\\evil.example/steal",
            "///evil.example/steal",
            "javascript:alert(1)",
            "/\t/evil.example/steal",
            "\t//evil.example/steal",
        ],
    )
    def test_unsafe_next_is_rejected_at_login_and_onboarding(
        self, unsafe_next: str
    ) -> None:
        user = _make_user(
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )

        login_client = Client()
        login_post = login_client.post(
            reverse("login"),
            {
                "username": user.username,
                "password": PASSWORD,
                "next": unsafe_next,
            },
        )
        assert login_post.status_code == 302
        assert login_post.url == reverse("home")
        assert "evil.example" not in login_post.url
        assert login_client.session.get("_auth_user_id") == str(user.pk)

        anon_client = Client()
        login_get = anon_client.get(reverse("login"), {"next": unsafe_next})
        assert login_get.status_code == 200
        assert login_get.context["next"] == ""
        assert unsafe_next not in login_get.content.decode()

        auth_get_client = Client()
        auth_get_client.force_login(user)
        auth_login_get = auth_get_client.get(reverse("login"), {"next": unsafe_next})
        assert auth_login_get.status_code == 302
        assert auth_login_get.url == reverse("home")

        profile_user = _make_user(
            username="onboardunsafe",
            email="onboard-unsafe@example.com",
            onboarding_step=User.OnboardingStep.PROFILE_SETUP,
            email_verified_at=timezone.now(),
        )
        onboard_client = Client()
        onboard_client.force_login(profile_user)

        onboarding_get = onboard_client.get(
            reverse("onboarding"), {"next": unsafe_next}
        )
        assert onboarding_get.status_code == 200
        assert onboarding_get.context["next"] == ""
        assert unsafe_next not in onboarding_get.content.decode()

        onboarding_post = onboard_client.post(
            reverse("onboarding"), {"bio": "Safe profile", "next": unsafe_next}
        )
        assert onboarding_post.status_code == 302
        assert onboarding_post.url == reverse("home")
        assert "evil.example" not in onboarding_post.url
        profile_user.refresh_from_db()
        assert profile_user.onboarding_step == User.OnboardingStep.COMPLETED

        completed_get = onboard_client.get(reverse("onboarding"), {"next": unsafe_next})
        assert completed_get.status_code == 302
        assert completed_get.url == reverse("home")

    def test_verification_redirect_ignores_attacker_supplied_next(
        self, client: Client
    ) -> None:
        user = _make_user()
        _, raw_token = issue_email_verification_token(user)
        verify_url = reverse("verify_email_token", kwargs={"token": raw_token})

        response = client.get(f"{verify_url}?next=https%3A%2F%2Fevil.example%2Fsteal")

        assert response.status_code == 302
        parsed = urlsplit(response.url)
        assert parsed.path == reverse("login")
        assert parse_qs(parsed.query) == {"next": [reverse("onboarding")]}
        assert "evil.example" not in response.url


class TestAdminSecurity:
    def test_email_verification_token_admin_is_read_only_and_hides_hash(
        self, client: Client
    ) -> None:
        superuser = _make_superuser()
        user = _make_user(
            username="tokenadminmember", email="tokenadminmember@example.com"
        )
        token, raw_token = issue_email_verification_token(user)
        client.force_login(superuser)
        model_admin = admin.site._registry[EmailVerificationToken]

        assert isinstance(model_admin, EmailVerificationTokenAdmin)
        assert "token_hash" not in model_admin.list_display
        assert "token_hash" not in getattr(model_admin, "list_filter", ())
        assert "token_hash" not in model_admin.search_fields
        assert "token_hash" not in model_admin.fields
        assert "token_hash" not in model_admin.readonly_fields
        request = RequestFactory().get(
            reverse("admin:identity_emailverificationtoken_changelist")
        )
        request.user = superuser
        assert model_admin.has_add_permission(request) is False
        assert model_admin.has_change_permission(request) is False
        assert model_admin.has_change_permission(request, token) is False
        assert model_admin.has_delete_permission(request) is False
        assert model_admin.has_delete_permission(request, token) is False

        changelist = client.get(
            reverse("admin:identity_emailverificationtoken_changelist")
        )
        assert changelist.status_code == 200
        content = changelist.content.decode()
        assert user.username in content
        assert token.token_hash not in content
        assert raw_token not in content

        add_response = client.get(reverse("admin:identity_emailverificationtoken_add"))
        change_url = reverse(
            "admin:identity_emailverificationtoken_change", args=[token.pk]
        )
        change_response = client.get(change_url)
        delete_response = client.get(
            reverse("admin:identity_emailverificationtoken_delete", args=[token.pk])
        )
        assert add_response.status_code == 403
        assert change_response.status_code == 200
        change_content = change_response.content.decode()
        assert token.token_hash not in change_content
        assert raw_token not in change_content
        assert client.post(change_url, {"user": str(user.pk)}).status_code == 403
        assert delete_response.status_code == 403

    def test_invitation_admin_send_only_pending_and_logs_without_pii(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        superuser = _make_superuser(
            username="inviteadmin", email="inviteadmin@example.com"
        )
        client.force_login(superuser)
        pending = _make_invitation(
            code="sendsecret1",
            recipient_email="sendsecret-pending@example.com",
            status=InvitationStatus.PENDING,
        )
        accepted = _make_invitation(
            code="sendsecret2",
            recipient_email="sendsecret-accepted@example.com",
            status=InvitationStatus.ACCEPTED,
        )
        expired = _make_invitation(
            code="sendsecret3",
            recipient_email="sendsecret-expired@example.com",
            status=InvitationStatus.EXPIRED,
        )
        revoked = _make_invitation(
            code="sendsecret4",
            recipient_email="sendsecret-revoked@example.com",
            status=InvitationStatus.REVOKED,
        )
        sent = _make_invitation(
            code="sendsecret5",
            recipient_email="sendsecret-sent@example.com",
            status=InvitationStatus.SENT,
        )
        before = timezone.now()

        with (
            django_capture_on_commit_callbacks(execute=True),
            caplog.at_level(logging.INFO),
        ):
            response = _run_admin_action(
                client,
                "send_invitation",
                [pending.pk, accepted.pk, expired.pk, revoked.pk, sent.pk],
            )

        assert response.status_code == 200
        content = response.content.decode()
        assert "Sent 1 invitation" in content
        assert "Skipped 4 invitation" in content
        pending.refresh_from_db()
        assert pending.status == InvitationStatus.SENT
        assert pending.invited_by_id == superuser.pk
        assert pending.last_sent_at is not None
        assert pending.last_sent_at >= before
        for unchanged, expected_status in (
            (accepted, InvitationStatus.ACCEPTED),
            (expired, InvitationStatus.EXPIRED),
            (revoked, InvitationStatus.REVOKED),
            (sent, InvitationStatus.SENT),
        ):
            unchanged.refresh_from_db()
            assert unchanged.status == expected_status
            assert unchanged.last_sent_at is None
            assert unchanged.invited_by_id is None

        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == [pending.recipient_email]
        assert _register_url(pending.code) in mail.outbox[0].body
        rendered = _rendered_logs(caplog)
        assert "identity.invitation.sent" in rendered
        assert "identity.invitation.send_skipped" in rendered
        for invitation in (pending, accepted, expired, revoked, sent):
            assert invitation.code not in rendered
            assert invitation.recipient_email not in rendered


class TestLogRedactionSecurity:
    def test_full_lifecycle_logs_and_response_bodies_do_not_leak_secrets(
        self,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        admin_client = Client()
        superuser = _make_superuser(
            username="redactionadmin", email="redaction-admin@example.com"
        )
        admin_client.force_login(superuser)
        decoy = _make_invitation(
            code="decoycode12", recipient_email="decoy-secret@example.com"
        )
        applicant_email = "ticket005-applicant-secret@example.com"
        applicant_reason = "ticket005 private reason 9f3a"
        applicant_password = "T005!ApplicantSecret#42"  # nosec B105
        reset_password = "T005!ResetSecret#84"  # nosec B105
        secrets_to_forbid: set[str] = {
            applicant_email,
            applicant_reason,
            applicant_password,
            reset_password,
            decoy.recipient_email,
            decoy.code,
        }
        mail_bodies: list[str] = []
        applicant_client = Client()

        with caplog.at_level(logging.DEBUG):
            with django_capture_on_commit_callbacks(execute=True):
                access_response = applicant_client.post(
                    reverse("request_access"),
                    {"email": applicant_email, "reason": applicant_reason},
                )
            assert access_response.status_code == 302
            assert len(mail.outbox) == 2
            mail_bodies.extend(message.body for message in mail.outbox)
            invitation = Invitation.objects.exclude(pk=decoy.pk).get()
            secrets_to_forbid.add(invitation.code)
            mail.outbox.clear()

            with django_capture_on_commit_callbacks(execute=True):
                admin_response = _run_admin_action(
                    admin_client, "send_invitation", [invitation.pk]
                )
            assert admin_response.status_code == 200
            assert len(mail.outbox) == 1
            invitation_mail = mail.outbox[0]
            mail_bodies.append(invitation_mail.body)
            register_path = _url_path_from_mail(invitation_mail, "/verify/")
            secrets_to_forbid.add(f"{SITE_URL}{register_path}")
            mail.outbox.clear()

            register_page = applicant_client.get(register_path)
            assert register_page.status_code == 200
            register_html = register_page.content.decode()
            assert applicant_email in register_html
            assert decoy.recipient_email not in register_html
            assert decoy.code not in register_html

            with django_capture_on_commit_callbacks(execute=True):
                register_response = applicant_client.post(
                    register_path,
                    _registration_payload(
                        username="redactionuser",
                        email=applicant_email,
                        password1=applicant_password,
                        password2=applicant_password,
                    ),
                )
            assert register_response.status_code == 302
            assert register_response.url == reverse("verify_email")
            user = User.objects.get(username="redactionuser")
            token = EmailVerificationToken.objects.get(user=user)
            secrets_to_forbid.add(token.token_hash)
            assert len(mail.outbox) == 2
            assert any(
                message.to == [django_settings.NEXOPIA_EMAIL] for message in mail.outbox
            )
            mail_bodies.extend(message.body for message in mail.outbox)
            first_verify_mail = next(
                message for message in mail.outbox if message.to == [applicant_email]
            )
            first_verify_path = _url_path_from_mail(first_verify_mail, "/verify-email/")
            first_raw_token = _raw_token_from_verify_path(first_verify_path)
            secrets_to_forbid.add(first_raw_token)
            secrets_to_forbid.add(first_verify_path)
            secrets_to_forbid.add(f"{SITE_URL}{first_verify_path}")
            mail.outbox.clear()

            login_response = applicant_client.post(
                reverse("login"),
                {
                    "username": "redactionuser",
                    "password": applicant_password,
                },
            )
            assert login_response.status_code == 302
            assert applicant_client.session.get("_auth_user_id") == str(user.pk)

            with django_capture_on_commit_callbacks(execute=True):
                resend_response = applicant_client.post(reverse("verify_email_resend"))
            assert resend_response.status_code == 302
            assert len(mail.outbox) == 1
            resend_mail = mail.outbox[0]
            mail_bodies.append(resend_mail.body)
            new_verify_path = _url_path_from_mail(resend_mail, "/verify-email/")
            new_raw_token = _raw_token_from_verify_path(new_verify_path)
            new_token = EmailVerificationToken.objects.get(
                user=user, consumed_at__isnull=True
            )
            secrets_to_forbid.add(new_raw_token)
            secrets_to_forbid.add(new_verify_path)
            secrets_to_forbid.add(f"{SITE_URL}{new_verify_path}")
            secrets_to_forbid.add(new_token.token_hash)
            mail.outbox.clear()

            old_verify_response = applicant_client.get(
                reverse("verify_email_token", kwargs={"token": first_raw_token})
            )
            assert old_verify_response.status_code == 200
            old_verify_html = old_verify_response.content.decode()
            assert "identity/verify_email_invalid.html" in [
                template.name for template in old_verify_response.templates
            ]
            assert first_raw_token not in old_verify_html
            assert applicant_email not in old_verify_html

            verify_response = applicant_client.get(new_verify_path)
            assert verify_response.status_code == 302
            assert verify_response.url == reverse("onboarding")
            onboarding_response = applicant_client.get(reverse("onboarding"))
            assert onboarding_response.status_code == 200
            assert "identity/onboarding/profile_setup.html" in [
                template.name for template in onboarding_response.templates
            ]
            onboarding_post = applicant_client.post(
                reverse("onboarding"), {"bio": "Ready to join"}
            )
            assert onboarding_post.status_code == 302
            user.refresh_from_db()
            assert user.onboarding_step == User.OnboardingStep.COMPLETED

            reset_client = Client()
            reset_request = reset_client.post(
                reverse("password_reset"), {"email": applicant_email}
            )
            assert reset_request.status_code == 302
            assert len(mail.outbox) == 1
            reset_mail = mail.outbox[0]
            mail_bodies.append(reset_mail.body)
            reset_path = _url_path_from_mail(reset_mail, "/reset/")
            reset_raw_token = reset_path.strip("/").split("/")[-1]
            secrets_to_forbid.add(reset_raw_token)
            secrets_to_forbid.add(reset_path)
            secrets_to_forbid.add(f"{SITE_URL}{reset_path}")
            mail.outbox.clear()

            reset_confirm = reset_client.get(reset_path)
            assert reset_confirm.status_code == 200
            reset_post = reset_client.post(
                reset_path,
                {
                    "new_password1": reset_password,
                    "new_password2": reset_password,
                },
            )
            assert reset_post.status_code == 302
            assert reset_post.url == reverse("password_reset_complete")
            user.refresh_from_db()
            assert user.check_password(reset_password) is True

            reset_replay = reset_client.get(reset_path)
            assert reset_replay.status_code == 200
            reset_replay_html = reset_replay.content.decode()
            assert reset_replay.context["validlink"] is False
            assert reset_raw_token not in reset_replay_html
            assert applicant_email not in reset_replay_html

            invalid_uidb64, _ = _reset_credentials(user)
            bad_reset_client = Client()
            bad_reset = bad_reset_client.get(
                reverse(
                    "password_reset_confirm",
                    kwargs={
                        "uidb64": invalid_uidb64,
                        "token": "invalid-secret-token",
                    },
                )
            )
            assert bad_reset.status_code == 200
            assert "invalid-secret-token" not in bad_reset.content.decode()

            bad_verify_client = Client()
            bad_verify = bad_verify_client.get(
                reverse(
                    "verify_email_token",
                    kwargs={"token": "invalid-verify-secret-token"},
                )
            )
            assert bad_verify.status_code == 200
            bad_verify_html = bad_verify.content.decode()
            assert "invalid-verify-secret-token" not in bad_verify_html
            assert applicant_email not in bad_verify_html

        assert len(caplog.records) > 0
        rendered = _rendered_logs(caplog) + "\n" + caplog.text
        for event in (
            "identity.request_access.submitted",
            "identity.invitation.sent",
            "identity.registration.completed",
            "identity.email_verification_token.issued",
            "identity.email_verification.resent",
            "identity.email_verification_token.consumed",
            "identity.password_reset.enqueued",
            "identity.password_reset.completed",
        ):
            assert event in rendered
        for secret in secrets_to_forbid:
            assert secret not in rendered
            assert secret not in caplog.text
        for body in mail_bodies:
            assert body.strip() not in rendered
            assert body.strip() not in caplog.text

    def test_enqueue_failure_does_not_log_exception_message_secrets(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        caplog: Any,
    ) -> None:
        invitation = _make_invitation()
        secret_email = "enqueue-secret@example.com"
        captured_tokens: list[str] = []

        def _fail_enqueue(user_id: int, raw_token: str) -> None:
            captured_tokens.append(raw_token)
            raise RuntimeError(
                f"delivery failed for {secret_email} {raw_token} {PASSWORD}"
            )

        with (
            patch(
                "identity.views.send_email_verification.delay",
                side_effect=_fail_enqueue,
            ),
            django_capture_on_commit_callbacks(execute=True),
            caplog.at_level(logging.ERROR),
        ):
            response = client.post(
                _register_url(), _registration_payload(email=secret_email)
            )

        assert response.status_code == 302
        assert response.url == reverse("verify_email")
        assert len(captured_tokens) == 1
        raw_token = captured_tokens[0]
        assert raw_token
        user = User.objects.get(email=secret_email)
        token = EmailVerificationToken.objects.get(user=user)
        assert token.token_hash == hashlib.sha256(raw_token.encode()).hexdigest()
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.ACCEPTED
        assert invitation.used_by_id == user.pk
        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == [django_settings.NEXOPIA_EMAIL]

        records = [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.email_verification.enqueue_failed"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("error_type") == "RuntimeError"
        assert vars(records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog) + "\n" + caplog.text
        for secret in (
            secret_email,
            PASSWORD,
            raw_token,
            token.token_hash,
            "delivery failed",
        ):
            assert secret not in rendered


class TestStateMachineBypassSecurity:
    def test_unverified_user_cannot_complete_onboarding_by_direct_post(
        self, client: Client
    ) -> None:
        user = _make_user(username="bypassuser", email="bypass@example.com")
        client.force_login(user)
        original_username = user.username
        original_email = user.email

        response = client.post(
            reverse("onboarding"),
            {
                "bio": "Bypass attempt",
                "onboarding_step": User.OnboardingStep.COMPLETED,
                "email_verified_at": "2020-01-01T00:00:00Z",
                "is_staff": "true",
                "is_superuser": "true",
                "is_active": "false",
                "username": "hackedname",
                "email": "hacked@example.com",
            },
        )

        assert response.status_code == 302
        assert _path_from_url(response.url) == reverse("verify_email")
        user.refresh_from_db()
        assert user.bio == ""
        assert user.onboarding_step == User.OnboardingStep.VERIFY_EMAIL
        assert user.email_verified_at is None
        assert user.is_staff is False
        assert user.is_superuser is False
        assert user.is_active is True
        assert user.username == original_username
        assert user.email == original_email

        stale_profile_user = _make_user(
            username="staleuser",
            email="stale@example.com",
            onboarding_step=User.OnboardingStep.PROFILE_SETUP,
            email_verified_at=None,
        )
        stale_client = Client()
        stale_client.force_login(stale_profile_user)

        stale_response = stale_client.post(
            reverse("onboarding"), {"bio": "Stale bypass"}
        )

        assert stale_response.status_code == 302
        assert _path_from_url(stale_response.url) == reverse("verify_email")
        stale_profile_user.refresh_from_db()
        assert stale_profile_user.bio == ""
        assert stale_profile_user.onboarding_step == User.OnboardingStep.PROFILE_SETUP
        assert stale_profile_user.email_verified_at is None

    def test_profile_activation_ignores_mass_assignment_fields(
        self, client: Client
    ) -> None:
        verified_at = timezone.now() - timedelta(hours=1)
        user = _make_user(
            username="activateuser",
            email="activate@example.com",
            onboarding_step=User.OnboardingStep.PROFILE_SETUP,
            email_verified_at=verified_at,
        )
        client.force_login(user)

        response = client.post(
            reverse("onboarding"),
            {
                "bio": "Valid bio",
                "next": "/",
                "onboarding_step": User.OnboardingStep.VERIFY_EMAIL,
                "email_verified_at": "1999-01-01T00:00:00Z",
                "is_staff": "true",
                "is_superuser": "true",
                "is_active": "false",
                "username": "hackedname",
                "email": "hacked@example.com",
            },
        )

        assert response.status_code == 302
        assert response.url == "/"
        user.refresh_from_db()
        assert user.bio == "Valid bio"
        assert user.onboarding_step == User.OnboardingStep.COMPLETED
        assert user.email_verified_at == verified_at
        assert user.is_staff is False
        assert user.is_superuser is False
        assert user.is_active is True
        assert user.username == "activateuser"
        assert user.email == "activate@example.com"

    def test_profile_edit_form_ignores_account_state_fields(
        self, client: Client
    ) -> None:
        verified_at = timezone.now() - timedelta(days=1)
        user = _make_user(
            username="edituser",
            email="edituser@example.com",
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=verified_at,
        )
        client.force_login(user)

        response = client.post(
            reverse("profile_edit", kwargs={"username": user.username}),
            {
                "bio": "Updated through edit",
                "onboarding_step": User.OnboardingStep.VERIFY_EMAIL,
                "email_verified_at": "1999-01-01T00:00:00Z",
                "is_staff": "true",
                "is_superuser": "true",
                "is_active": "false",
                "username": "hackedname",
                "email": "hacked@example.com",
            },
        )

        assert response.status_code == 200
        user.refresh_from_db()
        assert user.bio == "Updated through edit"
        assert user.onboarding_step == User.OnboardingStep.COMPLETED
        assert user.email_verified_at == verified_at
        assert user.is_staff is False
        assert user.is_superuser is False
        assert user.is_active is True
        assert user.username == "edituser"
        assert user.email == "edituser@example.com"

    def test_password_reset_confirm_ignores_mass_assignment_fields(
        self, client: Client
    ) -> None:
        verified_at = timezone.now() - timedelta(days=1)
        user = _make_user(
            username="resetbypass",
            email="resetbypass@example.com",
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=verified_at,
        )
        uidb64, token = _reset_credentials(user)
        reset_path = reverse(
            "password_reset_confirm",
            kwargs={"uidb64": uidb64, "token": token},
        )

        response = client.post(
            reset_path,
            {
                "new_password1": NEW_PASSWORD,
                "new_password2": NEW_PASSWORD,
                "onboarding_step": User.OnboardingStep.VERIFY_EMAIL,
                "email_verified_at": "1999-01-01T00:00:00Z",
                "is_staff": "true",
                "is_superuser": "true",
                "is_active": "false",
                "username": "hackedname",
                "email": "hacked@example.com",
            },
        )

        assert response.status_code == 302
        assert response.url == reverse("password_reset_complete")
        user.refresh_from_db()
        assert user.check_password(NEW_PASSWORD) is True
        assert user.check_password(PASSWORD) is False
        assert user.onboarding_step == User.OnboardingStep.COMPLETED
        assert user.email_verified_at == verified_at
        assert user.is_staff is False
        assert user.is_superuser is False
        assert user.is_active is True
        assert user.username == "resetbypass"
        assert user.email == "resetbypass@example.com"


class TestCeleryTaskArgLogFilter:
    _FORMAT = "Task %(name)s[%(id)s] succeeded in %(runtime)ss: %(return_value)s"
    _FORMATTER = logging.Formatter("%(levelname)s [%(name)s] %(message)s data=%(data)s")

    @staticmethod
    def _record(task_name: str, args_repr: str) -> logging.LogRecord:
        context: dict[str, Any] = {
            "id": "task-id-123",
            "name": task_name,
            "return_value": "None",
            "runtime": 0.25,
            "args": args_repr,
            "kwargs": "{}",
        }
        record = logging.LogRecord(
            "celery.app.trace",
            logging.INFO,
            __file__,
            1,
            TestCeleryTaskArgLogFilter._FORMAT,
            context,
            None,
        )
        record.data = context
        return record

    def test_filter_is_installed_on_configured_loggers_and_handlers(self) -> None:
        for logger_name in (
            "celery.app.trace",
            "celery.worker.strategy",
            "celery.worker.request",
            "celery.worker.control",
        ):
            logger = logging.getLogger(logger_name)
            assert any(
                isinstance(log_filter, RedactCeleryTaskArgsFilter)
                for log_filter in logger.filters
            )
        root = logging.getLogger()
        assert root.handlers
        assert any(
            any(
                isinstance(log_filter, RedactCeleryTaskArgsFilter)
                for log_filter in handler.filters
            )
            for handler in root.handlers
        )

    def test_logging_config_extends_django_defaults(self) -> None:
        logging_config = django_settings.LOGGING

        assert "django.server" in logging_config["loggers"]
        assert "django" in logging_config["loggers"]
        assert "mail_admins" in logging_config["handlers"]
        assert "console" in logging_config["handlers"]
        assert "require_debug_false" in logging_config["filters"]
        assert "require_debug_true" in logging_config["filters"]
        assert "django.server" in logging_config["formatters"]
        assert "redact_celery_task_args" in logging_config["filters"]
        assert logging_config["root"] == {
            "handlers": ["console"],
            "level": "INFO",
        }
        assert logging_config["loggers"]["django"]["propagate"] is False
        assert (
            "redact_celery_task_args"
            in logging_config["handlers"]["console"]["filters"]
        )
        assert (
            "redact_celery_task_args"
            in logging_config["handlers"]["django.server"]["filters"]
        )
        assert (
            "redact_celery_task_args"
            in logging_config["handlers"]["mail_admins"]["filters"]
        )

    @pytest.mark.parametrize(
        "task_name",
        [
            "identity.tasks.send_email_verification",
            "identity.tasks.send_password_reset_email",
        ],
    )
    def test_filter_redacts_sensitive_task_args_and_keeps_message(
        self, task_name: str
    ) -> None:
        record = self._record(task_name, "(7, 'topsecret-token')")

        assert RedactCeleryTaskArgsFilter().filter(record) is True

        message = record.getMessage()
        assert message == f"Task {task_name}[task-id-123] succeeded in 0.25s: None"
        assert "topsecret-token" not in message
        assert "topsecret-token" not in repr(vars(record))
        assert record.data["args"] == "<redacted>"
        assert record.data["kwargs"] == "<redacted>"
        assert record.data["id"] == "task-id-123"
        assert record.args["args"] == "<redacted>"

    def test_filter_leaves_non_sensitive_task_args(self) -> None:
        record = self._record("identity.tasks.track_signup", "(7,)")

        assert RedactCeleryTaskArgsFilter().filter(record) is True

        assert record.data["args"] == "(7,)"
        assert record.args["args"] == "(7,)"
        assert record.getMessage() == (
            "Task identity.tasks.track_signup[task-id-123] " "succeeded in 0.25s: None"
        )

    @pytest.mark.parametrize(
        "task_name",
        [
            "identity.tasks.send_email_verification",
            "identity.tasks.send_password_reset_email",
        ],
    )
    def test_trace_success_logged_through_configured_logger_is_redacted(
        self, caplog: Any, task_name: str
    ) -> None:
        caplog.clear()
        logger = logging.getLogger("celery.app.trace")
        raw_token = f"raw-token-{task_name.rsplit('.', 1)[-1]}"
        context = {
            "id": "trace-success-id",
            "name": task_name,
            "return_value": "None",
            "runtime": 0.25,
            "args": f"(9, '{raw_token}')",
            "kwargs": f"{{'token': '{raw_token}'}}",
        }

        with caplog.at_level(logging.INFO, logger="celery.app.trace"):
            logger.info(LOG_SUCCESS, context, extra={"data": context})

        record = next(
            item
            for item in caplog.records
            if item.name == "celery.app.trace"
            and "trace-success-id" in item.getMessage()
        )
        assert record.getMessage() == (
            f"Task {task_name}[trace-success-id] succeeded in 0.25s: None"
        )
        formatted = self._FORMATTER.format(record)
        assert "<redacted>" in formatted
        assert raw_token not in formatted
        assert raw_token not in record.getMessage()
        assert raw_token not in repr(vars(record))
        assert record.data["args"] == "<redacted>"
        assert record.data["kwargs"] == "<redacted>"
        assert record.args["args"] == "<redacted>"
        assert record.args["kwargs"] == "<redacted>"

    @pytest.mark.parametrize(
        "task_name",
        [
            "identity.tasks.send_email_verification",
            "identity.tasks.send_password_reset_email",
        ],
    )
    def test_trace_failure_logged_through_configured_logger_is_redacted(
        self, caplog: Any, task_name: str
    ) -> None:
        caplog.clear()
        logger = logging.getLogger("celery.app.trace")
        raw_token = f"raw-failure-token-{task_name.rsplit('.', 1)[-1]}"
        failure_context = {
            "id": "trace-failure-id",
            "name": task_name,
            "description": "raised unexpected",
            "exc": "RuntimeError('smtp unavailable')",
            "traceback": "Traceback (most recent call last): ...",
            "args": f"(9, '{raw_token}')",
            "kwargs": f"{{'token': '{raw_token}'}}",
        }

        with caplog.at_level(logging.ERROR, logger="celery.app.trace"):
            logger.log(
                logging.ERROR,
                LOG_FAILURE.strip(),
                failure_context,
                extra={"data": failure_context},
            )

        record = next(
            item
            for item in caplog.records
            if item.name == "celery.app.trace"
            and "trace-failure-id" in item.getMessage()
        )
        assert record.getMessage() == (
            f"Task {task_name}[trace-failure-id] raised unexpected: "
            "RuntimeError('smtp unavailable')"
        )
        formatted = self._FORMATTER.format(record)
        assert "<redacted>" in formatted
        assert raw_token not in formatted
        assert raw_token not in repr(vars(record))
        assert record.data["args"] == "<redacted>"
        assert record.data["kwargs"] == "<redacted>"
        assert record.args["args"] == "<redacted>"
        assert record.args["kwargs"] == "<redacted>"

    @pytest.mark.parametrize(
        "task_name",
        [
            "identity.tasks.send_email_verification",
            "identity.tasks.send_password_reset_email",
        ],
    )
    def test_strategy_received_logged_through_configured_logger_is_redacted(
        self, caplog: Any, task_name: str
    ) -> None:
        caplog.clear()
        logger = logging.getLogger("celery.worker.strategy")
        raw_token = f"raw-received-token-{task_name.rsplit('.', 1)[-1]}"
        context = {
            "id": "received-id",
            "name": task_name,
            "args": f"(7, '{raw_token}')",
            "kwargs": f"{{'token': '{raw_token}'}}",
            "eta": None,
        }

        with caplog.at_level(logging.INFO, logger="celery.worker.strategy"):
            logger.info(LOG_RECEIVED, context, extra={"data": context})

        record = next(
            item
            for item in caplog.records
            if item.name == "celery.worker.strategy"
            and "received-id" in item.getMessage()
        )
        assert record.getMessage() == f"Task {task_name}[received-id] received"
        formatted = self._FORMATTER.format(record)
        assert "<redacted>" in formatted
        assert raw_token not in formatted
        assert raw_token not in repr(vars(record))
        assert record.data["args"] == "<redacted>"
        assert record.data["kwargs"] == "<redacted>"
        assert record.args["args"] == "<redacted>"
        assert record.args["kwargs"] == "<redacted>"

    @pytest.mark.parametrize(
        "task_name",
        [
            "identity.tasks.send_email_verification",
            "identity.tasks.send_password_reset_email",
        ],
    )
    def test_strategy_eta_error_tuple_args_are_redacted_and_format(
        self, caplog: Any, task_name: str
    ) -> None:
        caplog.clear()
        logger = logging.getLogger("celery.worker.strategy")
        raw_token = f"raw-eta-token-{task_name.rsplit('.', 1)[-1]}"
        request_info = {
            "id": "eta-id",
            "name": task_name,
            "args": f"(7, '{raw_token}')",
            "kwargs": f"{{'token': '{raw_token}'}}",
            "type": task_name,
            "hostname": "worker@example",
        }

        with caplog.at_level(logging.ERROR, logger="celery.worker.strategy"):
            logger.error(
                "Couldn't convert ETA %r to timestamp: %r. Task: %r",
                "not-a-date",
                ValueError("bad eta"),
                request_info,
            )

        record = next(
            item
            for item in caplog.records
            if item.name == "celery.worker.strategy" and "eta-id" in item.getMessage()
        )
        message = record.getMessage()
        assert message.startswith(
            "Couldn't convert ETA 'not-a-date' to timestamp: "
            "ValueError('bad eta'). Task: "
        )
        assert "<redacted>" in message
        assert raw_token not in message
        assert raw_token not in repr(vars(record))
        assert isinstance(record.args, tuple)
        redacted_info = record.args[2]
        assert redacted_info["args"] == "<redacted>"
        assert redacted_info["kwargs"] == "<redacted>"
        formatted = logging.Formatter("%(levelname)s [%(name)s] %(message)s").format(
            record
        )
        assert raw_token not in formatted
        assert "eta-id" in formatted

    def test_unlisted_logger_record_is_redacted_by_root_handler(
        self, caplog: Any
    ) -> None:
        caplog.clear()
        logger = logging.getLogger("nexopia.tests.unlisted")
        raw_token = "raw-root-handler-token"
        context = {
            "id": "unlisted-id",
            "name": "identity.tasks.send_email_verification",
            "args": f"(3, '{raw_token}')",
            "kwargs": "{}",
        }

        with caplog.at_level(logging.INFO, logger="nexopia.tests.unlisted"):
            logger.info(
                "Task %(name)s[%(id)s] received", context, extra={"data": context}
            )

        record = next(
            item for item in caplog.records if item.name == "nexopia.tests.unlisted"
        )
        assert record.data["args"] == "<redacted>"
        assert record.args["args"] == "<redacted>"
        assert raw_token not in repr(vars(record))

    def test_celery_setup_logging_hooks_install_filters_on_new_handlers(
        self,
    ) -> None:
        root = logging.getLogger()
        root_handler = logging.StreamHandler()
        task_logger = logging.getLogger("celery.task")
        task_handler = logging.StreamHandler()
        root.addHandler(root_handler)
        task_logger.addHandler(task_handler)
        try:
            celery_signals.after_setup_logger.send(
                sender=None,
                logger=root,
                loglevel=logging.INFO,
                logfile=None,
                format="%(message)s",
                colorize=False,
            )
            celery_signals.after_setup_task_logger.send(
                sender=None,
                logger=task_logger,
                loglevel=logging.INFO,
                logfile=None,
                format="%(message)s",
                colorize=False,
            )

            assert any(
                isinstance(log_filter, RedactCeleryTaskArgsFilter)
                for log_filter in root_handler.filters
            )
            assert any(
                isinstance(log_filter, RedactCeleryTaskArgsFilter)
                for log_filter in task_handler.filters
            )
        finally:
            root.removeHandler(root_handler)
            task_logger.removeHandler(task_handler)
