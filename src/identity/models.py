from django.contrib.auth.models import AbstractUser
from django.db import models
import secrets

class User(AbstractUser):
    email = models.EmailField(unique=True, db_index=True)
    bio = models.TextField(max_length=500, blank=True)

    class OnboardingStep(models.TextChoices):
        COMPLETED = 'COMPLETED', 'Completed'
        VERIFY_EMAIL = 'VERIFY_EMAIL', 'Verify Email'
        PROFILE_SETUP = 'PROFILE_SETUP', 'Profile Setup'
    onboarding_step = models.CharField(
        max_length=20, 
        choices=OnboardingStep.choices, 
        default=OnboardingStep.VERIFY_EMAIL
    )

    USERNAME_FIELD = 'username'
    REQUIRED_FIELDS = ['email']

    def __str__(self):
        return self.email


def generate_invite_code(email):
    return secrets.token_urlsafe(8)

class Invitation(models.Model):
    code = models.CharField(max_length=12, default=generate_invite_code, unique=True, db_index=True)
    recipient_email = models.EmailField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    used_at = models.DateTimeField(null=True, blank=True)
    used_by = models.ForeignKey(User, related_name='accepted_invitation', null=True, blank=True, on_delete=models.SET_NULL)
    
    expires_at = models.DateTimeField(null=True, blank=True)
