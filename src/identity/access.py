"""Account access state machine: onboarding, invitations, email verification."""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from identity.models import (
    EmailVerificationToken,
    Invitation,
    InvitationStatus,
    User,
)

logger = logging.getLogger(__name__)

ACCOUNT_STATE_REGISTERED_UNVERIFIED = "registered_unverified"
ACCOUNT_STATE_VERIFIED_PROFILE_PENDING = "verified_profile_pending"
ACCOUNT_STATE_ACTIVE = "active"

_ONBOARDING_STEPS: frozenset[str] = frozenset(User.OnboardingStep.values)
_ALLOWED_ONBOARDING_TRANSITIONS: dict[str, frozenset[str]] = {
    User.OnboardingStep.VERIFY_EMAIL.value: frozenset(
        {User.OnboardingStep.PROFILE_SETUP.value}
    ),
    User.OnboardingStep.PROFILE_SETUP.value: frozenset(
        {User.OnboardingStep.COMPLETED.value}
    ),
    User.OnboardingStep.COMPLETED.value: frozenset(),
}
_ACCEPTABLE_INVITATION_STATUSES: frozenset[str] = frozenset(
    {InvitationStatus.PENDING.value, InvitationStatus.SENT.value}
)


def get_account_state(user: User) -> str:
    """Derive the coarse account state from onboarding and verification fields."""
    if user.onboarding_step == User.OnboardingStep.COMPLETED:
        return ACCOUNT_STATE_ACTIVE
    if user.onboarding_step == User.OnboardingStep.PROFILE_SETUP:
        return ACCOUNT_STATE_VERIFIED_PROFILE_PENDING
    if user.email_verified_at is not None:
        # Email is verified even if onboarding has not been advanced yet.
        return ACCOUNT_STATE_VERIFIED_PROFILE_PENDING
    return ACCOUNT_STATE_REGISTERED_UNVERIFIED


def transition_onboarding_step(user: User, to_step: str) -> User:
    """Validate and persist an onboarding step transition."""
    if to_step not in _ONBOARDING_STEPS:
        raise ValueError(f"Unknown onboarding step: {to_step}")
    from_step = user.onboarding_step
    allowed = _ALLOWED_ONBOARDING_TRANSITIONS.get(from_step, frozenset())
    if to_step not in allowed:
        raise ValueError(f"Invalid onboarding transition: {from_step} -> {to_step}")
    user.onboarding_step = to_step
    user.save(update_fields=["onboarding_step"])
    logger.info(
        "identity.onboarding_step.transitioned",
        extra={"user_id": user.pk, "from_step": from_step, "to_step": to_step},
    )
    return user


def _ensure_invitation_acceptable(invitation: Invitation) -> Invitation:
    if invitation.used_at is not None or invitation.used_by_id is not None:
        raise ValueError("Invitation has already been used.")
    if invitation.status == InvitationStatus.ACCEPTED:
        raise ValueError("Invitation has already been used.")
    if invitation.status == InvitationStatus.REVOKED:
        raise ValueError("Invitation has been revoked.")
    if invitation.status == InvitationStatus.EXPIRED:
        raise ValueError("Invitation has expired.")
    if invitation.status not in _ACCEPTABLE_INVITATION_STATUSES:
        raise ValueError("Invitation is not acceptable.")
    if invitation.expires_at is not None and invitation.expires_at <= timezone.now():
        invitation.status = InvitationStatus.EXPIRED
        invitation.save(update_fields=["status"])
        logger.info(
            "identity.invitation.expired",
            extra={"invitation_id": invitation.pk, "status": invitation.status},
        )
        raise ValueError("Invitation has expired.")
    return invitation


def validate_pending_invitation(code: str) -> Invitation:
    """Return an acceptable pending invitation or raise ``ValueError``."""
    if not code or not code.strip():
        raise ValueError("Invitation code is required.")
    invitation = Invitation.objects.filter(code=code).first()
    if invitation is None:
        raise ValueError("Invitation not found.")
    return _ensure_invitation_acceptable(invitation)


def accept_invitation(invitation_id: int, user: User) -> Invitation:
    """Accept a pending invitation for ``user`` exactly once."""
    validation_error: ValueError | None = None
    with transaction.atomic():
        invitation = (
            Invitation.objects.select_for_update().filter(pk=invitation_id).first()
        )
        if invitation is None:
            raise ValueError("Invitation not found.")
        try:
            invitation = _ensure_invitation_acceptable(invitation)
        except ValueError as error:
            # Keep any expiry status update committed when validation fails.
            validation_error = error
        else:
            invitation.status = InvitationStatus.ACCEPTED
            invitation.used_at = timezone.now()
            invitation.used_by = user
            invitation.save(update_fields=["status", "used_at", "used_by"])
    if validation_error is not None:
        raise validation_error
    logger.info(
        "identity.invitation.accepted",
        extra={"invitation_id": invitation.pk, "user_id": user.pk},
    )
    return invitation


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def issue_email_verification_token(
    user: User, ttl_seconds: int | None = None
) -> tuple[EmailVerificationToken, str]:
    """Create a new verification token and return ``(token, raw_token)``."""
    timeout = (
        ttl_seconds
        if ttl_seconds is not None
        else int(settings.EMAIL_VERIFICATION_TOKEN_TIMEOUT)
    )
    now = timezone.now()
    raw_token = secrets.token_urlsafe(32)
    with transaction.atomic():
        previous_count = EmailVerificationToken.objects.filter(
            user=user, consumed_at__isnull=True
        ).update(consumed_at=now)
        token = EmailVerificationToken.objects.create(
            user=user,
            token_hash=_hash_token(raw_token),
            expires_at=now + timedelta(seconds=timeout),
        )
    logger.info(
        "identity.email_verification_token.issued",
        extra={
            "user_id": user.pk,
            "token_id": token.pk,
            "previous_tokens_consumed": previous_count,
        },
    )
    return token, raw_token


def validate_email_verification_token(
    raw_token: str,
) -> EmailVerificationToken | None:
    """Return the token for a raw value when unused and unexpired."""
    if not raw_token:
        return None
    return (
        EmailVerificationToken.objects.filter(
            token_hash=_hash_token(raw_token),
            consumed_at__isnull=True,
            expires_at__gt=timezone.now(),
        )
        .select_related("user")
        .first()
    )


def consume_email_verification_token(raw_token: str) -> User | None:
    """Consume a valid raw token, verify the user, and advance onboarding."""
    if not raw_token:
        return None
    now = timezone.now()
    with transaction.atomic():
        token = (
            EmailVerificationToken.objects.select_for_update()
            .filter(
                token_hash=_hash_token(raw_token),
                consumed_at__isnull=True,
                expires_at__gt=now,
            )
            .first()
        )
        if token is None:
            return None
        user = User.objects.select_for_update().get(pk=token.user_id)
        token.consumed_at = now
        token.save(update_fields=["consumed_at"])
        if user.email_verified_at is None:
            user.email_verified_at = now
            user.save(update_fields=["email_verified_at"])
        if user.onboarding_step == User.OnboardingStep.VERIFY_EMAIL:
            transition_onboarding_step(user, User.OnboardingStep.PROFILE_SETUP)
    logger.info(
        "identity.email_verification_token.consumed",
        extra={
            "user_id": user.pk,
            "token_id": token.pk,
            "onboarding_step": user.onboarding_step,
        },
    )
    return user
