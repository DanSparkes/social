from __future__ import annotations

import logging
import smtplib
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.conf import settings as django_settings
from django.core import mail
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest, HttpResponse
from django.template import TemplateDoesNotExist, TemplateSyntaxError
from django.test import override_settings
from django.urls import NoReverseMatch, path
from django.utils import timezone
from identity.models import Invitation, InvitationStatus, User
from identity.tasks import (
    _format_timeout,
    send_email_verification,
    send_invitation_email,
    send_password_reset_email,
    send_request_access_emails,
    track_signup,
)
from nexopia.celery import app as celery_app

pytestmark = pytest.mark.django_db

INVITE_CODE = "invitecode12"
RECIPIENT_EMAIL = "invitee@example.com"
VERIFICATION_TOKEN = "verify-token-secret"
RESET_UIDB64 = "dXNlcg"
RESET_TOKEN = "reset-token-secret"
SECRET_NOTE = "private admin note"


def _dummy_view(request: HttpRequest, **kwargs: Any) -> HttpResponse:
    return HttpResponse("ok")


urlpatterns = [
    path("verify/<str:invite_code>/", _dummy_view, name="register"),
    path("verify-email/<str:token>/", _dummy_view, name="verify_email_token"),
    path(
        "reset/<str:uidb64>/<str:token>/",
        _dummy_view,
        name="password_reset_confirm",
    ),
]


@pytest.fixture(autouse=True)
def _isolated_urlconf(settings):
    settings.ROOT_URLCONF = __name__


@pytest.fixture(autouse=True)
def _clear_mail_outbox():
    mail.outbox = []
    yield
    mail.outbox = []


@pytest.fixture(autouse=True)
def _disable_celery_eager_result_storage():
    # Eager result storage would contact the Redis result backend, which is not
    # part of the host test environment; eager execution still runs inline.
    saved: list[tuple[Any, bool]] = []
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
    email: str = "member@example.com",
    username: str = "member",
    **overrides: Any,
) -> User:
    defaults: dict[str, Any] = {
        "username": username,
        "email": email,
        "password": "password123",  # nosec B106
    }
    defaults.update(overrides)
    return User.objects.create_user(**defaults)


def _make_invitation(**overrides: Any) -> Invitation:
    defaults: dict[str, Any] = {
        "code": INVITE_CODE,
        "recipient_email": RECIPIENT_EMAIL,
        "expires_at": timezone.now() + timedelta(hours=1),
    }
    defaults.update(overrides)
    return Invitation.objects.create(**defaults)


def _task_records(caplog: Any, message: str | None = None) -> list[logging.LogRecord]:
    records = [r for r in caplog.records if r.name == "identity.tasks"]
    if message is not None:
        records = [r for r in records if r.getMessage() == message]
    return records


def _rendered_logs(caplog: Any) -> str:
    return " ".join(
        record.getMessage() + " " + repr(vars(record)) for record in caplog.records
    )


class TestAuthEmailRetryPolicy:
    TASK_CASES = (
        pytest.param(send_request_access_emails, id="request-access"),
        pytest.param(send_invitation_email, id="invitation"),
        pytest.param(send_email_verification, id="email-verification"),
        pytest.param(send_password_reset_email, id="password-reset"),
    )

    @pytest.mark.parametrize("task", TASK_CASES)
    def test_retries_transient_mail_and_transport_errors(self, task: Any) -> None:
        for error in (
            smtplib.SMTPException("smtp failure"),
            smtplib.SMTPServerDisconnected("server disconnected"),
            ConnectionError("connection failed"),
            TimeoutError("timed out"),
            OSError("network failure"),
        ):
            assert isinstance(error, task.autoretry_for)

    @pytest.mark.parametrize("task", TASK_CASES)
    def test_does_not_retry_permanent_errors(self, task: Any) -> None:
        assert Exception not in task.autoretry_for
        for error in (
            ImproperlyConfigured("missing mail setting"),
            TemplateDoesNotExist("identity/emails/missing_body.txt"),
            TemplateSyntaxError("bad template"),
            NoReverseMatch("missing url"),
            RuntimeError("code bug"),
        ):
            assert not isinstance(error, task.autoretry_for)


