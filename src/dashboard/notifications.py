"""Notification creation, suppression, read state, and render-time URL safety.

``notify`` is the single entry point for creating in-app notifications. It
raises ``ValueError`` on invalid input and enforces self-notification
suppression, active-block suppression in either direction, recipient
preference toggles, JSON-safe payload validation, optional dedupe windows, and
transactional creation. Realtime delivery is dispatched only after the
creating transaction commits. Producers that must not fail a domain
transaction should call ``notify_best_effort`` instead, which catches and logs
notification failures without propagating them.

Callers must pass only minimal, non-identifying payload metadata in ``data``
(for example a short snippet). Usernames and emails are never logged; log
records use numeric ids only.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from datetime import timedelta
from functools import partial
from typing import Any

from dashboard import realtime
from dashboard.models import Notification, NotificationPreference
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.db import models, transaction
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from identity.models import User

logger = logging.getLogger(__name__)

__all__ = [
    "EMAIL_PREFERENCE_FIELDS",
    "IN_APP_PREFERENCE_FIELDS",
    "NOTIFICATIONS_FALLBACK_URL",
    "NotificationAccessContext",
    "get_or_create_preference",
    "mark_all_read",
    "mark_read",
    "notification_access",
    "notification_url",
    "notify",
    "notify_best_effort",
    "target_is_accessible",
]

NOTIFICATIONS_FALLBACK_URL = "/notifications/"

IN_APP_PREFERENCE_FIELDS: dict[str, str] = {
    Notification.Verb.REPLY.value: "in_app_replies",
    Notification.Verb.MENTION.value: "in_app_mentions",
    Notification.Verb.LIKE.value: "in_app_likes",
    Notification.Verb.CONNECTION_REQUEST.value: "in_app_connection_requests",
    Notification.Verb.CONNECTION_ACCEPTED.value: "in_app_connection_accepted",
    Notification.Verb.PROFILE_POST.value: "in_app_profile_posts",
    Notification.Verb.MODERATION_ACTION.value: "in_app_moderation_actions",
}

EMAIL_PREFERENCE_FIELDS: dict[str, str] = {
    Notification.Verb.REPLY.value: "email_replies",
    Notification.Verb.MENTION.value: "email_mentions",
    Notification.Verb.LIKE.value: "email_likes",
    Notification.Verb.CONNECTION_REQUEST.value: "email_connection_requests",
    Notification.Verb.CONNECTION_ACCEPTED.value: "email_connection_accepted",
    Notification.Verb.PROFILE_POST.value: "email_profile_posts",
    Notification.Verb.MODERATION_ACTION.value: "email_moderation_actions",
}


def _resolve_verb(verb: Notification.Verb | str) -> str:
    if isinstance(verb, Notification.Verb):
        return verb.value
    if not isinstance(verb, str):
        raise ValueError("Invalid notification verb.")
    try:
        return Notification.Verb(verb).value
    except ValueError as exc:
        raise ValueError("Invalid notification verb.") from exc


def _sanitize_data(data: object) -> dict[str, Any]:
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Notification data must be a JSON object.")
    try:
        serialized = json.dumps(
            data,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        decoded = json.loads(serialized)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Notification data must be JSON-safe.") from exc
    if not isinstance(decoded, dict):
        raise ValueError("Notification data must be a JSON object.")
    return decoded


def _resolve_target(
    target: models.Model | None,
) -> tuple[ContentType | None, int | None]:
    if target is None:
        return None, None
    if not isinstance(target, models.Model):
        raise ValueError("Notification target must be a saved model instance.")
    pk = getattr(target, "pk", None)
    if isinstance(pk, bool) or not isinstance(pk, int) or pk <= 0:
        raise ValueError("Notification target must be saved.")
    content_type = ContentType.objects.get_for_model(target)
    return content_type, pk


def _normalize_dedupe_window(
    dedupe_window: timedelta | float | None,
) -> timedelta | None:
    if dedupe_window is None:
        return None
    if isinstance(dedupe_window, timedelta):
        window = dedupe_window
    elif isinstance(dedupe_window, (int, float)) and not isinstance(
        dedupe_window, bool
    ):
        window = timedelta(seconds=float(dedupe_window))
    else:
        raise ValueError("dedupe_window must be a timedelta or number of seconds.")
    if window <= timedelta(0):
        raise ValueError("dedupe_window must be positive.")
    return window


def get_or_create_preference(user: User) -> NotificationPreference:
    """Return the user's preference row, creating defaults if it is missing."""
    preference, _ = NotificationPreference.objects.get_or_create(user=user)
    return preference


