"""Tests for the dashboard post_save preference-provisioning signal."""

from __future__ import annotations

import logging

import pytest
from dashboard.models import NotificationPreference
from dashboard.signals import create_notification_preference
from django.contrib.auth import get_user_model

User = get_user_model()


def _make_user(username: str) -> User:
    return User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
    )


@pytest.mark.django_db
class TestCreateNotificationPreference:
    def test_update_preserves_custom_toggles(self):
        user = _make_user("updater")
        preference = user.notification_preference
        preference.in_app_replies = False
        preference.email_replies = True
        preference.save()

        user.bio = "new bio"
        user.save()

        refreshed = NotificationPreference.objects.get(user=user)
        assert refreshed.pk == preference.pk
        assert refreshed.in_app_replies is False
        assert refreshed.email_replies is True
        assert NotificationPreference.objects.filter(user=user).count() == 1

    def test_preexisting_preference_is_reused_and_logged(self, caplog):
        user = _make_user("reused")
        NotificationPreference.objects.filter(user=user).delete()
        existing = NotificationPreference.objects.create(user=user)
        existing.in_app_mentions = False
        existing.save()

        with caplog.at_level(logging.INFO, logger="dashboard.signals"):
            create_notification_preference(User, instance=user, created=True)

        assert NotificationPreference.objects.get(user=user).pk == existing.pk
        assert NotificationPreference.objects.get(user=user).in_app_mentions is False
        assert "dashboard.notification_preference.reused" in caplog.text

    def test_created_false_is_noop(self):
        user = _make_user("noop")
        NotificationPreference.objects.filter(user=user).delete()

        create_notification_preference(User, instance=user, created=False)

        assert not NotificationPreference.objects.filter(user=user).exists()
