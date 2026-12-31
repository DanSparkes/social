"""Subscription, mute, and personal feed services for the dashboard.

Subscriptions and mutes target an allowlist of content types (users, forum
categories, and threads). The personal feed aggregates activity from subscribed
sources, applies visibility, mute, and block filters, deduplicates events, and
returns cursor-paginated immutable feed items.
"""

from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import TypeVar, cast

from dashboard import notifications as notification_service
from dashboard.models import Mute, Notification, Subscription, validate_target
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.core.paginator import Page, Paginator
from django.db import IntegrityError, models, transaction
from django.db.models import CharField, Exists, OuterRef, Q, QuerySet, Value
from django.db.models.functions import Cast, Concat
from django.urls import reverse
from django.utils.html import strip_tags
from forum.models import ForumCategory, Post, Thread
from graph.models import Block
from graph.permissions import can_view_profile_posts
from identity.models import User

logger = logging.getLogger(__name__)

__all__ = [
    "FeedItem",
    "FeedPage",
    "NotificationItem",
    "NotificationListing",
    "build_notification_item",
    "build_notification_items",
    "get_feed_for_user",
    "get_notification_item",
    "get_notifications_for_user",
    "has_unread_notifications",
    "is_muted",
    "is_subscribed",
    "toggle_mute",
    "toggle_subscription",
]

SNIPPET_MAX_LENGTH = 200
MAX_FEED_LIMIT = 50
MUTE_REASON_MAX_LENGTH = 200
NOTIFICATIONS_PER_PAGE = 20

FEED_LOADS_COUNTER = "dashboard:feed:loads"
FEED_ITEMS_COUNTER = "dashboard:feed:items"
FEED_EMPTY_COUNTER = "dashboard:feed:empty"

_ModelT = TypeVar("_ModelT", bound=models.Model)


@dataclass(frozen=True)
class FeedItem:
    """A single immutable entry in a user's personal feed."""

    type: str
    actor: User
    target: Thread
    snippet: str
    timestamp: datetime
    url: str
    event_key: str


@dataclass(frozen=True)
class FeedPage:
    """A chronological page of feed items with an optional continuation cursor."""

    items: list[FeedItem]
    next_cursor: str | None


@dataclass(frozen=True)
class NotificationItem:
    """A notification rendered with calm copy and render-time link safety."""

    notification: Notification
    copy: str
    url: str | None
    is_accessible: bool


@dataclass(frozen=True)
class NotificationListing:
    """One paginated slice of a user's notifications with unread state."""

    page_obj: Page
    items: list[NotificationItem]
    has_unread: bool


def _increment_counter(key: str, amount: int = 1) -> None:
    """Best-effort cache counter update; cache failures never break the feed."""
    try:
        if not cache.add(key, amount, timeout=None):
            cache.incr(key, amount)
    except Exception:
        logger.debug("dashboard.counter_unavailable", extra={"counter_key": key})


def _plain_snippet(text: str | None, max_length: int = SNIPPET_MAX_LENGTH) -> str:
    """Return plain text shortened for a feed snippet (never raw HTML)."""
    if not text:
        return ""
    plain = strip_tags(str(text))
    collapsed = " ".join(plain.split())
    return collapsed[:max_length]


def _coerce_target_id(value: object) -> int:
    """Coerce a toggle target id from an int or numeric string."""
    if isinstance(value, bool) or value is None:
        raise ValueError("Invalid target.")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError as exc:
            raise ValueError("Invalid target.") from exc
    raise ValueError("Invalid target.")


def _resolve_toggle_target(
    content_type_id: int, object_id: int
) -> tuple[ContentType, int]:
    """Validate toggle inputs and return the resolved content type and object id."""
    content_type_id = _coerce_target_id(content_type_id)
    object_id = _coerce_target_id(object_id)
    content_type = ContentType.objects.filter(pk=content_type_id).first()
    if content_type is None:
        raise ValueError("Invalid target.")
    try:
        validate_target(content_type, object_id)
    except ValidationError as exc:
        raise ValueError("Invalid target.") from exc
    return content_type, object_id