def _is_saved_user(user: object) -> bool:
    pk = getattr(user, "pk", None)
    return isinstance(pk, int) and not isinstance(pk, bool) and pk > 0


def notify(
    recipient: User,
    verb: Notification.Verb | str,
    actor: User | None = None,
    target: models.Model | None = None,
    data: dict[str, Any] | None = None,
    *,
    dedupe_window: timedelta | float | None = None,
) -> Notification | None:
    """Create a notification for ``recipient`` or return ``None`` if suppressed.

    Suppression rules: self-notifications, active blocks in either direction,
    recipient in-app preference disabled for the verb, invalid/deleted target
    access is not checked at creation time (targets are re-checked at render
    time), and duplicates within ``dedupe_window``.
    """
    if not _is_saved_user(recipient):
        raise ValueError("Notification recipient must be saved.")
    recipient_pk = recipient.pk
    recipient_id = recipient_pk if isinstance(recipient_pk, int) else 0

    actor_pk: int | None = None
    if actor is not None:
        if not _is_saved_user(actor):
            raise ValueError("Notification actor must be saved or omitted.")
        raw_actor_pk = actor.pk
        actor_pk = raw_actor_pk if isinstance(raw_actor_pk, int) else None

    verb_value = _resolve_verb(verb)
    data_payload = _sanitize_data(data)
    content_type, object_id = _resolve_target(target)
    window = _normalize_dedupe_window(dedupe_window)

    if actor_pk is not None and actor_pk == recipient_id:
        logger.debug(
            "dashboard.notification.suppressed_self",
            extra={"recipient_id": recipient_id, "verb": verb_value},
        )
        return None

    if actor is not None and actor_pk is not None:
        from graph.services import is_blocked

        if is_blocked(recipient, actor):
            logger.info(
                "dashboard.notification.suppressed_blocked",
                extra={
                    "recipient_id": recipient_id,
                    "actor_id": actor_pk,
                    "verb": verb_value,
                },
            )
            return None

    preference = get_or_create_preference(recipient)
    preference_field = IN_APP_PREFERENCE_FIELDS[verb_value]
    if not bool(getattr(preference, preference_field, True)):
        logger.info(
            "dashboard.notification.suppressed_preference",
            extra={
                "recipient_id": recipient_id,
                "actor_id": actor_pk,
                "verb": verb_value,
                "preference_field": preference_field,
            },
        )
        return None

    with transaction.atomic():
        if window is not None:
            cutoff = timezone.now() - window
            duplicates = Notification.objects.filter(
                recipient_id=recipient_id,
                actor_id=actor_pk,
                verb=verb_value,
                created_at__gte=cutoff,
            )
            if content_type is None:
                duplicates = duplicates.filter(
                    content_type__isnull=True,
                    object_id__isnull=True,
                )
            else:
                duplicates = duplicates.filter(
                    content_type=content_type,
                    object_id=object_id,
                )
            if duplicates.exists():
                logger.info(
                    "dashboard.notification.suppressed_dedupe",
                    extra={
                        "recipient_id": recipient_id,
                        "actor_id": actor_pk,
                        "verb": verb_value,
                    },
                )
                return None

        notification = Notification.objects.create(
            recipient=recipient,
            actor=actor,
            verb=verb_value,
            content_type=content_type,
            object_id=object_id,
            data=data_payload,
        )
        notification_id = notification.pk
        resolved_url = notification_url(notification, recipient)
        event: dict[str, Any] = {
            "id": notification_id,
            "verb": notification.verb,
            "url": resolved_url,
            "created_at": notification.created_at.isoformat(),
        }
        transaction.on_commit(partial(realtime.publish_user_event, recipient_id, event))

    logger.info(
        "dashboard.notification.created",
        extra={
            "notification_id": notification_id,
            "recipient_id": recipient_id,
            "actor_id": actor_pk,
            "verb": verb_value,
            "has_target": content_type is not None,
            "has_url": resolved_url is not None,
        },
    )
    return notification


