from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.contrib.admin import helpers
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse
from django.test import Client, RequestFactory, override_settings
from django.urls import path, reverse
from django.utils import timezone
from identity.admin import (
    EmailVerificationTokenAdmin,
    InvitationAdmin,
    ProfileCustomizationAdmin,
    UserAdmin,
)
from identity.models import (
    EmailVerificationToken,
    Invitation,
    InvitationStatus,
    ProfileCustomization,
)
from identity.request_access import (
    REQUEST_ACCESS_RATE_LIMITED_MESSAGE,
    REQUEST_ACCESS_SUCCESS_MESSAGE,
    RequestAccessForm,
    request_access_view,
)

User = get_user_model()

pytestmark = pytest.mark.django_db


def _login_view(request: HttpRequest) -> HttpResponse:
    return HttpResponse("login")


def _home_view(request: HttpRequest) -> HttpResponse:
    return HttpResponse("home")


urlpatterns = [
    path("request_access", request_access_view, name="request_access"),
    path("request-access/", request_access_view, name="request_access_dashed"),
    path("login/", _login_view, name="login"),
    path("onboarding", _home_view, name="onboarding"),
    path("", _home_view, name="home"),
    path("admin/", admin.site.urls),
]


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _isolated_urlconf(settings: Any) -> None:
    settings.ROOT_URLCONF = __name__


def _make_user(
    email: str = "existing@example.com",
    username: str = "existing",
    **overrides: Any,
) -> Any:
    defaults: dict[str, Any] = {
        "username": username,
        "email": email,
        "password": "password123",  # nosec B106
    }
    defaults.update(overrides)
    return User.objects.create_user(**defaults)


def _make_invitation(**overrides: Any) -> Invitation:
    defaults: dict[str, Any] = {
        "code": "invitecode12",
        "recipient_email": "invitee@example.com",
        "status": InvitationStatus.PENDING,
        "expires_at": timezone.now() + timedelta(hours=1),
    }
    defaults.update(overrides)
    return Invitation.objects.create(**defaults)


def _response_messages(response: Any) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def _rendered_logs(caplog: Any, logger_name: str) -> str:
    return " ".join(
        record.getMessage() + " " + repr(vars(record))
        for record in caplog.records
        if record.name == logger_name
    )


def _make_admin_client(client: Client) -> tuple[Client, Any]:
    superuser = User.objects.create_superuser(
        username="siteadmin",
        email="siteadmin@example.com",
        password="password123",  # nosec B106
    )
    client.force_login(superuser)
    return client, superuser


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


