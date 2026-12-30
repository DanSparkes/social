"""Tests for forum.utils thread helpers."""

from __future__ import annotations

from datetime import timedelta

import pytest
from dashboard.models import Notification
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from forum.utils import (
    create_thread_for_parent,
    get_recent_forums_for_user,
    get_threads_for_parent,
    prefetch_thread_posts,
)
from identity.models import User


def _make_user(username: str) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


@pytest.fixture
def category(db) -> ForumCategory:
    return ForumCategory.objects.create(name="Tech", slug="tech")


def _thread(author: User, parent, title: str) -> Thread:
    return Thread.objects.create(
        title=title,
        author=author,
        content_type=ContentType.objects.get_for_model(parent),
        object_id=parent.pk,
    )


def _post(thread: Thread, author: User, content: str, **update) -> Post:
    post = Post.objects.create(thread=thread, author=author, content=content)
    if update:
        Post.objects.filter(pk=post.pk).update(**update)
        post.refresh_from_db()
    return post


@pytest.mark.django_db
class TestGetThreadsForParent:
    def test_filters_by_parent_and_loads_author(self, category):
        author = _make_user("author")
        other = _make_user("other")
        second_category = ForumCategory.objects.create(name="Gaming", slug="gaming")
        _thread(author, category, "in category")
        _thread(author, second_category, "in other category")
        _thread(author, other, "on other profile")
        Thread.objects.create(
            title="same id different content type",
            author=author,
            content_type=ContentType.objects.get_for_model(User),
            object_id=category.pk,
        )

        threads = list(
            get_threads_for_parent(
                ContentType.objects.get_for_model(ForumCategory), category.pk
            )
        )

        assert [t.title for t in threads] == ["in category"]
        assert threads[0].author.username == "author"

    def test_empty_parent(self, category):
        assert (
            list(
                get_threads_for_parent(
                    ContentType.objects.get_for_model(ForumCategory), category.pk
                )
            )
            == []
        )


@pytest.mark.django_db
class TestCreateThreadForParent:
    def test_creates_thread_and_opening_post(self, category):
        author = _make_user("author")

        thread, post = create_thread_for_parent(
            author,
            ContentType.objects.get_for_model(ForumCategory),
            category.pk,
            "New topic",
            "<p>Opening</p>",
        )

        assert Thread.objects.filter(pk=thread.pk).count() == 1
        assert Post.objects.filter(pk=post.pk, thread=thread, author=author).exists()
        assert post.content == "<p>Opening</p>"

    def test_category_parent_does_not_notify(self, category):
        author = _make_user("author")
        create_thread_for_parent(
            author,
            ContentType.objects.get_for_model(ForumCategory),
            category.pk,
            "New topic",
            "<p>Opening</p>",
        )
        assert Notification.objects.count() == 0

    def test_profile_parent_notifies_owner(self):
        owner = _make_user("owner")
        author = _make_user("author")

        thread, _post_ = create_thread_for_parent(
            author,
            ContentType.objects.get_for_model(User),
            owner.pk,
            "On your profile",
            "<p>Hi</p>",
        )

        notification = Notification.objects.get()
        assert notification.recipient_id == owner.pk
        assert notification.actor_id == author.pk
        assert notification.verb == Notification.Verb.PROFILE_POST
        assert notification.object_id == thread.pk

    def test_profile_parent_self_post_does_not_notify(self):
        owner = _make_user("owner")
        create_thread_for_parent(
            owner,
            ContentType.objects.get_for_model(User),
            owner.pk,
            "My own",
            "<p>Hi</p>",
        )
        assert Notification.objects.count() == 0

    def test_missing_owner_does_not_notify(self):
        author = _make_user("author")
        ghost = _make_user("ghost")
        pk = ghost.pk
        ghost.delete()

        thread, _post_ = create_thread_for_parent(
            author,
            ContentType.objects.get_for_model(User),
            pk,
            "Ghost profile",
            "<p>Hi</p>",
        )

        assert Thread.objects.filter(pk=thread.pk).exists()
        assert Notification.objects.count() == 0


@pytest.mark.django_db
class TestPrefetchThreadPosts:
    def test_posts_prefetched_in_created_order(self, category):
        author = _make_user("author")
        thread = _thread(author, category, "Topic")
        later = _post(
            thread, author, "later", created_at=timezone.now() + timedelta(minutes=1)
        )
        _post(
            thread, author, "earlier", created_at=timezone.now() - timedelta(minutes=1)
        )

        loaded = list(prefetch_thread_posts(Thread.objects.all()))

        assert [p.content for p in loaded[0].forum_posts.all()] == ["earlier", "later"]
        assert loaded[0].forum_posts.all()[0].author.username == "author"
        assert loaded[0].forum_posts.all()[1].pk == later.pk

    @pytest.mark.parametrize(
        ("include_hidden", "expected"),
        [(False, ["visible"]), (True, ["visible", "hidden"])],
    )
    def test_hidden_posts_filtered_by_option(
        self, category, include_hidden: bool, expected: list[str]
    ) -> None:
        author = _make_user("author")
        thread = _thread(author, category, "Topic")
        now = timezone.now()
        _post(thread, author, "visible", created_at=now - timedelta(minutes=1))
        _post(thread, author, "hidden", created_at=now, is_hidden=True)

        loaded = list(
            prefetch_thread_posts(Thread.objects.all(), include_hidden=include_hidden)
        )

        assert [p.content for p in loaded[0].forum_posts.all()] == expected