def _safe_numeric_id(value: object) -> int | None:
    pk = getattr(value, "pk", None)
    return pk if isinstance(pk, int) and not isinstance(pk, bool) and pk > 0 else None


def notify_best_effort(
    recipient: User,
    verb: Notification.Verb | str,
    actor: User | None = None,
    target: models.Model | None = None,
    data: dict[str, Any] | None = None,
    *,
    dedupe_window: timedelta | float | None = None,
) -> Notification | None:
    """Call :func:`notify` and log failures without aborting the caller's work.

    Use this from domain producers running inside a transaction so a
    notification failure cannot roll back the persisted state change.
    """
    verb_value = verb.value if isinstance(verb, Notification.Verb) else verb
    try:
        return notify(
            recipient,
            verb,
            actor=actor,
            target=target,
            data=data,
            dedupe_window=dedupe_window,
        )
    except Exception as exc:
        logger.warning(
            "dashboard.notification.failed",
            extra={
                "recipient_id": _safe_numeric_id(recipient),
                "actor_id": _safe_numeric_id(actor),
                "verb": verb_value,
                "error_type": type(exc).__name__,
            },
        )
        return None


def _has_target_reference(notification: Notification) -> bool:
    return (
        notification.content_type_id is not None or notification.object_id is not None
    )


def _load_notification_target(
    notification: Notification,
    context: NotificationAccessContext | None = None,
) -> models.Model | None:
    if notification.content_type_id is None or notification.object_id is None:
        return None
    if context is not None:
        return context.targets.get(
            (notification.content_type_id, str(notification.object_id))
        )
    try:
        content_type = notification.content_type
    except ObjectDoesNotExist:
        return None
    if content_type is None:
        return None
    model_class = content_type.model_class()
    if model_class is None:
        return None
    try:
        return model_class._base_manager.filter(pk=notification.object_id).first()
    except (TypeError, ValueError):
        return None


def _is_staff_override(user: User) -> bool:
    return bool(
        getattr(user, "is_staff", False) or getattr(user, "is_superuser", False)
    )


class NotificationAccessContext:
    """Batch-loaded state for render-time access checks over one notification list.

    Build with :meth:`for_notifications` covering every notification passed to
    the access helpers; a context does not lazily load targets outside that set.
    """

    def __init__(
        self,
        targets: dict[tuple[int, str], models.Model | None],
        blocked_user_ids: set[int],
        *,
        profile_visibility: dict[int, bool] | None = None,
        profile_post_visibility: dict[int, bool] | None = None,
        thread_parents: dict[int, models.Model | None] | None = None,
        post_threads: dict[int, Thread | None] | None = None,
    ) -> None:
        self.targets = targets
        self.blocked_user_ids = blocked_user_ids
        self.profile_visibility = profile_visibility or {}
        self.profile_post_visibility = profile_post_visibility or {}
        self.thread_parents = thread_parents or {}
        self.post_threads = post_threads or {}

    @classmethod
    def for_notifications(
        cls, notifications: Iterable[Notification], user: User
    ) -> NotificationAccessContext:
        ids_by_ct = _group_object_ids(
            (notification.content_type_id, notification.object_id)
            for notification in notifications
        )
        targets = _batch_load_targets(ids_by_ct)
        threads = [obj for obj in targets.values() if isinstance(obj, Thread)]
        posts = [obj for obj in targets.values() if isinstance(obj, Post)]
        post_threads = _load_post_threads(posts)
        all_threads = threads + [
            thread for thread in post_threads.values() if thread is not None
        ]
        thread_parents = _load_thread_parents(all_threads)
        return cls(
            targets=targets,
            blocked_user_ids=_active_blocked_user_ids_for_access(user),
            thread_parents=thread_parents,
            post_threads=post_threads,
        )