def _toggle_row(
    model: type[Mute | Subscription],
    *,
    user: User,
    content_type: ContentType,
    object_id: int,
    defaults: dict[str, object] | None = None,
) -> bool:
    with transaction.atomic():
        deleted, _ = model.objects.filter(
            user=user,
            content_type=content_type,
            object_id=object_id,
        ).delete()
        if deleted:
            return False
        try:
            with transaction.atomic():
                model.objects.create(
                    user=user,
                    content_type=content_type,
                    object_id=object_id,
                    **(defaults or {}),
                )
        except IntegrityError:
            logger.info(
                "dashboard.toggle.race_resolved",
                extra={
                    "user_id": user.pk,
                    "content_type": f"{content_type.app_label}.{content_type.model}",
                    "content_type_id": content_type.pk,
                    "object_id": object_id,
                    "model": model.__name__,
                },
            )
        return True


def toggle_subscription(user: User, content_type_id: int, object_id: int) -> bool:
    """Toggle a subscription and return whether the target is now subscribed."""
    content_type, object_id = _resolve_toggle_target(content_type_id, object_id)
    active = _toggle_row(
        Subscription,
        user=user,
        content_type=content_type,
        object_id=object_id,
    )
    action = "subscribe" if active else "unsubscribe"
    logger.info(
        "dashboard.subscription.toggled",
        extra={
            "user_id": user.pk,
            "content_type": f"{content_type.app_label}.{content_type.model}",
            "content_type_id": content_type.pk,
            "object_id": object_id,
            "action": action,
        },
    )
    return active


def toggle_mute(
    user: User, content_type_id: int, object_id: int, reason: str = ""
) -> bool:
    """Toggle a mute and return whether the target is now muted."""
    if not isinstance(reason, str) or len(reason) > MUTE_REASON_MAX_LENGTH:
        raise ValueError("Invalid mute reason.")
    content_type, object_id = _resolve_toggle_target(content_type_id, object_id)
    active = _toggle_row(
        Mute,
        user=user,
        content_type=content_type,
        object_id=object_id,
        defaults={"reason": reason},
    )
    action = "mute" if active else "unmute"
    logger.info(
        "dashboard.mute.toggled",
        extra={
            "user_id": user.pk,
            "content_type": f"{content_type.app_label}.{content_type.model}",
            "content_type_id": content_type.pk,
            "object_id": object_id,
            "action": action,
        },
    )
    return active


def _content_object_pk(content_object: object) -> int | None:
    if content_object is None:
        return None
    pk = getattr(content_object, "pk", None)
    if not isinstance(pk, int) or isinstance(pk, bool) or pk <= 0:
        return None
    return pk


def is_subscribed(user: User, content_object: object) -> bool:
    """Return whether ``user`` is subscribed to ``content_object``."""
    if user is None or getattr(user, "pk", None) is None:
        return False
    pk = _content_object_pk(content_object)
    if pk is None:
        return False
    content_type = ContentType.objects.get_for_model(cast(models.Model, content_object))
    return Subscription.objects.filter(
        user=user, content_type=content_type, object_id=pk
    ).exists()


def is_muted(user: User, content_object: object) -> bool:
    """Return whether ``user`` has muted ``content_object``."""
    if user is None or getattr(user, "pk", None) is None:
        return False
    pk = _content_object_pk(content_object)
    if pk is None:
        return False
    content_type = ContentType.objects.get_for_model(cast(models.Model, content_object))
    return Mute.objects.filter(
        user=user, content_type=content_type, object_id=pk
    ).exists()


