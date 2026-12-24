from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from typing import Any

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.utils import timezone
from identity.access import (
    ACCOUNT_STATE_ACTIVE,
    ACCOUNT_STATE_REGISTERED_UNVERIFIED,
    ACCOUNT_STATE_VERIFIED_PROFILE_PENDING,
    accept_invitation,
    consume_email_verification_token,
    get_account_state,
    issue_email_verification_token,
    transition_onboarding_step,
    validate_email_verification_token,
    validate_pending_invitation,
)
from identity.models import (
    EmailVerificationToken,
    Invitation,
    InvitationStatus,
    generate_invite_code,
)

User = get_user_model()

INVITE_CODE = "invitecode12"


def _make_user(
    email: str,
    username: str,
    onboarding_step: str = User.OnboardingStep.COMPLETED,
) -> Any:
    user = User.objects.create_user(
        username=username,
        email=email,
        password="password123",  # nosec B106
    )
    user.onboarding_step = onboarding_step
    user.save(update_fields=["onboarding_step"])
    return user


def _make_invitation(**overrides: Any) -> Invitation:
    defaults: dict[str, Any] = {
        "code": INVITE_CODE,
        "expires_at": timezone.now() + timedelta(hours=1),
    }
    defaults.update(overrides)
    return Invitation.objects.create(**defaults)