def _group_object_ids(
    pairs: Iterable[tuple[int | None, object]],
) -> dict[int, set[object]]:
    grouped: dict[int, set[object]] = {}
    for content_type_id, object_id in pairs:
        if content_type_id is None or object_id is None:
            continue
        grouped.setdefault(content_type_id, set()).add(object_id)
    return grouped


def _batch_load_models(
    ids_by_ct: dict[int, set[object]],
) -> dict[tuple[int, str], models.Model]:
    loaded: dict[tuple[int, str], models.Model] = {}
    for content_type_id, object_ids in ids_by_ct.items():
        try:
            content_type = ContentType.objects.get_for_id(content_type_id)
        except ContentType.DoesNotExist:
            continue
        model_class = content_type.model_class()
        if model_class is None:
            continue
        for obj in model_class._base_manager.filter(pk__in=object_ids):
            loaded[(content_type_id, str(obj.pk))] = obj
    return loaded


def _batch_load_targets(
    ids_by_ct: dict[int, set[object]],
) -> dict[tuple[int, str], models.Model | None]:
    loaded = _batch_load_models(ids_by_ct)
    return {
        key: loaded.get(key)
        for key in ((ct, str(oid)) for ct, oids in ids_by_ct.items() for oid in oids)
    }


def _load_thread_parents(
    threads: Iterable[Thread],
) -> dict[int, models.Model | None]:
    thread_list = list(threads)
    loaded = _batch_load_models(
        _group_object_ids(
            (thread.content_type_id, thread.object_id) for thread in thread_list
        )
    )
    return {
        thread.pk: loaded.get((thread.content_type_id, str(thread.object_id)))
        for thread in thread_list
    }


def _load_post_threads(posts: Iterable[Post]) -> dict[int, Thread | None]:
    thread_ids = {post.thread_id for post in posts if post.thread_id is not None}
    if not thread_ids:
        return {}
    threads = {
        thread.pk: thread for thread in Thread._base_manager.filter(pk__in=thread_ids)
    }
    return {post.pk: threads.get(post.thread_id) for post in posts}


def _active_blocked_user_ids_for_access(user: User) -> set[int]:
    from graph.models import Block

    rows = Block.objects.filter(
        models.Q(blocker_id=user.pk) | models.Q(blocked_id=user.pk),
        removed_at__isnull=True,
    ).values_list("blocker_id", "blocked_id")
    blocked_user_ids: set[int] = set()
    for blocker_id, blocked_id in rows:
        blocked_user_ids.add(blocked_id if blocker_id == user.pk else blocker_id)
    blocked_user_ids.discard(user.pk)
    return blocked_user_ids


def _is_blocked_for_access(
    user: User, other: Any, context: NotificationAccessContext | None
) -> bool:
    if context is not None:
        other_pk = getattr(other, "pk", None)
        return other_pk is not None and other_pk in context.blocked_user_ids
    from graph.services import is_blocked

    return is_blocked(user, other)


