"""View tests for notifications page, HTMX mark-read actions, and navbar dot."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from dashboard.models import Notification
from dashboard.sse import NOTIFICATION_EVENTS_PATH, notification_events
from dashboard.views import (
    mark_all_notifications_read,
    mark_notification_read,
    notification_item,
    notification_unread_status,
    notifications_page,
    open_notification,
)
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from django.urls import resolve, reverse
from django.utils import timezone
from forum.models import ForumCategory, Thread
from graph.models import Block
from identity.models import User, UserPrivacySettings

Vis = UserPrivacySettings.Visibility


def _make_user(username: str, *, completed: bool = True, **extra: Any) -> User:
    if completed:
        extra.setdefault("onboarding_step", User.OnboardingStep.COMPLETED)
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
        **extra,
    )
    return user


def _make_category(slug: str = "general") -> ForumCategory:
    return ForumCategory.objects.create(name=slug.title(), slug=slug, description="")


def _make_forum_thread(
    author: User, category: ForumCategory, *, title: str = "Forum thread"
) -> Thread:
    return Thread.objects.create(
        title=title,
        author=author,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )


def _make_profile_thread(
    owner: User, *, author: User | None = None, title: str = "Profile thread"
) -> Thread:
    return Thread.objects.create(
        title=title,
        author=author or owner,
        content_type=ContentType.objects.get_for_model(User),
        object_id=owner.pk,
    )


def _set_privacy(user: User, **fields: Any) -> None:
    UserPrivacySettings.objects.update_or_create(user=user, defaults=fields)


def _direct_notification(
    recipient: User,
    verb: str = Notification.Verb.REPLY,
    *,
    actor: User | None = None,
    target: Any = None,
    is_read: bool = False,
    created_at: Any = None,
) -> Notification:
    content_type = (
        ContentType.objects.get_for_model(target) if target is not None else None
    )
    object_id = target.pk if target is not None else None
    notification = Notification.objects.create(
        recipient=recipient,
        actor=actor,
        verb=verb,
        content_type=content_type,
        object_id=object_id,
        is_read=is_read,
        read_at=timezone.now() if is_read else None,
        data={},
    )
    if created_at is not None:
        Notification.objects.filter(pk=notification.pk).update(created_at=created_at)
        notification.refresh_from_db()
    return notification


def _client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _row_content(content: str, notification_id: int) -> str:
    marker = f'id="notification-row-{notification_id}"'
    start = content.index(marker)
    end = content.index("</li>", start) + len("</li>")
    return content[start:end]


def _dot_markup(content: str) -> str:
    marker = content.index("data-notification-dot")
    start = content.rfind("<", 0, marker)
    end = content.index(">", marker) + 1
    return content[start:end]


def test_notification_routes_resolve_and_reverse() -> None:
    cases = [
        ("notifications", [], "/notifications/", notifications_page),
        (
            "mark_notification_read",
            [5],
            "/notifications/5/read/",
            mark_notification_read,
        ),
        (
            "mark_all_notifications_read",
            [],
            "/notifications/read-all/",
            mark_all_notifications_read,
        ),
        (
            "notification_unread_status",
            [],
            "/notifications/unread-status/",
            notification_unread_status,
        ),
        (
            "open_notification",
            [5],
            "/notifications/5/open/",
            open_notification,
        ),
        (
            "notification_item",
            [5],
            "/notifications/5/item/",
            notification_item,
        ),
        (
            "notification_events",
            [],
            "/events/notifications/",
            notification_events,
        ),
    ]
    assert NOTIFICATION_EVENTS_PATH == "/events/notifications/"
    for name, args, path, view in cases:
        assert reverse(name, args=args) == path
        match = resolve(path)
        assert match.func is view
        assert match.url_name == name


@pytest.mark.django_db
def test_notifications_page_requires_login() -> None:
    response = Client().get(reverse("notifications"))
    assert response.status_code == 302
    assert reverse("login") in response["Location"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("name", "args", "method"),
    [
        ("notification_unread_status", [], "get"),
        ("notification_item", [1], "get"),
        ("open_notification", [1], "get"),
        ("mark_notification_read", [1], "post"),
        ("mark_all_notifications_read", [], "post"),
    ],
)
def test_other_notification_routes_require_login(
    name: str, args: list[int], method: str
) -> None:
    client = Client()
    request_method = getattr(client, method)
    response = request_method(reverse(name, args=args))
    assert response.status_code == 302
    assert reverse("login") in response["Location"]


@pytest.mark.django_db
def test_cross_user_isolation_and_mark_read_404() -> None:
    viewer = _make_user("viewer")
    other = _make_user("other")
    theirs = _direct_notification(other, Notification.Verb.MENTION, actor=viewer)
    client = _client_for(viewer)

    page = client.get(reverse("notifications"))
    assert page.status_code == 200
    assert f'data-notification-id="{theirs.pk}"' not in page.content.decode()

    marked = client.post(reverse("mark_notification_read", args=[theirs.pk]))
    assert marked.status_code == 404
    theirs.refresh_from_db()
    assert theirs.is_read is False

    item = client.get(reverse("notification_item", args=[theirs.pk]))
    assert item.status_code == 404

    opened = client.get(reverse("open_notification", args=[theirs.pk]))
    assert opened.status_code == 404
    theirs.refresh_from_db()
    assert theirs.is_read is False

    mark_all = client.post(reverse("mark_all_notifications_read"))
    assert mark_all.status_code == 302
    theirs.refresh_from_db()
    assert theirs.is_read is False


@pytest.mark.django_db
def test_page_lists_own_notifications_newest_first() -> None:
    viewer = _make_user("viewer")
    other = _make_user("other")
    actor = _make_user("actor")
    base = timezone.now() - timedelta(hours=3)
    older = _direct_notification(viewer, actor=actor, created_at=base)
    newer = _direct_notification(
        viewer,
        Notification.Verb.MENTION,
        actor=actor,
        created_at=base + timedelta(hours=1),
    )
    theirs = _direct_notification(
        other, actor=actor, created_at=base + timedelta(hours=2)
    )

    response = _client_for(viewer).get(reverse("notifications"))

    assert response.status_code == 200
    assert "dashboard/notifications.html" in [
        template.name for template in response.templates
    ]
    items = response.context["notification_items"]
    assert [item.notification.pk for item in items] == [newer.pk, older.pk]
    content = response.content.decode()
    assert content.index(f'data-notification-id="{newer.pk}"') < content.index(
        f'data-notification-id="{older.pk}"'
    )
    assert f'data-notification-id="{theirs.pk}"' not in content


@pytest.mark.django_db
def test_page_paginates_twenty_per_page() -> None:
    viewer = _make_user("viewer")
    base = timezone.now() - timedelta(days=1)
    notifications = [
        _direct_notification(viewer, created_at=base + timedelta(minutes=index))
        for index in range(21)
    ]
    client = _client_for(viewer)

    first_page = client.get(reverse("notifications"))
    assert first_page.status_code == 200
    page_obj = first_page.context["page_obj"]
    assert page_obj.number == 1
    assert page_obj.paginator.count == 21
    first_items = first_page.context["notification_items"]
    assert len(first_items) == 20
    assert [item.notification.pk for item in first_items] == [
        notification.pk for notification in reversed(notifications)
    ][:20]
    assert "?page=2" in first_page.content.decode()

    second_page = client.get(reverse("notifications"), {"page": 2})
    assert second_page.status_code == 200
    assert second_page.context["page_obj"].number == 2
    second_items = second_page.context["notification_items"]
    assert [item.notification.pk for item in second_items] == [notifications[0].pk]
    assert "?page=1" in second_page.content.decode()


@pytest.mark.django_db
def test_page_htmx_request_returns_list_partial() -> None:
    viewer = _make_user("viewer")
    _direct_notification(viewer)
    client = _client_for(viewer)

    full = client.get(reverse("notifications"))
    assert full.status_code == 200
    assert b"<!DOCTYPE html>" in full.content

    partial = client.get(reverse("notifications"), HTTP_HX_REQUEST="true")
    assert partial.status_code == 200
    assert "dashboard/partials/notification_list.html" in [
        template.name for template in partial.templates
    ]
    content = partial.content.decode()
    assert "<!DOCTYPE html>" not in content
    assert 'id="notification-list-region"' in content


@pytest.mark.django_db
def test_page_empty_state() -> None:
    viewer = _make_user("viewer")
    response = _client_for(viewer).get(reverse("notifications"))
    assert response.status_code == 200
    content = response.content.decode()
    assert "No notifications yet." in content
    assert "Mark all as read" not in content
    assert "data-notification-empty" in content


@pytest.mark.django_db
def test_page_distinguishes_unread_and_read_rows() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    unread = _direct_notification(viewer, actor=actor)
    read = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=actor, is_read=True
    )

    response = _client_for(viewer).get(reverse("notifications"))
    content = response.content.decode()
    unread_row = _row_content(content, unread.pk)
    read_row = _row_content(content, read.pk)

    assert "notification-row--unread" in unread_row
    assert "notification-row--unread" not in read_row
    assert "Unread" in unread_row
    assert "Mark as read" in unread_row
    assert "Mark as read" not in read_row
    assert (
        f'action="{reverse("mark_notification_read", args=[unread.pk])}"' in unread_row
    )
    assert f'data-notification-id="{read.pk}"' in read_row


@pytest.mark.django_db
def test_page_actor_null_and_deleted_fall_back_to_neutral_copy() -> None:
    viewer = _make_user("viewer")
    _direct_notification(viewer, Notification.Verb.REPLY, actor=None)
    actor = _make_user("actor")
    deleted = _direct_notification(viewer, Notification.Verb.MENTION, actor=actor)
    _direct_notification(viewer, Notification.Verb.LIKE, actor=None)
    actor.delete()
    deleted.refresh_from_db()
    assert deleted.actor_id is None

    content = _client_for(viewer).get(reverse("notifications")).content.decode()
    assert "Someone replied to your post" in content
    assert "Someone mentioned you" in content
    assert "Someone liked your post" in content


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("verb", "expected"),
    [
        (Notification.Verb.REPLY, "actor replied to your post"),
        (Notification.Verb.MENTION, "actor mentioned you"),
        (
            Notification.Verb.CONNECTION_REQUEST,
            "actor sent you a connection request",
        ),
        (
            Notification.Verb.CONNECTION_ACCEPTED,
            "actor accepted your connection request",
        ),
        (Notification.Verb.PROFILE_POST, "actor posted on your profile"),
        (Notification.Verb.LIKE, "actor liked your post"),
        (Notification.Verb.MODERATION_ACTION, "actor took a moderation action"),
    ],
)
def test_verb_copy_uses_accessible_actor(verb: str, expected: str) -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    _direct_notification(viewer, verb, actor=actor)
    content = _client_for(viewer).get(reverse("notifications")).content.decode()
    assert expected in content


@pytest.mark.django_db
def test_like_copy_uses_thread_target_label() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category, title="Liked thread")
    _direct_notification(viewer, Notification.Verb.LIKE, actor=actor, target=thread)

    content = _client_for(viewer).get(reverse("notifications")).content.decode()
    assert "actor liked your thread" in content


@pytest.mark.django_db
def test_accessible_target_links_to_thread() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category, title="Visible thread")
    notification = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=actor, target=thread
    )

    response = _client_for(viewer).get(reverse("notifications"))
    row = _row_content(response.content.decode(), notification.pk)
    expected_url = reverse("open_notification", args=[notification.pk])
    assert f'href="{expected_url}"' in row
    assert "actor replied to your post" in row
    assert "Content no longer available." not in row


@pytest.mark.django_db
def test_open_notification_marks_read_and_redirects_to_target() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category, title="Visible thread")
    notification = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=actor, target=thread
    )
    client = _client_for(viewer)
    target_url = reverse("thread_detail", args=[category.slug, thread.pk])

    response = client.get(reverse("open_notification", args=[notification.pk]))

    assert response.status_code == 302
    assert response["Location"] == target_url
    notification.refresh_from_db()
    assert notification.is_read is True
    assert notification.read_at is not None
    read_at = notification.read_at

    second = client.get(reverse("open_notification", args=[notification.pk]))

    assert second.status_code == 302
    assert second["Location"] == target_url
    notification.refresh_from_db()
    assert notification.read_at == read_at


@pytest.mark.django_db
def test_open_notification_target_gone_marks_read_and_falls_back() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    category = _make_category()
    thread = _make_forum_thread(actor, category, title="Gone thread")
    notification = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=actor, target=thread
    )
    thread.delete()

    response = _client_for(viewer).get(
        reverse("open_notification", args=[notification.pk])
    )

    assert response.status_code == 302
    assert response["Location"] == reverse("notifications")
    notification.refresh_from_db()
    assert notification.is_read is True


@pytest.mark.django_db
def test_open_notification_post_returns_405_and_leaves_unread() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    notification = _direct_notification(viewer, Notification.Verb.MENTION, actor=actor)
    client = _client_for(viewer)

    response = client.post(reverse("open_notification", args=[notification.pk]))

    assert response.status_code == 405
    notification.refresh_from_db()
    assert notification.is_read is False


@pytest.mark.django_db
def test_open_notification_missing_returns_404() -> None:
    viewer = _make_user("viewer")

    response = _client_for(viewer).get(reverse("open_notification", args=[999999]))

    assert response.status_code == 404


@pytest.mark.django_db
def test_private_target_shows_unavailable_without_leaking_details() -> None:
    viewer = _make_user("viewer")
    owner = _make_user("owner")
    actor = _make_user("poster")
    _set_privacy(
        owner,
        profile_visibility=Vis.AUTHENTICATED,
        profile_posts_visibility=Vis.PRIVATE,
    )
    thread = _make_profile_thread(owner, author=actor, title="Secret profile thread")
    notification = _direct_notification(
        viewer, Notification.Verb.PROFILE_POST, actor=actor, target=thread
    )

    response = _client_for(viewer).get(reverse("notifications"))
    content = response.content.decode()
    row = _row_content(content, notification.pk)
    assert "Content no longer available." in row
    assert 'href="' not in row
    assert "Someone posted on your profile" in row
    assert "poster posted on your profile" not in content
    assert "Secret profile thread" not in content
    assert actor.username not in row


@pytest.mark.django_db
def test_blocked_actor_target_shows_unavailable_without_actor_copy() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("blockedactor")
    category = _make_category("blocked-forum")
    thread = _make_forum_thread(actor, category)
    notification = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=actor, target=thread
    )
    Block.objects.create(blocker=viewer, blocked=actor)

    response = _client_for(viewer).get(reverse("notifications"))
    row = _row_content(response.content.decode(), notification.pk)
    assert "Content no longer available." in row
    assert 'href="' not in row
    assert "Someone replied to your post" in row
    assert "blockedactor replied to your post" not in row


@pytest.mark.django_db
def test_deleted_target_shows_unavailable() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    category = _make_category("deleted-forum")
    thread = _make_forum_thread(actor, category)
    notification = _direct_notification(
        viewer, Notification.Verb.REPLY, actor=actor, target=thread
    )
    thread.delete()

    response = _client_for(viewer).get(reverse("notifications"))
    row = _row_content(response.content.decode(), notification.pk)
    assert "Content no longer available." in row
    assert 'href="' not in row


@pytest.mark.django_db
def test_mark_one_read_own_and_idempotent() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    notification = _direct_notification(viewer, actor=actor)
    client = _client_for(viewer)

    first = client.post(reverse("mark_notification_read", args=[notification.pk]))
    assert first.status_code == 302
    assert first["Location"] == reverse("notifications")
    notification.refresh_from_db()
    assert notification.is_read is True
    assert notification.read_at is not None
    read_at = notification.read_at

    second = client.post(reverse("mark_notification_read", args=[notification.pk]))
    assert second.status_code == 302
    notification.refresh_from_db()
    assert notification.read_at == read_at


@pytest.mark.django_db
def test_mark_one_read_missing_returns_404() -> None:
    viewer = _make_user("viewer")
    response = _client_for(viewer).post(
        reverse("mark_notification_read", args=[999999])
    )
    assert response.status_code == 404


@pytest.mark.django_db
def test_mark_read_get_returns_405() -> None:
    viewer = _make_user("viewer")
    notification = _direct_notification(viewer)
    response = _client_for(viewer).get(
        reverse("mark_notification_read", args=[notification.pk])
    )
    assert response.status_code == 405
    notification.refresh_from_db()
    assert notification.is_read is False


@pytest.mark.django_db
def test_mark_one_read_htmx_returns_updated_row_and_oob_dot() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    _direct_notification(viewer, actor=actor)
    notification = _direct_notification(viewer, Notification.Verb.MENTION, actor=actor)
    client = _client_for(viewer)

    response = client.post(
        reverse("mark_notification_read", args=[notification.pk]),
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    content = response.content.decode()
    row = _row_content(content, notification.pk)
    assert "notification-row--unread" not in row
    assert "Mark as read" not in row
    assert 'hx-swap-oob="true"' in content
    dot = _dot_markup(content)
    assert 'data-has-unread="true"' in dot
    assert " hidden" not in dot


@pytest.mark.django_db
def test_mark_last_unread_htmx_hides_dot() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    notification = _direct_notification(viewer, actor=actor)
    client = _client_for(viewer)

    response = client.post(
        reverse("mark_notification_read", args=[notification.pk]),
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert "Mark as read" not in content
    assert 'hx-swap-oob="true"' in content
    dot = _dot_markup(content)
    assert 'data-has-unread="false"' in dot
    assert " hidden" in dot


@pytest.mark.django_db
def test_mark_all_read_marks_only_own_and_hides_dot() -> None:
    viewer = _make_user("viewer")
    other = _make_user("other")
    actor = _make_user("actor")
    first = _direct_notification(viewer, actor=actor)
    second = _direct_notification(viewer, Notification.Verb.MENTION, actor=actor)
    already_read = _direct_notification(viewer, actor=actor, is_read=True)
    other_unread = _direct_notification(other, actor=actor)
    previous_read_at = already_read.read_at
    client = _client_for(viewer)

    response = client.post(reverse("mark_all_notifications_read"))
    assert response.status_code == 302
    assert response["Location"] == reverse("notifications")
    first.refresh_from_db()
    second.refresh_from_db()
    already_read.refresh_from_db()
    other_unread.refresh_from_db()
    assert first.is_read is True
    assert second.is_read is True
    assert first.read_at is not None
    assert second.read_at is not None
    assert already_read.read_at == previous_read_at
    assert other_unread.is_read is False

    dot_response = client.get(reverse("notification_unread_status"))
    dot_content = dot_response.content.decode()
    assert dot_response.status_code == 200
    assert 'data-has-unread="false"' in dot_content
    assert " hidden" in dot_content


@pytest.mark.django_db
def test_mark_all_read_htmx_returns_refreshed_list_and_dot() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    first = _direct_notification(viewer, actor=actor)
    second = _direct_notification(viewer, Notification.Verb.MENTION, actor=actor)
    client = _client_for(viewer)

    response = client.post(
        reverse("mark_all_notifications_read"),
        HTTP_HX_REQUEST="true",
    )
    assert response.status_code == 200
    content = response.content.decode()
    assert 'id="notification-list-region"' in content
    assert "Mark all as read" not in content
    assert "notification-row--unread" not in content
    assert f'data-notification-id="{first.pk}"' in content
    assert f'data-notification-id="{second.pk}"' in content
    assert 'hx-swap-oob="true"' in content
    dot = _dot_markup(content)
    assert 'data-has-unread="false"' in dot
    assert " hidden" in dot


@pytest.mark.django_db
def test_mark_all_read_get_returns_405() -> None:
    viewer = _make_user("viewer")
    notification = _direct_notification(viewer)
    response = _client_for(viewer).get(reverse("mark_all_notifications_read"))
    assert response.status_code == 405
    notification.refresh_from_db()
    assert notification.is_read is False


@pytest.mark.django_db
def test_mark_all_read_non_htmx_redirect_preserves_valid_page_only() -> None:
    viewer = _make_user("viewer")
    client = _client_for(viewer)
    with_page = client.post(reverse("mark_all_notifications_read"), {"page": "2"})
    assert with_page.status_code == 302
    assert with_page["Location"] == f"{reverse('notifications')}?page=2"
    unsafe = client.post(reverse("mark_all_notifications_read"), {"page": "evil"})
    assert unsafe.status_code == 302
    assert unsafe["Location"] == reverse("notifications")


@pytest.mark.django_db
def test_unread_status_requires_login_and_reflects_state() -> None:
    anonymous = Client().get(reverse("notification_unread_status"))
    assert anonymous.status_code == 302
    assert reverse("login") in anonymous["Location"]

    viewer = _make_user("viewer")
    client = _client_for(viewer)
    empty = client.get(reverse("notification_unread_status"))
    assert empty.status_code == 200
    empty_content = empty.content.decode()
    assert 'data-has-unread="false"' in empty_content
    assert " hidden" in empty_content

    notification = _direct_notification(viewer)
    unread = client.get(reverse("notification_unread_status"))
    unread_content = unread.content.decode()
    assert unread.status_code == 200
    assert 'data-has-unread="true"' in unread_content
    assert " hidden" not in unread_content

    client.post(reverse("mark_notification_read", args=[notification.pk]))
    after = client.get(reverse("notification_unread_status"))
    after_content = after.content.decode()
    assert 'data-has-unread="false"' in after_content
    assert " hidden" in after_content
    assert client.post(reverse("notification_unread_status")).status_code == 405


@pytest.mark.django_db
def test_notification_item_endpoint_is_owner_scoped() -> None:
    viewer = _make_user("viewer")
    other = _make_user("other")
    actor = _make_user("actor")
    own = _direct_notification(viewer, actor=actor)
    theirs = _direct_notification(other, actor=actor)
    client = _client_for(viewer)

    response = client.get(reverse("notification_item", args=[own.pk]))
    assert response.status_code == 200
    assert f'data-notification-id="{own.pk}"' in response.content.decode()
    assert client.get(reverse("notification_item", args=[theirs.pk])).status_code == 404
    assert client.get(reverse("notification_item", args=[999999])).status_code == 404
    assert client.post(reverse("notification_item", args=[own.pk])).status_code == 405
    assert Client().get(reverse("notification_item", args=[own.pk])).status_code == 302


@pytest.mark.django_db
def test_base_template_has_realtime_client_markers() -> None:
    viewer = _make_user("viewer")
    response = _client_for(viewer).get(reverse("home"))
    assert response.status_code == 200
    content = response.content.decode()
    assert "EventSource(" in content
    assert 'addEventListener("notification"' in content
    assert 'document.addEventListener("visibilitychange"' in content
    assert "document.hidden" in content
    assert "eventSource.close();" in content
    assert 'window.addEventListener("pagehide", closeEvents);' in content
    assert "pollIntervalMs = 30000" in content
    assert "setInterval(pollNotifications, pollIntervalMs)" in content
    assert "htmx.ajax" in content
    assert 'hx-get="/notifications/unread-status/"' in content
    assert 'hx-trigger="load"' in content
    assert "data-notification-dot" in content
    assert 'var notificationsUrl = "/notifications/";' in content
    assert 'var itemUrlBase = "/notifications/0/item/";' in content
    assert '<link rel="icon" href="data:image/svg+xml,' in content
    assert "data-notification-mark-all" in content
    assert 'if (!document.querySelector("[data-notification-mark-all]")) {' in content
    assert (
        'return itemUrlBase.replace(/\\/0(\\/|$)/, "/" + String(id) + "$1");' in content
    )
    assert "notification-count" not in content
    assert "notification-badge" not in content


@pytest.mark.django_db
def test_unread_notifications_page_has_mark_all_read_form_marker() -> None:
    viewer = _make_user("viewer")
    actor = _make_user("actor")
    _direct_notification(viewer, actor=actor)
    content = _client_for(viewer).get(reverse("notifications")).content.decode()
    assert "data-notification-mark-all" in content
    assert "Mark all as read" in content


@pytest.mark.django_db
def test_anonymous_page_has_no_notification_client_or_dot() -> None:
    response = Client().get(reverse("login"))
    assert response.status_code == 200
    content = response.content.decode()
    assert "EventSource(" not in content
    assert "data-notification-dot" not in content
    assert 'hx-get="/notifications/unread-status/"' not in content


@pytest.mark.django_db
def test_incomplete_onboarding_user_has_no_realtime_client_and_routes_redirect() -> (
    None
):
    user = _make_user(
        "setup",
        completed=False,
        email_verified_at=timezone.now(),
        onboarding_step=User.OnboardingStep.PROFILE_SETUP,
    )
    client = _client_for(user)

    onboarding = client.get(reverse("onboarding"))
    assert onboarding.status_code == 200
    onboarding_content = onboarding.content.decode()
    assert "EventSource(" not in onboarding_content
    assert "data-notification-dot" not in onboarding_content
    assert 'hx-get="/notifications/unread-status/"' not in onboarding_content

    for url in (
        reverse("notifications"),
        reverse("notification_unread_status"),
        reverse("notification_item", args=[1]),
    ):
        response = client.get(url)
        assert response.status_code == 302
        assert reverse("onboarding") in response["Location"]

    mark_all = client.post(reverse("mark_all_notifications_read"))
    assert mark_all.status_code == 302
    assert reverse("onboarding") in mark_all["Location"]
