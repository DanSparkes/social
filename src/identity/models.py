from __future__ import annotations

import secrets

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.validators import URLValidator
from django.db import models
from identity.services import validate_theme_config


class User(AbstractUser):
    email: models.EmailField = models.EmailField(unique=True, db_index=True)
    bio: models.TextField = models.TextField(max_length=500, blank=True)
    created_at: models.DateTimeField = models.DateTimeField(auto_now_add=True)

    class OnboardingStep(models.TextChoices):
        COMPLETED = "COMPLETED", "Completed"
        VERIFY_EMAIL = "VERIFY_EMAIL", "Verify Email"
        PROFILE_SETUP = "PROFILE_SETUP", "Profile Setup"

    onboarding_step: models.CharField = models.CharField(
        max_length=20,
        choices=OnboardingStep.choices,
        default=OnboardingStep.VERIFY_EMAIL,
    )
    email_verified_at: models.DateTimeField = models.DateTimeField(
        null=True, blank=True
    )

    USERNAME_FIELD = "username"
    REQUIRED_FIELDS = ["email"]

    def __str__(self) -> str:
        # Username is the public identifier (used in URLs/admin search);
        # email is PII and must not leak via __str__ into logs/debug output.
        return self.username


def generate_invite_code(email: str = "") -> str:
    return secrets.token_urlsafe(8)


class InvitationStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    SENT = "sent", "Sent"
    ACCEPTED = "accepted", "Accepted"
    EXPIRED = "expired", "Expired"
    REVOKED = "revoked", "Revoked"


class Invitation(models.Model):
    code: models.CharField = models.CharField(
        max_length=12, default=generate_invite_code, unique=True, db_index=True
    )
    recipient_email: models.EmailField = models.EmailField(blank=True, null=True)

    created_at: models.DateTimeField = models.DateTimeField(auto_now_add=True)
    used_at: models.DateTimeField = models.DateTimeField(null=True, blank=True)
    used_by: models.ForeignKey[User | None, User | None] = models.ForeignKey(
        User,
        related_name="accepted_invitation",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    status: models.CharField = models.CharField(
        max_length=16,
        choices=InvitationStatus,
        default=InvitationStatus.PENDING,
        db_index=True,
    )
    invited_by: models.ForeignKey[User | None, User | None] = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="sent_invitations",
    )
    last_sent_at: models.DateTimeField = models.DateTimeField(null=True, blank=True)
    notes: models.TextField = models.TextField(blank=True, default="")

    expires_at: models.DateTimeField = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        # PK only: code is a bearer secret and recipient_email is PII.
        return f"Invitation {self.pk}"


class EmailVerificationToken(models.Model):
    user: models.ForeignKey[User, User] = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="email_verification_tokens",
    )
    token_hash: models.CharField = models.CharField(
        max_length=64, unique=True, db_index=True
    )
    expires_at: models.DateTimeField = models.DateTimeField()
    consumed_at: models.DateTimeField = models.DateTimeField(null=True, blank=True)
    created_at: models.DateTimeField = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "consumed_at"]),
            models.Index(fields=["expires_at"]),
        ]

    def __str__(self) -> str:
        # PK only: token_hash is a credential digest and must not leak via logs.
        return f"Email verification token {self.pk}"