def _can_view_profile_for_access(
    user: User,
    owner: User,
    context: NotificationAccessContext | None,
    *,
    posts: bool,
) -> bool:
    from graph.permissions import can_view_profile, can_view_profile_posts

    cache = (
        (context.profile_post_visibility if posts else context.profile_visibility)
        if context is not None
        else None
    )
    if cache is not None and owner.pk in cache:
        return cache[owner.pk]
    allowed = (
        can_view_profile_posts(user, owner, audit=False)
        if posts
        else can_view_profile(user, owner, audit=False)
    )
    if cache is not None:
        cache[owner.pk] = allowed
    return allowed


def _thread_parent_for_access(
    thread: Thread, context: NotificationAccessContext | None
) -> models.Model | None:
    if context is not None:
        if thread.pk not in context.thread_parents:
            return None
        return context.thread_parents[thread.pk]
    return thread.parent_object


def _post_thread_for_access(
    post: Post, context: NotificationAccessContext | None
) -> Thread | None:
    if context is not None:
        return context.post_threads.get(post.pk)
    try:
        return post.thread
    except ObjectDoesNotExist:
        return None


def _can_view_thread(
    user: User, thread: Thread, context: NotificationAccessContext | None = None
) -> bool:
    if not _is_staff_override(user) and thread.is_hidden:
        return False
    author = thread.author
    if (
        not _is_staff_override(user)
        and author is not None
        and _is_blocked_for_access(user, author, context)
    ):
        return False
    parent = _thread_parent_for_access(thread, context)
    if parent is None:
        return False
    if isinstance(parent, User):
        return _can_view_profile_for_access(user, parent, context, posts=True)
    return True


def _can_view_post(
    user: User, post: Post, context: NotificationAccessContext | None = None
) -> bool:
    if not _is_staff_override(user) and post.is_hidden:
        return False
    author = post.author
    if (
        not _is_staff_override(user)
        and author is not None
        and _is_blocked_for_access(user, author, context)
    ):
        return False
    thread = _post_thread_for_access(post, context)
    return thread is not None and _can_view_thread(user, thread, context)


def _target_is_accessible_for_user(
    notification: Notification,
    user: User,
    target: models.Model,
    context: NotificationAccessContext | None = None,
) -> bool:
    if notification.actor_id is not None:
        try:
            actor = notification.actor
        except ObjectDoesNotExist:
            actor = None
        if actor is not None and _is_blocked_for_access(user, actor, context):
            return False

    if isinstance(target, User):
        return _can_view_profile_for_access(user, target, context, posts=False)
    if isinstance(target, Thread):
        return _can_view_thread(user, target, context)
    if isinstance(target, Post):
        return _can_view_post(user, target, context)
    if isinstance(target, ForumCategory):
        return True
    logger.info(
        "dashboard.notification.unknown_target_type",
        extra={
            "notification_id": notification.pk,
            "target_type": type(target).__name__,
        },
    )
    return False


def _notification_target_url(
    notification: Notification,
    target: models.Model,
    context: NotificationAccessContext | None = None,
) -> str | None:
    try:
        if isinstance(target, User):
            return reverse("profile", args=[target.username])
        if isinstance(target, ForumCategory):
            return reverse("forum_detail", args=[target.slug])
        if isinstance(target, Thread):
            return _thread_url(target, context)
        if isinstance(target, Post):
            thread = _post_thread_for_access(target, context)
            return _thread_url(thread, context) if thread is not None else None
    except ObjectDoesNotExist:
        return None
    except NoReverseMatch:
        logger.warning(
            "dashboard.notification.url_reverse_failed",
            extra={
                "notification_id": notification.pk,
                "target_type": type(target).__name__,
            },
        )
        return NOTIFICATIONS_FALLBACK_URL
    return NOTIFICATIONS_FALLBACK_URL