class TestSendRequestAccessEmails:
    def test_sends_acknowledgement_and_admin_notification(self):
        invitation = _make_invitation(notes="Please let me in")

        send_request_access_emails.delay(invitation.pk)

        assert len(mail.outbox) == 2
        admin_notification = mail.outbox[0]
        assert admin_notification.to == [django_settings.NEXOPIA_EMAIL]
        assert admin_notification.from_email == django_settings.DEFAULT_FROM_EMAIL
        assert "access request" in admin_notification.subject.lower()
        assert str(invitation.pk) in admin_notification.body
        assert RECIPIENT_EMAIL in admin_notification.body
        assert "Please let me in" in admin_notification.body

        acknowledgement = mail.outbox[1]
        assert acknowledgement.to == [RECIPIENT_EMAIL]
        assert acknowledgement.from_email == django_settings.DEFAULT_FROM_EMAIL
        assert "access request" in acknowledgement.subject.lower()
        assert "Thanks for requesting access to Nexopia" in acknowledgement.body
        assert invitation.code not in acknowledgement.body

    def test_missing_invitation_skips_without_email(self, caplog):
        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_request_access_emails.delay(999999)

        assert mail.outbox == []
        records = _task_records(
            caplog, "identity.request_access_email.skipped_missing_invitation"
        )
        assert len(records) == 1
        assert vars(records[0]).get("invitation_id") == 999999

    @pytest.mark.parametrize("recipient_email", [None, "", "   "])
    def test_missing_recipient_skips_and_logs_without_secrets(
        self, recipient_email, caplog
    ):
        invitation = _make_invitation(
            recipient_email=recipient_email,
            notes=SECRET_NOTE,
        )

        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_request_access_emails.delay(invitation.pk)

        assert mail.outbox == []
        records = _task_records(
            caplog, "identity.request_access_email.skipped_missing_recipient"
        )
        assert len(records) == 1
        assert vars(records[0]).get("invitation_id") == invitation.pk
        rendered = _rendered_logs(caplog)
        assert invitation.code not in rendered
        assert SECRET_NOTE not in rendered

    def test_send_failure_reraises_and_logs_without_secrets(self, caplog):
        invitation = _make_invitation(notes=SECRET_NOTE)

        with (
            caplog.at_level(logging.ERROR, logger="identity.tasks"),
            patch(
                "identity.tasks.send_mail",
                side_effect=RuntimeError("smtp unavailable"),
            ),
            pytest.raises(RuntimeError, match="smtp unavailable"),
        ):
            send_request_access_emails(invitation.pk)

        assert mail.outbox == []
        records = _task_records(caplog)
        assert {record.getMessage() for record in records} == {
            "identity.request_access_email.admin_notification_failed"
        }
        assert vars(records[0]).get("invitation_id") == invitation.pk
        rendered = _rendered_logs(caplog)
        assert RECIPIENT_EMAIL not in rendered
        assert invitation.code not in rendered
        assert SECRET_NOTE not in rendered

    def test_admin_failure_retry_sends_ack_once(self, caplog):
        invitation = _make_invitation(notes=SECRET_NOTE)
        call_count = 0

        def flaky_send_mail(*args: Any, **kwargs: Any) -> int:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("smtp unavailable")
            return mail.send_mail(*args, **kwargs)

        with (
            caplog.at_level(logging.ERROR, logger="identity.tasks"),
            patch("identity.tasks.send_mail", side_effect=flaky_send_mail),
        ):
            with pytest.raises(RuntimeError, match="smtp unavailable"):
                send_request_access_emails(invitation.pk)
            assert mail.outbox == []

            # Simulate Celery retrying the task after the admin send failure.
            send_request_access_emails(invitation.pk)

        assert [message.to for message in mail.outbox] == [
            [django_settings.NEXOPIA_EMAIL],
            [RECIPIENT_EMAIL],
        ]
        assert sum(RECIPIENT_EMAIL in message.to for message in mail.outbox) == 1
        rendered = _rendered_logs(caplog)
        assert RECIPIENT_EMAIL not in rendered
        assert invitation.code not in rendered
        assert SECRET_NOTE not in rendered

    def test_ack_failure_after_admin_sent_logs_and_reraises_without_secrets(
        self, caplog
    ):
        invitation = _make_invitation()
        call_count = 0

        def flaky_send_mail(*args: Any, **kwargs: Any) -> int:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return mail.send_mail(*args, **kwargs)
            raise RuntimeError("smtp unavailable")

        with (
            caplog.at_level(logging.ERROR, logger="identity.tasks"),
            patch("identity.tasks.send_mail", side_effect=flaky_send_mail),
            pytest.raises(RuntimeError, match="smtp unavailable"),
        ):
            send_request_access_emails(invitation.pk)

        assert len(mail.outbox) == 1
        assert mail.outbox[0].to == [django_settings.NEXOPIA_EMAIL]
        records = _task_records(caplog, "identity.request_access_email.ack_failed")
        assert len(records) == 1
        assert vars(records[0]).get("invitation_id") == invitation.pk
        rendered = _rendered_logs(caplog)
        assert RECIPIENT_EMAIL not in rendered
        assert invitation.code not in rendered


