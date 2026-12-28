from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from dashboard.models import Mute, Subscription
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from forum.models import Post, Thread
from forum.tests.test_forum import FakeRedis
from identity.models import UserPrivacySettings
from nexopia.test_css import normalize_css

User = get_user_model()


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _fake_redis():
    fake = FakeRedis()
    with patch("forum.templatetags.forum_likes._redis", fake):
        yield fake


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


def _profile_url(user: Any) -> str:
    return reverse("profile", kwargs={"username": user.username})


def _create_profile_post(owner: Any, *, content: str = "<p>Profile post</p>") -> Thread:
    content_type = ContentType.objects.get_for_model(User)
    thread = Thread.objects.create(
        title="Profile post",
        author=owner,
        content_type=content_type,
        object_id=owner.pk,
    )
    Post.objects.create(thread=thread, author=owner, content=content)
    return thread


@pytest.fixture
def owner(db):
    return _make_user("owner")


@pytest.fixture
def viewer(db):
    return _make_user("viewer")


@pytest.mark.django_db
class TestProfileSubscriptionControls:
    def test_non_self_profile_renders_controls_and_defaults(self, owner, viewer):
        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        assert response.context["is_own_profile"] is False
        assert response.context["is_subscribed"] is False
        assert response.context["is_muted"] is False
        assert (
            response.context["content_type_id"]
            == ContentType.objects.get_for_model(User).pk
        )
        content = response.content.decode()
        assert "Subscribe" in content
        assert 'aria-label="More actions"' in content
        assert "Mute" in content
        assert 'id="relationship-actions"' in content
        assert Subscription.objects.count() == 0
        assert Mute.objects.count() == 0

    def test_profile_action_buttons_have_compiled_readable_text_color(
        self, owner, viewer
    ):
        response = _client_for(viewer).get(_profile_url(owner))
        assert response.status_code == 200
        content = response.content.decode()
        action_buttons = [
            tag
            for tag in re.findall(r"<button\b[^>]*>", content)
            if f'hx-post="{reverse("toggle_subscription")}"' in tag
            or 'aria-label="More actions"' in tag
            or f'hx-post="{reverse("toggle_mute")}"' in tag
        ]
        assert len(action_buttons) == 3
        for tag in action_buttons:
            assert "bg-nex-surface" in tag
            assert "text-nex-text" in tag

        css = normalize_css(
            (Path(settings.BASE_DIR) / "static" / "css" / "output.css").read_text(
                encoding="utf-8"
            )
        )
        assert ".text-nex-text {" in css
        text_rule = css.split(".text-nex-text {", 1)[1].split("}", 1)[0]
        assert "color: rgb(var(--nex-text) / var(--tw-text-opacity, 1));" in text_rule

    def test_subscribe_toggle_updates_label_and_row(self, owner, viewer):
        client = _client_for(viewer)
        user_content_type = ContentType.objects.get_for_model(User)
        url = reverse("toggle_subscription")
        payload = {"content_type": user_content_type.pk, "object_id": owner.pk}

        response = client.post(url, payload, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        assert response["HX-Trigger"] == "subscriptionChanged"
        content = response.content.decode()
        assert "Unsubscribe" in content
        assert "Subscribe" not in content
        assert 'aria-pressed="true"' in content
        assert f'hx-post="{url}"' in content
        assert Subscription.objects.filter(
            user=viewer,
            content_type=user_content_type,
            object_id=owner.pk,
        ).exists()

        page = client.get(_profile_url(owner))

        assert page.status_code == 200
        assert page.context["is_subscribed"] is True
        assert "Unsubscribe" in page.content.decode()

        response = client.post(url, payload, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        content = response.content.decode()
        assert "Subscribe" in content
        assert "Unsubscribe" not in content
        assert not Subscription.objects.filter(
            user=viewer,
            content_type=user_content_type,
            object_id=owner.pk,
        ).exists()

    def test_mute_toggle_updates_label_and_row(self, owner, viewer):
        client = _client_for(viewer)
        user_content_type = ContentType.objects.get_for_model(User)
        url = reverse("toggle_mute")
        payload = {"content_type": user_content_type.pk, "object_id": owner.pk}

        response = client.post(url, payload, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        assert response["HX-Trigger"] == "muteChanged"
        content = response.content.decode()
        assert "Unmute" in content
        assert "Mute" not in content
        assert 'aria-pressed="true"' in content
        assert f'hx-post="{url}"' in content
        assert Mute.objects.filter(
            user=viewer,
            content_type=user_content_type,
            object_id=owner.pk,
        ).exists()

        page = client.get(_profile_url(owner))

        assert page.status_code == 200
        assert page.context["is_muted"] is True
        assert "Unmute" in page.content.decode()

        response = client.post(url, payload, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        content = response.content.decode()
        assert "Mute" in content
        assert "Unmute" not in content
        assert not Mute.objects.filter(
            user=viewer,
            content_type=user_content_type,
            object_id=owner.pk,
        ).exists()

    def test_own_profile_hides_controls(self, owner):
        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        assert response.context["is_own_profile"] is True
        assert response.context["is_subscribed"] is False
        assert response.context["is_muted"] is False
        content = response.content.decode()
        assert reverse("toggle_subscription") not in content
        assert reverse("toggle_mute") not in content
        assert 'aria-label="More actions"' not in content
        assert "Subscribe" not in content
        assert "Mute" not in content

    def test_profile_renders_with_existing_post_and_no_subscriptions(
        self, owner, viewer
    ):
        _create_profile_post(owner, content="<p>Profile post remains visible</p>")

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Profile post remains visible" in content
        assert "Subscribe" in content
        assert Subscription.objects.count() == 0
        assert Mute.objects.count() == 0

    def test_private_profile_denial_hides_controls(self, owner, viewer):
        UserPrivacySettings.objects.filter(user=owner).update(
            profile_visibility=UserPrivacySettings.Visibility.PRIVATE
        )

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 404
        content = response.content.decode()
        assert reverse("toggle_subscription") not in content
        assert reverse("toggle_mute") not in content

    def test_anonymous_public_profile_has_no_controls(self, owner):
        UserPrivacySettings.objects.filter(user=owner).update(
            profile_visibility=UserPrivacySettings.Visibility.PUBLIC,
            profile_posts_visibility=UserPrivacySettings.Visibility.PUBLIC,
        )

        response = Client().get(_profile_url(owner))

        assert response.status_code == 200
        assert response.context["is_subscribed"] is False
        assert response.context["is_muted"] is False
        content = response.content.decode()
        assert reverse("toggle_subscription") not in content
        assert reverse("toggle_mute") not in content
        assert 'aria-label="More actions"' not in content
