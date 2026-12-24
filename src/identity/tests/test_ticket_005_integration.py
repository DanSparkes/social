"""End-to-end integration tests for ticket 005 against the real URLconf."""

from __future__ import annotations

import hashlib
import importlib
import re
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from django.conf import settings as django_settings
from django.contrib.admin import helpers
from django.contrib.auth.tokens import default_token_generator
from django.contrib.messages import get_messages
from django.core import mail
from django.core.cache import cache
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from identity.access import issue_email_verification_token
from identity.forms import ProfileActivationForm, ProfileSetupForm
from identity.models import (
    EmailVerificationToken,
    Invitation,
    InvitationStatus,
    User,
    UserPrivacySettings,
)
from nexopia.celery import app as celery_app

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
    **overrides: Any,
) -> User:
    user = User.objects.create_user(
        username=username,
        email=email,
        password=PASSWORD,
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


def _path_from_url(url: str) -> str:
    return urlsplit(url).path


class TestRequestAccessIntegration:
    def test_get_routes_render_the_request_access_form(self, client: Client) -> None:
        for path in ("/request-access/", "/request_access"):
            response = client.get(path)

            assert response.status_code == 200
            assert "identity/request_access.html" in [
                template.name for template in response.templates
            ]
            content = response.content.decode()
            assert 'name="email"' in content
            assert 'name="reason"' in content
            assert f'action="{reverse("request_access")}"' in content

    def test_anonymous_post_creates_pending_invitation_and_sends_emails(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(
                reverse("request_access"),
                {
                    "email": "  NewApplicant@Example.COM  ",
                    "reason": "  Please invite me  ",
                },
            )

        assert response.status_code == 302
        assert response.url == reverse("login")
        assert _response_messages(response) == [
            "Thank you for your interest! We will get back to you soon."
        ]

        invitation = Invitation.objects.get()
        assert invitation.recipient_email == "newapplicant@example.com"
        assert invitation.status == InvitationStatus.PENDING
        assert invitation.notes == "Please invite me"
        assert invitation.code
        assert invitation.invited_by is None
        assert invitation.used_at is None
        assert invitation.last_sent_at is None
        assert User.objects.count() == 0

        assert len(mail.outbox) == 2
        admin_notification = mail.outbox[0]
        assert admin_notification.to == [django_settings.NEXOPIA_EMAIL]
        assert admin_notification.from_email == django_settings.DEFAULT_FROM_EMAIL
        assert "access request" in admin_notification.subject.lower()
        assert f"Invitation ID: {invitation.pk}" in admin_notification.body
        assert "newapplicant@example.com" in admin_notification.body
        assert "Please invite me" in admin_notification.body
        assert f"{SITE_URL}/admin/" in admin_notification.body

        acknowledgement = mail.outbox[1]
        assert acknowledgement.to == ["newapplicant@example.com"]
        assert acknowledgement.from_email == django_settings.DEFAULT_FROM_EMAIL
        assert "access request" in acknowledgement.subject.lower()
        assert "Thanks for requesting access to Nexopia" in acknowledgement.body
        assert invitation.code not in acknowledgement.body
        assert "Please invite me" not in acknowledgement.body

        login_page = client.get(response.url)
        assert login_page.status_code == 200
        assert "newapplicant@example.com" not in login_page.content.decode()

    def test_legacy_request_access_route_accepts_posts(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        with django_capture_on_commit_callbacks(execute=True):
            response = client.post(
                "/request_access",
                {"email": "legacy-applicant@example.com"},
            )

        assert response.status_code == 302
        assert response.url == reverse("login")
        invitation = Invitation.objects.get()
        assert invitation.recipient_email == "legacy-applicant@example.com"
        assert invitation.status == InvitationStatus.PENDING
        assert len(mail.outbox) == 2


class TestAdminInvitationIntegration:
    def test_admin_send_renders_email_then_skips_sent_and_revokes(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        superuser = _make_superuser()
        client.force_login(superuser)
        invitation = _make_invitation()
        before = timezone.now()

        with django_capture_on_commit_callbacks(execute=True):
            response = _run_admin_action(client, "send_invitation", [invitation.pk])

        assert response.status_code == 200
        assert "Sent 1 invitation" in response.content.decode()
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.SENT
        assert invitation.invited_by_id == superuser.pk
        assert invitation.last_sent_at is not None
        assert before <= invitation.last_sent_at <= timezone.now()
        assert invitation.used_at is None

        assert len(mail.outbox) == 1
        invitation_mail = mail.outbox[0]
        assert invitation_mail.to == [INVITE_EMAIL]
        assert "invited" in invitation_mail.subject.lower()
        registration_path = _url_path_from_mail(invitation_mail, "/verify/")
        assert registration_path == _register_url(invitation.code)
        assert "expires on" in invitation_mail.body
        mail.outbox.clear()
        last_sent_at = invitation.last_sent_at

        # A sent invitation cannot be sent again.
        with django_capture_on_commit_callbacks(execute=True):
            resend_response = _run_admin_action(
                client, "send_invitation", [invitation.pk]
            )

        assert resend_response.status_code == 200
        assert "Skipped 1 invitation" in resend_response.content.decode()
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.SENT
        assert invitation.last_sent_at == last_sent_at
        assert mail.outbox == []

        with django_capture_on_commit_callbacks(execute=True):
            revoke_response = _run_admin_action(
                client, "revoke_invitation", [invitation.pk]
            )

        assert revoke_response.status_code == 200
        assert "Revoked 1 invitation" in revoke_response.content.decode()
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.REVOKED
        assert mail.outbox == []

        # Revoked invitations cannot be sent or revoked again, and cannot
        # register a user.
        for action in ("send_invitation", "revoke_invitation"):
            with django_capture_on_commit_callbacks(execute=True):
                skipped = _run_admin_action(client, action, [invitation.pk])
            assert skipped.status_code == 200
            assert "Skipped 1 invitation" in skipped.content.decode()
            invitation.refresh_from_db()
            assert invitation.status == InvitationStatus.REVOKED
            assert mail.outbox == []

        applicant = Client()
        register_attempt = applicant.get(_register_url(invitation.code))
        assert register_attempt.status_code == 302
        assert register_attempt.url == reverse("request_access")
        assert User.objects.count() == 1  # only the superuser
        assert EmailVerificationToken.objects.count() == 0

    def test_admin_changelist_visibility_and_filters_work(self, client: Client) -> None:
        superuser = _make_superuser()
        client.force_login(superuser)
        verified_at = timezone.now()
        unverified = _make_user(
            username="pendingmember",
            email="pendingmember@example.com",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
            email_verified_at=None,
        )
        verified = _make_user(
            username="completedmember",
            email="completedmember@example.com",
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=verified_at,
        )
        pending = _make_invitation(
            code="smokeinvite1",
            recipient_email="pending-smoke@example.com",
            status=InvitationStatus.PENDING,
        )
        accepted = _make_invitation(
            code="smokeinvite2",
            recipient_email="accepted-smoke@example.com",
            status=InvitationStatus.ACCEPTED,
        )
        token, raw_token = issue_email_verification_token(unverified)

        user_list = reverse("admin:identity_user_changelist")
        by_step = client.get(f"{user_list}?onboarding_step__exact=VERIFY_EMAIL")
        assert by_step.status_code == 200
        content = by_step.content.decode()
        assert unverified.username in content
        assert verified.username not in content

        by_unverified = client.get(f"{user_list}?email_verified_at__isnull=True")
        assert by_unverified.status_code == 200
        content = by_unverified.content.decode()
        assert unverified.username in content
        assert verified.username not in content

        by_verified = client.get(f"{user_list}?email_verified_at__isnull=False")
        assert by_verified.status_code == 200
        content = by_verified.content.decode()
        assert verified.username in content
        assert unverified.username not in content

        invitation_list = reverse("admin:identity_invitation_changelist")
        invitations = client.get(f"{invitation_list}?status__exact=pending")
        assert invitations.status_code == 200
        content = invitations.content.decode()
        assert pending.recipient_email in content
        assert pending.code in content
        assert accepted.recipient_email not in content
        assert accepted.code not in content

        token_list = client.get(
            reverse("admin:identity_emailverificationtoken_changelist")
        )
        assert token_list.status_code == 200
        content = token_list.content.decode()
        assert unverified.username in content
        assert token.token_hash not in content
        assert raw_token not in content


class TestRegistrationOnboardingLifecycleIntegration:
    def test_full_lifecycle_from_request_access_to_active_home(
        self,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        applicant = Client()
        admin_client = Client()
        superuser = _make_superuser(
            username="lifecycleadmin", email="lifecycleadmin@example.com"
        )
        admin_client.force_login(superuser)

        applicant_email = "lifecycle-invitee@example.com"
        with django_capture_on_commit_callbacks(execute=True):
            access_response = applicant.post(
                reverse("request_access"),
                {"email": applicant_email, "reason": "Let me join"},
            )
        assert access_response.status_code == 302
        assert access_response.url == reverse("login")
        invitation = Invitation.objects.get()
        assert invitation.status == InvitationStatus.PENDING
        assert len(mail.outbox) == 2
        mail.outbox.clear()

        with django_capture_on_commit_callbacks(execute=True):
            send_response = _run_admin_action(
                admin_client, "send_invitation", [invitation.pk]
            )
        assert send_response.status_code == 200
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.SENT
        invitation_mail = mail.outbox[0]
        register_path = _url_path_from_mail(invitation_mail, "/verify/")
        assert register_path == _register_url(invitation.code)
        mail.outbox.clear()

        form_response = applicant.get(register_path)
        assert form_response.status_code == 200
        assert "identity/register.html" in [
            template.name for template in form_response.templates
        ]
        assert isinstance(form_response.context["form"], ProfileSetupForm)
        assert form_response.context["form"].initial["email"] == applicant_email
        form_content = form_response.content.decode()
        assert f'value="{applicant_email}"' in form_content
        assert f'action="{register_path}"' in form_content

        registration_payload = {
            "username": "lifecyclemember",
            "email": applicant_email,
            "bio": "Hello from the lifecycle",
            "password1": PASSWORD,
            "password2": PASSWORD,
            # Attempts to mass-assign server-owned account fields.
            "onboarding_step": User.OnboardingStep.COMPLETED,
            "email_verified_at": "2020-01-01T00:00:00Z",
            "is_staff": "true",
            "is_superuser": "true",
            "is_active": "false",
        }
        with django_capture_on_commit_callbacks(execute=True):
            register_response = applicant.post(register_path, registration_payload)

        assert register_response.status_code == 302
        assert register_response.url == reverse("verify_email")
        assert applicant.session.get("_auth_user_id") is None
        assert register_response.wsgi_request.user.is_anonymous
        user = User.objects.get(username="lifecyclemember")
        assert user.email == applicant_email
        assert user.bio == "Hello from the lifecycle"
        assert user.check_password(PASSWORD) is True
        assert user.onboarding_step == User.OnboardingStep.VERIFY_EMAIL
        assert user.email_verified_at is None
        assert user.is_staff is False
        assert user.is_superuser is False
        assert user.is_active is True

        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.ACCEPTED
        assert invitation.used_by_id == user.pk
        assert invitation.used_at is not None
        token = EmailVerificationToken.objects.get(user=user)
        assert token.consumed_at is None
        assert token.expires_at > timezone.now()

        assert len(mail.outbox) == 2
        verification_mail = mail.outbox[0]
        assert verification_mail.to == [applicant_email]
        assert "verify" in verification_mail.subject.lower()
        verify_path = _url_path_from_mail(verification_mail, "/verify-email/")
        raw_token = verify_path.strip("/").split("/")[-1]
        assert token.token_hash == hashlib.sha256(raw_token.encode()).hexdigest()
        assert raw_token != token.token_hash
        assert mail.outbox[1].to == [django_settings.NEXOPIA_EMAIL]
        mail.outbox.clear()

        verify_response = applicant.get(verify_path, follow=True)
        assert verify_response.status_code == 200
        assert "dashboard/login.html" in [
            template.name for template in verify_response.templates
        ]
        assert len(verify_response.redirect_chain) == 1
        login_url, _ = verify_response.redirect_chain[0]
        assert _path_from_url(login_url) == reverse("login")
        assert parse_qs(urlsplit(login_url).query) == {"next": [reverse("onboarding")]}
        assert applicant.session.get("_auth_user_id") is None

        user.refresh_from_db()
        token.refresh_from_db()
        assert user.email_verified_at is not None
        verified_at = user.email_verified_at
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP
        assert token.consumed_at is not None

        replay = applicant.get(verify_path)
        assert replay.status_code == 200
        assert "identity/verify_email_invalid.html" in [
            template.name for template in replay.templates
        ]
        assert raw_token not in replay.content.decode()

        login_response = applicant.post(
            reverse("login"),
            {
                "username": "lifecyclemember",
                "password": PASSWORD,
                "next": reverse("onboarding"),
            },
        )
        assert login_response.status_code == 302
        assert login_response.url == reverse("onboarding")
        assert applicant.session.get("_auth_user_id") == str(user.pk)

        onboarding_get = applicant.get(reverse("onboarding"))
        assert onboarding_get.status_code == 200
        assert "identity/onboarding/profile_setup.html" in [
            template.name for template in onboarding_get.templates
        ]
        assert isinstance(onboarding_get.context["form"], ProfileActivationForm)
        onboarding_html = onboarding_get.content.decode()
        assert 'name="bio"' in onboarding_html
        assert 'name="password1"' not in onboarding_html

        onboarding_post = applicant.post(
            reverse("onboarding"),
            {"bio": "Ready to join the network", "next": "/"},
        )
        assert onboarding_post.status_code == 302
        assert onboarding_post.url == "/"
        user.refresh_from_db()
        assert user.bio == "Ready to join the network"
        assert user.onboarding_step == User.OnboardingStep.COMPLETED
        assert user.email_verified_at == verified_at
        token.refresh_from_db()
        assert token.consumed_at is not None

        home_response = applicant.get("/")
        assert home_response.status_code == 200
        assert "home.html" in [template.name for template in home_response.templates]

        replay_after_completion = applicant.get(verify_path)
        assert replay_after_completion.status_code == 200
        assert raw_token not in replay_after_completion.content.decode()

    def test_resend_from_pending_page_replaces_token_and_only_new_link_works(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        user = _make_user()
        old_token, old_raw = issue_email_verification_token(user)
        login_response = client.post(
            reverse("login"),
            {"username": user.username, "password": PASSWORD},
        )
        assert login_response.status_code == 302

        pending_page = client.get(reverse("verify_email"))
        assert pending_page.status_code == 200
        assert "identity/verify_email_pending.html" in [
            template.name for template in pending_page.templates
        ]
        assert (
            f'action="{reverse("verify_email_resend")}"'
            in pending_page.content.decode()
        )

        with django_capture_on_commit_callbacks(execute=True):
            resend_response = client.post(reverse("verify_email_resend"))

        assert resend_response.status_code == 302
        assert resend_response.url == reverse("verify_email")
        pending_after = client.get(resend_response.url)
        assert pending_after.status_code == 200
        assert "identity/verify_email_pending.html" in [
            template.name for template in pending_after.templates
        ]
        assert any(
            "new verification email" in message.lower()
            for message in _response_messages(pending_after)
        )

        assert len(mail.outbox) == 1
        new_mail = mail.outbox[0]
        assert new_mail.to == [user.email]
        new_path = _url_path_from_mail(new_mail, "/verify-email/")
        new_raw = new_path.strip("/").split("/")[-1]
        assert new_raw != old_raw
        mail.outbox.clear()

        old_token.refresh_from_db()
        assert old_token.consumed_at is not None
        new_token = EmailVerificationToken.objects.get(
            user=user, consumed_at__isnull=True
        )
        assert new_token.pk != old_token.pk
        assert new_token.token_hash == hashlib.sha256(new_raw.encode()).hexdigest()

        old_path = reverse("verify_email_token", kwargs={"token": old_raw})
        old_link_response = client.get(old_path)
        assert old_link_response.status_code == 200
        assert "identity/verify_email_invalid.html" in [
            template.name for template in old_link_response.templates
        ]
        assert old_raw not in old_link_response.content.decode()
        user.refresh_from_db()
        assert user.email_verified_at is None
        assert user.onboarding_step == User.OnboardingStep.VERIFY_EMAIL

        new_link_response = client.get(new_path, follow=True)
        assert new_link_response.status_code == 200
        paths = [_path_from_url(url) for url, _ in new_link_response.redirect_chain]
        assert paths == [reverse("onboarding")]
        assert "identity/onboarding/profile_setup.html" in [
            template.name for template in new_link_response.templates
        ]
        user.refresh_from_db()
        new_token.refresh_from_db()
        assert user.email_verified_at is not None
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP
        assert new_token.consumed_at is not None

    def test_password_reset_end_to_end_and_token_replay(self, client: Client) -> None:
        user = _make_user(
            username="resetmember",
            email="resetmember@example.com",
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        old_password_hash = user.password

        login_page = client.get(reverse("login"))
        assert login_page.status_code == 200
        assert "Forgot password?" in login_page.content.decode()

        reset_client = Client()
        with override_settings(
            PASSWORD_RESET_RATE_LIMIT=5, PASSWORD_RESET_RATE_WINDOW=3600
        ):
            response = reset_client.post(
                reverse("password_reset"), {"email": "ResetMember@Example.com"}
            )

        assert response.status_code == 302
        assert response.url == reverse("password_reset_done")
        done_page = reset_client.get(response.url)
        assert done_page.status_code == 200
        assert "If an account matches that email address" in done_page.content.decode()
        assert len(mail.outbox) == 1
        reset_mail = mail.outbox[0]
        assert reset_mail.to == [user.email]
        assert "reset" in reset_mail.subject.lower()
        reset_path = _url_path_from_mail(reset_mail, "/reset/")
        parts = [part for part in reset_path.split("/") if part]
        assert len(parts) == 3
        assert parts[0] == "reset"
        assert parts[1]
        reset_token = parts[2]
        assert reset_client.session.get("_auth_user_id") is None

        confirm_get = reset_client.get(reset_path)
        assert confirm_get.status_code == 200
        assert "registration/password_reset_confirm.html" in [
            template.name for template in confirm_get.templates
        ]
        assert confirm_get.context["validlink"] is True
        assert f'action="{reset_path}"' in confirm_get.content.decode()

        confirm_post = reset_client.post(
            reset_path,
            {"new_password1": NEW_PASSWORD, "new_password2": NEW_PASSWORD},
        )
        assert confirm_post.status_code == 302
        assert confirm_post.url == reverse("password_reset_complete")
        complete_page = reset_client.get(confirm_post.url)
        assert complete_page.status_code == 200
        assert "Password reset complete" in complete_page.content.decode()
        assert reset_client.session.get("_auth_user_id") is None

        user.refresh_from_db()
        assert user.password != old_password_hash
        assert user.check_password(NEW_PASSWORD) is True
        assert user.check_password(PASSWORD) is False
        assert default_token_generator.check_token(user, reset_token) is False

        replay_get = reset_client.get(reset_path)
        assert replay_get.status_code == 200
        assert replay_get.context["validlink"] is False
        assert reset_token not in replay_get.content.decode()
        replay_post = reset_client.post(
            reset_path,
            {"new_password1": PASSWORD, "new_password2": PASSWORD},
        )
        assert replay_post.status_code == 200
        assert replay_post.context["validlink"] is False
        user.refresh_from_db()
        assert user.check_password(NEW_PASSWORD) is True
        assert user.check_password(PASSWORD) is False

        login_client = Client()
        old_login = login_client.post(
            reverse("login"),
            {"username": user.username, "password": PASSWORD},
        )
        assert old_login.status_code == 200
        assert _response_messages(old_login) == ["Invalid username or password"]
        assert login_client.session.get("_auth_user_id") is None

        new_login = login_client.post(
            reverse("login"),
            {"username": user.username, "password": NEW_PASSWORD},
        )
        assert new_login.status_code == 302
        assert new_login.url == reverse("home")
        assert login_client.session.get("_auth_user_id") == str(user.pk)


class TestMiddlewareIntegration:
    def test_unverified_gating_preserves_safe_next_and_reaches_pending_page(
        self, client: Client
    ) -> None:
        user = _make_user()
        client.force_login(user)
        original = "/forums/?page=2&sort=new"

        blocked = client.get(original)
        assert blocked.status_code == 302
        assert blocked.url == (
            f"{reverse('onboarding')}?next=%2Fforums%2F%3Fpage%3D2%26sort%3Dnew"
        )

        followed = client.get(original, follow=True)
        assert followed.status_code == 200
        paths = [_path_from_url(url) for url, _ in followed.redirect_chain]
        assert paths[0] == reverse("onboarding")
        assert paths[-1] == reverse("verify_email")
        assert len(paths) == len(set(paths))
        assert "identity/verify_email_pending.html" in [
            template.name for template in followed.templates
        ]

        privacy_block = client.get(reverse("privacy_settings"))
        assert privacy_block.status_code == 302
        assert privacy_block.url == (
            f"{reverse('onboarding')}?next=%2Fsettings%2Fprivacy%2F"
        )

    def test_unverified_login_redirects_to_pending_through_onboarding(
        self, client: Client
    ) -> None:
        user = _make_user()

        response = client.post(
            reverse("login"),
            {"username": user.username, "password": PASSWORD},
            follow=True,
        )

        assert response.status_code == 200
        assert "identity/verify_email_pending.html" in [
            template.name for template in response.templates
        ]
        paths = [_path_from_url(url) for url, _ in response.redirect_chain]
        assert reverse("onboarding") in paths
        assert paths[-1] == reverse("verify_email")
        assert client.session.get("_auth_user_id") == str(user.pk)

    def test_verified_profile_setup_is_gated_but_completed_user_is_free(
        self, client: Client
    ) -> None:
        profile_user = _make_user(
            username="profileuser",
            email="profileuser@example.com",
            onboarding_step=User.OnboardingStep.PROFILE_SETUP,
            email_verified_at=timezone.now(),
        )
        client.force_login(profile_user)

        blocked = client.get(reverse("forums"))
        assert blocked.status_code == 302
        assert blocked.url == f"{reverse('onboarding')}?next=%2Fforums%2F"
        onboarded = client.get(blocked.url, follow=True)
        assert onboarded.status_code == 200
        assert "identity/onboarding/profile_setup.html" in [
            template.name for template in onboarded.templates
        ]
        assert onboarded.context["next"] == "/forums/"

        completed = _make_user(
            username="completeduser",
            email="completeduser@example.com",
            onboarding_step=User.OnboardingStep.COMPLETED,
            email_verified_at=timezone.now(),
        )
        free_client = Client()
        free_client.force_login(completed)
        for path in ("/", "/forums/", "/settings/privacy/"):
            assert free_client.get(path).status_code == 200

    def test_blocked_privacy_post_is_not_performed(self, client: Client) -> None:
        user = _make_user()
        client.force_login(user)
        privacy, _ = UserPrivacySettings.objects.get_or_create(user=user)
        initial_visibility = privacy.profile_visibility
        initial_activity = privacy.show_activity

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
        privacy.refresh_from_db()
        assert privacy.profile_visibility == initial_visibility
        assert privacy.show_activity == initial_activity

    def test_staff_and_superuser_are_exempt_from_onboarding_gate(
        self,
    ) -> None:
        staff = _make_user(
            username="staffmember",
            email="staffmember@example.com",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
            email_verified_at=None,
            is_staff=True,
        )
        staff_client = Client()
        staff_client.force_login(staff)
        for path in ("/", "/forums/", "/settings/privacy/"):
            assert staff_client.get(path).status_code == 200

        superuser = _make_superuser(
            username="gatesuperuser", email="gatesuperuser@example.com"
        )
        assert superuser.onboarding_step == User.OnboardingStep.VERIFY_EMAIL
        assert superuser.email_verified_at is None
        superuser_client = Client()
        superuser_client.force_login(superuser)
        for path in ("/", "/forums/", "/settings/privacy/"):
            assert superuser_client.get(path).status_code == 200

    def test_allowed_onboarding_routes_and_logout_are_not_gated(
        self, client: Client
    ) -> None:
        user = _make_user()
        client.force_login(user)

        assert client.get(reverse("verify_email")).status_code == 200
        assert client.get(reverse("verify_email_resend")).status_code == 200
        assert client.get(reverse("request_access")).status_code == 200
        assert client.get(reverse("password_reset")).status_code == 200
        unknown = client.get(_register_url("unknowncode"))
        assert unknown.status_code == 302
        assert unknown.url == reverse("request_access")

        logout_response = client.post(reverse("logout"))
        assert logout_response.status_code == 302
        assert logout_response.url == reverse("login")
        assert client.session.get("_auth_user_id") is None