class TestSendInvitationEmail:
    def test_sends_invitation_link(self):
        invitation = _make_invitation()

        send_invitation_email.delay(invitation.pk)

        assert len(mail.outbox) == 1
        sent = mail.outbox[0]
        assert sent.to == [RECIPIENT_EMAIL]
        assert sent.from_email == django_settings.DEFAULT_FROM_EMAIL
        assert "invited" in sent.subject.lower()
        expected_url = f"{django_settings.SITE_URL}/verify/{invitation.code}/"
        assert expected_url in sent.body
        assert invitation.code in sent.body
        assert "expires on" in sent.body

    @pytest.mark.parametrize(
        "status", [InvitationStatus.PENDING, InvitationStatus.SENT]
    )
    def test_does_not_mutate_invitation_status_or_last_sent_at(self, status):
        invitation = _make_invitation(status=status)

        send_invitation_email.delay(invitation.pk)

        invitation.refresh_from_db()
        assert invitation.status == status
        assert invitation.last_sent_at is None

    def test_missing_invitation_skips_without_email(self, caplog):
        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_invitation_email.delay(999999)

        assert mail.outbox == []
        records = _task_records(
            caplog, "identity.invitation_email.skipped_missing_invitation"
        )
        assert len(records) == 1
        assert vars(records[0]).get("invitation_id") == 999999

    @pytest.mark.parametrize(
        "status",
        [
            InvitationStatus.ACCEPTED,
            InvitationStatus.REVOKED,
            InvitationStatus.EXPIRED,
        ],
    )
    def test_stale_status_skips_and_logs_without_secrets(self, status, caplog):
        invitation = _make_invitation(status=status)

        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_invitation_email.delay(invitation.pk)

        assert mail.outbox == []
        records = _task_records(
            caplog, "identity.invitation_email.skipped_stale_status"
        )
        assert len(records) == 1
        assert vars(records[0]).get("invitation_id") == invitation.pk
        assert vars(records[0]).get("status") == status
        rendered = _rendered_logs(caplog)
        assert invitation.code not in rendered
        assert RECIPIENT_EMAIL not in rendered

    @pytest.mark.parametrize("recipient_email", [None, "", "   "])
    def test_missing_recipient_skips_and_logs_without_secrets(
        self, recipient_email, caplog
    ):
        invitation = _make_invitation(recipient_email=recipient_email)

        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_invitation_email.delay(invitation.pk)

        assert mail.outbox == []
        records = _task_records(
            caplog, "identity.invitation_email.skipped_missing_recipient"
        )
        assert len(records) == 1
        assert vars(records[0]).get("invitation_id") == invitation.pk
        rendered = _rendered_logs(caplog)
        assert invitation.code not in rendered

    def test_send_failure_reraises_and_logs_without_secrets(self, caplog):
        invitation = _make_invitation()

        with (
            caplog.at_level(logging.ERROR, logger="identity.tasks"),
            patch(
                "identity.tasks.send_mail",
                side_effect=RuntimeError("smtp unavailable"),
            ),
            pytest.raises(RuntimeError, match="smtp unavailable"),
        ):
            send_invitation_email(invitation.pk)

        assert mail.outbox == []
        records = _task_records(caplog)
        assert {record.getMessage() for record in records} == {
            "identity.invitation_email.send_failed"
        }
        assert vars(records[0]).get("invitation_id") == invitation.pk
        rendered = _rendered_logs(caplog)
        assert invitation.code not in rendered
        assert RECIPIENT_EMAIL not in rendered

    def test_link_build_failure_reraises_and_logs_without_secrets(self, caplog):
        invitation = _make_invitation()

        with (
            caplog.at_level(logging.ERROR, logger="identity.tasks"),
            patch(
                "identity.tasks.reverse",
                side_effect=NoReverseMatch(f"reverse failed for {invitation.code}"),
            ),
            pytest.raises(NoReverseMatch),
        ):
            send_invitation_email(invitation.pk)

        assert mail.outbox == []
        records = _task_records(caplog, "identity.invitation_email.send_failed")
        assert len(records) == 1
        assert vars(records[0]).get("invitation_id") == invitation.pk
        rendered = _rendered_logs(caplog)
        assert invitation.code not in rendered
        assert RECIPIENT_EMAIL not in rendered
        assert invitation.code not in caplog.text
        assert RECIPIENT_EMAIL not in caplog.text
        assert "reverse failed" not in caplog.text


