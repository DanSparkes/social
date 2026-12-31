"""Tests for Notification models, service suppression rules, and URL safety."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import pytest
from dashboard import notifications, realtime
from dashboard.models import Notification, NotificationPreference, Subscription
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from graph.models import Block
from identity.models import User, UserPrivacySettings

Vis = UserPrivacySettings.Visibility


def _make_user(username: str = "alice", **extra: Any) -> User:
    return User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
        **extra,
    )


def _make_category(slug: str = "general", name: str | None = None) -> ForumCategory:
    return ForumCategory.objects.create(
        name=name or slug.title(),
        slug=slug,
        description="",
    )


def _make_forum_thread(
    author: User,
    category: ForumCategory,
    *,
    title: str = "Forum thread",
) -> Thread:
    return Thread.objects.create(
        title=title,
        author=author,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )


def _make_profile_thread(
    owner: User,
    *,
    author: User | None = None,
    title: str = "Profile thread",
) -> Thread:
    return Thread.objects.create(
        title=title,
        author=author or owner,
        content_type=ContentType.objects.get_for_model(User),
        object_id=owner.pk,
    )


def _make_post(thread: Thread, author: User, content: str = "Reply") -> Post:
    return Post.objects.create(thread=thread, author=author, content=content)


def _direct_notification(
    recipient: User,
    verb: str = Notification.Verb.REPLY,
    *,
    actor: User | None = None,
    target: Any = None,
    data: dict[str, Any] | None = None,
    is_read: bool = False,
    read_at: Any = None,
) -> Notification:
    content_type = (
        ContentType.objects.get_for_model(target) if target is not None else None
    )
    object_id = target.pk if target is not None else None
    return Notification.objects.create(
        recipient=recipient,
        actor=actor,
        verb=verb,
        content_type=content_type,
        object_id=object_id,
        data=data or {},
        is_read=is_read,
        read_at=read_at,
    )


def _set_privacy(user: User, **fields: Any) -> None:
    UserPrivacySettings.objects.update_or_create(user=user, defaults=fields)


def _extra(record: logging.LogRecord, key: str) -> Any:
    return vars(record).get(key)


@pytest.mark.django_db
def test_notify_creates_notification_with_expected_fields() -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category)

    notification = notifications.notify(
        recipient,
        Notification.Verb.REPLY,
        actor=actor,
        target=thread,
        data={"snippet": "hello", "post_id": 5},
    )

    assert notification is not None
    notification.refresh_from_db()
    assert notification.recipient_id == recipient.pk
    assert notification.actor_id == actor.pk
    assert notification.verb == Notification.Verb.REPLY
    assert notification.content_type_id == ContentType.objects.get_for_model(Thread).pk
    assert notification.object_id == thread.pk
    assert notification.target == thread
    assert notification.data == {"snippet": "hello", "post_id": 5}
    assert notification.is_read is False
    assert notification.read_at is None
    assert notification.created_at is not None


@pytest.mark.django_db
def test_notify_accepts_string_verb_and_optional_fields() -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")

    notification = notifications.notify(recipient, "mention", actor=actor)

    assert notification is not None
    assert notification.verb == Notification.Verb.MENTION
    assert notification.content_type_id is None
    assert notification.object_id is None
    assert notification.data == {}
    assert notification.actor_id == actor.pk


@pytest.mark.django_db
@pytest.mark.parametrize("verb", ["", "bogus", "REPLY", None, 123, True])
def test_notify_rejects_invalid_verb_without_creating_rows(verb: Any) -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")

    with pytest.raises(ValueError):
        notifications.notify(recipient, verb, actor=actor)

    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_notify_rejects_unsaved_recipient_or_actor() -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    unsaved = User(username="unsaved", email="unsaved@example.com")

    with pytest.raises(ValueError):
        notifications.notify(unsaved, Notification.Verb.REPLY, actor=actor)
    with pytest.raises(ValueError):
        notifications.notify(recipient, Notification.Verb.REPLY, actor=unsaved)

    assert Notification.objects.count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    "data",
    [
        ["not", "a", "dict"],
        "string",
        42,
        {"bad": object()},
        {"bad": float("nan")},
        {"bad": float("inf")},
        {"bad": {1, 2}},
    ],
)
def test_notify_rejects_non_json_safe_data(data: Any) -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")

    with pytest.raises(ValueError):
        notifications.notify(recipient, Notification.Verb.REPLY, actor=actor, data=data)

    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_notify_canonicalizes_json_safe_data() -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")

    notification = notifications.notify(
        recipient,
        Notification.Verb.REPLY,
        actor=actor,
        data={"tags": ("a", "b"), "count": 2},
    )

    assert notification is not None
    notification.refresh_from_db()
    assert notification.data == {"tags": ["a", "b"], "count": 2}


@pytest.mark.django_db
def test_notify_rejects_invalid_or_unsaved_target() -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    category = _make_category()
    unsaved_thread = Thread(
        title="Unsaved",
        author=actor,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )

    with pytest.raises(ValueError):
        notifications.notify(
            recipient, Notification.Verb.REPLY, actor=actor, target="thread"
        )
    with pytest.raises(ValueError):
        notifications.notify(
            recipient, Notification.Verb.REPLY, actor=actor, target=unsaved_thread
        )

    assert Notification.objects.count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("bad_window", [0, -1, True, "5", timedelta(0), timedelta(-1)])
def test_notify_rejects_invalid_dedupe_window(bad_window: Any) -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")

    with pytest.raises(ValueError):
        notifications.notify(
            recipient,
            Notification.Verb.REPLY,
            actor=actor,
            dedupe_window=bad_window,
        )

    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_notify_suppresses_self_notification(
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = _make_user("alone")

    with caplog.at_level(logging.DEBUG, logger="dashboard.notifications"):
        result = notifications.notify(user, Notification.Verb.REPLY, actor=user)

    assert result is None
    assert Notification.objects.count() == 0
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.notification.suppressed_self"
    ]
    assert len(records) == 1
    assert _extra(records[0], "recipient_id") == user.pk


@pytest.mark.django_db
@pytest.mark.parametrize("blocker_is_recipient", [True, False])
def test_notify_suppresses_active_block_in_either_direction(
    blocker_is_recipient: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    if blocker_is_recipient:
        Block.objects.create(blocker=recipient, blocked=actor)
    else:
        Block.objects.create(blocker=actor, blocked=recipient)

    with caplog.at_level(logging.INFO, logger="dashboard.notifications"):
        result = notifications.notify(recipient, Notification.Verb.REPLY, actor=actor)

    assert result is None
    assert Notification.objects.count() == 0
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.notification.suppressed_blocked"
    ]
    assert len(records) == 1
    assert _extra(records[0], "recipient_id") == recipient.pk
    assert _extra(records[0], "actor_id") == actor.pk


@pytest.mark.django_db
def test_notify_allows_notification_when_block_is_removed() -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    Block.objects.create(
        blocker=recipient,
        blocked=actor,
        removed_at=timezone.now(),
        removed_by=recipient,
    )

    result = notifications.notify(recipient, Notification.Verb.REPLY, actor=actor)

    assert result is not None
    assert Notification.objects.count() == 1


@pytest.mark.django_db
def test_user_gets_default_notification_preferences() -> None:
    user = _make_user("pref")

    preference = NotificationPreference.objects.get(user=user)

    assert preference.in_app_replies is True
    assert preference.in_app_mentions is True
    assert preference.in_app_connection_requests is True
    assert preference.in_app_connection_accepted is True
    assert preference.in_app_profile_posts is True
    assert preference.in_app_moderation_actions is True
    assert preference.in_app_likes is True
    assert preference.email_replies is False
    assert preference.email_mentions is False
    assert preference.email_connection_requests is False
    assert preference.email_connection_accepted is False
    assert preference.email_profile_posts is False
    assert preference.email_moderation_actions is False
    assert preference.email_likes is False


@pytest.mark.django_db
def test_notify_creates_missing_preference_row_with_defaults() -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    NotificationPreference.objects.filter(user=recipient).delete()
    assert not NotificationPreference.objects.filter(user=recipient).exists()

    result = notifications.notify(recipient, Notification.Verb.REPLY, actor=actor)

    assert result is not None
    assert NotificationPreference.objects.filter(user=recipient).exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("verb", "field"),
    sorted(notifications.IN_APP_PREFERENCE_FIELDS.items()),
)
def test_notify_honors_in_app_preference_toggle_per_verb(
    verb: str,
    field: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    preference = notifications.get_or_create_preference(recipient)
    setattr(preference, field, False)
    preference.save(update_fields=[field])

    with caplog.at_level(logging.INFO, logger="dashboard.notifications"):
        result = notifications.notify(recipient, verb, actor=actor)

    assert result is None
    assert Notification.objects.count() == 0
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.notification.suppressed_preference"
    ]
    assert len(records) == 1
    assert _extra(records[0], "preference_field") == field


@pytest.mark.django_db
def test_disabled_preference_for_one_verb_does_not_block_others() -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    preference = notifications.get_or_create_preference(recipient)
    preference.in_app_replies = False
    preference.save(update_fields=["in_app_replies"])

    assert notifications.notify(recipient, Notification.Verb.REPLY, actor=actor) is None
    mention = notifications.notify(recipient, Notification.Verb.MENTION, actor=actor)

    assert mention is not None
    assert Notification.objects.count() == 1


@pytest.mark.django_db
def test_notify_dedupe_window_suppresses_duplicates_and_expires() -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category)

    first = notifications.notify(
        recipient,
        Notification.Verb.REPLY,
        actor=actor,
        target=thread,
        dedupe_window=timedelta(minutes=5),
    )
    assert first is not None

    duplicate = notifications.notify(
        recipient,
        Notification.Verb.REPLY,
        actor=actor,
        target=thread,
        dedupe_window=timedelta(minutes=5),
    )
    assert duplicate is None
    assert Notification.objects.count() == 1

    Notification.objects.filter(pk=first.pk).update(
        created_at=timezone.now() - timedelta(minutes=10)
    )
    after_window = notifications.notify(
        recipient,
        Notification.Verb.REPLY,
        actor=actor,
        target=thread,
        dedupe_window=300,
    )

    assert after_window is not None
    assert Notification.objects.count() == 2


@pytest.mark.django_db
def test_notify_dedupe_matches_distinct_actor_target_and_generic() -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    other_actor = _make_user("other")
    category = _make_category()
    thread = _make_forum_thread(actor, category)
    other_thread = _make_forum_thread(actor, category, title="Other thread")

    assert (
        notifications.notify(
            recipient,
            Notification.Verb.REPLY,
            actor=actor,
            target=thread,
            dedupe_window=60,
        )
        is not None
    )
    assert (
        notifications.notify(
            recipient,
            Notification.Verb.REPLY,
            actor=other_actor,
            target=thread,
            dedupe_window=60,
        )
        is not None
    )
    assert (
        notifications.notify(
            recipient,
            Notification.Verb.REPLY,
            actor=actor,
            target=other_thread,
            dedupe_window=60,
        )
        is not None
    )
    assert (
        notifications.notify(
            recipient,
            Notification.Verb.REPLY,
            actor=actor,
            dedupe_window=60,
        )
        is not None
    )
    assert (
        notifications.notify(
            recipient,
            Notification.Verb.REPLY,
            actor=actor,
            dedupe_window=60,
        )
        is None
    )
    assert Notification.objects.count() == 4


@pytest.mark.django_db
def test_notify_rolls_back_with_savepoint() -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")

    with transaction.atomic():
        result = notifications.notify(recipient, Notification.Verb.REPLY, actor=actor)
        assert result is not None
        transaction.set_rollback(True)

    assert Notification.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_notify_publishes_only_after_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    published: list[tuple[int, dict[str, Any]]] = []
    monkeypatch.setattr(
        realtime,
        "publish_user_event",
        lambda user_id, event: published.append((user_id, event)),
    )

    with transaction.atomic():
        rolled_back = notifications.notify(
            recipient, Notification.Verb.REPLY, actor=actor
        )
        assert rolled_back is not None
        assert Notification.objects.filter(pk=rolled_back.pk).exists()
        transaction.set_rollback(True)

    assert Notification.objects.count() == 0
    assert published == []

    committed = notifications.notify(recipient, Notification.Verb.REPLY, actor=actor)

    assert committed is not None
    assert Notification.objects.count() == 1
    assert len(published) == 1
    assert published[0][0] == recipient.pk
    assert published[0][1]["id"] == committed.pk


@pytest.mark.django_db
def test_notify_publishes_lightweight_event_on_commit(
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Any,
) -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category)
    published: list[tuple[int, dict[str, Any]]] = []
    monkeypatch.setattr(
        realtime,
        "publish_user_event",
        lambda user_id, event: published.append((user_id, event)),
    )

    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        notification = notifications.notify(
            recipient,
            Notification.Verb.REPLY,
            actor=actor,
            target=thread,
        )
        assert notification is not None
        assert published == []

    assert len(callbacks) == 1
    callbacks[0]()

    assert len(published) == 1
    user_id, event = published[0]
    assert user_id == recipient.pk
    assert event == {
        "id": notification.pk,
        "verb": "reply",
        "url": reverse("thread_detail", args=[category.slug, thread.pk]),
        "created_at": notification.created_at.isoformat(),
    }


@pytest.mark.django_db
def test_mark_read_marks_own_notification_and_is_idempotent() -> None:
    user = _make_user("reader")
    notification = _direct_notification(user)

    result = notifications.mark_read(user, notification.pk)

    assert result is not None
    assert result.pk == notification.pk
    assert result.is_read is True
    assert result.read_at is not None
    first_read_at = result.read_at
    result.refresh_from_db()
    assert result.is_read is True
    assert result.read_at == first_read_at

    second = notifications.mark_read(user, notification.pk)

    assert second is not None
    assert second.is_read is True
    assert second.read_at == first_read_at


@pytest.mark.django_db
def test_mark_read_does_not_modify_or_leak_other_users_notification(
    caplog: pytest.LogCaptureFixture,
) -> None:
    owner = _make_user("owner")
    attacker = _make_user("attacker")
    notification = _direct_notification(owner)

    with caplog.at_level(logging.WARNING, logger="dashboard.notifications"):
        result = notifications.mark_read(attacker, notification.pk)

    assert result is None
    notification.refresh_from_db()
    assert notification.is_read is False
    assert notification.read_at is None
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.notification.mark_read_not_found"
    ]
    assert len(records) == 1
    assert _extra(records[0], "user_id") == attacker.pk
    assert _extra(records[0], "notification_id") == notification.pk
    rendered = " ".join(str(value) for value in vars(records[0]).values())
    assert owner.username not in rendered
    assert attacker.username not in rendered
    assert owner.email not in rendered


@pytest.mark.django_db
@pytest.mark.parametrize("notification_id", [0, -1, True, None, "abc", 1.5])
def test_mark_read_rejects_invalid_ids(
    notification_id: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = _make_user("reader")

    with caplog.at_level(logging.WARNING, logger="dashboard.notifications"):
        result = notifications.mark_read(user, notification_id)

    assert result is None
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.notification.mark_read_invalid"
    ]
    assert len(records) == 1
    assert _extra(records[0], "user_id") == user.pk


@pytest.mark.django_db
def test_mark_read_accepts_numeric_string_and_missing_id_returns_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = _make_user("reader")
    notification = _direct_notification(user)

    result = notifications.mark_read(user, str(notification.pk))
    assert result is not None
    assert result.is_read is True

    with caplog.at_level(logging.WARNING, logger="dashboard.notifications"):
        assert notifications.mark_read(user, 999999) is None
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.notification.mark_read_not_found"
    ]
    assert len(records) == 1
    assert _extra(records[0], "notification_id") == 999999


@pytest.mark.django_db
def test_mark_read_unsaved_user_returns_none() -> None:
    unsaved = User(username="unsaved", email="unsaved@example.com")

    assert notifications.mark_read(unsaved, 1) is None


@pytest.mark.django_db
def test_mark_all_read_scoped_to_user_and_counts_unread(
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = _make_user("reader")
    other = _make_user("other")
    unread_one = _direct_notification(user)
    unread_two = _direct_notification(user)
    old_read_at = timezone.now() - timedelta(days=1)
    already_read = _direct_notification(user, is_read=True, read_at=old_read_at)
    other_unread = _direct_notification(other)

    with caplog.at_level(logging.INFO, logger="dashboard.notifications"):
        updated = notifications.mark_all_read(user)

    assert updated == 2
    for notification in (unread_one, unread_two):
        notification.refresh_from_db()
        assert notification.is_read is True
        assert notification.read_at is not None
    already_read.refresh_from_db()
    assert already_read.is_read is True
    assert already_read.read_at == old_read_at
    other_unread.refresh_from_db()
    assert other_unread.is_read is False
    assert other_unread.read_at is None

    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.notification.marked_all_read"
    ]
    assert len(records) == 1
    assert _extra(records[0], "user_id") == user.pk
    assert _extra(records[0], "updated_count") == 2
    assert notifications.mark_all_read(user) == 0


@pytest.mark.django_db
def test_mark_all_read_unsaved_user_returns_zero() -> None:
    unsaved = User(username="unsaved", email="unsaved@example.com")

    assert notifications.mark_all_read(unsaved) == 0


@pytest.mark.django_db
def test_notification_url_and_accessibility_for_forum_thread() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category)
    notification = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=actor, target=thread
    )

    assert notifications.target_is_accessible(notification, viewer) is True
    assert notifications.notification_url(notification, viewer) == reverse(
        "thread_detail", args=[category.slug, thread.pk]
    )


@pytest.mark.django_db
def test_notification_url_and_accessibility_for_profile_target_and_thread() -> None:
    viewer = _make_user("viewer")
    owner = _make_user("owner")
    profile_notification = _direct_notification(
        viewer, Notification.Verb.CONNECTION_REQUEST, actor=owner, target=owner
    )
    thread = _make_profile_thread(owner)
    thread_notification = _direct_notification(
        viewer, Notification.Verb.PROFILE_POST, actor=owner, target=thread
    )

    assert notifications.target_is_accessible(profile_notification, viewer) is True
    assert notifications.notification_url(profile_notification, viewer) == reverse(
        "profile", args=[owner.username]
    )
    assert notifications.target_is_accessible(thread_notification, viewer) is True
    assert notifications.notification_url(thread_notification, viewer) == reverse(
        "profile", args=[owner.username]
    )


@pytest.mark.django_db
def test_notification_url_and_accessibility_for_post_and_category_targets() -> None:
    viewer = _make_user("viewer")
    thread_author = _make_user("thread_author")
    reply_author = _make_user("reply_author")
    category = _make_category()
    thread = _make_forum_thread(thread_author, category)
    reply = _make_post(thread, reply_author)
    post_notification = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=reply_author, target=reply
    )
    category_notification = _direct_notification(
        viewer, Notification.Verb.MENTION, actor=thread_author, target=category
    )

    assert notifications.target_is_accessible(post_notification, viewer) is True
    assert notifications.notification_url(post_notification, viewer) == reverse(
        "thread_detail", args=[category.slug, thread.pk]
    )
    assert notifications.target_is_accessible(category_notification, viewer) is True
    assert notifications.notification_url(category_notification, viewer) == reverse(
        "forum_detail", args=[category.slug]
    )


@pytest.mark.django_db
def test_notification_url_falls_back_for_generic_target() -> None:
    viewer = _make_user("viewer")
    generic_notification = _direct_notification(viewer)

    assert notifications.target_is_accessible(generic_notification, viewer) is True
    assert (
        notifications.notification_url(generic_notification, viewer)
        == notifications.NOTIFICATIONS_FALLBACK_URL
    )


@pytest.mark.django_db
def test_unknown_target_type_is_not_accessible() -> None:
    viewer = _make_user("viewer")
    category = _make_category()
    subscription = Subscription.objects.create(
        user=viewer,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )
    unknown_notification = _direct_notification(viewer, target=subscription)

    assert notifications.target_is_accessible(unknown_notification, viewer) is False
    assert notifications.notification_url(unknown_notification, viewer) is None


@pytest.mark.django_db
def test_post_target_is_accessible_in_batched_context() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category)
    reply = _make_post(thread, actor)
    notification = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=actor, target=reply
    )

    context = notifications.NotificationAccessContext.for_notifications(
        [notification], viewer
    )

    assert (
        notifications.target_is_accessible(notification, viewer, context=context)
        is True
    )
    assert notifications.notification_url(
        notification, viewer, context=context
    ) == reverse("thread_detail", args=[category.slug, thread.pk])


@pytest.mark.django_db
def test_notification_url_returns_none_for_deleted_targets() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category)
    reply = _make_post(thread, actor)
    thread_notification = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=actor, target=thread
    )
    post_notification = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=actor, target=reply
    )

    thread.delete()
    reply.delete()

    for notification in (thread_notification, post_notification):
        notification.refresh_from_db()
        assert notifications.target_is_accessible(notification, viewer) is False
        assert notifications.notification_url(notification, viewer) is None


@pytest.mark.django_db
def test_notification_url_returns_none_for_deleted_profile_target() -> None:
    viewer = _make_user("viewer")
    owner = _make_user("owner")
    notification = _direct_notification(
        viewer, Notification.Verb.CONNECTION_REQUEST, target=owner
    )

    owner.delete()
    notification.refresh_from_db()

    assert notifications.target_is_accessible(notification, viewer) is False
    assert notifications.notification_url(notification, viewer) is None


@pytest.mark.django_db
def test_notification_url_returns_none_when_thread_parent_removed() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category)
    notification = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=actor, target=thread
    )

    category.delete()

    assert notifications.target_is_accessible(notification, viewer) is False
    assert notifications.notification_url(notification, viewer) is None


@pytest.mark.django_db
def test_notification_url_returns_none_for_missing_target_reference() -> None:
    viewer = _make_user("viewer")
    notification = Notification.objects.create(
        recipient=viewer,
        verb=Notification.Verb.REPLY,
        content_type=ContentType.objects.get_for_model(Thread),
        object_id=None,
    )

    assert notifications.target_is_accessible(notification, viewer) is False
    assert notifications.notification_url(notification, viewer) is None


@pytest.mark.django_db
@pytest.mark.parametrize("posts_private", [False, True])
def test_notification_url_respects_profile_privacy(
    posts_private: bool,
) -> None:
    viewer = _make_user("viewer")
    owner = _make_user("owner")
    _set_privacy(
        owner,
        profile_visibility=Vis.AUTHENTICATED,
        profile_posts_visibility=Vis.PRIVATE if posts_private else Vis.AUTHENTICATED,
    )
    profile_notification = _direct_notification(
        viewer, Notification.Verb.CONNECTION_REQUEST, target=owner
    )
    thread = _make_profile_thread(owner)
    thread_notification = _direct_notification(
        viewer, Notification.Verb.PROFILE_POST, target=thread
    )

    if posts_private:
        assert notifications.target_is_accessible(profile_notification, viewer) is True
        assert notifications.notification_url(profile_notification, viewer) == reverse(
            "profile", args=[owner.username]
        )
        assert notifications.target_is_accessible(thread_notification, viewer) is False
        assert notifications.notification_url(thread_notification, viewer) is None
    else:
        assert notifications.target_is_accessible(thread_notification, viewer) is True
        assert notifications.notification_url(thread_notification, viewer) == reverse(
            "profile", args=[owner.username]
        )


@pytest.mark.django_db
def test_notification_url_returns_none_for_private_profile_target() -> None:
    viewer = _make_user("viewer")
    owner = _make_user("owner")
    _set_privacy(owner, profile_visibility=Vis.PRIVATE)
    notification = _direct_notification(
        viewer, Notification.Verb.CONNECTION_REQUEST, actor=owner, target=owner
    )

    assert notifications.target_is_accessible(notification, viewer) is False
    assert notifications.notification_url(notification, viewer) is None


@pytest.mark.django_db
def test_notification_url_returns_none_after_block_or_blocked_author() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    profile_notification = _direct_notification(
        viewer, Notification.Verb.CONNECTION_REQUEST, actor=actor, target=actor
    )
    own_thread = _make_forum_thread(viewer, _make_category())
    reply_notification = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=actor, target=own_thread
    )
    assert notifications.notification_url(profile_notification, viewer) == reverse(
        "profile", args=[actor.username]
    )

    Block.objects.create(blocker=viewer, blocked=actor)

    for notification in (profile_notification, reply_notification):
        assert notifications.target_is_accessible(notification, viewer) is False
        assert notifications.notification_url(notification, viewer) is None


@pytest.mark.django_db
def test_notification_url_returns_none_for_anonymous_or_unsaved_user() -> None:
    owner = _make_user("owner")
    notification = _direct_notification(
        owner, Notification.Verb.CONNECTION_REQUEST, target=owner
    )

    assert notifications.target_is_accessible(notification, AnonymousUser()) is False
    assert notifications.notification_url(notification, AnonymousUser()) is None
    unsaved = User(username="unsaved", email="unsaved@example.com")
    assert notifications.target_is_accessible(notification, unsaved) is False
    assert notifications.notification_url(notification, unsaved) is None


@pytest.mark.django_db
def test_notify_logs_created_event_with_numeric_ids_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category)

    with caplog.at_level(logging.INFO, logger="dashboard.notifications"):
        notification = notifications.notify(
            recipient,
            Notification.Verb.REPLY,
            actor=actor,
            target=thread,
        )

    assert notification is not None
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.notification.created"
    ]
    assert len(records) == 1
    record = records[0]
    assert _extra(record, "notification_id") == notification.pk
    assert _extra(record, "recipient_id") == recipient.pk
    assert _extra(record, "actor_id") == actor.pk
    assert _extra(record, "verb") == "reply"
    assert _extra(record, "has_target") is True
    assert _extra(record, "has_url") is True
    rendered = " ".join(str(value) for value in vars(record).values())
    assert recipient.username not in rendered
    assert recipient.email not in rendered
    assert actor.username not in rendered
    assert actor.email not in rendered


@pytest.mark.django_db
def test_notification_access_loads_and_checks_target_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category)
    notification = notifications.notify(
        recipient,
        Notification.Verb.REPLY,
        actor=actor,
        target=thread,
    )
    assert notification is not None
    loaded_ids: list[int] = []
    original_load = notifications._load_notification_target

    def _counting_load(
        notification: Notification,
        context: notifications.NotificationAccessContext | None = None,
    ) -> Any:
        loaded_ids.append(notification.pk)
        return original_load(notification, context)

    monkeypatch.setattr(notifications, "_load_notification_target", _counting_load)

    accessible, url = notifications.notification_access(notification, recipient)

    assert accessible is True
    assert url == reverse("thread_detail", args=[category.slug, thread.pk])
    assert loaded_ids == [notification.pk]


@pytest.mark.django_db
def test_notify_best_effort_returns_created_notification() -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")

    notification = notifications.notify_best_effort(
        recipient, Notification.Verb.MODERATION_ACTION, actor=actor
    )

    assert notification is not None
    assert notification.recipient_id == recipient.pk
    assert notification.actor_id == actor.pk
    assert Notification.objects.filter(pk=notification.pk).exists()


@pytest.mark.django_db
def test_notify_best_effort_logs_failure_without_propagating(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    recipient = _make_user("recipient")
    actor = _make_user("actor")

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("secret-detail")

    monkeypatch.setattr(notifications, "notify", _boom)

    with caplog.at_level(logging.WARNING, logger="dashboard.notifications"):
        result = notifications.notify_best_effort(
            recipient, Notification.Verb.REPLY, actor=actor
        )

    assert result is None
    records = [
        record
        for record in caplog.records
        if record.getMessage() == "dashboard.notification.failed"
    ]
    assert len(records) == 1
    record = records[0]
    assert _extra(record, "recipient_id") == recipient.pk
    assert _extra(record, "actor_id") == actor.pk
    assert _extra(record, "verb") == Notification.Verb.REPLY.value
    assert _extra(record, "error_type") == "RuntimeError"
    rendered = " ".join(str(value) for value in vars(record).values())
    assert "secret-detail" not in rendered
    assert recipient.username not in rendered
    assert recipient.email not in rendered
    assert actor.username not in rendered
    assert actor.email not in rendered