class UserPrivacySettings(models.Model):
    """Per-user controls for profile visibility and social interactions.

    Defaults stay conservative but usable: profiles are visible to signed-in
    members and profile posting is limited to mutual connections.
    """

    class Visibility(models.TextChoices):
        PUBLIC = "public", "Anyone"
        AUTHENTICATED = "authenticated", "Signed-in members"
        MUTUALS = "mutuals", "Mutual connections"
        TRUSTED = "trusted", "Trusted connections"
        PRIVATE = "private", "Only me"

    class PostOnProfile(models.TextChoices):
        KNOWN = "known", "People I know"
        MUTUALS = "mutuals", "Mutual connections"
        TRUSTED = "trusted", "Trusted connections"
        NO_ONE = "no_one", "No one"

    class ReplyChoice(models.TextChoices):
        EVERYONE_AUTHENTICATED = "everyone_authenticated", "Any signed-in member"
        MUTUALS = "mutuals", "Mutual connections"
        TRUSTED = "trusted", "Trusted connections"

    class MentionChoice(models.TextChoices):
        EVERYONE_AUTHENTICATED = "everyone_authenticated", "Any signed-in member"
        MUTUALS = "mutuals", "Mutual connections"
        TRUSTED = "trusted", "Trusted connections"
        NO_ONE = "no_one", "No one"

    user: models.OneToOneField[User, User] = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="privacy_settings",
    )
    profile_visibility: models.CharField = models.CharField(
        max_length=24,
        choices=Visibility.choices,
        default=Visibility.AUTHENTICATED,
    )
    profile_posts_visibility: models.CharField = models.CharField(
        max_length=24,
        choices=Visibility.choices,
        default=Visibility.AUTHENTICATED,
    )
    who_can_post_on_profile: models.CharField = models.CharField(
        max_length=24,
        choices=PostOnProfile.choices,
        default=PostOnProfile.MUTUALS,
    )
    who_can_reply_to_my_threads: models.CharField = models.CharField(
        max_length=24,
        choices=ReplyChoice.choices,
        default=ReplyChoice.EVERYONE_AUTHENTICATED,
    )
    who_can_mention_me: models.CharField = models.CharField(
        max_length=24,
        choices=MentionChoice.choices,
        default=MentionChoice.MUTUALS,
    )
    show_activity: models.BooleanField = models.BooleanField(default=False)
    created_at: models.DateTimeField = models.DateTimeField(auto_now_add=True)
    updated_at: models.DateTimeField = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        # User PK only: username and email are PII and must not leak via logs.
        return f"Privacy settings for user {self.user_id}"


class ProfileCustomization(models.Model):
    """Per-user profile presentation and theme preferences.

    Visibility toggles stay on ``UserPrivacySettings``; this model stores only
    presentation data and bounded theme tokens.
    """

    class AccentPreset(models.TextChoices):
        RETRO = "retro", "Retro"
        CALM = "calm", "Calm"
        FOREST = "forest", "Forest"
        OCEAN = "ocean", "Ocean"
        SUNSET = "sunset", "Sunset"
        PLUM = "plum", "Plum"

    class ProfileLayout(models.TextChoices):
        CLASSIC = "classic", "Classic"
        COMPACT = "compact", "Compact"
        FOCUSED = "focused", "Focused"

    user: models.OneToOneField[User, User] = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="profile_customization",
    )
    display_name: models.CharField = models.CharField(max_length=60, blank=True)
    tagline: models.CharField = models.CharField(max_length=120, blank=True)
    location_text: models.CharField = models.CharField(max_length=80, blank=True)
    website_url: models.URLField = models.URLField(
        max_length=200,
        blank=True,
        validators=[URLValidator(schemes=["http", "https"])],
    )
    accent_preset: models.CharField = models.CharField(
        max_length=24,
        choices=AccentPreset.choices,
        default=AccentPreset.RETRO,
    )
    profile_layout: models.CharField = models.CharField(
        max_length=24,
        choices=ProfileLayout.choices,
        default=ProfileLayout.CLASSIC,
    )
    theme_config: models.JSONField = models.JSONField(default=dict, blank=True)
    created_at: models.DateTimeField = models.DateTimeField(auto_now_add=True)
    updated_at: models.DateTimeField = models.DateTimeField(auto_now=True)

    def clean(self) -> None:
        super().clean()
        self.theme_config = validate_theme_config(self.theme_config)

    def __str__(self) -> str:
        # User PK only: username and email are PII and must not leak via logs.
        return f"Profile customization for user {self.user_id}"
