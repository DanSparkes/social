from __future__ import annotations

import secrets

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
