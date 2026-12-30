from __future__ import annotations

import base64
import logging
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from dashboard import notifications, services
from dashboard.models import Mute, Notification, Subscription
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from graph.models import Block, Relationship, Status, Tier
from identity.models import User, UserPrivacySettings

Vis = UserPrivacySettings.Visibility


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


def _make_user(username: str, **extra: Any) -> User:
    return User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
        **extra,
    )


def _make_category(slug: str, name: str | None = None) -> ForumCategory:
    return ForumCategory.objects.create(
        name=name or slug.title(),
        slug=slug,
        description="",
    )


def _set_thread_time(thread: Thread, timestamp: datetime) -> None:
    Thread.objects.filter(pk=thread.pk).update(created_at=timestamp)
    thread.refresh_from_db()


def _set_post_time(post: Post, timestamp: datetime) -> None:
    Post.objects.filter(pk=post.pk).update(created_at=timestamp)
    post.refresh_from_db()


def _make_forum_thread(
    author: User,
    category: ForumCategory,
    *,
    title: str = "Forum thread",
    content: str = "<p>Initial post</p>",
    thread_time: datetime | None = None,
    initial_post_time: datetime | None = None,
) -> tuple[Thread, Post]:
    thread = Thread.objects.create(
        title=title,
        author=author,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )
    post = Post.objects.create(thread=thread, author=author, content=content)
    if thread_time is not None:
        _set_thread_time(thread, thread_time)
    if initial_post_time is not None:
        _set_post_time(post, initial_post_time)
    return thread, post


def _make_profile_thread(
    owner: User,
    *,
    author: User | None = None,
    title: str = "Profile thread",
    content: str = "<p>Profile initial post</p>",
    thread_time: datetime | None = None,
    initial_post_time: datetime | None = None,
) -> tuple[Thread, Post]:
    thread_author = author or owner
    thread = Thread.objects.create(
        title=title,
        author=thread_author,
        content_type=ContentType.objects.get_for_model(User),
        object_id=owner.pk,
    )
    post = Post.objects.create(thread=thread, author=thread_author, content=content)
    if thread_time is not None:
        _set_thread_time(thread, thread_time)
    if initial_post_time is not None:
        _set_post_time(post, initial_post_time)
    return thread, post


def _add_reply(
    thread: Thread,
    author: User,
    content: str,
    *,
    created_at: datetime | None = None,
) -> Post:
    post = Post.objects.create(thread=thread, author=author, content=content)
    if created_at is not None:
        _set_post_time(post, created_at)
    return post


def _subscribe(user: User, target: Any) -> Subscription:
    return Subscription.objects.create(
        user=user,
        content_type=ContentType.objects.get_for_model(target),
        object_id=target.pk,
    )


def _mute(user: User, target: Any, *, reason: str = "") -> Mute:
    return Mute.objects.create(
        user=user,
        content_type=ContentType.objects.get_for_model(target),
        object_id=target.pk,
        reason=reason,
    )


def _block(
    blocker: User, blocked: User, *, removed_at: datetime | None = None
) -> Block:
    return Block.objects.create(
        blocker=blocker,
        blocked=blocked,
        removed_at=removed_at,
        removed_by=blocker if removed_at is not None else None,
    )


def _set_privacy(user: User, **fields: Any) -> None:
    UserPrivacySettings.objects.update_or_create(user=user, defaults=fields)
    user.refresh_from_db()


def _relate(viewer: User, owner: User, tier: str) -> Relationship:
    return Relationship.objects.create(
        from_user=owner,
        to_user=viewer,
        requested_by=owner,
        tier=tier,
        status=Status.ACTIVE,
        accepted_at=timezone.now(),
    )


def _extra(record: logging.LogRecord, key: str) -> Any:
    return vars(record).get(key)