def _token_hash(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _rendered_record(record: logging.LogRecord) -> str:
    return record.getMessage() + " " + repr(vars(record))


@pytest.mark.django_db
class TestAccountState:
    def test_unverified_user_is_registered_unverified(self):
        user = _make_user(
            "unverified@example.com",
            "unverified",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )

        assert get_account_state(user) == ACCOUNT_STATE_REGISTERED_UNVERIFIED

    def test_profile_pending_user_with_verified_email(self):
        user = _make_user(
            "pending@example.com",
            "pending",
            onboarding_step=User.OnboardingStep.PROFILE_SETUP,
        )
        user.email_verified_at = timezone.now()
        user.save(update_fields=["email_verified_at"])

        assert get_account_state(user) == ACCOUNT_STATE_VERIFIED_PROFILE_PENDING

    def test_verified_email_without_step_advance_is_profile_pending(self):
        user = _make_user(
            "verified@example.com",
            "verified",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )
        user.email_verified_at = timezone.now()
        user.save(update_fields=["email_verified_at"])

        assert get_account_state(user) == ACCOUNT_STATE_VERIFIED_PROFILE_PENDING

    def test_completed_user_is_active(self):
        user = _make_user("active@example.com", "active")

        assert get_account_state(user) == ACCOUNT_STATE_ACTIVE


@pytest.mark.django_db
class TestOnboardingTransitions:
    def test_verify_email_to_profile_setup_logs_structured_transition(self, caplog):
        user = _make_user(
            "step-owner@example.com",
            "step_owner",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )

        with caplog.at_level(logging.INFO, logger="identity.access"):
            result = transition_onboarding_step(user, User.OnboardingStep.PROFILE_SETUP)

        assert result == user
        user.refresh_from_db()
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP

        records = [
            record
            for record in caplog.records
            if record.name == "identity.access"
            and record.getMessage() == "identity.onboarding_step.transitioned"
        ]
        assert len(records) == 1
        record = records[0]
        assert vars(record).get("user_id") == user.pk
        assert vars(record).get("from_step") == User.OnboardingStep.VERIFY_EMAIL
        assert vars(record).get("to_step") == User.OnboardingStep.PROFILE_SETUP
        rendered = _rendered_record(record)
        assert user.username not in rendered
        assert user.email not in rendered

    def test_profile_setup_to_completed(self):
        user = _make_user(
            "complete@example.com",
            "complete",
            onboarding_step=User.OnboardingStep.PROFILE_SETUP,
        )

        transition_onboarding_step(user, User.OnboardingStep.COMPLETED)

        user.refresh_from_db()
        assert user.onboarding_step == User.OnboardingStep.COMPLETED

    @pytest.mark.parametrize(
        ("from_step", "to_step"),
        [
            (User.OnboardingStep.VERIFY_EMAIL, User.OnboardingStep.COMPLETED),
            (User.OnboardingStep.VERIFY_EMAIL, User.OnboardingStep.VERIFY_EMAIL),
            (User.OnboardingStep.PROFILE_SETUP, User.OnboardingStep.VERIFY_EMAIL),
            (User.OnboardingStep.PROFILE_SETUP, User.OnboardingStep.PROFILE_SETUP),
            (User.OnboardingStep.COMPLETED, User.OnboardingStep.PROFILE_SETUP),
            (User.OnboardingStep.COMPLETED, User.OnboardingStep.VERIFY_EMAIL),
            (User.OnboardingStep.VERIFY_EMAIL, "BOGUS"),
        ],
    )
    def test_invalid_transition_raises_and_leaves_step_unchanged(
        self, from_step, to_step
    ):
        user = _make_user(
            "invalid-step@example.com",
            "invalid_step",
            onboarding_step=from_step,
        )

        with pytest.raises(ValueError):
            transition_onboarding_step(user, to_step)

        user.refresh_from_db()
        assert user.onboarding_step == from_step


@pytest.mark.django_db
class TestInvitationModelDefaults:
    def test_default_invite_code_requires_no_arguments(self):
        first = Invitation.objects.create(recipient_email="first@example.com")
        second = Invitation.objects.create(recipient_email="second@example.com")

        assert first.code
        assert second.code
        assert first.code != second.code

    def test_generate_invite_code_accepts_zero_or_one_argument(self):
        assert generate_invite_code()
        assert generate_invite_code("explicit@example.com")


@pytest.mark.django_db
class TestInvitationValidation:
    @pytest.mark.parametrize(
        "status", [InvitationStatus.PENDING, InvitationStatus.SENT]
    )
    def test_acceptable_invitation_is_returned(self, status):
        invitation = _make_invitation(status=status)

        result = validate_pending_invitation(invitation.code)

        assert result.pk == invitation.pk

    def test_invitation_without_expiry_is_acceptable(self):
        invitation = _make_invitation(expires_at=None)

        result = validate_pending_invitation(invitation.code)

        assert result.pk == invitation.pk

    @pytest.mark.parametrize("code", ["", "   "])
    def test_blank_code_raises(self, code):
        with pytest.raises(ValueError):
            validate_pending_invitation(code)

    def test_missing_code_raises(self):
        with pytest.raises(ValueError):
            validate_pending_invitation("doesnotexist")

    @pytest.mark.parametrize(
        "status",
        [InvitationStatus.ACCEPTED, InvitationStatus.REVOKED],
    )
    def test_closed_or_revoked_invitation_raises(self, status):
        invitation = _make_invitation(status=status)

        with pytest.raises(ValueError):
            validate_pending_invitation(invitation.code)

    def test_expired_status_invitation_raises(self):
        invitation = _make_invitation(status=InvitationStatus.EXPIRED)

        with pytest.raises(ValueError):
            validate_pending_invitation(invitation.code)

    def test_used_invitation_raises(self):
        invitation = _make_invitation(used_at=timezone.now())

        with pytest.raises(ValueError):
            validate_pending_invitation(invitation.code)

    def test_invitation_with_used_by_raises(self):
        user = _make_user("acceptor@example.com", "acceptor")
        invitation = _make_invitation(used_by=user)

        with pytest.raises(ValueError):
            validate_pending_invitation(invitation.code)

    def test_unacceptable_status_raises(self):
        invitation = _make_invitation(status="mystery")

        with pytest.raises(ValueError):
            validate_pending_invitation(invitation.code)

    def test_past_expiry_marks_expired_logs_and_raises(self, caplog):
        invitation = _make_invitation(expires_at=timezone.now() - timedelta(seconds=1))

        with (
            caplog.at_level(logging.INFO, logger="identity.access"),
            pytest.raises(ValueError),
        ):
            validate_pending_invitation(invitation.code)

        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.EXPIRED
        records = [
            record
            for record in caplog.records
            if record.name == "identity.access"
            and record.getMessage() == "identity.invitation.expired"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("invitation_id") == invitation.pk


@pytest.mark.django_db
class TestInvitationAcceptance:
    @pytest.mark.parametrize(
        "status", [InvitationStatus.PENDING, InvitationStatus.SENT]
    )
    def test_accept_marks_invitation_accepted(self, status, caplog):
        user = _make_user("accept@example.com", "accept")
        invitation = _make_invitation(status=status)
        before = timezone.now()

        with caplog.at_level(logging.INFO, logger="identity.access"):
            result = accept_invitation(invitation.pk, user)

        assert result.pk == invitation.pk
        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.ACCEPTED
        assert invitation.used_by_id == user.pk
        assert invitation.used_at is not None
        assert invitation.used_at >= before
        assert invitation.last_sent_at is None

        records = [
            record
            for record in caplog.records
            if record.name == "identity.access"
            and record.getMessage() == "identity.invitation.accepted"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("invitation_id") == invitation.pk
        assert vars(records[0]).get("user_id") == user.pk

        with pytest.raises(ValueError):
            validate_pending_invitation(invitation.code)

    def test_accept_missing_invitation_raises(self):
        user = _make_user("missing-invite@example.com", "missing_invite")

        with pytest.raises(ValueError):
            accept_invitation(999999, user)

    def test_accept_revoked_invitation_raises(self):
        user = _make_user("revoked-invite@example.com", "revoked_invite")
        invitation = _make_invitation(status=InvitationStatus.REVOKED)

        with pytest.raises(ValueError):
            accept_invitation(invitation.pk, user)

        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.REVOKED
        assert invitation.used_by_id is None

    def test_accept_expired_status_raises(self):
        user = _make_user("expired-invite@example.com", "expired_invite")
        invitation = _make_invitation(status=InvitationStatus.EXPIRED)

        with pytest.raises(ValueError):
            accept_invitation(invitation.pk, user)

        invitation.refresh_from_db()
        assert invitation.used_by_id is None

    def test_accept_past_expiry_marks_expired_and_raises(self):
        user = _make_user("late-invite@example.com", "late_invite")
        invitation = _make_invitation(expires_at=timezone.now() - timedelta(seconds=1))

        with pytest.raises(ValueError):
            accept_invitation(invitation.pk, user)

        invitation.refresh_from_db()
        assert invitation.status == InvitationStatus.EXPIRED
        assert invitation.used_by_id is None
        assert invitation.used_at is None

    def test_accept_already_used_invitation_raises_without_overwrite(self):
        original_user = _make_user("original@example.com", "original_user")
        other_user = _make_user("other@example.com", "other_user")
        used_at = timezone.now() - timedelta(minutes=5)
        invitation = _make_invitation(
            status=InvitationStatus.ACCEPTED,
            used_at=used_at,
            used_by=original_user,
        )

        with pytest.raises(ValueError):
            accept_invitation(invitation.pk, other_user)

        invitation.refresh_from_db()
        assert invitation.used_by_id == original_user.pk
        assert invitation.used_at == used_at


@pytest.mark.django_db
class TestEmailVerificationTokens:
    def test_issue_stores_hash_and_default_expiry(self):
        user = _make_user(
            "issue@example.com",
            "issue",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )
        before = timezone.now()

        token, raw_token = issue_email_verification_token(user)

        after = timezone.now()
        assert raw_token
        assert token.user_id == user.pk
        assert token.token_hash == _token_hash(raw_token)
        assert token.token_hash != raw_token
        assert token.consumed_at is None
        timeout = timedelta(seconds=settings.EMAIL_VERIFICATION_TOKEN_TIMEOUT)
        assert before + timeout <= token.expires_at <= after + timeout

    def test_issue_honors_custom_ttl(self):
        user = _make_user(
            "ttl@example.com",
            "ttl",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )
        before = timezone.now()

        token, _ = issue_email_verification_token(user, ttl_seconds=120)

        after = timezone.now()
        assert (
            before + timedelta(seconds=120)
            <= token.expires_at
            <= after + timedelta(seconds=120)
        )

    def test_issue_consumes_previous_unused_tokens(self):
        user = _make_user(
            "resend@example.com",
            "resend",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )
        first_token, first_raw = issue_email_verification_token(user)

        second_token, second_raw = issue_email_verification_token(user)

        first_token.refresh_from_db()
        second_token.refresh_from_db()
        assert first_token.consumed_at is not None
        assert second_token.consumed_at is None
        assert validate_email_verification_token(first_raw) is None
        validated = validate_email_verification_token(second_raw)
        assert validated is not None
        assert validated.pk == second_token.pk

    def test_validate_returns_unused_unexpired_token(self):
        user = _make_user(
            "validate@example.com",
            "validate",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )
        token, raw_token = issue_email_verification_token(user)

        result = validate_email_verification_token(raw_token)

        assert result is not None
        assert result.pk == token.pk

    @pytest.mark.parametrize("raw_token", ["", "wrong-token"])
    def test_validate_rejects_unknown_or_empty_token(self, raw_token):
        assert validate_email_verification_token(raw_token) is None

    def test_validate_rejects_expired_token(self):
        user = _make_user(
            "expired-token@example.com",
            "expired_token",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )
        token, raw_token = issue_email_verification_token(user)
        EmailVerificationToken.objects.filter(pk=token.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        assert validate_email_verification_token(raw_token) is None

    def test_validate_rejects_consumed_token(self):
        user = _make_user(
            "consumed-token@example.com",
            "consumed_token",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )
        _, raw_token = issue_email_verification_token(user)
        EmailVerificationToken.objects.filter(token_hash=_token_hash(raw_token)).update(
            consumed_at=timezone.now()
        )

        assert validate_email_verification_token(raw_token) is None

    def test_consume_verifies_user_advances_step_and_logs_without_secrets(self, caplog):
        user = _make_user(
            "consume@example.com",
            "consume_user",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )
        token, raw_token = issue_email_verification_token(user)
        before = timezone.now()

        with caplog.at_level(logging.INFO, logger="identity.access"):
            result = consume_email_verification_token(raw_token)

        assert result is not None
        assert result.pk == user.pk
        user.refresh_from_db()
        token.refresh_from_db()
        assert token.consumed_at is not None
        assert user.email_verified_at is not None
        assert user.email_verified_at >= before
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP
        assert get_account_state(user) == ACCOUNT_STATE_VERIFIED_PROFILE_PENDING

        consumed_records = [
            record
            for record in caplog.records
            if record.name == "identity.access"
            and record.getMessage() == "identity.email_verification_token.consumed"
        ]
        assert len(consumed_records) == 1
        assert vars(consumed_records[0]).get("user_id") == user.pk
        assert vars(consumed_records[0]).get("token_id") == token.pk
        transition_records = [
            record
            for record in caplog.records
            if record.name == "identity.access"
            and record.getMessage() == "identity.onboarding_step.transitioned"
        ]
        assert len(transition_records) == 1
        for record in caplog.records:
            if record.name != "identity.access":
                continue
            rendered = _rendered_record(record)
            assert raw_token not in rendered
            assert token.token_hash not in rendered
            assert user.username not in rendered
            assert user.email not in rendered

    def test_consume_is_single_use(self):
        user = _make_user(
            "single-use@example.com",
            "single_use",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )
        _, raw_token = issue_email_verification_token(user)

        first = consume_email_verification_token(raw_token)
        second = consume_email_verification_token(raw_token)

        assert first is not None
        assert second is None
        assert validate_email_verification_token(raw_token) is None

    def test_consume_unknown_or_empty_token_returns_none(self):
        assert consume_email_verification_token("") is None
        assert consume_email_verification_token("unknown-token") is None

    def test_consume_expired_token_returns_none_and_leaves_user_unverified(self):
        user = _make_user(
            "expired-consume@example.com",
            "expired_consume",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )
        token, raw_token = issue_email_verification_token(user)
        EmailVerificationToken.objects.filter(pk=token.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )

        assert consume_email_verification_token(raw_token) is None

        user.refresh_from_db()
        token.refresh_from_db()
        assert user.email_verified_at is None
        assert user.onboarding_step == User.OnboardingStep.VERIFY_EMAIL
        assert token.consumed_at is None

    def test_consume_preserves_existing_email_verified_at(self):
        user = _make_user(
            "preserve@example.com",
            "preserve",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )
        verified_at = timezone.now() - timedelta(days=1)
        user.email_verified_at = verified_at
        user.save(update_fields=["email_verified_at"])
        _, raw_token = issue_email_verification_token(user)

        result = consume_email_verification_token(raw_token)

        assert result is not None
        user.refresh_from_db()
        assert user.email_verified_at == verified_at
        assert user.onboarding_step == User.OnboardingStep.PROFILE_SETUP

    def test_consume_for_completed_user_keeps_completed_step(self):
        user = _make_user(
            "completed-token@example.com",
            "completed_token",
            onboarding_step=User.OnboardingStep.COMPLETED,
        )
        user.email_verified_at = timezone.now()
        user.save(update_fields=["email_verified_at"])
        _, raw_token = issue_email_verification_token(user)

        result = consume_email_verification_token(raw_token)

        assert result is not None
        user.refresh_from_db()
        assert user.onboarding_step == User.OnboardingStep.COMPLETED

    def test_token_str_does_not_reveal_hash(self):
        user = _make_user(
            "str@example.com",
            "token_str",
            onboarding_step=User.OnboardingStep.VERIFY_EMAIL,
        )
        token, _ = issue_email_verification_token(user)

        assert str(token) == f"Email verification token {token.pk}"
        assert token.token_hash not in str(token)
