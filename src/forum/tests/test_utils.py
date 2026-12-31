"""Tests for forum.utils thread helpers."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from dashboard.models import Notification
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from forum.utils import (
    create_thread_for_parent,
    get_recent_activity_for_user,
    get_recent_forums_for_user,
    get_threads_for_parent,
    prefetch_thread_posts,
)
from graph.models import Block, Relationship, Status, Tier
from identity.models import User, UserPrivacySettings


def _make_user(username: str, **extra: Any) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
        **extra,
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


@pytest.mark.django_db
class TestGetRecentActivityForUser:
    def test_missing_category_is_cached_across_posts(self):
        user = _make_user("poster")
        viewer = _make_user("viewer")
        category = ForumCategory.objects.create(name="Tech", slug="tech")
        first = _thread(user, category, "First")
        second = _thread(user, category, "Second")
        _post(first, user, "first")
        _post(second, user, "second")
        category.delete()

        with CaptureQueriesContext(connection) as queries:
            get_recent_activity_for_user(viewer, user)

        category_queries = [
            query
            for query in queries.captured_queries
            if '"forum_forumcategory"' in query["sql"]
        ]
        assert len(category_queries) == 1

    def test_hidden_opening_post_does_not_define_visible_thread_start(self):
        user = _make_user("poster")
        viewer = _make_user("viewer")
        category = ForumCategory.objects.create(name="Tech", slug="tech")
        thread = _thread(user, category, "Topic")
        _post(thread, user, "hidden opening", is_hidden=True)
        _post(thread, user, "visible reply")

        results = get_recent_activity_for_user(viewer, user)

        assert len(results) == 1
        assert results[0]["kind"] == "thread_start"
        assert results[0]["thread_start"] is True

    def test_activity_kinds_contexts_and_urls(self):
        user = _make_user("poster")
        viewer = _make_user("viewer")
        category = ForumCategory.objects.create(name="Tech", slug="tech")
        now = timezone.now()

        forum_thread = _thread(user, category, "Forum topic")
        _post(
            forum_thread,
            user,
            "<p>Opening forum post</p>",
            created_at=now - timedelta(minutes=2),
        )
        _post(
            forum_thread,
            user,
            "<p>Forum reply</p>",
            created_at=now - timedelta(minutes=1),
        )
        profile_thread = _thread(user, user, "Profile post title")
        _post(profile_thread, user, "<p>Profile post body</p>", created_at=now)

        results = get_recent_activity_for_user(viewer, user)

        assert [item["kind"] for item in results] == ["post", "reply", "thread_start"]
        assert [item["action_label"] for item in results] == [
            "Posted",
            "Replied",
            "Started a thread",
        ]
        profile_item, reply_item, thread_start_item = results

        assert profile_item["thread_start"] is True
        assert profile_item["context"] == "profile"
        assert profile_item["context_label"] == f"{user.username}'s space"
        assert profile_item["url"] == reverse(
            "profile_thread_detail",
            kwargs={"username": user.username, "thread_pk": profile_thread.pk},
        )
        assert profile_item["title"] == "Profile post title"
        assert profile_item["snippet"] == "Profile post body"
        assert profile_item["thread"] == profile_thread

        assert reply_item["thread_start"] is False
        assert reply_item["context"] == "forum"
        assert reply_item["context_label"] == "Tech"
        assert reply_item["url"] == reverse(
            "thread_detail",
            kwargs={"slug": "tech", "thread_pk": forum_thread.pk},
        )
        assert reply_item["snippet"] == "Forum reply"

        assert thread_start_item["thread_start"] is True
        assert thread_start_item["context"] == "forum"
        assert thread_start_item["title"] == "Forum topic"

    def test_limit_and_recency_order(self):
        user = _make_user("poster")
        viewer = _make_user("viewer")
        category = ForumCategory.objects.create(name="Tech", slug="tech")
        now = timezone.now()
        for index in range(3):
            thread = _thread(user, category, f"Topic {index}")
            _post(
                thread,
                user,
                f"<p>Body {index}</p>",
                created_at=now - timedelta(minutes=10 - index),
            )

        results = get_recent_activity_for_user(viewer, user, limit=2)

        assert [item["title"] for item in results] == ["Topic 2", "Topic 1"]

    def test_hidden_posts_filtered_for_visitors_but_shown_to_owner_and_staff(self):
        user = _make_user("poster")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        category = ForumCategory.objects.create(name="Tech", slug="tech")
        now = timezone.now()
        thread = _thread(user, category, "Topic")
        _post(thread, user, "<p>visible</p>", created_at=now - timedelta(minutes=2))
        _post(
            thread,
            user,
            "<p>hidden</p>",
            created_at=now - timedelta(minutes=1),
            is_hidden=True,
        )

        viewer_results = get_recent_activity_for_user(viewer, user)
        owner_results = get_recent_activity_for_user(user, user)
        staff_results = get_recent_activity_for_user(staff, user)

        assert [item["snippet"] for item in viewer_results] == ["visible"]
        assert [item["snippet"] for item in owner_results] == ["hidden", "visible"]
        assert [item["snippet"] for item in staff_results] == ["hidden", "visible"]

    def test_hidden_threads_filtered_by_visibility_rules(self):
        user = _make_user("poster")
        viewer = _make_user("viewer")
        category = ForumCategory.objects.create(name="Tech", slug="tech")
        now = timezone.now()
        forum_thread = _thread(user, category, "Hidden forum thread")
        _post(forum_thread, user, "<p>forum hidden body</p>", created_at=now)
        Thread.objects.filter(pk=forum_thread.pk).update(is_hidden=True)
        profile_thread = _thread(user, user, "Hidden profile thread")
        _post(profile_thread, user, "<p>profile hidden body</p>", created_at=now)
        Thread.objects.filter(pk=profile_thread.pk).update(is_hidden=True)

        viewer_results = get_recent_activity_for_user(viewer, user)
        owner_results = get_recent_activity_for_user(user, user)

        assert viewer_results == []
        assert [item["title"] for item in owner_results] == ["Hidden profile thread"]

    def test_activity_excludes_blocked_thread_authors(self):
        user = _make_user("poster")
        viewer = _make_user("viewer")
        blocked_author = _make_user("blocked")
        category = ForumCategory.objects.create(name="Tech", slug="tech")
        now = timezone.now()
        visible_thread = _thread(user, category, "Visible topic")
        _post(visible_thread, user, "<p>visible</p>", created_at=now)
        blocked_thread = _thread(blocked_author, category, "Blocked topic")
        _post(
            blocked_thread,
            blocked_author,
            "<p>blocked op</p>",
            created_at=now - timedelta(minutes=2),
        )
        _post(
            blocked_thread,
            user,
            "<p>reply in blocked topic</p>",
            created_at=now - timedelta(minutes=1),
        )

        before_block = get_recent_activity_for_user(viewer, user)
        Block.objects.create(blocker=viewer, blocked=blocked_author)
        after_block = get_recent_activity_for_user(viewer, user)

        assert [item["title"] for item in before_block] == [
            "Visible topic",
            "Blocked topic",
        ]
        assert [item["title"] for item in after_block] == ["Visible topic"]

    def test_profile_space_threads_require_profile_posts_visibility(self):
        user = _make_user("poster")
        viewer = _make_user("viewer")
        mutual = _make_user("mutual")
        now = timezone.now()
        profile_thread = _thread(user, user, "Profile post")
        _post(profile_thread, user, "<p>profile body</p>", created_at=now)
        UserPrivacySettings.objects.filter(user=user).update(
            profile_posts_visibility=UserPrivacySettings.Visibility.MUTUALS
        )
        Relationship.objects.create(
            from_user=user,
            to_user=mutual,
            requested_by=user,
            tier=Tier.MUTUAL,
            status=Status.ACTIVE,
            accepted_at=now,
        )

        assert get_recent_activity_for_user(viewer, user) == []
        assert [
            item["title"] for item in get_recent_activity_for_user(mutual, user)
        ] == ["Profile post"]