def notification_access(
    notification: Notification,
    user: User,
    *,
    context: NotificationAccessContext | None = None,
) -> tuple[bool, str | None]:
    """Return ``(accessible, url)`` while loading and checking the target once."""
    if not _has_target_reference(notification):
        if (
            isinstance(user, User)
            and _is_saved_user(user)
            and getattr(user, "is_authenticated", False)
        ):
            return True, NOTIFICATIONS_FALLBACK_URL
        return True, None
    if not isinstance(user, User) or not _is_saved_user(user):
        return False, None

    target = _load_notification_target(notification, context)
    if target is None:
        return False, None
    if not _target_is_accessible_for_user(notification, user, target, context):
        return False, None
    if not getattr(user, "is_authenticated", False):
        return True, None
    return True, _notification_target_url(notification, target, context)


def target_is_accessible(
    notification: Notification,
    user: User,
    *,
    context: NotificationAccessContext | None = None,
) -> bool:
    """Return whether ``user`` may currently view the notification's target.

    Targets can be deleted or become private/blocked after creation, so views
    and URL builders must call this at render time. Notification without a
    target is trivially accessible; a concrete target that cannot be resolved or
    whose model is unsupported is not accessible.
    """
    return notification_access(notification, user, context=context)[0]


def _thread_url(
    thread: Thread, context: NotificationAccessContext | None = None
) -> str | None:
    parent = _thread_parent_for_access(thread, context)
    if isinstance(parent, User):
        return reverse("profile", args=[parent.username])
    if isinstance(parent, ForumCategory):
        return reverse("thread_detail", args=[parent.slug, thread.pk])
    return None


def notification_url(
    notification: Notification,
    user: User,
    *,
    context: NotificationAccessContext | None = None,
) -> str | None:
    """Resolve a safe URL for a notification target at render time.

    Returns ``None`` when the viewer is anonymous, the target is missing or of
    an unknown type, or the viewer lacks permission. Generic (targetless)
    notifications fall back to the notifications page.
    """
    return notification_access(notification, user, context=context)[1]


def _coerce_notification_id(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped.isdigit():
            return None
        parsed = int(stripped)
        return parsed if parsed > 0 else None
    return None


def mark_read(user: User, notification_id: int | str) -> Notification | None:
    """Mark one notification read for its own recipient, idempotently.

    Returns the notification (including when it was already read), or ``None``
    when the id is invalid, the notification does not exist, or it belongs to
    another user. Ownership failures are indistinguishable to callers and are
    logged with numeric ids only.
    """
    if not _is_saved_user(user):
        return None
    user_pk = user.pk
    user_id = user_pk if isinstance(user_pk, int) else 0
    resolved_id = _coerce_notification_id(notification_id)
    if resolved_id is None:
        logger.warning(
            "dashboard.notification.mark_read_invalid",
            extra={"user_id": user_id, "reason": "invalid_id"},
        )
        return None

    with transaction.atomic():
        notification = (
            Notification.objects.select_for_update()
            .filter(pk=resolved_id, recipient_id=user_id)
            .first()
        )
        if notification is None:
            logger.warning(
                "dashboard.notification.mark_read_not_found",
                extra={"user_id": user_id, "notification_id": resolved_id},
            )
            return None
        if notification.is_read:
            logger.info(
                "dashboard.notification.mark_read_noop",
                extra={"user_id": user_id, "notification_id": resolved_id},
            )
            return notification
        notification.is_read = True
        notification.read_at = timezone.now()
        notification.save(update_fields=["is_read", "read_at"])

    logger.info(
        "dashboard.notification.marked_read",
        extra={"user_id": user_id, "notification_id": resolved_id},
    )
    return notification


def mark_all_read(user: User) -> int:
    """Mark all unread notifications read for ``user`` and return the count."""
    if not _is_saved_user(user):
        return 0
    user_pk = user.pk
    user_id = user_pk if isinstance(user_pk, int) else 0
    now = timezone.now()
    with transaction.atomic():
        updated = Notification.objects.filter(
            recipient_id=user_id,
            is_read=False,
        ).update(is_read=True, read_at=now)
    logger.info(
        "dashboard.notification.marked_all_read",
        extra={"user_id": user_id, "updated_count": updated},
    )
    return updated
