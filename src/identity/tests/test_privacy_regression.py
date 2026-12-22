from __future__ import annotations

import logging
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from forum.models import Post, Thread
from graph.models import Block
from identity.models import UserPrivacySettings

User = get_user_model()

VALID_PRIVACY_POST = {
    "profile_visibility": "trusted",
    "profile_posts_visibility": "mutuals",
    "who_can_post_on_profile": "no_one",
    "who_can_reply_to_my_threads": "trusted",
    "who_can_mention_me": "no_one",
}

_STANDARD_LOG_RECORD_KEYS = frozenset(
    vars(logging.LogRecord("", logging.INFO, "", 0, "", (), None)).keys()
) | {"message", "asctime"}


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def owner(db):
    return _make_user("owner")


@pytest.fixture
def viewer(db):
    return _make_user("viewer")


def _make_user(username: str, **extra: Any) -> Any:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
        **extra,
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


def _client_for(user: Any) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _block(blocker: Any, blocked: Any) -> Block:
    return Block.objects.create(blocker=blocker, blocked=blocked)


def _profile_url(user: Any) -> str:
    return reverse("profile", kwargs={"username": user.username})


@pytest.mark.django_db
class TestPrivacySettingsPersistenceRegression:
    def test_unchecking_show_activity_persists_false(self, owner):
        UserPrivacySettings.objects.filter(user=owner).update(show_activity=True)

        response = _client_for(owner).post(
            reverse("privacy_settings"),
            VALID_PRIVACY_POST,
        )

        assert response.status_code == 302
        assert (
            UserPrivacySettings.objects.get(user=owner).show_activity is False
        )  # nosec B101


@pytest.mark.django_db
class TestPrivacySettingsObservabilityRegression:
    def test_update_log_carries_only_user_id_and_no_pii(self, db, caplog):
        secret_user = _make_user("privacy_owner_secret")
        client = _client_for(secret_user)

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = client.post(reverse("privacy_settings"), VALID_PRIVACY_POST)

        assert response.status_code == 302
        records = [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.privacy_settings.updated"
        ]
        assert len(records) == 1
        record = records[0]
        assert vars(record).get("user_id") == secret_user.pk
        assert set(vars(record)) - _STANDARD_LOG_RECORD_KEYS == {"user_id"}
        rendered = record.getMessage() + " " + repr(vars(record))
        assert secret_user.username not in rendered
        assert secret_user.email not in rendered

    def test_invalid_update_does_not_emit_event_or_increment_counter(
        self, owner, caplog
    ):
        invalid = {**VALID_PRIVACY_POST, "profile_visibility": "bogus"}

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = _client_for(owner).post(
                reverse("privacy_settings"),
                invalid,
                HTTP_HX_REQUEST="true",
            )

        assert response.status_code == 200
        assert "HX-Trigger" not in response
        assert cache.get("identity.privacy_settings.updated") is None
        assert not [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.privacy_settings.updated"
        ]


@pytest.mark.django_db
class TestActivityVisibilityRegression:
    def test_activity_visible_to_permitted_non_owner(self, owner, viewer):
        UserPrivacySettings.objects.filter(user=owner).update(show_activity=True)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        assert response.context["can_view_activity"] is True
        assert "Active Forums" in response.content.decode()


@pytest.mark.django_db
class TestPrivacyEnforcementRegression:
    def test_profile_edit_direct_post_by_other_user_forbidden_without_change(
        self, owner, viewer
    ):
        owner_bio_before = owner.bio

        response = _client_for(viewer).post(
            reverse("profile_edit", kwargs={"username": owner.username}),
            {"bio": "hijacked bio"},
        )

        assert response.status_code == 403
        owner.refresh_from_db()
        assert owner.bio == owner_bio_before

    def test_profile_thread_direct_post_denied_when_owner_settings_missing(
        self, owner, viewer
    ):
        UserPrivacySettings.objects.filter(user=owner).delete()
        url = reverse("create_profile_thread", kwargs={"user_id": owner.pk})

        response = _client_for(viewer).post(
            url,
            {"title": "Hi", "content": "<p>Hi without settings</p>"},
        )

        assert response.status_code == 403
        assert Thread.objects.count() == 0
        assert Post.objects.count() == 0

    def test_blocked_profile_post_emits_denial_log_and_counter(
        self, owner, viewer, caplog
    ):
        _block(owner, viewer)
        url = reverse("create_profile_thread", kwargs={"user_id": owner.pk})

        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            response = _client_for(viewer).post(
                url,
                {"title": "Hi", "content": "<p>Blocked profile post</p>"},
            )

        assert response.status_code == 403
        assert Thread.objects.count() == 0
        denied = [
            record
            for record in caplog.records
            if record.name == "graph.permissions"
            and record.getMessage() == "permissions.denied"
        ]
        assert any(
            getattr(record, "action", None) == "post_on_profile"
            and getattr(record, "reason_code", None) == "blocked"
            for record in denied
        )
        assert cache.get("permissions:denied:blocked") == 1
        assert cache.get("permissions:denied:post_on_profile:blocked") == 1
