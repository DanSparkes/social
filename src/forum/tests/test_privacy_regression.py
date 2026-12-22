from __future__ import annotations

import logging
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from forum.models import ForumCategory, Post, Thread
from forum.tests.test_forum import FakeRedis
from identity.models import UserPrivacySettings

User = get_user_model()
ReplyChoice = UserPrivacySettings.ReplyChoice


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def fake_redis():
    return FakeRedis()


@pytest.fixture(autouse=True)
def _patch_redis(fake_redis):
    with (
        patch("forum.views._redis", fake_redis),
        patch("forum.templatetags.forum_likes._redis", fake_redis),
    ):
        yield fake_redis


@pytest.fixture
def category(db):
    return ForumCategory.objects.create(
        name="Technology", slug="technology", description="Tech talk"
    )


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


def _set_privacy(user: Any, **fields: Any) -> None:
    UserPrivacySettings.objects.filter(user=user).update(**fields)
    user.refresh_from_db()


def _make_thread(author: Any, category: ForumCategory) -> tuple[Thread, Post]:
    content_type = ContentType.objects.get_for_model(ForumCategory)
    thread = Thread.objects.create(
        title="Test thread",
        author=author,
        content_type=content_type,
        object_id=category.pk,
    )
    op = Post.objects.create(thread=thread, author=author, content="<p>Original</p>")
    return thread, op


def _thread_url(category: ForumCategory, thread: Thread) -> str:
    return reverse("thread_detail", args=[category.slug, thread.pk])


def _post_reply(client: Client, category: ForumCategory, thread: Thread):
    return client.post(
        _thread_url(category, thread),
        {"content": "<p>Reply</p>"},
    )


@pytest.mark.django_db
class TestReplyMissingSettingsRegression:
    def test_reply_denied_when_author_settings_missing_at_view_level(self, category):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread, _ = _make_thread(author, category)
        UserPrivacySettings.objects.filter(user=author).delete()
        client = _client_for(viewer)

        detail = client.get(_thread_url(category, thread))

        assert detail.status_code == 200
        assert detail.context["can_reply"] is False
        assert 'id="reply-form"' not in detail.content.decode()

        before = Post.objects.filter(thread=thread).count()
        response = _post_reply(client, category, thread)

        assert response.status_code == 403
        assert Post.objects.filter(thread=thread).count() == before
        assert not Post.objects.filter(content="<p>Reply</p>").exists()

    def test_like_allowed_when_author_settings_missing(self, category, fake_redis):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _, post = _make_thread(author, category)
        UserPrivacySettings.objects.filter(user=author).delete()
        content_type = ContentType.objects.get_for_model(Post)

        response = _client_for(viewer).post(
            reverse("toggle_like", args=[content_type.pk, post.pk])
        )

        assert response.status_code == 200
        like_key = f"likes:{content_type.pk}:{post.pk}"
        assert fake_redis.sismember(like_key, str(viewer.pk))

    def test_denied_reply_emits_denial_log_and_counter(self, category, caplog):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _set_privacy(author, who_can_reply_to_my_threads=ReplyChoice.MUTUALS)
        thread, _ = _make_thread(author, category)

        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            response = _post_reply(_client_for(viewer), category, thread)

        assert response.status_code == 403
        denied = [
            record
            for record in caplog.records
            if record.name == "graph.permissions"
            and record.getMessage() == "permissions.denied"
        ]
        assert any(
            getattr(record, "action", None) == "reply_to_thread"
            and getattr(record, "reason_code", None) == "tier_insufficient"
            for record in denied
        )
        assert cache.get("permissions:denied:tier_insufficient") == 1
        assert cache.get("permissions:denied:reply_to_thread:tier_insufficient") == 1