class TestSendEmailVerification:
    @override_settings(EMAIL_VERIFICATION_TOKEN_TIMEOUT=7200)
    def test_sends_verification_link(self):
        user = _make_user()

        send_email_verification.delay(user.pk, VERIFICATION_TOKEN)

        assert len(mail.outbox) == 1
        sent = mail.outbox[0]
        assert sent.to == [user.email]
        assert sent.from_email == django_settings.DEFAULT_FROM_EMAIL
        assert "verify" in sent.subject.lower()
        expected_url = f"{django_settings.SITE_URL}/verify-email/{VERIFICATION_TOKEN}/"
        assert expected_url in sent.body
        assert "2 hours" in sent.body

    def test_missing_user_skips_without_email(self, caplog):
        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_email_verification.delay(999999, VERIFICATION_TOKEN)

        assert mail.outbox == []
        records = _task_records(
            caplog, "identity.email_verification.skipped_missing_user"
        )
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == 999999
        rendered = _rendered_logs(caplog)
        assert VERIFICATION_TOKEN not in rendered

    @pytest.mark.parametrize("email", ["", "   "])
    def test_missing_email_skips_and_logs_without_secrets(self, email, caplog):
        user = _make_user(email=email)

        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_email_verification.delay(user.pk, VERIFICATION_TOKEN)

        assert mail.outbox == []
        records = _task_records(
            caplog, "identity.email_verification.skipped_missing_recipient"
        )
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert VERIFICATION_TOKEN not in rendered

    def test_already_verified_skips_without_email(self, caplog):
        user = _make_user()
        user.email_verified_at = timezone.now()
        user.save(update_fields=["email_verified_at"])

        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_email_verification.delay(user.pk, VERIFICATION_TOKEN)

        assert mail.outbox == []
        records = _task_records(
            caplog, "identity.email_verification.skipped_already_verified"
        )
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert VERIFICATION_TOKEN not in rendered
        assert user.email not in rendered

    @pytest.mark.parametrize("token", ["", "   "])
    def test_missing_token_skips(self, token, caplog):
        user = _make_user()

        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_email_verification.delay(user.pk, token)

        assert mail.outbox == []
        records = _task_records(
            caplog, "identity.email_verification.skipped_missing_token"
        )
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk

    def test_send_failure_reraises_and_logs_without_secrets(self, caplog):
        user = _make_user()

        with (
            caplog.at_level(logging.ERROR, logger="identity.tasks"),
            patch(
                "identity.tasks.send_mail",
                side_effect=RuntimeError("smtp unavailable"),
            ),
            pytest.raises(RuntimeError, match="smtp unavailable"),
        ):
            send_email_verification(user.pk, VERIFICATION_TOKEN)

        assert mail.outbox == []
        records = _task_records(caplog)
        assert {record.getMessage() for record in records} == {
            "identity.email_verification.send_failed"
        }
        assert vars(records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert VERIFICATION_TOKEN not in rendered
        assert user.email not in rendered
        assert django_settings.SITE_URL not in rendered

    def test_link_build_failure_reraises_and_logs_without_secrets(self, caplog):
        user = _make_user()

        with (
            caplog.at_level(logging.ERROR, logger="identity.tasks"),
            patch(
                "identity.tasks.reverse",
                side_effect=NoReverseMatch(f"reverse failed for {VERIFICATION_TOKEN}"),
            ),
            pytest.raises(NoReverseMatch),
        ):
            send_email_verification(user.pk, VERIFICATION_TOKEN)

        assert mail.outbox == []
        records = _task_records(caplog, "identity.email_verification.send_failed")
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert VERIFICATION_TOKEN not in rendered
        assert user.email not in rendered
        assert VERIFICATION_TOKEN not in caplog.text
        assert user.email not in caplog.text
        assert "reverse failed" not in caplog.text


class TestSendPasswordResetEmail:
    @override_settings(PASSWORD_RESET_TIMEOUT=1800)
    def test_sends_password_reset_link(self):
        user = _make_user()

        send_password_reset_email.delay(user.pk, RESET_UIDB64, RESET_TOKEN)

        assert len(mail.outbox) == 1
        sent = mail.outbox[0]
        assert sent.to == [user.email]
        assert sent.from_email == django_settings.DEFAULT_FROM_EMAIL
        assert "reset" in sent.subject.lower()
        expected_url = f"{django_settings.SITE_URL}/reset/{RESET_UIDB64}/{RESET_TOKEN}/"
        assert expected_url in sent.body
        assert "30 minutes" in sent.body

    def test_missing_user_skips_without_email(self, caplog):
        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_password_reset_email.delay(999999, RESET_UIDB64, RESET_TOKEN)

        assert mail.outbox == []
        records = _task_records(caplog, "identity.password_reset.skipped_missing_user")
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == 999999
        rendered = _rendered_logs(caplog)
        assert RESET_UIDB64 not in rendered
        assert RESET_TOKEN not in rendered

    def test_inactive_user_skips_without_email(self, caplog):
        user = _make_user()
        user.is_active = False
        user.save(update_fields=["is_active"])

        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_password_reset_email.delay(user.pk, RESET_UIDB64, RESET_TOKEN)

        assert mail.outbox == []
        records = _task_records(caplog, "identity.password_reset.skipped_inactive_user")
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert RESET_UIDB64 not in rendered
        assert RESET_TOKEN not in rendered
        assert user.email not in rendered

    def test_unusable_password_skips_without_email(self, caplog):
        user = _make_user()
        user.set_unusable_password()
        user.save(update_fields=["password"])

        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_password_reset_email.delay(user.pk, RESET_UIDB64, RESET_TOKEN)

        assert mail.outbox == []
        records = _task_records(
            caplog, "identity.password_reset.skipped_unusable_password"
        )
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert RESET_UIDB64 not in rendered
        assert RESET_TOKEN not in rendered

    @pytest.mark.parametrize("email", ["", "   "])
    def test_missing_email_skips_without_email(self, email, caplog):
        user = _make_user(email=email)

        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_password_reset_email.delay(user.pk, RESET_UIDB64, RESET_TOKEN)

        assert mail.outbox == []
        records = _task_records(
            caplog, "identity.password_reset.skipped_missing_recipient"
        )
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert RESET_UIDB64 not in rendered
        assert RESET_TOKEN not in rendered

    @pytest.mark.parametrize(
        ("uidb64", "token"),
        [
            ("", RESET_TOKEN),
            ("   ", RESET_TOKEN),
            (RESET_UIDB64, ""),
            (RESET_UIDB64, "   "),
        ],
    )
    def test_missing_reset_token_skips(self, uidb64, token, caplog):
        user = _make_user()

        with caplog.at_level(logging.WARNING, logger="identity.tasks"):
            send_password_reset_email.delay(user.pk, uidb64, token)

        assert mail.outbox == []
        records = _task_records(caplog, "identity.password_reset.skipped_missing_token")
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk

    def test_send_failure_reraises_and_logs_without_secrets(self, caplog):
        user = _make_user()

        with (
            caplog.at_level(logging.ERROR, logger="identity.tasks"),
            patch(
                "identity.tasks.send_mail",
                side_effect=RuntimeError("smtp unavailable"),
            ),
            pytest.raises(RuntimeError, match="smtp unavailable"),
        ):
            send_password_reset_email(user.pk, RESET_UIDB64, RESET_TOKEN)

        assert mail.outbox == []
        records = _task_records(caplog)
        assert {record.getMessage() for record in records} == {
            "identity.password_reset.send_failed"
        }
        assert vars(records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert RESET_UIDB64 not in rendered
        assert RESET_TOKEN not in rendered
        assert user.email not in rendered
        assert django_settings.SITE_URL not in rendered

    def test_link_build_failure_reraises_and_logs_without_secrets(self, caplog):
        user = _make_user()

        with (
            caplog.at_level(logging.ERROR, logger="identity.tasks"),
            patch(
                "identity.tasks.reverse",
                side_effect=NoReverseMatch(
                    f"reverse failed for {RESET_UIDB64} {RESET_TOKEN}"
                ),
            ),
            pytest.raises(NoReverseMatch),
        ):
            send_password_reset_email(user.pk, RESET_UIDB64, RESET_TOKEN)

        assert mail.outbox == []
        records = _task_records(caplog, "identity.password_reset.send_failed")
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        rendered = _rendered_logs(caplog)
        assert RESET_UIDB64 not in rendered
        assert RESET_TOKEN not in rendered
        assert user.email not in rendered
        assert RESET_UIDB64 not in caplog.text
        assert RESET_TOKEN not in caplog.text
        assert user.email not in caplog.text
        assert "reverse failed" not in caplog.text


class TestTrackSignup:
    def test_existing_signup_task_still_sends_welcome_email(self, caplog):
        user = _make_user()

        with caplog.at_level(logging.INFO, logger="identity.tasks"):
            track_signup.delay(user.pk, source="invite")

        assert len(mail.outbox) == 1
        sent = mail.outbox[0]
        assert sent.subject == "Welcome to Nexopia!"
        assert sent.from_email == django_settings.NEXOPIA_EMAIL
        assert sent.to == [django_settings.NEXOPIA_EMAIL]
        records = _task_records(caplog, "New user signup recorded")
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == user.pk
        assert vars(records[0]).get("source") == "invite"

    def test_missing_user_returns_without_email(self, caplog):
        with caplog.at_level(logging.ERROR, logger="identity.tasks"):
            track_signup.delay(999999)

        assert mail.outbox == []
        records = _task_records(caplog, "track_signup failed: user not found")
        assert len(records) == 1


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (1, "1 minute"),
        (30, "1 minute"),
        (60, "1 minute"),
        (61, "2 minutes"),
        (3599, "60 minutes"),
        (3600, "1 hour"),
        (7200, "2 hours"),
    ],
)
def test_format_timeout(seconds: int, expected: str) -> None:
    assert _format_timeout(seconds) == expected
