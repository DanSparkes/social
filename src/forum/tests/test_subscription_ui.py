from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from dashboard.models import Mute, Subscription
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from forum.models import ForumCategory, Post, Thread
from forum.tests.test_forum import FakeRedis
from identity.models import UserPrivacySettings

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


@pytest.fixture
def viewer(db):
    return _make_user("viewer")


@pytest.fixture
def category(db):
    return ForumCategory.objects.create(
        name="General Discussion",
        slug="general-discussion",
        description="General talk",
    )


@pytest.fixture
def thread(category, viewer):
    content_type = ContentType.objects.get_for_model(ForumCategory)
    thread = Thread.objects.create(
        title="Subscription UI thread",
        author=viewer,
        content_type=content_type,
        object_id=category.pk,
    )
    Post.objects.create(
        thread=thread, author=viewer, content="<p>Original post body</p>"
    )
    Post.objects.create(
        thread=thread, author=viewer, content="<p>Existing reply body</p>"
    )
    return thread


def _forum_url(category: ForumCategory) -> str:
    return reverse("forum_detail", args=[category.slug])


def _thread_url(category: ForumCategory, thread: Thread) -> str:
    return reverse("thread_detail", args=[category.slug, thread.pk])


@pytest.mark.django_db
class TestForumSubscriptionControls:
    def test_forum_detail_renders_controls_without_subscriptions(
        self, viewer, category
    ):
        response = _client_for(viewer).get(_forum_url(category))

        assert response.status_code == 200
        assert response.context["is_subscribed"] is False
        assert response.context["is_muted"] is False
        assert (
            response.context["content_type_id"]
            == ContentType.objects.get_for_model(ForumCategory).pk
        )
        content = response.content.decode()
        assert "Subscribe" in content
        assert 'aria-label="More actions"' in content
        assert "Mute" in content
        assert "New Topic" in content
        assert Subscription.objects.count() == 0
        assert Mute.objects.count() == 0

    def test_forum_detail_htmx_renders_controls(self, viewer, category):
        response = _client_for(viewer).get(_forum_url(category), HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        content = response.content.decode()
        assert "<html" not in content
        assert "Subscribe" in content
        assert reverse("toggle_subscription") in content
        assert reverse("toggle_mute") in content

    def test_subscribe_toggle_updates_button_and_row(self, viewer, category):
        client = _client_for(viewer)
        content_type = ContentType.objects.get_for_model(ForumCategory)
        url = reverse("toggle_subscription")
        payload = {"content_type": content_type.pk, "object_id": category.pk}

        response = client.post(url, payload, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        assert response["HX-Trigger"] == "subscriptionChanged"
        content = response.content.decode()
        assert "Unsubscribe" in content
        assert "Subscribe" not in content
        assert 'aria-pressed="true"' in content
        assert f'hx-post="{url}"' in content
        assert Subscription.objects.filter(
            user=viewer, content_type=content_type, object_id=category.pk
        ).exists()

        page = client.get(_forum_url(category))

        assert page.status_code == 200
        assert page.context["is_subscribed"] is True
        assert "Unsubscribe" in page.content.decode()

        response = client.post(url, payload, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        content = response.content.decode()
        assert "Subscribe" in content
        assert "Unsubscribe" not in content
        assert not Subscription.objects.filter(
            user=viewer, content_type=content_type, object_id=category.pk
        ).exists()

    def test_mute_toggle_updates_button_and_row(self, viewer, category):
        client = _client_for(viewer)
        content_type = ContentType.objects.get_for_model(ForumCategory)
        url = reverse("toggle_mute")
        payload = {"content_type": content_type.pk, "object_id": category.pk}

        response = client.post(url, payload, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        assert response["HX-Trigger"] == "muteChanged"
        content = response.content.decode()
        assert "Unmute" in content
        assert "Mute" not in content
        assert 'aria-pressed="true"' in content
        assert f'hx-post="{url}"' in content
        assert Mute.objects.filter(
            user=viewer, content_type=content_type, object_id=category.pk
        ).exists()

        page = client.get(_forum_url(category))

        assert page.status_code == 200
        assert page.context["is_muted"] is True
        assert "Unmute" in page.content.decode()

        response = client.post(url, payload, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        content = response.content.decode()
        assert "Mute" in content
        assert "Unmute" not in content
        assert not Mute.objects.filter(
            user=viewer, content_type=content_type, object_id=category.pk
        ).exists()


@pytest.mark.django_db
class TestThreadSubscriptionControls:
    def test_thread_detail_renders_controls_and_content(self, viewer, category, thread):
        response = _client_for(viewer).get(_thread_url(category, thread))

        assert response.status_code == 200
        assert response.context["is_subscribed"] is False
        assert response.context["is_muted"] is False
        assert (
            response.context["content_type_id"]
            == ContentType.objects.get_for_model(Thread).pk
        )
        content = response.content.decode()
        assert "Subscribe" in content
        assert "Mute" in content
        assert 'aria-label="More actions"' in content
        assert "Original post body" in content
        assert "Existing reply body" in content
        assert Subscription.objects.count() == 0
        assert Mute.objects.count() == 0

    def test_thread_detail_resolves_mentions_once_for_op_and_replies(
        self, viewer, category, thread
    ):
        from forum.content import _users_by_name

        alice = _make_user("alice")
        bob = _make_user("bob")
        UserPrivacySettings.objects.filter(user__in=[alice, bob]).update(
            who_can_mention_me=UserPrivacySettings.MentionChoice.EVERYONE_AUTHENTICATED
        )
        posts = list(thread.forum_posts.order_by("created_at", "pk"))
        posts[0].content = "hi @alice"
        posts[0].save(update_fields=["content"])
        posts[1].content = "hey @bob"
        posts[1].save(update_fields=["content"])

        with patch("forum.content._users_by_name", wraps=_users_by_name) as resolver:
            response = _client_for(viewer).get(_thread_url(category, thread))

        assert response.status_code == 200
        assert resolver.call_count == 1
        content = response.content.decode()
        assert '<a class="mention" href="/u/alice/">@alice</a>' in content
        assert '<a class="mention" href="/u/bob/">@bob</a>' in content

    def test_thread_subscribe_and_mute_toggles(self, viewer, category, thread):
        client = _client_for(viewer)
        thread_content_type = ContentType.objects.get_for_model(Thread)
        subscribe_url = reverse("toggle_subscription")
        mute_url = reverse("toggle_mute")
        payload = {
            "content_type": thread_content_type.pk,
            "object_id": thread.pk,
        }

        subscribe_response = client.post(subscribe_url, payload, HTTP_HX_REQUEST="true")

        assert subscribe_response.status_code == 200
        assert subscribe_response["HX-Trigger"] == "subscriptionChanged"
        assert "Unsubscribe" in subscribe_response.content.decode()
        assert Subscription.objects.filter(
            user=viewer,
            content_type=thread_content_type,
            object_id=thread.pk,
        ).exists()

        mute_response = client.post(mute_url, payload, HTTP_HX_REQUEST="true")

        assert mute_response.status_code == 200
        assert mute_response["HX-Trigger"] == "muteChanged"
        assert "Unmute" in mute_response.content.decode()
        assert Mute.objects.filter(
            user=viewer,
            content_type=thread_content_type,
            object_id=thread.pk,
        ).exists()

        page = client.get(_thread_url(category, thread))

        assert page.status_code == 200
        assert page.context["is_subscribed"] is True
        assert page.context["is_muted"] is True
        content = page.content.decode()
        assert "Unsubscribe" in content
        assert "Unmute" in content
        assert "Existing reply body" in content

        unsubscribe_response = client.post(
            subscribe_url, payload, HTTP_HX_REQUEST="true"
        )
        unmute_response = client.post(mute_url, payload, HTTP_HX_REQUEST="true")

        assert "Subscribe" in unsubscribe_response.content.decode()
        assert "Mute" in unmute_response.content.decode()
        assert not Subscription.objects.filter(
            user=viewer,
            content_type=thread_content_type,
            object_id=thread.pk,
        ).exists()
        assert not Mute.objects.filter(
            user=viewer,
            content_type=thread_content_type,
            object_id=thread.pk,
        ).exists()