@pytest.mark.django_db
class TestRequestAccessView:
    def test_get_renders_request_access_form(self, client: Client) -> None:
        response = client.get(reverse("request_access"))

        assert response.status_code == 200
        assert "identity/request_access.html" in [
            template.name for template in response.templates
        ]
        assert isinstance(response.context["form"], RequestAccessForm)
        content = response.content.decode()
        assert 'name="email"' in content
        assert 'name="reason"' in content
        assert 'name="csrfmiddlewaretoken"' in content
        assert f'action="{reverse("request_access")}"' in content

    def test_valid_post_creates_pending_invitation_and_enqueues_after_commit(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        with (
            patch(
                "identity.request_access.send_request_access_emails.delay"
            ) as delay_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            response = client.post(
                reverse("request_access"),
                {
                    "email": "  NewUser@Example.COM  ",
                    "reason": "  Please let me in  ",
                },
            )

        assert response.status_code == 302
        assert response.url == reverse("login")
        invitation = Invitation.objects.get()
        assert invitation.recipient_email == "newuser@example.com"
        assert invitation.status == InvitationStatus.PENDING
        assert invitation.notes == "Please let me in"
        assert invitation.invited_by is None
        assert invitation.last_sent_at is None
        assert len(callbacks) == 1
        delay_mock.assert_called_once_with(invitation.pk)
        assert _response_messages(response) == [REQUEST_ACCESS_SUCCESS_MESSAGE]

    def test_valid_post_without_reason_stores_blank_notes(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        with (
            patch(
                "identity.request_access.send_request_access_emails.delay"
            ) as delay_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            response = client.post(
                reverse("request_access"),
                {"email": "no-reason@example.com"},
            )

        assert response.status_code == 302
        invitation = Invitation.objects.get()
        assert invitation.recipient_email == "no-reason@example.com"
        assert invitation.notes == ""
        assert len(callbacks) == 1
        delay_mock.assert_called_once_with(invitation.pk)

    @pytest.mark.parametrize("existing_state", [None, "active", "inactive"])
    def test_response_is_neutral_whether_email_exists(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        existing_state: str | None,
    ) -> None:
        email = "neutral@example.com"
        if existing_state == "active":
            _make_user(email=email, username="activeaccount")
        elif existing_state == "inactive":
            user = _make_user(email=email, username="inactiveaccount")
            user.is_active = False
            user.save(update_fields=["is_active"])

        with (
            patch(
                "identity.request_access.send_request_access_emails.delay"
            ) as delay_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            response = client.post(
                reverse("request_access"),
                {"email": f"  {email.upper()}  "},
            )

        assert response.status_code == 302
        assert response.url == reverse("login")
        assert _response_messages(response) == [REQUEST_ACCESS_SUCCESS_MESSAGE]
        invitations = list(Invitation.objects.all())
        assert len(invitations) == 1
        assert invitations[0].recipient_email == email
        assert invitations[0].status == InvitationStatus.PENDING
        assert len(callbacks) == 1
        delay_mock.assert_called_once_with(invitations[0].pk)

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            {"email": ""},
            {"email": "   "},
            {"email": "not-an-email"},
            {"email": "invalid@", "reason": "still invalid"},
        ],
    )
    def test_invalid_email_rerenders_with_errors_and_creates_nothing(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        payload: dict[str, str],
    ) -> None:
        with (
            patch(
                "identity.request_access.send_request_access_emails.delay"
            ) as delay_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            response = client.post(reverse("request_access"), payload)

        assert response.status_code == 200
        form = response.context["form"]
        assert "email" in form.errors
        assert Invitation.objects.count() == 0
        assert len(callbacks) == 0
        delay_mock.assert_not_called()
        content = response.content.decode()
        for error in form.errors["email"]:
            assert str(error) in content

    @override_settings(REQUEST_ACCESS_RATE_LIMIT=2, REQUEST_ACCESS_RATE_WINDOW=30)
    def test_rate_limit_allows_quota_then_returns_429_without_creation(
        self,
        client: Client,
        caplog: Any,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        with (
            patch(
                "identity.request_access.send_request_access_emails.delay"
            ) as delay_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            caplog.at_level(logging.INFO, logger="identity.request_access"),
        ):
            responses = [
                client.post(
                    reverse("request_access"),
                    {"email": f"user{index}@example.com"},
                )
                for index in range(3)
            ]

        assert [response.status_code for response in responses] == [302, 302, 429]
        retry_after = int(responses[2]["Retry-After"])
        assert 1 <= retry_after <= 30
        assert responses[2].content.decode() == REQUEST_ACCESS_RATE_LIMITED_MESSAGE
        assert Invitation.objects.count() == 2
        assert len(callbacks) == 2
        assert delay_mock.call_count == 2

        records = [
            record
            for record in caplog.records
            if record.name == "identity.request_access"
            and record.getMessage() == "identity.request_access.rate_limited"
        ]
        assert len(records) == 1
        rendered = _rendered_logs(caplog, "identity.request_access")
        assert "user0@example.com" not in rendered
        assert "user1@example.com" not in rendered
        assert "user2@example.com" not in rendered

    def test_rate_limit_backend_failure_fails_closed(
        self,
        client: Client,
        monkeypatch: pytest.MonkeyPatch,
        caplog: Any,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        def _fail_rate_limit(*args: Any, **kwargs: Any) -> tuple[bool, int]:
            raise RuntimeError("cache unavailable")

        monkeypatch.setattr(
            "identity.request_access.check_rate_limit", _fail_rate_limit
        )

        email = "fail-closed@example.com"
        with (
            patch(
                "identity.request_access.send_request_access_emails.delay"
            ) as delay_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            caplog.at_level(logging.ERROR, logger="identity.request_access"),
        ):
            response = client.post(reverse("request_access"), {"email": email})

        assert response.status_code == 429
        assert int(response["Retry-After"]) >= 1
        assert response.content.decode() == REQUEST_ACCESS_RATE_LIMITED_MESSAGE
        assert Invitation.objects.count() == 0
        assert len(callbacks) == 0
        delay_mock.assert_not_called()
        records = [
            record
            for record in caplog.records
            if record.name == "identity.request_access"
            and record.getMessage() == "identity.request_access.rate_limit_unavailable"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("error_type") == "RuntimeError"
        assert email not in _rendered_logs(caplog, "identity.request_access")

    def test_submitted_log_is_structured_and_omits_pii(
        self,
        client: Client,
        caplog: Any,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        email = "log-check@example.com"
        reason = "private reason for the admin"
        with (
            patch("identity.request_access.send_request_access_emails.delay"),
            django_capture_on_commit_callbacks(execute=True),
            caplog.at_level(logging.INFO, logger="identity.request_access"),
        ):
            response = client.post(
                reverse("request_access"),
                {"email": email, "reason": reason},
            )

        assert response.status_code == 302
        invitation = Invitation.objects.get()
        records = [
            record
            for record in caplog.records
            if record.name == "identity.request_access"
            and record.getMessage() == "identity.request_access.submitted"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("invitation_id") == invitation.pk
        rendered = _rendered_logs(caplog, "identity.request_access")
        assert email not in rendered
        assert reason not in rendered
        assert invitation.code not in rendered


@pytest.mark.django_db
class TestInvitationAdminActions:
    def test_send_invitation_transitions_pending_and_enqueues_task(
        self,
        client: Client,
        caplog: Any,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        admin_client, superuser = _make_admin_client(client)
        invitation = _make_invitation()
        before = timezone.now()

        with (
            patch("identity.admin.send_invitation_email.delay") as delay_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
            caplog.at_level(logging.INFO, logger="identity.admin"),
        ):
            response = _run_admin_action(
                admin_client, "send_invitation", [invitation.pk]
            )

        invitation.refresh_from_db()
        assert response.status_code == 200
        assert invitation.status == InvitationStatus.SENT
        assert invitation.invited_by_id == superuser.pk
        assert invitation.last_sent_at is not None
        assert before <= invitation.last_sent_at <= timezone.now()
        assert len(callbacks) == 1
        delay_mock.assert_called_once_with(invitation.pk)
        assert "Sent 1 invitation" in response.content.decode()

        records = [
            record
            for record in caplog.records
            if record.name == "identity.admin"
            and record.getMessage() == "identity.invitation.sent"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("invitation_id") == invitation.pk
        assert vars(records[0]).get("status") == InvitationStatus.SENT
        rendered = _rendered_logs(caplog, "identity.admin")
        assert invitation.code not in rendered
        assert invitation.recipient_email not in rendered

    def test_send_invitation_preserves_existing_invited_by(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        admin_client, _ = _make_admin_client(client)
        inviter = _make_user(email="inviter@example.com", username="inviter")
        invitation = _make_invitation(invited_by=inviter)

        with (
            patch("identity.admin.send_invitation_email.delay") as delay_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            response = _run_admin_action(
                admin_client, "send_invitation", [invitation.pk]
            )

        invitation.refresh_from_db()
        assert response.status_code == 200
        assert invitation.status == InvitationStatus.SENT
        assert invitation.invited_by_id == inviter.pk
        assert invitation.last_sent_at is not None
        assert len(callbacks) == 1
        delay_mock.assert_called_once_with(invitation.pk)

    @pytest.mark.parametrize(
        "status",
        [
            InvitationStatus.SENT,
            InvitationStatus.ACCEPTED,
            InvitationStatus.EXPIRED,
            InvitationStatus.REVOKED,
        ],
    )
    def test_send_invitation_skips_non_pending(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
        status: str,
    ) -> None:
        admin_client, _ = _make_admin_client(client)
        invitation = _make_invitation(status=status)

        with (
            patch("identity.admin.send_invitation_email.delay") as delay_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            response = _run_admin_action(
                admin_client, "send_invitation", [invitation.pk]
            )

        invitation.refresh_from_db()
        assert response.status_code == 200
        assert invitation.status == status
        assert invitation.last_sent_at is None
        assert invitation.invited_by_id is None
        assert len(callbacks) == 0
        delay_mock.assert_not_called()
        assert "Skipped 1 invitation" in response.content.decode()

    def test_send_invitation_enqueues_only_each_pending_id(
        self,
        client: Client,
        django_capture_on_commit_callbacks: Any,
    ) -> None:
        admin_client, _ = _make_admin_client(client)
        first = _make_invitation(code="invitecodea")
        second = _make_invitation(code="invitecodeb")
        skipped = _make_invitation(code="invitecodec", status=InvitationStatus.ACCEPTED)

        with (
            patch("identity.admin.send_invitation_email.delay") as delay_mock,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            response = _run_admin_action(
                admin_client,
                "send_invitation",
                [first.pk, second.pk, skipped.pk],
            )

        assert response.status_code == 200
        assert len(callbacks) == 2
        assert delay_mock.call_count == 2
        assert sorted(call.args[0] for call in delay_mock.call_args_list) == sorted(
            [first.pk, second.pk]
        )
        first.refresh_from_db()
        second.refresh_from_db()
        skipped.refresh_from_db()
        assert first.status == InvitationStatus.SENT
        assert second.status == InvitationStatus.SENT
        assert skipped.status == InvitationStatus.ACCEPTED
        content = response.content.decode()
        assert "Sent 2 invitation" in content
        assert "Skipped 1 invitation" in content

    @pytest.mark.parametrize(
        "status", [InvitationStatus.PENDING, InvitationStatus.SENT]
    )
    def test_revoke_invitation_transitions_pending_or_sent(
        self,
        client: Client,
        caplog: Any,
        status: str,
    ) -> None:
        admin_client, _ = _make_admin_client(client)
        invitation = _make_invitation(status=status)

        with (
            patch("identity.admin.send_invitation_email.delay") as delay_mock,
            caplog.at_level(logging.INFO, logger="identity.admin"),
        ):
            response = _run_admin_action(
                admin_client, "revoke_invitation", [invitation.pk]
            )

        invitation.refresh_from_db()
        assert response.status_code == 200
        assert invitation.status == InvitationStatus.REVOKED
        delay_mock.assert_not_called()
        assert "Revoked 1 invitation" in response.content.decode()

        records = [
            record
            for record in caplog.records
            if record.name == "identity.admin"
            and record.getMessage() == "identity.invitation.revoked"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("invitation_id") == invitation.pk
        assert vars(records[0]).get("status") == InvitationStatus.REVOKED
        rendered = _rendered_logs(caplog, "identity.admin")
        assert invitation.code not in rendered
        assert invitation.recipient_email not in rendered

    @pytest.mark.parametrize(
        "status",
        [
            InvitationStatus.ACCEPTED,
            InvitationStatus.EXPIRED,
            InvitationStatus.REVOKED,
        ],
    )
    def test_revoke_invitation_skips_terminal_statuses(
        self,
        client: Client,
        status: str,
    ) -> None:
        admin_client, _ = _make_admin_client(client)
        invitation = _make_invitation(status=status)

        with patch("identity.admin.send_invitation_email.delay") as delay_mock:
            response = _run_admin_action(
                admin_client, "revoke_invitation", [invitation.pk]
            )

        invitation.refresh_from_db()
        assert response.status_code == 200
        assert invitation.status == status
        delay_mock.assert_not_called()
        assert "Skipped 1 invitation" in response.content.decode()


class TestAdminConfiguration:
    def test_user_admin_exposes_email_verified_at_and_onboarding(
        self,
    ) -> None:
        model_admin = admin.site._registry[User]

        assert isinstance(model_admin, UserAdmin)
        assert "onboarding_step" in model_admin.list_display
        assert "email_verified_at" in model_admin.list_display
        assert "onboarding_step" in model_admin.list_filter
        assert "email_verified_at" in model_admin.list_filter
        assert "email_verified_at" in model_admin.readonly_fields
        fieldset_fields = {
            field for _, options in model_admin.fieldsets for field in options["fields"]
        }
        assert "onboarding_step" in fieldset_fields
        assert "email_verified_at" in fieldset_fields
        assert "username" in fieldset_fields
        assert "email" in fieldset_fields

    def test_invitation_admin_visibility_and_n_plus_one_guard(self) -> None:
        model_admin = admin.site._registry[Invitation]

        assert isinstance(model_admin, InvitationAdmin)
        for field in (
            "status",
            "invited_by",
            "last_sent_at",
            "code",
            "recipient_email",
        ):
            assert field in model_admin.list_display
        for field in ("status", "invited_by", "last_sent_at"):
            assert field in model_admin.list_filter
        assert "invited_by" in model_admin.list_select_related
        assert "used_by" in model_admin.list_select_related
        assert {
            "mark_used",
            "send_invitation",
            "revoke_invitation",
        } <= set(model_admin.actions)

    def test_profile_customization_admin_select_related(self) -> None:
        model_admin = admin.site._registry[ProfileCustomization]

        assert isinstance(model_admin, ProfileCustomizationAdmin)
        assert "user" in model_admin.list_display
        assert model_admin.list_select_related == ("user",)

    def test_email_verification_token_admin_is_read_only(self, client: Client) -> None:
        superuser = User.objects.create_superuser(
            username="tokenadmin",
            email="tokenadmin@example.com",
            password="password123",  # nosec B106
        )
        model_admin = admin.site._registry[EmailVerificationToken]

        assert isinstance(model_admin, EmailVerificationTokenAdmin)
        assert tuple(model_admin.list_display) == (
            "id",
            "user",
            "created_at",
            "expires_at",
            "consumed_at",
        )
        assert "token_hash" not in model_admin.list_display
        assert "token_hash" not in model_admin.search_fields
        assert "token_hash" not in model_admin.readonly_fields
        assert set(model_admin.readonly_fields) <= set(model_admin.list_display)

        request = RequestFactory().get("/admin/identity/emailverificationtoken/")
        request.user = superuser
        token = EmailVerificationToken.objects.create(
            user=superuser,
            token_hash="a" * 64,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        assert model_admin.has_add_permission(request) is False
        assert model_admin.has_change_permission(request) is False
        assert model_admin.has_change_permission(request, token) is False
        assert model_admin.has_delete_permission(request) is False
        assert model_admin.has_delete_permission(request, token) is False

        client.force_login(superuser)
        response = client.get(reverse("admin:identity_emailverificationtoken_add"))
        assert response.status_code == 403