@pytest.mark.django_db
class TestGetRecentForumsForUser:
    def test_recent_first_dedup_and_limit(self):
        user = _make_user("poster")
        other = _make_user("other")
        cats = [
            ForumCategory.objects.create(name=f"C{i}", slug=f"c{i}") for i in range(3)
        ]
        now = timezone.now()
        for i, cat in enumerate(cats):
            thread = _thread(user, cat, f"T{i}")
            _post(thread, user, f"p{i}", created_at=now - timedelta(minutes=10 - i))
        # Older post in the newest category must not duplicate the category.
        _post(
            _thread(user, cats[2], "old"),
            user,
            "old",
            created_at=now - timedelta(hours=2),
        )
        # Another user's posts must not appear.
        _post(_thread(other, cats[0], "other"), other, "other", created_at=now)

        results = get_recent_forums_for_user(user, limit=2)

        assert [r["category"] for r in results] == [cats[2], cats[1]]
        assert results[0]["last_post"] == now - timedelta(minutes=8)

    def test_default_limit_is_five(self):
        user = _make_user("poster")
        now = timezone.now()
        cats = [
            ForumCategory.objects.create(name=f"Default {i}", slug=f"default-{i}")
            for i in range(6)
        ]
        for i, cat in enumerate(cats):
            thread = _thread(user, cat, f"T{i}")
            _post(thread, user, f"p{i}", created_at=now - timedelta(minutes=10 - i))

        results = get_recent_forums_for_user(user)

        assert [r["category"] for r in results] == list(reversed(cats[1:]))

    def test_no_forum_posts_returns_empty(self):
        user = _make_user("poster")
        assert get_recent_forums_for_user(user) == []

    def test_missing_category_skipped(self, category):
        user = _make_user("poster")
        thread = _thread(user, category, "Doomed")
        _post(thread, user, "gone soon")
        category.delete()

        assert get_recent_forums_for_user(user) == []

    def test_ignores_hidden_posts_and_hidden_threads(self):
        user = _make_user("poster")
        now = timezone.now()
        visible_cat = ForumCategory.objects.create(name="Visible", slug="visible")
        hidden_post_cat = ForumCategory.objects.create(
            name="Hidden post", slug="hidden-post"
        )
        hidden_thread_cat = ForumCategory.objects.create(
            name="Hidden thread", slug="hidden-thread"
        )
        visible_thread = _thread(user, visible_cat, "Visible")
        visible_post = _post(
            visible_thread, user, "visible", created_at=now - timedelta(minutes=3)
        )
        _post(visible_thread, user, "hidden reply", created_at=now, is_hidden=True)
        _post(
            _thread(user, hidden_post_cat, "Hidden post"),
            user,
            "hidden post",
            created_at=now,
            is_hidden=True,
        )
        hidden_thread = _thread(user, hidden_thread_cat, "Hidden thread")
        _post(hidden_thread, user, "hidden thread post", created_at=now)
        Thread.objects.filter(pk=hidden_thread.pk).update(is_hidden=True)

        results = get_recent_forums_for_user(user)

        assert [r["category"] for r in results] == [visible_cat]
        assert results[0]["last_post"] == visible_post.created_at


@pytest.mark.django_db
def test_reply_and_profile_thread_persist_when_notification_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dashboard import notifications
    from forum.utils import create_reply

    author = _make_user("author")
    owner = _make_user("owner")
    category = ForumCategory.objects.create(name="Tech", slug="tech")
    thread = _thread(owner, category, "Topic")

    def _boom(*args, **kwargs):
        raise RuntimeError("notification backend unavailable")

    monkeypatch.setattr(notifications, "notify", _boom)

    reply = create_reply(thread, author, "<p>Hello</p>")
    profile_thread, opening_post = create_thread_for_parent(
        author,
        ContentType.objects.get_for_model(User),
        owner.pk,
        "Profile topic",
        "<p>Hi</p>",
    )

    assert Post.objects.filter(pk=reply.pk).exists()
    assert Thread.objects.filter(pk=profile_thread.pk).exists()
    assert Post.objects.filter(pk=opening_post.pk).exists()
    assert Notification.objects.count() == 0
