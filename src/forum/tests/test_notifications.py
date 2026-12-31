"""Notification hook tests for forum replies and thread creation."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from dashboard import notifications as notification_service
from dashboard.models import Notification
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from django.urls import reverse
from forum.models import ForumCategory, Like, Post, Thread
from forum.tests.test_forum import FakeRedis
from forum.utils import create_reply
from graph.models import Block

User = get_user_model()


@pytest.fixture(autouse=True)
def _patch_redis():
    fake = FakeRedis()
    with (
        patch("forum.views._redis", fake),
        patch("forum.templatetags.forum_likes._redis", fake),
    ):
        yield fake


@pytest.fixture
def category(db) -> ForumCategory:
    return ForumCategory.objects.create(
        name="Technology", slug="technology", description="Tech talk"
    )


def _make_user(username: str) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


def _client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _make_thread(author: User, category: ForumCategory) -> tuple[Thread, Post]:
    thread = Thread.objects.create(
        title="Thread title",
        author=author,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )
    op = Post.objects.create(thread=thread, author=author, content="<p>Original</p>")
    return thread, op


def _make_profile_thread(thread_author: User, owner: User) -> tuple[Thread, Post]:
    thread = Thread.objects.create(
        title="Profile thread",
        author=thread_author,
        content_type=ContentType.objects.get_for_model(User),
        object_id=owner.pk,
    )
    op = Post.objects.create(
        thread=thread, author=thread_author, content="<p>Profile post</p>"
    )
    return thread, op


def _reply_url(category: ForumCategory, thread: Thread) -> str:
    return reverse("thread_detail", args=[category.slug, thread.pk])


@pytest.mark.django_db
def test_forum_reply_notifies_thread_author_once(category):
    author = _make_user("author")
    replier = _make_user("replier")
    thread, _op = _make_thread(author, category)

    response = _client_for(replier).post(
        _reply_url(category, thread), {"content": "<p>New reply</p>"}
    )

    assert response.status_code == 200
    reply = Post.objects.get(thread=thread, author=replier)
    notification = Notification.objects.get()
    assert notification.recipient_id == author.pk
    assert notification.actor_id == replier.pk
    assert notification.verb == Notification.Verb.REPLY
    assert notification.content_type == ContentType.objects.get_for_model(Post)
    assert notification.object_id == reply.pk
    assert notification.target == reply
    assert notification.data == {}
    assert Notification.objects.count() == 1


@pytest.mark.django_db
def test_forum_thread_creation_does_not_notify_self(category):
    author = _make_user("author")

    response = _client_for(author).post(
        reverse("create_thread", args=[category.slug]),
        {"title": "Brand new", "content": "<p>Opening post</p>"},
    )

    assert response.status_code == 200
    assert Thread.objects.count() == 1
    assert Post.objects.count() == 1
    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_self_reply_does_not_notify_thread_author(category):
    author = _make_user("author")
    thread, op = _make_thread(author, category)

    response = _client_for(author).post(
        _reply_url(category, thread), {"content": "<p>Self reply</p>"}
    )

    assert response.status_code == 200
    assert Post.objects.filter(thread=thread).count() == 2
    assert not Notification.objects.filter(recipient=author, object_id=op.pk).exists()
    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_reply_to_profile_space_thread_notifies_thread_author():
    owner = _make_user("profile_owner")
    thread_author = _make_user("thread_author")
    replier = _make_user("replier")
    thread, _op = _make_profile_thread(thread_author, owner)

    reply = create_reply(thread, replier, "<p>Profile reply</p>")

    notification = Notification.objects.get()
    assert notification.recipient_id == thread_author.pk
    assert notification.actor_id == replier.pk
    assert notification.verb == Notification.Verb.REPLY
    assert notification.content_type == ContentType.objects.get_for_model(Post)
    assert notification.object_id == reply.pk
    assert notification.data == {}
    assert not Notification.objects.filter(recipient=owner).exists()


@pytest.mark.django_db
def test_blocked_replier_creates_no_notification(category):
    author = _make_user("author")
    replier = _make_user("replier")
    thread, _op = _make_thread(author, category)
    Block.objects.create(blocker=author, blocked=replier)

    response = _client_for(replier).post(
        _reply_url(category, thread), {"content": "<p>Blocked reply</p>"}
    )

    assert response.status_code == 404
    assert Post.objects.filter(thread=thread).count() == 1
    assert Notification.objects.count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("blocker_is_author", [True, False])
def test_reply_hook_suppresses_blocked_actor_in_either_direction(
    category, blocker_is_author
):
    author = _make_user("author")
    replier = _make_user("replier")
    thread, _op = _make_thread(author, category)
    blocker, blocked = (author, replier) if blocker_is_author else (replier, author)
    Block.objects.create(blocker=blocker, blocked=blocked)

    create_reply(thread, replier, "<p>Blocked hook</p>")

    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_reply_respects_in_app_reply_preference_toggle(category):
    author = _make_user("author")
    replier = _make_user("replier")
    thread, _op = _make_thread(author, category)
    preference = notification_service.get_or_create_preference(author)
    preference.in_app_replies = False
    preference.save(update_fields=["in_app_replies"])

    response = _client_for(replier).post(
        _reply_url(category, thread), {"content": "<p>Muted reply</p>"}
    )

    assert response.status_code == 200
    assert Post.objects.filter(thread=thread, author=replier).exists()
    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_liking_post_notifies_post_author(category):
    author = _make_user("author")
    liker = _make_user("liker")
    _thread, post = _make_thread(author, category)
    content_type = ContentType.objects.get_for_model(Post)

    response = _client_for(liker).post(
        reverse("toggle_like", args=[content_type.pk, post.pk])
    )

    assert response.status_code == 200
    notification = Notification.objects.get()
    assert notification.recipient_id == author.pk
    assert notification.actor_id == liker.pk
    assert notification.verb == Notification.Verb.LIKE
    assert notification.content_type == content_type
    assert notification.object_id == post.pk
    assert notification.data == {}


@pytest.mark.django_db
def test_self_like_creates_no_notification(category):
    author = _make_user("author")
    _thread, post = _make_thread(author, category)
    content_type = ContentType.objects.get_for_model(Post)

    response = _client_for(author).post(
        reverse("toggle_like", args=[content_type.pk, post.pk])
    )

    assert response.status_code == 200
    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_like_respects_in_app_like_preference_toggle(category):
    author = _make_user("author")
    liker = _make_user("liker")
    _thread, post = _make_thread(author, category)
    content_type = ContentType.objects.get_for_model(Post)
    preference = notification_service.get_or_create_preference(author)
    preference.in_app_likes = False
    preference.save(update_fields=["in_app_likes"])

    response = _client_for(liker).post(
        reverse("toggle_like", args=[content_type.pk, post.pk])
    )

    assert response.status_code == 200
    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_unlike_creates_no_notification(category):
    author = _make_user("author")
    liker = _make_user("liker")
    _thread, post = _make_thread(author, category)
    content_type = ContentType.objects.get_for_model(Post)
    Like.objects.create(user=liker, content_type=content_type, object_id=post.pk)

    response = _client_for(liker).post(
        reverse("toggle_like", args=[content_type.pk, post.pk])
    )

    assert response.status_code == 200
    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_relike_within_dedupe_window_does_not_duplicate_notification(category):
    author = _make_user("author")
    liker = _make_user("liker")
    _thread, post = _make_thread(author, category)
    content_type = ContentType.objects.get_for_model(Post)
    client = _client_for(liker)
    url = reverse("toggle_like", args=[content_type.pk, post.pk])

    assert client.post(url).status_code == 200
    assert Notification.objects.count() == 1
    assert client.post(url).status_code == 200
    assert Notification.objects.count() == 1
    assert client.post(url).status_code == 200
    assert Notification.objects.count() == 1


@pytest.mark.django_db
def test_liking_thread_notifies_thread_author(category):
    author = _make_user("author")
    liker = _make_user("liker")
    thread, _post = _make_thread(author, category)
    content_type = ContentType.objects.get_for_model(Thread)

    response = _client_for(liker).post(
        reverse("toggle_like", args=[content_type.pk, thread.pk])
    )

    assert response.status_code == 200
    notification = Notification.objects.get()
    assert notification.recipient_id == author.pk
    assert notification.verb == Notification.Verb.LIKE
    assert notification.content_type == content_type
    assert notification.object_id == thread.pk


@pytest.mark.django_db
def test_blocked_like_creates_no_notification(category):
    author = _make_user("author")
    liker = _make_user("liker")
    _thread, post = _make_thread(author, category)
    content_type = ContentType.objects.get_for_model(Post)
    Block.objects.create(blocker=author, blocked=liker)

    response = _client_for(liker).post(
        reverse("toggle_like", args=[content_type.pk, post.pk])
    )

    assert response.status_code == 403
    assert Notification.objects.count() == 0