def _encode_cursor(timestamp: datetime, event_key: str) -> str:
    payload = json.dumps(
        {"ts": timestamp.isoformat(), "key": event_key},
        separators=(",", ":"),
        sort_keys=True,
    )
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: object) -> tuple[datetime, str]:
    if not isinstance(cursor, str) or not cursor:
        raise ValueError("Invalid cursor.")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(decoded.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError
        timestamp_raw = payload.get("ts")
        event_key = payload.get("key")
        if (
            not isinstance(timestamp_raw, str)
            or not isinstance(event_key, str)
            or not event_key
        ):
            raise ValueError
        timestamp = datetime.fromisoformat(timestamp_raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid cursor.") from exc
    if timestamp.tzinfo is None:
        raise ValueError("Invalid cursor.")
    return timestamp, event_key


def _get_content_types() -> tuple[ContentType, ContentType, ContentType]:
    content_types = ContentType.objects.get_for_models(User, ForumCategory, Thread)
    return (
        content_types[User],
        content_types[ForumCategory],
        content_types[Thread],
    )


def _subscription_sets(
    user: User,
    user_ct: ContentType,
    category_ct: ContentType,
    thread_ct: ContentType,
) -> tuple[set[int], set[int], set[int]]:
    subscribed_users: set[int] = set()
    subscribed_categories: set[int] = set()
    subscribed_threads: set[int] = set()
    rows = Subscription.objects.filter(user=user).values_list(
        "content_type_id", "object_id"
    )
    for content_type_id, object_id in rows:
        if content_type_id == user_ct.pk:
            subscribed_users.add(object_id)
        elif content_type_id == category_ct.pk:
            subscribed_categories.add(object_id)
        elif content_type_id == thread_ct.pk:
            subscribed_threads.add(object_id)
    return subscribed_users, subscribed_categories, subscribed_threads


def _mute_sets(
    user: User,
    user_ct: ContentType,
    category_ct: ContentType,
    thread_ct: ContentType,
) -> tuple[set[int], set[int], set[int]]:
    muted_users: set[int] = set()
    muted_categories: set[int] = set()
    muted_threads: set[int] = set()
    rows = Mute.objects.filter(user=user).values_list("content_type_id", "object_id")
    for content_type_id, object_id in rows:
        if content_type_id == user_ct.pk:
            muted_users.add(object_id)
        elif content_type_id == category_ct.pk:
            muted_categories.add(object_id)
        elif content_type_id == thread_ct.pk:
            muted_threads.add(object_id)
    return muted_users, muted_categories, muted_threads


def _active_blocked_user_ids(user: User) -> set[int]:
    rows = Block.objects.filter(
        Q(blocker_id=user.pk) | Q(blocked_id=user.pk),
        removed_at__isnull=True,
    ).values_list("blocker_id", "blocked_id")
    blocked: set[int] = set()
    for blocker_id, blocked_id in rows:
        if blocker_id == user.pk:
            blocked.add(blocked_id)
        if blocked_id == user.pk:
            blocked.add(blocker_id)
    blocked.discard(user.pk)
    return blocked


def _bound_queryset(
    queryset: QuerySet[_ModelT],
    *,
    key_prefix: str,
    cursor_position: tuple[datetime, str] | None,
    limit: int,
) -> QuerySet[_ModelT]:
    queryset = queryset.annotate(
        _event_key=Concat(
            Value(key_prefix, output_field=CharField()),
            Cast("pk", CharField()),
            output_field=CharField(),
        )
    )
    if cursor_position is not None:
        cursor_timestamp, cursor_key = cursor_position
        queryset = queryset.filter(
            Q(created_at__lt=cursor_timestamp)
            | Q(created_at=cursor_timestamp, _event_key__lt=cursor_key)
        )
    return queryset.order_by("-created_at", "-_event_key")[:limit]


def _exclude_initial_posts(queryset: QuerySet[Post]) -> QuerySet[Post]:
    earlier_posts = (
        Post.objects.filter(thread_id=OuterRef("thread_id"))
        .filter(
            Q(created_at__lt=OuterRef("created_at"))
            | Q(created_at=OuterRef("created_at"), pk__lt=OuterRef("pk"))
        )
        .order_by()
    )
    return queryset.annotate(_has_earlier_post=Exists(earlier_posts)).filter(
        _has_earlier_post=True
    )


def _can_view_profile_for_feed(
    viewer: User,
    owner: User | None,
    cache_for_owner: dict[int, bool],
    owner_id: int,
) -> bool:
    if owner_id in cache_for_owner:
        return cache_for_owner[owner_id]
    allowed = owner is not None and can_view_profile_posts(viewer, owner, audit=False)
    cache_for_owner[owner_id] = allowed
    return allowed


def _add_event(events: dict[str, FeedItem], item: FeedItem) -> None:
    events.setdefault(item.event_key, item)


def _visible_threads(
    queryset: QuerySet[Thread], *, can_see_hidden: bool
) -> QuerySet[Thread]:
    if can_see_hidden:
        return queryset
    return queryset.filter(is_hidden=False)


def _visible_posts(queryset: QuerySet[Post], *, can_see_hidden: bool) -> QuerySet[Post]:
    if can_see_hidden:
        return queryset
    return queryset.filter(is_hidden=False, thread__is_hidden=False)


def _build_events(
    viewer: User,
    *,
    user_ct: ContentType,
    category_ct: ContentType,
    subscribed_user_ids: set[int],
    subscribed_category_ids: set[int],
    subscribed_thread_ids: set[int],
    muted_user_ids: set[int],
    muted_category_ids: set[int],
    muted_thread_ids: set[int],
    blocked_user_ids: set[int],
    cursor_position: tuple[datetime, str] | None,
    limit: int,
) -> list[FeedItem]:
    suppressed_user_ids = blocked_user_ids | muted_user_ids
    source_limit = limit + 1
    can_see_hidden = bool(
        getattr(viewer, "is_staff", False) or getattr(viewer, "is_superuser", False)
    )

    subscribed_threads: list[Thread] = []
    if subscribed_thread_ids:
        subscribed_threads_qs = _visible_threads(
            Thread.objects.filter(pk__in=subscribed_thread_ids).select_related(
                "author"
            ),
            can_see_hidden=can_see_hidden,
        )
        subscribed_threads = list(subscribed_threads_qs)

    category_parent_ids = set(subscribed_category_ids)
    owner_ids = set(subscribed_user_ids)
    for thread in subscribed_threads:
        if thread.content_type_id == category_ct.pk:
            category_parent_ids.add(thread.object_id)
        elif thread.content_type_id == user_ct.pk:
            owner_ids.add(thread.object_id)

    categories = ForumCategory.objects.in_bulk(category_parent_ids)
    users = User.objects.select_related("privacy_settings").in_bulk(owner_ids)

    visibility_cache: dict[int, bool] = {}
    visible_owner_ids = {
        owner_id
        for owner_id in owner_ids
        if owner_id not in suppressed_user_ids
        and _can_view_profile_for_feed(
            viewer, users.get(owner_id), visibility_cache, owner_id
        )
    }
    visible_subscribed_profile_ids = visible_owner_ids & subscribed_user_ids

    available_category_ids = set(categories) - muted_category_ids
    eligible_category_ids = subscribed_category_ids & available_category_ids
    eligible_subscribed_thread_ids: set[int] = set()
    for thread in subscribed_threads:
        if thread.pk in muted_thread_ids:
            continue
        if (
            thread.content_type_id == category_ct.pk
            and thread.object_id in available_category_ids
        ) or (
            thread.content_type_id == user_ct.pk
            and thread.object_id in visible_owner_ids
        ):
            eligible_subscribed_thread_ids.add(thread.pk)

    events: dict[str, FeedItem] = {}

    forum_thread_events: list[Thread] = []
    if eligible_category_ids:
        forum_threads = _visible_threads(
            Thread.objects.filter(
                content_type=category_ct,
                object_id__in=eligible_category_ids,
            ).exclude(pk__in=muted_thread_ids),
            can_see_hidden=can_see_hidden,
        )
        if suppressed_user_ids:
            forum_threads = forum_threads.exclude(author_id__in=suppressed_user_ids)
        forum_thread_events = list(
            _bound_queryset(
                forum_threads.select_related("author"),
                key_prefix="thread:",
                cursor_position=cursor_position,
                limit=source_limit,
            )
        )

    profile_thread_events: list[Thread] = []
    if visible_subscribed_profile_ids:
        profile_threads = _visible_threads(
            Thread.objects.filter(
                content_type=user_ct,
                object_id__in=visible_subscribed_profile_ids,
            ).exclude(pk__in=muted_thread_ids),
            can_see_hidden=can_see_hidden,
        )
        if suppressed_user_ids:
            profile_threads = profile_threads.exclude(author_id__in=suppressed_user_ids)
        profile_thread_events = list(
            _bound_queryset(
                profile_threads.select_related("author"),
                key_prefix="thread:",
                cursor_position=cursor_position,
                limit=source_limit,
            )
        )

    subscribed_thread_posts: list[Post] = []
    if eligible_subscribed_thread_ids:
        thread_posts = _visible_posts(
            Post.objects.filter(thread_id__in=eligible_subscribed_thread_ids),
            can_see_hidden=can_see_hidden,
        )
        if suppressed_user_ids:
            thread_posts = thread_posts.exclude(author_id__in=suppressed_user_ids)
        thread_posts = _exclude_initial_posts(thread_posts).select_related("author")
        subscribed_thread_posts = list(
            _bound_queryset(
                thread_posts,
                key_prefix="post:",
                cursor_position=cursor_position,
                limit=source_limit,
            )
        )

    profile_posts: list[Post] = []
    if visible_subscribed_profile_ids:
        profile_space_posts = _visible_posts(
            Post.objects.filter(
                thread__content_type=user_ct,
                thread__object_id__in=visible_subscribed_profile_ids,
            ).exclude(thread_id__in=muted_thread_ids),
            can_see_hidden=can_see_hidden,
        )
        if suppressed_user_ids:
            profile_space_posts = profile_space_posts.exclude(
                author_id__in=suppressed_user_ids
            )
        profile_space_posts = _exclude_initial_posts(
            profile_space_posts
        ).select_related("author")
        profile_posts = list(
            _bound_queryset(
                profile_space_posts,
                key_prefix="post:",
                cursor_position=cursor_position,
                limit=source_limit,
            )
        )

    selected_threads = forum_thread_events + profile_thread_events
    threads_by_id = {thread.pk: thread for thread in subscribed_threads}
    threads_by_id.update({thread.pk: thread for thread in selected_threads})

    selected_posts = subscribed_thread_posts + profile_posts
    missing_thread_ids = {
        post.thread_id for post in selected_posts
    } - threads_by_id.keys()
    if missing_thread_ids:
        missing_threads = _visible_threads(
            Thread.objects.filter(pk__in=missing_thread_ids).select_related("author"),
            can_see_hidden=can_see_hidden,
        )
        threads_by_id.update(missing_threads.in_bulk())

    for thread in selected_threads:
        actor = cast(User, thread.author)
        if thread.content_type_id == category_ct.pk:
            category = categories.get(thread.object_id)
            if category is None:
                continue
            _add_event(
                events,
                FeedItem(
                    type="forum_thread",
                    actor=actor,
                    target=thread,
                    snippet=_plain_snippet(thread.title),
                    timestamp=thread.created_at,
                    url=reverse("thread_detail", args=[category.slug, thread.pk]),
                    event_key=f"thread:{thread.pk}",
                ),
            )
        elif thread.content_type_id == user_ct.pk:
            owner = users.get(thread.object_id)
            if owner is None:
                continue
            _add_event(
                events,
                FeedItem(
                    type="profile_thread",
                    actor=actor,
                    target=thread,
                    snippet=_plain_snippet(thread.title),
                    timestamp=thread.created_at,
                    url=reverse("profile", args=[owner.username]),
                    event_key=f"thread:{thread.pk}",
                ),
            )

    for post in selected_posts:
        post_thread = threads_by_id.get(post.thread_id)
        if post_thread is None:
            continue
        actor = cast(User, post.author)
        if post_thread.content_type_id == category_ct.pk:
            if post_thread.pk not in eligible_subscribed_thread_ids:
                continue
            category = categories.get(post_thread.object_id)
            if category is None:
                continue
            url = reverse("thread_detail", args=[category.slug, post_thread.pk])
            event_type = "thread_post"
        elif post_thread.content_type_id == user_ct.pk:
            owner = users.get(post_thread.object_id)
            if owner is None:
                continue
            subscribed_thread = post_thread.pk in eligible_subscribed_thread_ids
            subscribed_owner = post_thread.object_id in visible_subscribed_profile_ids
            if not subscribed_thread and not subscribed_owner:
                continue
            url = reverse("profile", args=[owner.username])
            event_type = "thread_post" if subscribed_thread else "profile_post"
        else:
            continue
        _add_event(
            events,
            FeedItem(
                type=event_type,
                actor=actor,
                target=post_thread,
                snippet=_plain_snippet(post.content),
                timestamp=post.created_at,
                url=url,
                event_key=f"post:{post.pk}",
            ),
        )

    return sorted(
        events.values(),
        key=lambda item: (item.timestamp, item.event_key),
        reverse=True,
    )


def get_feed_for_user(
    user: User, cursor: str | None = None, limit: int = 20
) -> FeedPage:
    """Return a cursor-paginated chronological feed for ``user``."""
    start = time.perf_counter()
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("Limit must be a positive integer.")
    effective_limit = min(limit, MAX_FEED_LIMIT)
    cursor_position = _decode_cursor(cursor) if cursor is not None else None

    user_ct, category_ct, thread_ct = _get_content_types()
    subscribed_user_ids, subscribed_category_ids, subscribed_thread_ids = (
        _subscription_sets(user, user_ct, category_ct, thread_ct)
    )
    muted_user_ids, muted_category_ids, muted_thread_ids = _mute_sets(
        user, user_ct, category_ct, thread_ct
    )
    blocked_user_ids = _active_blocked_user_ids(user)

    ordered = _build_events(
        user,
        user_ct=user_ct,
        category_ct=category_ct,
        subscribed_user_ids=subscribed_user_ids,
        subscribed_category_ids=subscribed_category_ids,
        subscribed_thread_ids=subscribed_thread_ids,
        muted_user_ids=muted_user_ids,
        muted_category_ids=muted_category_ids,
        muted_thread_ids=muted_thread_ids,
        blocked_user_ids=blocked_user_ids,
        cursor_position=cursor_position,
        limit=effective_limit,
    )

    page_items = ordered[:effective_limit]
    next_cursor = (
        _encode_cursor(page_items[-1].timestamp, page_items[-1].event_key)
        if len(ordered) > effective_limit and page_items
        else None
    )

    duration_ms = round((time.perf_counter() - start) * 1000, 2)
    logger.info(
        "dashboard.feed.loaded",
        extra={
            "user_id": user.pk,
            "duration_ms": duration_ms,
            "item_count": len(page_items),
            "empty": len(page_items) == 0,
            "cursor": cursor is not None,
        },
    )
    _increment_counter(FEED_LOADS_COUNTER)
    _increment_counter(FEED_ITEMS_COUNTER, len(page_items))
    if not page_items:
        _increment_counter(FEED_EMPTY_COUNTER)

    return FeedPage(items=page_items, next_cursor=next_cursor)


_NOTIFICATION_ACTOR_COPY: dict[str, str] = {
    Notification.Verb.REPLY.value: "{actor} replied to your post",
    Notification.Verb.MENTION.value: "{actor} mentioned you",
    Notification.Verb.CONNECTION_REQUEST.value: (
        "{actor} sent you a connection request"
    ),
    Notification.Verb.CONNECTION_ACCEPTED.value: (
        "{actor} accepted your connection request"
    ),
    Notification.Verb.PROFILE_POST.value: "{actor} posted on your profile",
    Notification.Verb.MODERATION_ACTION.value: "{actor} took a moderation action",
}

_NOTIFICATION_NEUTRAL_COPY: dict[str, str] = {
    Notification.Verb.REPLY.value: "Someone replied to your post",
    Notification.Verb.MENTION.value: "Someone mentioned you",
    Notification.Verb.CONNECTION_REQUEST.value: "You received a connection request",
    Notification.Verb.CONNECTION_ACCEPTED.value: (
        "Your connection request was accepted"
    ),
    Notification.Verb.PROFILE_POST.value: "Someone posted on your profile",
    Notification.Verb.MODERATION_ACTION.value: "A moderation action was taken",
}


def _notification_actor_name(notification: Notification) -> str | None:
    if notification.actor_id is None:
        return None
    try:
        actor = notification.actor
    except ObjectDoesNotExist:
        return None
    if actor is None:
        return None
    username = getattr(actor, "username", None)
    return username if isinstance(username, str) and username else None


def _notification_copy(notification: Notification, actor_name: str | None) -> str:
    if notification.verb == Notification.Verb.LIKE.value:
        content_type = (
            notification.content_type if notification.content_type_id else None
        )
        target_label = (
            "thread"
            if content_type is not None and content_type.model == "thread"
            else "post"
        )
        if actor_name:
            return f"{actor_name} liked your {target_label}"
        return f"Someone liked your {target_label}"
    if actor_name:
        template = _NOTIFICATION_ACTOR_COPY.get(notification.verb)
        if template is not None:
            return template.format(actor=actor_name)
    return _NOTIFICATION_NEUTRAL_COPY.get(
        notification.verb, "You have a new notification"
    )


def build_notification_item(
    notification: Notification,
    user: User,
    *,
    context: notification_service.NotificationAccessContext | None = None,
) -> NotificationItem:
    """Resolve one notification's accessible URL and calm display copy."""
    accessible, url = notification_service.notification_access(
        notification, user, context=context
    )
    actor_name = _notification_actor_name(notification) if accessible and url else None
    return NotificationItem(
        notification=notification,
        copy=_notification_copy(notification, actor_name),
        url=url,
        is_accessible=accessible,
    )


def build_notification_items(
    notifications: list[Notification], user: User
) -> list[NotificationItem]:
    """Build renderable items for a page of notifications."""
    context = notification_service.NotificationAccessContext.for_notifications(
        notifications, user
    )
    return [
        build_notification_item(notification, user, context=context)
        for notification in notifications
    ]


def has_unread_notifications(user: User) -> bool:
    """Return whether ``user`` has at least one unread notification."""
    if getattr(user, "pk", None) is None:
        return False
    return Notification.objects.filter(recipient=user, is_read=False).exists()


def get_notifications_for_user(
    user: User, page_number: int | str | None = None
) -> NotificationListing:
    """Return a paginated, newest-first slice of ``user``'s notifications."""
    queryset = Notification.objects.filter(recipient=user).select_related(
        "actor", "content_type"
    )
    paginator = Paginator(queryset, NOTIFICATIONS_PER_PAGE)
    page_obj = paginator.get_page(page_number)
    items = build_notification_items(list(page_obj.object_list), user)
    return NotificationListing(
        page_obj=page_obj,
        items=items,
        has_unread=has_unread_notifications(user),
    )


def get_notification_item(user: User, notification_id: int) -> NotificationItem | None:
    """Return one of ``user``'s notifications as a renderable item, or None."""
    notification = (
        Notification.objects.filter(recipient=user, pk=notification_id)
        .select_related("actor", "content_type")
        .first()
    )
    if notification is None:
        return None
    return build_notification_item(notification, user)
