from __future__ import annotations

import secrets

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.db import models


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

    USERNAME_FIELD = "username"
    REQUIRED_FIELDS = ["email"]

    def __str__(self) -> str:
        # Username is the public identifier (used in URLs/admin search);
        # email is PII and must not leak via __str__ into logs/debug output.
        return self.username


def generate_invite_code(email: str) -> str:
    return secrets.token_urlsafe(8)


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

    expires_at: models.DateTimeField = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        # PK only: code is a bearer secret and recipient_email is PII.
        return f"Invitation {self.pk}"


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