@pytest.mark.django_db
class TestToggleSubscription:
    def test_subscribe_and_unsubscribe_category(self) -> None:
        user = _make_user("viewer")
        category = _make_category("general")
        content_type = ContentType.objects.get_for_model(ForumCategory)

        assert services.is_subscribed(user, category) is False
        assert services.toggle_subscription(user, content_type.pk, category.pk) is True
        assert Subscription.objects.filter(
            user=user, content_type=content_type, object_id=category.pk
        ).exists()
        assert services.is_subscribed(user, category) is True

        assert services.toggle_subscription(user, content_type.pk, category.pk) is False
        assert not Subscription.objects.filter(
            user=user, content_type=content_type, object_id=category.pk
        ).exists()
        assert services.is_subscribed(user, category) is False

    @pytest.mark.parametrize("kind", ["user", "forum", "thread"])
    def test_toggle_roundtrip_for_each_target_kind(self, kind: str) -> None:
        user = _make_user("viewer")
        other = _make_user("other")
        if kind == "user":
            target: Any = other
        elif kind == "forum":
            target = _make_category("general")
        else:
            category = _make_category("general")
            target, _ = _make_forum_thread(other, category)
        content_type = ContentType.objects.get_for_model(target)

        assert services.toggle_subscription(user, content_type.pk, target.pk) is True
        assert services.is_subscribed(user, target) is True
        assert services.toggle_subscription(user, content_type.pk, target.pk) is False
        assert services.is_subscribed(user, target) is False

    def test_multiple_users_are_independent(self) -> None:
        first = _make_user("first")
        second = _make_user("second")
        category = _make_category("general")
        content_type = ContentType.objects.get_for_model(ForumCategory)

        assert services.toggle_subscription(first, content_type.pk, category.pk) is True
        assert services.is_subscribed(first, category) is True
        assert services.is_subscribed(second, category) is False

        assert (
            services.toggle_subscription(second, content_type.pk, category.pk) is True
        )
        assert (
            services.toggle_subscription(first, content_type.pk, category.pk) is False
        )
        assert services.is_subscribed(first, category) is False
        assert services.is_subscribed(second, category) is True
        assert (
            Subscription.objects.filter(
                content_type=content_type, object_id=category.pk
            ).count()
            == 1
        )

    def test_numeric_string_ids_are_coerced(self) -> None:
        user = _make_user("viewer")
        category = _make_category("general")
        content_type = ContentType.objects.get_for_model(ForumCategory)

        assert (
            services.toggle_subscription(user, str(content_type.pk), str(category.pk))
            is True
        )
        assert services.is_subscribed(user, category) is True

    def test_is_subscribed_false_for_none_or_unsaved(self) -> None:
        user = _make_user("viewer")

        assert services.is_subscribed(user, None) is False
        assert (
            services.is_subscribed(user, ForumCategory(name="Unsaved", slug="unsaved"))
            is False
        )

    @pytest.mark.parametrize(
        ("content_type_id", "object_id"),
        [
            (None, 1),
            ("not-an-int", 1),
            (True, 1),
            (1.5, 1),
            (999999, 1),
            (None, None),
        ],
    )
    def test_invalid_ids_raise_value_error(
        self, content_type_id: Any, object_id: Any
    ) -> None:
        user = _make_user("viewer")

        with pytest.raises(ValueError):
            services.toggle_subscription(user, content_type_id, object_id)
        assert Subscription.objects.count() == 0

    def test_disallowed_and_missing_targets_raise_without_rows(self) -> None:
        user = _make_user("viewer")
        category = _make_category("general")
        thread, _ = _make_forum_thread(user, category)
        post = Post.objects.create(thread=thread, author=user, content="hello")
        post_ct = ContentType.objects.get_for_model(Post)
        category_ct = ContentType.objects.get_for_model(ForumCategory)

        with pytest.raises(ValueError):
            services.toggle_subscription(user, post_ct.pk, post.pk)
        with pytest.raises(ValueError):
            services.toggle_subscription(user, category_ct.pk, 999999)
        with pytest.raises(ValueError):
            services.toggle_subscription(user, category_ct.pk, None)
        assert Subscription.objects.count() == 0

    def test_concurrent_subscribe_race_returns_active(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        user = _make_user("viewer")
        category = _make_category("general")
        content_type = ContentType.objects.get_for_model(ForumCategory)
        Subscription.objects.create(
            user=user, content_type=content_type, object_id=category.pk
        )

        def _noop_delete(_self: object) -> tuple[int, dict[str, int]]:
            return (0, {})

        monkeypatch.setattr("django.db.models.query.QuerySet.delete", _noop_delete)
        with caplog.at_level(logging.INFO, logger="dashboard.services"):
            assert (
                services.toggle_subscription(user, content_type.pk, category.pk) is True
            )

        assert Subscription.objects.filter(
            user=user, content_type=content_type, object_id=category.pk
        ).exists()
        race_records = [
            record
            for record in caplog.records
            if record.getMessage() == "dashboard.toggle.race_resolved"
        ]
        assert len(race_records) == 1
        assert _extra(race_records[0], "user_id") == user.pk
        assert _extra(race_records[0], "content_type") == "forum.forumcategory"
        assert _extra(race_records[0], "content_type_id") == content_type.pk
        assert _extra(race_records[0], "object_id") == category.pk
        assert _extra(race_records[0], "model") == "Subscription"


@pytest.mark.django_db
class TestToggleMute:
    def test_toggle_persists_reason_and_state(self) -> None:
        user = _make_user("viewer")
        category = _make_category("general")
        content_type = ContentType.objects.get_for_model(ForumCategory)

        assert services.is_muted(user, category) is False
        assert (
            services.toggle_mute(user, content_type.pk, category.pk, reason="Too noisy")
            is True
        )
        mute = Mute.objects.get(
            user=user, content_type=content_type, object_id=category.pk
        )
        assert mute.reason == "Too noisy"
        assert services.is_muted(user, category) is True

        assert services.toggle_mute(user, content_type.pk, category.pk) is False
        assert not Mute.objects.filter(
            user=user, content_type=content_type, object_id=category.pk
        ).exists()
        assert services.is_muted(user, category) is False

    def test_concurrent_mute_race_returns_active(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        user = _make_user("viewer")
        category = _make_category("general")
        content_type = ContentType.objects.get_for_model(ForumCategory)
        Mute.objects.create(
            user=user,
            content_type=content_type,
            object_id=category.pk,
            reason="original",
        )

        def _noop_delete(_self: object) -> tuple[int, dict[str, int]]:
            return (0, {})

        monkeypatch.setattr("django.db.models.query.QuerySet.delete", _noop_delete)
        with caplog.at_level(logging.INFO, logger="dashboard.services"):
            assert (
                services.toggle_mute(
                    user, content_type.pk, category.pk, reason="concurrent"
                )
                is True
            )

        mute = Mute.objects.get(
            user=user, content_type=content_type, object_id=category.pk
        )
        assert mute.reason == "original"
        race_records = [
            record
            for record in caplog.records
            if record.getMessage() == "dashboard.toggle.race_resolved"
        ]
        assert len(race_records) == 1
        assert _extra(race_records[0], "user_id") == user.pk
        assert _extra(race_records[0], "model") == "Mute"

    def test_default_reason_is_blank(self) -> None:
        user = _make_user("viewer")
        category = _make_category("general")
        content_type = ContentType.objects.get_for_model(ForumCategory)

        assert services.toggle_mute(user, content_type.pk, category.pk) is True
        mute = Mute.objects.get(
            user=user, content_type=content_type, object_id=category.pk
        )
        assert mute.reason == ""

    def test_reason_length_boundary(self) -> None:
        user = _make_user("viewer")
        category = _make_category("general")
        content_type = ContentType.objects.get_for_model(ForumCategory)

        with pytest.raises(ValueError):
            services.toggle_mute(user, content_type.pk, category.pk, reason="x" * 201)
        assert Mute.objects.count() == 0

        assert (
            services.toggle_mute(user, content_type.pk, category.pk, reason="x" * 200)
            is True
        )
        assert services.is_muted(user, category) is True

    @pytest.mark.parametrize(
        ("content_type_id", "object_id"),
        [
            (None, 1),
            ("not-an-int", 1),
            (1.5, 1),
            (True, 1),
            (999999, 1),
        ],
    )
    def test_invalid_content_type_or_missing_ids_raise(
        self, content_type_id: Any, object_id: Any
    ) -> None:
        user = _make_user("viewer")

        with pytest.raises(ValueError):
            services.toggle_mute(user, content_type_id, object_id)
        assert Mute.objects.count() == 0

    @pytest.mark.parametrize(
        "case",
        [
            "missing_none",
            "missing_string",
            "zero",
            "nonexistent",
            "disallowed_post",
        ],
    )
    def test_invalid_object_targets_raise_and_create_no_rows(self, case: str) -> None:
        user = _make_user("viewer")
        category = _make_category("general")
        thread, _ = _make_forum_thread(user, category)
        post = Post.objects.create(thread=thread, author=user, content="hello")
        category_ct = ContentType.objects.get_for_model(ForumCategory)
        post_ct = ContentType.objects.get_for_model(Post)
        content_type_id, object_id = {
            "missing_none": (category_ct.pk, None),
            "missing_string": (category_ct.pk, "not-an-int"),
            "zero": (category_ct.pk, 0),
            "nonexistent": (category_ct.pk, 999999),
            "disallowed_post": (post_ct.pk, post.pk),
        }[case]

        with pytest.raises(ValueError):
            services.toggle_mute(user, content_type_id, object_id)
        assert Mute.objects.count() == 0

    def test_is_muted_false_for_none_or_unsaved(self) -> None:
        user = _make_user("viewer")

        assert services.is_muted(user, None) is False
        assert (
            services.is_muted(user, ForumCategory(name="Unsaved", slug="unsaved"))
            is False
        )


@pytest.mark.django_db
class TestFeedComposition:
    def test_feed_includes_all_subscribed_sources_only(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        other_actor = _make_user("other")
        profile_owner = _make_user("profile_owner")
        unsubscribed_owner = _make_user("unsubscribed_owner")
        category = _make_category("general")
        other_category = _make_category("other")
        base = timezone.now() - timedelta(days=1)

        forum_thread, _ = _make_forum_thread(
            actor,
            category,
            title="<b>Forum topic</b>",
            thread_time=base + timedelta(minutes=1),
            initial_post_time=base,
        )
        _subscribe(viewer, category)
        unsubscribed_forum_thread, _ = _make_forum_thread(
            other_actor,
            other_category,
            title="Unsubscribed forum topic",
            thread_time=base + timedelta(minutes=2),
            initial_post_time=base,
        )
        subscribed_thread, _ = _make_forum_thread(
            other_actor,
            other_category,
            title="Subscribed thread",
            thread_time=base + timedelta(minutes=3),
            initial_post_time=base,
        )
        _subscribe(viewer, subscribed_thread)
        thread_reply = _add_reply(
            subscribed_thread,
            actor,
            "<p>Thread reply <strong>body</strong></p>",
            created_at=base + timedelta(minutes=4),
        )
        _add_reply(
            unsubscribed_forum_thread,
            actor,
            "Hidden reply",
            created_at=base + timedelta(minutes=5),
        )

        profile_thread, _ = _make_profile_thread(
            profile_owner,
            author=actor,
            title="Profile topic",
            content="<p>Initial profile post</p>",
            thread_time=base + timedelta(minutes=6),
            initial_post_time=base,
        )
        _subscribe(viewer, profile_owner)
        profile_reply = _add_reply(
            profile_thread,
            other_actor,
            "<p>Profile reply <em>body</em></p>",
            created_at=base + timedelta(minutes=7),
        )
        _make_profile_thread(
            unsubscribed_owner,
            author=actor,
            title="Unsubscribed profile topic",
            thread_time=base + timedelta(minutes=8),
            initial_post_time=base,
        )

        page = services.get_feed_for_user(viewer)
        by_key = {item.event_key: item for item in page.items}

        assert set(by_key) == {
            f"thread:{forum_thread.pk}",
            f"thread:{profile_thread.pk}",
            f"post:{thread_reply.pk}",
            f"post:{profile_reply.pk}",
        }

        forum_item = by_key[f"thread:{forum_thread.pk}"]
        assert forum_item.type == "forum_thread"
        assert forum_item.actor == actor
        assert forum_item.target == forum_thread
        assert forum_item.snippet == "Forum topic"
        assert forum_item.timestamp == forum_thread.created_at
        assert forum_item.url == reverse(
            "thread_detail", args=[category.slug, forum_thread.pk]
        )

        thread_reply_item = by_key[f"post:{thread_reply.pk}"]
        assert thread_reply_item.type == "thread_post"
        assert thread_reply_item.actor == actor
        assert thread_reply_item.target == subscribed_thread
        assert thread_reply_item.snippet == "Thread reply body"
        assert thread_reply_item.timestamp == thread_reply.created_at
        assert thread_reply_item.url == reverse(
            "thread_detail", args=[other_category.slug, subscribed_thread.pk]
        )

        profile_thread_item = by_key[f"thread:{profile_thread.pk}"]
        assert profile_thread_item.type == "profile_thread"
        assert profile_thread_item.actor == actor
        assert profile_thread_item.target == profile_thread
        assert profile_thread_item.snippet == "Profile topic"
        assert profile_thread_item.timestamp == profile_thread.created_at
        assert profile_thread_item.url == reverse(
            "profile", args=[profile_owner.username]
        )

        profile_reply_item = by_key[f"post:{profile_reply.pk}"]
        assert profile_reply_item.type == "profile_post"
        assert profile_reply_item.actor == other_actor
        assert profile_reply_item.target == profile_thread
        assert profile_reply_item.snippet == "Profile reply body"
        assert profile_reply_item.timestamp == profile_reply.created_at
        assert profile_reply_item.url == reverse(
            "profile", args=[profile_owner.username]
        )

    def test_subscribed_profile_thread_reply_uses_thread_post_type(self) -> None:
        viewer = _make_user("viewer")
        owner = _make_user("owner")
        author = _make_user("author")
        now = timezone.now()
        profile_thread, _ = _make_profile_thread(
            owner,
            author=author,
            title="Profile thread",
            initial_post_time=now - timedelta(hours=2),
        )
        _subscribe(viewer, profile_thread)
        reply = _add_reply(
            profile_thread,
            author,
            "<p>Profile-space reply</p>",
            created_at=now - timedelta(hours=1),
        )

        page = services.get_feed_for_user(viewer)

        assert len(page.items) == 1
        item = page.items[0]
        assert item.type == "thread_post"
        assert item.target == profile_thread
        assert item.event_key == f"post:{reply.pk}"
        assert item.url == reverse("profile", args=[owner.username])

    def test_snippet_strips_html_collapses_whitespace_and_truncates(self) -> None:
        viewer = _make_user("viewer")
        author = _make_user("author")
        category = _make_category("general")
        forum_category = _make_category("forum")
        _subscribe(viewer, category)
        _subscribe(viewer, forum_category)
        thread, _ = _make_forum_thread(author, category, title="Short title")
        _subscribe(viewer, thread)
        long_text = "<p>Hello     <strong>world</strong> " + "x" * 300 + "</p>"
        _add_reply(thread, author, long_text)
        long_title = "T" * 250
        _make_forum_thread(author, forum_category, title=long_title)

        page = services.get_feed_for_user(viewer)
        reply_item = next(
            item for item in page.items if item.event_key.startswith("post:")
        )
        title_item = next(item for item in page.items if item.type == "forum_thread")

        assert "<" not in reply_item.snippet
        assert ">" not in reply_item.snippet
        assert reply_item.snippet.startswith("Hello world ")
        assert len(reply_item.snippet) == services.SNIPPET_MAX_LENGTH
        assert len(title_item.snippet) == services.SNIPPET_MAX_LENGTH
        assert "<" not in title_item.snippet


@pytest.mark.django_db
class TestFeedOrdering:
    def test_events_ordered_newest_first_across_sources(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        owner = _make_user("owner")
        category = _make_category("general")
        base = timezone.now() - timedelta(days=1)
        _subscribe(viewer, category)
        _subscribe(viewer, owner)

        oldest_thread, _ = _make_forum_thread(
            actor,
            category,
            title="Oldest",
            thread_time=base + timedelta(minutes=1),
            initial_post_time=base,
        )
        second_thread, _ = _make_profile_thread(
            owner,
            author=actor,
            title="Second",
            thread_time=base + timedelta(minutes=2),
            initial_post_time=base,
        )
        third_thread, _ = _make_profile_thread(
            owner,
            author=actor,
            title="Third",
            thread_time=base + timedelta(minutes=3),
            initial_post_time=base,
        )
        reply = _add_reply(
            second_thread,
            actor,
            "Newest reply",
            created_at=base + timedelta(minutes=4),
        )

        page = services.get_feed_for_user(viewer)

        assert [item.event_key for item in page.items] == [
            f"post:{reply.pk}",
            f"thread:{third_thread.pk}",
            f"thread:{second_thread.pk}",
            f"thread:{oldest_thread.pk}",
        ]
        timestamps = [item.timestamp for item in page.items]
        assert timestamps == sorted(timestamps, reverse=True)

    def test_equal_timestamps_are_ordered_by_event_key_descending(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        category = _make_category("general")
        _subscribe(viewer, category)
        same_time = timezone.now() - timedelta(hours=1)

        first, _ = _make_forum_thread(
            actor, category, title="First", thread_time=same_time
        )
        second, _ = _make_forum_thread(
            actor, category, title="Second", thread_time=same_time
        )

        page = services.get_feed_for_user(viewer)

        expected = sorted([f"thread:{first.pk}", f"thread:{second.pk}"], reverse=True)
        assert [item.event_key for item in page.items] == expected


@pytest.mark.django_db
class TestMutePrecedence:
    def test_muted_forum_hides_threads_and_subscribed_thread_replies(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        category = _make_category("general")
        _subscribe(viewer, category)
        _make_forum_thread(actor, category, title="Forum thread")
        subscribed_thread, _ = _make_forum_thread(
            actor, category, title="Subscribed thread"
        )
        _subscribe(viewer, subscribed_thread)
        _add_reply(subscribed_thread, actor, "<p>Reply in muted forum</p>")
        _mute(viewer, category)

        page = services.get_feed_for_user(viewer)

        assert page.items == []

    def test_muted_thread_hides_replies_and_thread_creation(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        category = _make_category("general")
        _subscribe(viewer, category)
        thread, _ = _make_forum_thread(actor, category, title="Muted thread")
        _subscribe(viewer, thread)
        _add_reply(thread, actor, "Reply in muted thread")
        _mute(viewer, thread)

        page = services.get_feed_for_user(viewer)

        assert page.items == []

    def test_muted_user_hides_profile_space(self) -> None:
        viewer = _make_user("viewer")
        owner = _make_user("owner")
        author = _make_user("author")
        _subscribe(viewer, owner)
        thread, _ = _make_profile_thread(owner, author=author, title="Profile thread")
        _add_reply(thread, author, "Profile reply")
        _mute(viewer, owner)

        page = services.get_feed_for_user(viewer)

        assert page.items == []

    def test_muted_actor_hides_their_forum_threads_and_replies(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        other = _make_user("other")
        category = _make_category("general")
        reply_category = _make_category("replies")
        _subscribe(viewer, category)
        _make_forum_thread(actor, category, title="Actor thread")
        subscribed_thread, _ = _make_forum_thread(
            other, reply_category, title="Other thread"
        )
        _subscribe(viewer, subscribed_thread)
        _add_reply(subscribed_thread, actor, "Actor reply")
        _mute(viewer, actor)

        page = services.get_feed_for_user(viewer)

        assert page.items == []

    def test_muting_self_does_not_crash(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        category = _make_category("general")
        _subscribe(viewer, category)
        _make_forum_thread(actor, category, title="Visible")
        user_ct = ContentType.objects.get_for_model(User)

        assert services.toggle_mute(viewer, user_ct.pk, viewer.pk) is True
        page = services.get_feed_for_user(viewer)

        assert [item.snippet for item in page.items] == ["Visible"]


@pytest.mark.django_db
class TestBlockPrecedence:
    @pytest.mark.parametrize("blocker_is_viewer", [True, False])
    def test_active_block_hides_actor_items_in_either_direction(
        self, blocker_is_viewer: bool
    ) -> None:
        viewer = _make_user("viewer")
        blocked = _make_user("blocked")
        other = _make_user("other")
        category = _make_category("general")
        reply_category = _make_category("replies")
        _subscribe(viewer, category)
        _make_forum_thread(blocked, category, title="Blocked thread")
        _make_forum_thread(other, category, title="Visible thread")
        subscribed_thread, _ = _make_forum_thread(
            other, reply_category, title="Thread with blocked reply"
        )
        _subscribe(viewer, subscribed_thread)
        _add_reply(subscribed_thread, blocked, "Blocked reply")

        before = services.get_feed_for_user(viewer)
        assert len(before.items) == 3

        _block(
            viewer if blocker_is_viewer else blocked,
            blocked if blocker_is_viewer else viewer,
        )
        after = services.get_feed_for_user(viewer)

        assert [item.snippet for item in after.items] == ["Visible thread"]

    @pytest.mark.parametrize("blocker_is_viewer", [True, False])
    def test_active_block_hides_profile_space(self, blocker_is_viewer: bool) -> None:
        viewer = _make_user("viewer")
        owner = _make_user("owner")
        other = _make_user("other")
        _subscribe(viewer, owner)
        thread, _ = _make_profile_thread(owner, author=other, title="Profile thread")
        _add_reply(thread, other, "Profile reply")
        _block(
            viewer if blocker_is_viewer else owner,
            owner if blocker_is_viewer else viewer,
        )

        page = services.get_feed_for_user(viewer)

        assert page.items == []

    @pytest.mark.parametrize("blocker_is_viewer", [True, False])
    def test_soft_deleted_block_does_not_hide_forum_or_profile(
        self, blocker_is_viewer: bool
    ) -> None:
        viewer = _make_user("viewer")
        other = _make_user("other")
        category = _make_category("general")
        _subscribe(viewer, category)
        _subscribe(viewer, other)
        _make_forum_thread(other, category, title="Visible forum thread")
        _make_profile_thread(other, title="Visible profile thread")
        _block(
            viewer if blocker_is_viewer else other,
            other if blocker_is_viewer else viewer,
            removed_at=timezone.now(),
        )

        page = services.get_feed_for_user(viewer)

        assert {item.type for item in page.items} == {
            "forum_thread",
            "profile_thread",
        }
        assert {item.snippet for item in page.items} == {
            "Visible forum thread",
            "Visible profile thread",
        }


@pytest.mark.django_db
class TestFeedVisibility:
    @pytest.mark.parametrize(
        ("profile_visibility", "posts_visibility", "tier", "expected"),
        [
            (Vis.PUBLIC, Vis.PUBLIC, None, True),
            (Vis.AUTHENTICATED, Vis.AUTHENTICATED, None, True),
            (Vis.MUTUALS, Vis.PUBLIC, None, False),
            (Vis.PUBLIC, Vis.MUTUALS, Tier.KNOWN, False),
            (Vis.PUBLIC, Vis.MUTUALS, Tier.MUTUAL, True),
            (Vis.PUBLIC, Vis.TRUSTED, Tier.MUTUAL, False),
            (Vis.PUBLIC, Vis.PRIVATE, Tier.TRUSTED, False),
        ],
    )
    def test_profile_content_visibility_matrix(
        self,
        profile_visibility: str,
        posts_visibility: str,
        tier: str | None,
        expected: bool,
    ) -> None:
        viewer = _make_user("viewer")
        owner = _make_user("owner")
        author = _make_user("author")
        _set_privacy(
            owner,
            profile_visibility=profile_visibility,
            profile_posts_visibility=posts_visibility,
        )
        if tier is not None:
            _relate(viewer, owner, tier)
        _subscribe(viewer, owner)
        thread, _ = _make_profile_thread(
            owner, author=author, title="Secret profile title"
        )
        _add_reply(thread, author, "<p>Secret profile body</p>")

        page = services.get_feed_for_user(viewer)

        if expected:
            assert {item.type for item in page.items} == {
                "profile_thread",
                "profile_post",
            }
            assert {item.snippet for item in page.items} == {
                "Secret profile title",
                "Secret profile body",
            }
        else:
            assert page.items == []

    def test_private_profile_hidden_while_forum_feed_still_visible(self) -> None:
        viewer = _make_user("viewer")
        owner = _make_user("owner")
        actor = _make_user("actor")
        category = _make_category("general")
        _subscribe(viewer, category)
        _subscribe(viewer, owner)
        _set_privacy(owner, profile_posts_visibility=Vis.PRIVATE)
        _make_profile_thread(
            owner,
            author=actor,
            title="Secret title",
            content="<p>Secret body</p>",
        )
        _make_forum_thread(actor, category, title="Forum visible")

        page = services.get_feed_for_user(viewer)

        assert [item.snippet for item in page.items] == ["Forum visible"]
        rendered = " ".join(item.snippet for item in page.items)
        assert "Secret" not in rendered

    def test_subscribed_profile_thread_hidden_when_profile_posts_private(
        self,
    ) -> None:
        viewer = _make_user("viewer")
        owner = _make_user("owner")
        author = _make_user("author")
        _set_privacy(owner, profile_posts_visibility=Vis.PRIVATE)
        thread, _ = _make_profile_thread(
            owner, author=author, title="Private profile thread"
        )
        _add_reply(thread, author, "Private profile reply")
        _subscribe(viewer, thread)

        page = services.get_feed_for_user(viewer)

        assert page.items == []


@pytest.mark.django_db
class TestFeedHiddenContent:
    def test_hidden_forum_thread_and_replies_excluded(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        category = _make_category("general")
        _subscribe(viewer, category)
        visible_thread, _ = _make_forum_thread(actor, category, title="Visible")
        hidden_thread, _ = _make_forum_thread(actor, category, title="Hidden")
        _add_reply(hidden_thread, actor, "Hidden reply")
        Thread.objects.filter(pk=hidden_thread.pk).update(is_hidden=True)
        _subscribe(viewer, hidden_thread)

        page = services.get_feed_for_user(viewer)

        assert [item.event_key for item in page.items] == [
            f"thread:{visible_thread.pk}"
        ]

    def test_hidden_forum_reply_excluded(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        category = _make_category("general")
        _subscribe(viewer, category)
        thread, _ = _make_forum_thread(actor, category, title="Visible")
        _subscribe(viewer, thread)
        visible_reply = _add_reply(thread, actor, "Visible reply")
        hidden_reply = _add_reply(thread, actor, "Hidden reply")
        Post.objects.filter(pk=hidden_reply.pk).update(is_hidden=True)

        page = services.get_feed_for_user(viewer)

        assert {item.event_key for item in page.items} == {
            f"thread:{thread.pk}",
            f"post:{visible_reply.pk}",
        }

    def test_hidden_profile_thread_and_replies_excluded(self) -> None:
        viewer = _make_user("viewer")
        owner = _make_user("owner")
        author = _make_user("author")
        _subscribe(viewer, owner)
        visible_thread, _ = _make_profile_thread(owner, author=author, title="Visible")
        hidden_thread, _ = _make_profile_thread(owner, author=author, title="Hidden")
        _add_reply(hidden_thread, author, "Hidden reply")
        Thread.objects.filter(pk=hidden_thread.pk).update(is_hidden=True)
        _subscribe(viewer, hidden_thread)

        page = services.get_feed_for_user(viewer)

        assert [item.event_key for item in page.items] == [
            f"thread:{visible_thread.pk}"
        ]

    def test_hidden_profile_reply_excluded(self) -> None:
        viewer = _make_user("viewer")
        owner = _make_user("owner")
        author = _make_user("author")
        _subscribe(viewer, owner)
        thread, _ = _make_profile_thread(owner, author=author, title="Visible")
        visible_reply = _add_reply(thread, author, "Visible reply")
        hidden_reply = _add_reply(thread, author, "Hidden reply")
        Post.objects.filter(pk=hidden_reply.pk).update(is_hidden=True)

        page = services.get_feed_for_user(viewer)

        assert {item.event_key for item in page.items} == {
            f"thread:{thread.pk}",
            f"post:{visible_reply.pk}",
        }

    def test_staff_sees_hidden_forum_content(self) -> None:
        viewer = _make_user("staff", is_staff=True)
        actor = _make_user("actor")
        category = _make_category("general")
        _subscribe(viewer, category)
        hidden_thread, hidden_post = _make_forum_thread(actor, category, title="Hidden")
        _add_reply(hidden_thread, actor, "Hidden reply")
        Thread.objects.filter(pk=hidden_thread.pk).update(is_hidden=True)
        Post.objects.filter(pk=hidden_post.pk).update(is_hidden=True)
        _subscribe(viewer, hidden_thread)

        page = services.get_feed_for_user(viewer)

        assert {item.type for item in page.items} == {"forum_thread", "thread_post"}

    def test_visibility_helpers_filter_hidden_threads_and_posts(self) -> None:
        actor = _make_user("actor")
        category = _make_category("general")
        visible_thread, visible_post = _make_forum_thread(
            actor, category, title="Visible"
        )
        hidden_thread, hidden_post = _make_forum_thread(actor, category, title="Hidden")
        hidden_reply = _add_reply(visible_thread, actor, "Hidden reply")
        Thread.objects.filter(pk=hidden_thread.pk).update(is_hidden=True)
        Post.objects.filter(pk=hidden_reply.pk).update(is_hidden=True)

        assert set(
            services._visible_threads(Thread.objects.all(), can_see_hidden=False)
        ) == {visible_thread}
        assert set(
            services._visible_threads(Thread.objects.all(), can_see_hidden=True)
        ) == {visible_thread, hidden_thread}
        assert set(
            services._visible_posts(Post.objects.all(), can_see_hidden=False)
        ) == {visible_post}
        assert set(
            services._visible_posts(Post.objects.all(), can_see_hidden=True)
        ) == {visible_post, hidden_post, hidden_reply}


@pytest.mark.django_db
class TestFeedDedupe:
    def test_subscribed_thread_and_user_reply_appears_once(self) -> None:
        viewer = _make_user("viewer")
        owner = _make_user("owner")
        author = _make_user("author")
        _subscribe(viewer, owner)
        thread, _ = _make_profile_thread(owner, author=author, title="Dedupe thread")
        _subscribe(viewer, thread)
        reply = _add_reply(thread, author, "Reply once")

        page = services.get_feed_for_user(viewer)

        post_items = [
            item for item in page.items if item.event_key == f"post:{reply.pk}"
        ]
        assert len(post_items) == 1
        assert post_items[0].type == "thread_post"
        assert [
            item.event_key
            for item in page.items
            if item.event_key.startswith("thread:")
        ] == [f"thread:{thread.pk}"]

    def test_thread_creation_not_duplicated_as_initial_post(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        owner = _make_user("owner")
        category = _make_category("general")
        _subscribe(viewer, category)
        forum_thread, initial_forum_post = _make_forum_thread(
            actor, category, title="Forum dedupe"
        )
        _subscribe(viewer, forum_thread)
        _subscribe(viewer, owner)
        profile_thread, initial_profile_post = _make_profile_thread(
            owner, author=actor, title="Profile dedupe"
        )
        _subscribe(viewer, profile_thread)

        page = services.get_feed_for_user(viewer)
        keys = {item.event_key for item in page.items}

        assert keys == {
            f"thread:{forum_thread.pk}",
            f"thread:{profile_thread.pk}",
        }
        assert f"post:{initial_forum_post.pk}" not in keys
        assert f"post:{initial_profile_post.pk}" not in keys

    def test_overlapping_forum_thread_and_user_subscriptions_dedupe(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        owner = _make_user("owner")
        category = _make_category("general")
        _subscribe(viewer, category)
        _subscribe(viewer, owner)
        forum_thread, _ = _make_forum_thread(actor, category, title="Overlap forum")
        _subscribe(viewer, forum_thread)
        _add_reply(forum_thread, actor, "Overlap reply")
        profile_thread, _ = _make_profile_thread(
            owner, author=actor, title="Overlap profile"
        )
        _subscribe(viewer, profile_thread)
        _add_reply(profile_thread, actor, "Profile overlap reply")

        page = services.get_feed_for_user(viewer)
        keys = [item.event_key for item in page.items]

        assert len(keys) == len(set(keys)) == 4
        assert {item.type for item in page.items} == {
            "forum_thread",
            "profile_thread",
            "thread_post",
        }


@pytest.mark.django_db
class TestFeedPagination:
    def test_pagination_returns_disjoint_pages_with_cursors(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        category = _make_category("general")
        _subscribe(viewer, category)
        base = timezone.now() - timedelta(days=1)
        threads: list[Thread] = []
        for index in range(5):
            thread, _ = _make_forum_thread(
                actor,
                category,
                title=f"Thread {index}",
                thread_time=base + timedelta(minutes=index),
                initial_post_time=base - timedelta(minutes=1),
            )
            threads.append(thread)

        first = services.get_feed_for_user(viewer, limit=2)
        assert len(first.items) == 2
        assert first.next_cursor is not None

        second = services.get_feed_for_user(viewer, cursor=first.next_cursor, limit=2)
        assert len(second.items) == 2
        assert second.next_cursor is not None

        third = services.get_feed_for_user(viewer, cursor=second.next_cursor, limit=2)
        assert len(third.items) == 1
        assert third.next_cursor is None

        keys = [item.event_key for item in [*first.items, *second.items, *third.items]]
        assert len(keys) == len(set(keys)) == 5
        assert keys == [f"thread:{thread.pk}" for thread in reversed(threads)]

    @pytest.mark.parametrize(
        "cursor",
        [
            "",
            "not a valid cursor",
            "e30=",
            base64.urlsafe_b64encode(
                b'{"ts": "not-a-date", "key": "thread:1"}'
            ).decode(),
            base64.urlsafe_b64encode(b'{"ts": 123, "key": "thread:1"}').decode(),
            base64.urlsafe_b64encode(b'{"key": "thread:1"}').decode(),
            base64.urlsafe_b64encode(
                b'{"ts": "2026-01-01T00:00:00", "key": "thread:1"}'
            ).decode(),
        ],
    )
    def test_invalid_cursor_raises_value_error(self, cursor: str) -> None:
        viewer = _make_user("viewer")
        _subscribe(viewer, _make_category("general"))

        with pytest.raises(ValueError):
            services.get_feed_for_user(viewer, cursor=cursor)

    @pytest.mark.parametrize("cursor", [123, ["bad"]])
    def test_non_string_cursor_raises_value_error(self, cursor: Any) -> None:
        viewer = _make_user("viewer")

        with pytest.raises(ValueError):
            services.get_feed_for_user(viewer, cursor=cursor)

    @pytest.mark.parametrize("limit", [0, -1, -100, True, False, "10", 1.5, None])
    def test_invalid_limit_raises_value_error(self, limit: Any) -> None:
        viewer = _make_user("viewer")

        with pytest.raises(ValueError):
            services.get_feed_for_user(viewer, limit=limit)

    def test_limit_above_max_clamps_to_fifty(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        category = _make_category("general")
        category_ct = ContentType.objects.get_for_model(ForumCategory)
        _subscribe(viewer, category)
        for index in range(51):
            Thread.objects.create(
                title=f"Thread {index}",
                author=actor,
                content_type=category_ct,
                object_id=category.pk,
            )

        page = services.get_feed_for_user(viewer, limit=500)

        assert len(page.items) == 50
        assert page.next_cursor is not None


@pytest.mark.django_db
class TestFeedQueryCount:
    def test_query_count_bounded_and_does_not_grow_with_items(self) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        owner = _make_user("owner")
        category = _make_category("general")
        base = timezone.now() - timedelta(days=1)
        _subscribe(viewer, category)
        _subscribe(viewer, owner)
        for index in range(3):
            thread, _ = _make_forum_thread(
                actor,
                category,
                title=f"Thread {index}",
                thread_time=base + timedelta(minutes=index),
                initial_post_time=base - timedelta(minutes=1),
            )
            _add_reply(thread, actor, f"Reply {index}")
        profile_thread, _ = _make_profile_thread(
            owner,
            author=actor,
            title="Profile thread",
            initial_post_time=base - timedelta(minutes=1),
        )
        _add_reply(profile_thread, actor, "<p>Profile reply</p>")

        # Warm up ContentType cache so the measured counts are comparable.
        services.get_feed_for_user(viewer)
        with CaptureQueriesContext(connection) as first_queries:
            first_page = services.get_feed_for_user(viewer)

        assert len(first_page.items) == 5

        for index in range(3, 10):
            _make_forum_thread(
                actor,
                category,
                title=f"Extra thread {index}",
                thread_time=base + timedelta(minutes=index),
                initial_post_time=base - timedelta(minutes=1),
            )

        with CaptureQueriesContext(connection) as second_queries:
            second_page = services.get_feed_for_user(viewer)

        assert len(second_page.items) == len(first_page.items) + 7
        assert len(first_queries) <= 15
        assert len(second_queries) <= 15
        assert len(second_queries) == len(first_queries)


@pytest.mark.django_db
class TestFeedObservability:
    def test_toggle_logs_structured_fields_without_pii(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        user = _make_user("alice")
        category = _make_category("general")
        content_type = ContentType.objects.get_for_model(ForumCategory)

        with caplog.at_level(logging.INFO, logger="dashboard.services"):
            assert (
                services.toggle_subscription(user, content_type.pk, category.pk) is True
            )
            assert (
                services.toggle_subscription(user, content_type.pk, category.pk)
                is False
            )
            assert (
                services.toggle_mute(user, content_type.pk, category.pk, reason="noise")
                is True
            )
            assert services.toggle_mute(user, content_type.pk, category.pk) is False

        records = [
            record for record in caplog.records if record.name == "dashboard.services"
        ]
        subscription_records = [
            record
            for record in records
            if record.getMessage() == "dashboard.subscription.toggled"
        ]
        mute_records = [
            record
            for record in records
            if record.getMessage() == "dashboard.mute.toggled"
        ]

        assert [_extra(record, "action") for record in subscription_records] == [
            "subscribe",
            "unsubscribe",
        ]
        assert [_extra(record, "action") for record in mute_records] == [
            "mute",
            "unmute",
        ]
        for record in records:
            assert _extra(record, "user_id") == user.pk
            assert _extra(record, "content_type") == "forum.forumcategory"
            assert _extra(record, "content_type_id") == content_type.pk
            assert _extra(record, "object_id") == category.pk

        forbidden = {user.username, user.email}
        for record in records:
            rendered = (
                record.getMessage()
                + " "
                + " ".join(
                    str(getattr(record, key, ""))
                    for key in (
                        "user_id",
                        "content_type",
                        "content_type_id",
                        "object_id",
                        "action",
                    )
                )
            )
            for token in forbidden:
                assert token not in rendered

    def test_feed_logs_loaded_metrics_and_updates_cache_counters(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        category = _make_category("general")
        _subscribe(viewer, category)
        _make_forum_thread(actor, category, title="First")
        _make_forum_thread(actor, category, title="Second")

        with caplog.at_level(logging.INFO, logger="dashboard.services"):
            page = services.get_feed_for_user(viewer)

        assert len(page.items) == 2
        feed_records = [
            record
            for record in caplog.records
            if record.name == "dashboard.services"
            and record.getMessage() == "dashboard.feed.loaded"
        ]
        assert len(feed_records) == 1
        record = feed_records[0]
        assert _extra(record, "user_id") == viewer.pk
        assert _extra(record, "item_count") == 2
        assert _extra(record, "empty") is False
        assert _extra(record, "cursor") is False
        duration = _extra(record, "duration_ms")
        assert isinstance(duration, (int, float))
        assert duration >= 0
        assert cache.get("dashboard:feed:loads") == 1
        assert cache.get("dashboard:feed:items") == 2
        assert cache.get("dashboard:feed:empty") is None

    def test_empty_feed_logs_and_increments_empty_counter(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        viewer = _make_user("viewer")

        with caplog.at_level(logging.INFO, logger="dashboard.services"):
            page = services.get_feed_for_user(viewer)

        assert page.items == []
        assert page.next_cursor is None
        record = next(
            record
            for record in caplog.records
            if record.name == "dashboard.services"
            and record.getMessage() == "dashboard.feed.loaded"
        )
        assert _extra(record, "user_id") == viewer.pk
        assert _extra(record, "item_count") == 0
        assert _extra(record, "empty") is True
        assert _extra(record, "cursor") is False
        assert cache.get("dashboard:feed:loads") == 1
        assert cache.get("dashboard:feed:items") == 0
        assert cache.get("dashboard:feed:empty") == 1

    def test_feed_log_reports_cursor_true_when_paginating(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        viewer = _make_user("viewer")
        actor = _make_user("actor")
        category = _make_category("general")
        _subscribe(viewer, category)
        for index in range(3):
            _make_forum_thread(actor, category, title=f"Thread {index}")
        first = services.get_feed_for_user(viewer, limit=2)
        assert first.next_cursor is not None
        caplog.clear()

        with caplog.at_level(logging.INFO, logger="dashboard.services"):
            services.get_feed_for_user(viewer, cursor=first.next_cursor, limit=2)

        record = next(
            record
            for record in caplog.records
            if record.name == "dashboard.services"
            and record.getMessage() == "dashboard.feed.loaded"
        )
        assert _extra(record, "cursor") is True
        assert _extra(record, "item_count") == 1

    def test_cache_failure_does_not_break_feed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _BrokenCache:
            def add(self, *args: Any, **kwargs: Any) -> bool:
                raise RuntimeError("cache unavailable")

            def incr(self, *args: Any, **kwargs: Any) -> int:
                raise RuntimeError("cache unavailable")

        viewer = _make_user("viewer")
        actor = _make_user("actor")
        category = _make_category("general")
        _subscribe(viewer, category)
        _make_forum_thread(actor, category, title="Still loaded")
        monkeypatch.setattr(services, "cache", _BrokenCache())

        page = services.get_feed_for_user(viewer)

        assert [item.snippet for item in page.items] == ["Still loaded"]


@pytest.mark.django_db
def test_build_notification_item_calls_notification_access_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    category = _make_category("general")
    thread, _ = _make_forum_thread(actor, category)
    notification = notifications.notify(
        recipient,
        Notification.Verb.REPLY,
        actor=actor,
        target=thread,
    )
    assert notification is not None
    access_calls: list[int] = []
    original_access = notifications.notification_access

    def _counting_access(
        notification: Notification,
        user: User,
        *,
        context: notifications.NotificationAccessContext | None = None,
    ) -> tuple[bool, str | None]:
        access_calls.append(notification.pk)
        return original_access(notification, user, context=context)

    monkeypatch.setattr(notifications, "notification_access", _counting_access)

    item = services.build_notification_item(notification, recipient)

    assert item.is_accessible is True
    assert item.url == reverse("thread_detail", args=[category.slug, thread.pk])
    assert item.copy == "actor replied to your post"
    assert access_calls == [notification.pk]


@pytest.mark.django_db
def test_notification_listing_batches_target_and_block_lookups() -> None:
    recipient = _make_user("recipient")
    category = _make_category("general")
    actors = [_make_user(f"actor{index}") for index in range(8)]

    def _add_notifications(count: int) -> None:
        for actor in actors[:count]:
            thread, _ = _make_forum_thread(
                actor, category, title=f"Thread {actor.username}"
            )
            notification = notifications.notify(
                recipient, Notification.Verb.REPLY, actor=actor, target=thread
            )
            assert notification is not None

    def _count_queries(expected_items: int) -> int:
        with CaptureQueriesContext(connection) as captured:
            listing = services.get_notifications_for_user(recipient)
        assert len(listing.items) == expected_items
        assert all(item.is_accessible for item in listing.items)
        return len(captured)

    _add_notifications(2)
    few = _count_queries(2)
    _add_notifications(6)
    many = _count_queries(8)
    assert many - few <= 10
