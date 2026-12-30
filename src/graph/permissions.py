"""Central, read-only permission helpers for visibility and interactions.

Policy evaluation is shared across helpers and follows this order:

1. Self-access: an authenticated viewer acting on themselves is allowed,
   except self-reporting which is always denied. Self-access ignores privacy
   settings, including ``PRIVATE`` and ``show_activity=False``.
2. Staff/superuser moderation override: authenticated staff/superusers are
   allowed and emit a ``permissions.staff_override`` audit log. Self-report
   is still denied; it is checked before this override.
3. Missing policy data (owner/author/target/privacy settings) denies by
   default.
4. An active block in either direction denies authenticated viewers.
5. Setting-specific thresholds apply (visibility, posting, replying,
   mentioning, activity).

Visibility matrix: ``PUBLIC`` allows anonymous viewers, ``AUTHENTICATED``
requires a signed-in viewer, ``MUTUALS`` requires an active ``MUTUAL`` or
``TRUSTED`` relationship, ``TRUSTED`` requires ``TRUSTED``, and ``PRIVATE``
allows only self/staff.

Every denial emits a structured ``permissions.denied`` log record with
``action``, ``actor_id``, ``target_id``, and ``reason_code`` and increments
best-effort cache counters under ``permissions:denied:<reason_code>`` and
``permissions:denied:<action>:<reason_code>``. Logs and keys contain only
numeric ids, never usernames, emails, or content.

Render-time capability checks pass ``audit=False`` or use ``action_flags`` so
rendering never records denials for actions that were not requested; access
checks and write attempts keep the default audited behavior.
"""

from __future__ import annotations

import logging
from typing import Any

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from graph.models import Tier
from graph.services import get_relationship_tier, is_blocked
from identity.models import UserPrivacySettings

logger = logging.getLogger(__name__)

__all__ = [
    "DENIED_COUNTER_PREFIX",
    "action_flags",
    "can_like",
    "can_manage_profile_thread",
    "can_mention",
    "can_post_on_profile",
    "can_reply_to_thread",
    "can_report",
    "can_view_activity",
    "can_view_profile",
    "can_view_profile_posts",
]

DENIED_COUNTER_PREFIX = "permissions:denied"

_TIER_RANK = {
    Tier.KNOWN: 0,
    Tier.MUTUAL: 1,
    Tier.TRUSTED: 2,
}


def _pk(obj: Any) -> Any:
    return getattr(obj, "pk", None)


def _is_authenticated(viewer: Any) -> bool:
    return bool(getattr(viewer, "is_authenticated", False)) and _pk(viewer) is not None


def _is_staff(viewer: Any) -> bool:
    if not _is_authenticated(viewer):
        return False
    return bool(
        getattr(viewer, "is_staff", False) or getattr(viewer, "is_superuser", False)
    )


def _is_self(viewer: Any, other: Any) -> bool:
    if not _is_authenticated(viewer):
        return False
    other_pk = _pk(other)
    return other_pk is not None and other_pk == _pk(viewer)


def _actor_id(viewer: Any) -> Any:
    return _pk(viewer) if _is_authenticated(viewer) else None


def _increment_counter(key: str) -> None:
    try:
        if not cache.add(key, 1, timeout=None):
            cache.incr(key)
    except Exception:
        logger.debug(
            "permissions.counter_unavailable",
            extra={"counter_key": key},
        )


def _deny(
    action: str,
    viewer: Any,
    target_id: Any,
    reason_code: str,
    *,
    audit: bool = True,
) -> bool:
    if audit:
        logger.info(
            "permissions.denied",
            extra={
                "action": action,
                "actor_id": _actor_id(viewer),
                "target_id": target_id,
                "reason_code": reason_code,
            },
        )
        _increment_counter(f"{DENIED_COUNTER_PREFIX}:{reason_code}")
        _increment_counter(f"{DENIED_COUNTER_PREFIX}:{action}:{reason_code}")
    return False


def _allow_staff(
    action: str,
    viewer: Any,
    target_id: Any,
    *,
    audit: bool = True,
) -> bool:
    if audit:
        logger.info(
            "permissions.staff_override",
            extra={
                "action": action,
                "actor_id": _actor_id(viewer),
                "target_id": target_id,
                "reason_code": "staff_override",
            },
        )
    return True


def _get_privacy_settings(user: Any) -> UserPrivacySettings | None:
    if user is None or _pk(user) is None:
        return None
    try:
        privacy = user.privacy_settings
    except (ObjectDoesNotExist, AttributeError):
        return None
    if not isinstance(privacy, UserPrivacySettings):
        return None
    return privacy


def _safe_attr(obj: Any, name: str) -> Any:
    try:
        return getattr(obj, name, None)
    except ObjectDoesNotExist:
        return None


def _resolve_author(content_object: Any) -> Any:
    if content_object is None:
        return None
    author = _safe_attr(content_object, "author")
    if author is not None:
        return author
    if isinstance(content_object, get_user_model()):
        return content_object
    return None


def _thread_profile_owner(thread: Any) -> Any:
    parent = _safe_attr(thread, "parent_object")
    if parent is None:
        return None
    if isinstance(parent, get_user_model()):
        return parent
    return None


def _tier_at_least(viewer: Any, target: Any, minimum: Tier) -> bool:
    tier = get_relationship_tier(viewer, target)
    if tier is None:
        return False
    return _TIER_RANK[tier] >= _TIER_RANK[minimum]


def _visibility_denial_reason(viewer: Any, owner: Any, visibility: str) -> str | None:
    if visibility == UserPrivacySettings.Visibility.PUBLIC:
        return None
    if visibility == UserPrivacySettings.Visibility.PRIVATE:
        return "private"
    if not _is_authenticated(viewer):
        return "anonymous"
    if visibility == UserPrivacySettings.Visibility.AUTHENTICATED:
        return None
    if visibility == UserPrivacySettings.Visibility.MUTUALS:
        return (
            None if _tier_at_least(viewer, owner, Tier.MUTUAL) else "tier_insufficient"
        )
    if visibility == UserPrivacySettings.Visibility.TRUSTED:
        return (
            None if _tier_at_least(viewer, owner, Tier.TRUSTED) else "tier_insufficient"
        )
    return "invalid_setting"


def can_view_profile(viewer: Any, owner: Any, *, audit: bool = True) -> bool:
    """Return whether ``viewer`` may view ``owner``'s profile.

    Self and staff are allowed first; then missing settings and blocks deny.
    Public profiles allow anonymous viewers, authenticated profiles require a
    signed-in viewer, mutuals require MUTUAL+, trusted requires TRUSTED, and
    private denies everyone except self/staff.
    """
    action = "view_profile"
    target_id = _pk(owner)
    if _is_self(viewer, owner):
        return True
    if _is_staff(viewer):
        return _allow_staff(action, viewer, target_id, audit=audit)
    privacy = _get_privacy_settings(owner)
    if privacy is None:
        return _deny(action, viewer, target_id, "settings_missing", audit=audit)
    if _is_authenticated(viewer) and is_blocked(viewer, owner):
        return _deny(action, viewer, target_id, "blocked", audit=audit)
    reason = _visibility_denial_reason(viewer, owner, privacy.profile_visibility)
    if reason is not None:
        return _deny(action, viewer, target_id, reason, audit=audit)
    return True


def can_view_profile_posts(viewer: Any, owner: Any, *, audit: bool = True) -> bool:
    """Return whether ``viewer`` may view posts on ``owner``'s profile.

    Requires profile visibility first and then post visibility; self/staff are
    allowed first, and missing settings/blocks deny.
    """
    action = "view_profile_posts"
    target_id = _pk(owner)
    if _is_self(viewer, owner):
        return True
    if _is_staff(viewer):
        return _allow_staff(action, viewer, target_id, audit=audit)
    privacy = _get_privacy_settings(owner)
    if privacy is None:
        return _deny(action, viewer, target_id, "settings_missing", audit=audit)
    if _is_authenticated(viewer) and is_blocked(viewer, owner):
        return _deny(action, viewer, target_id, "blocked", audit=audit)
    for visibility in (
        privacy.profile_visibility,
        privacy.profile_posts_visibility,
    ):
        reason = _visibility_denial_reason(viewer, owner, visibility)
        if reason is not None:
            return _deny(action, viewer, target_id, reason, audit=audit)
    return True


def can_post_on_profile(viewer: Any, owner: Any, *, audit: bool = True) -> bool:
    """Return whether ``viewer`` may post in ``owner``'s profile space.

    Self/staff pass first; otherwise the viewer must be signed in, unblocked
    with the owner, and at or above the tier required by
    ``who_can_post_on_profile`` (``NO_ONE`` denies).
    """
    action = "post_on_profile"
    target_id = _pk(owner)
    if _is_self(viewer, owner):
        return True
    if _is_staff(viewer):
        return _allow_staff(action, viewer, target_id, audit=audit)
    privacy = _get_privacy_settings(owner)
    if privacy is None:
        return _deny(action, viewer, target_id, "settings_missing", audit=audit)
    if not _is_authenticated(viewer):
        return _deny(action, viewer, target_id, "anonymous", audit=audit)
    if is_blocked(viewer, owner):
        return _deny(action, viewer, target_id, "blocked", audit=audit)
    choice = privacy.who_can_post_on_profile
    if choice == UserPrivacySettings.PostOnProfile.NO_ONE:
        return _deny(action, viewer, target_id, "setting_disallows", audit=audit)
    if choice == UserPrivacySettings.PostOnProfile.KNOWN:
        required = Tier.KNOWN
    elif choice == UserPrivacySettings.PostOnProfile.MUTUALS:
        required = Tier.MUTUAL
    elif choice == UserPrivacySettings.PostOnProfile.TRUSTED:
        required = Tier.TRUSTED
    else:
        return _deny(action, viewer, target_id, "invalid_setting", audit=audit)
    if not _tier_at_least(viewer, owner, required):
        return _deny(action, viewer, target_id, "tier_insufficient", audit=audit)
    return True


def can_reply_to_thread(viewer: Any, thread: Any, *, audit: bool = True) -> bool:
    """Return whether ``viewer`` may reply to ``thread``.

    Thread authors and staff pass first; profile-space owners may also reply to
    unlocked threads in their own space. Otherwise the viewer must be signed in,
    the thread must have an author, the thread must not be locked, the author
    must have privacy settings, neither the author nor a profile owner targeted
    by the thread may be blocked, and the author's reply policy must allow the
    viewer's tier. For guest profile-space threads (thread parent is a different
    user), the profile owner's ``who_can_post_on_profile`` policy must also allow
    the viewer.
    """
    action = "reply_to_thread"
    author = _safe_attr(thread, "author")
    thread_pk = _pk(thread)
    target_id = thread_pk if thread_pk is not None else _pk(author)
    profile_owner = _thread_profile_owner(thread)
    if _is_self(viewer, author):
        return True
    if _is_staff(viewer):
        return _allow_staff(action, viewer, target_id, audit=audit)
    if not _is_authenticated(viewer):
        return _deny(action, viewer, target_id, "anonymous", audit=audit)
    if author is None:
        return _deny(action, viewer, target_id, "author_missing", audit=audit)
    if _safe_attr(thread, "is_locked"):
        return _deny(action, viewer, target_id, "locked", audit=audit)
    if profile_owner is not None and _is_self(viewer, profile_owner):
        return True
    privacy = _get_privacy_settings(author)
    if privacy is None:
        return _deny(action, viewer, target_id, "settings_missing", audit=audit)
    if is_blocked(viewer, author):
        return _deny(action, viewer, target_id, "blocked", audit=audit)
    guest_profile_thread = profile_owner is not None and _pk(profile_owner) != _pk(
        author
    )
    if guest_profile_thread and is_blocked(viewer, profile_owner):
        return _deny(action, viewer, target_id, "blocked", audit=audit)
    choice = privacy.who_can_reply_to_my_threads
    if choice == UserPrivacySettings.ReplyChoice.EVERYONE_AUTHENTICATED:
        pass
    elif choice == UserPrivacySettings.ReplyChoice.MUTUALS:
        if not _tier_at_least(viewer, author, Tier.MUTUAL):
            return _deny(action, viewer, target_id, "tier_insufficient", audit=audit)
    elif choice == UserPrivacySettings.ReplyChoice.TRUSTED:
        if not _tier_at_least(viewer, author, Tier.TRUSTED):
            return _deny(action, viewer, target_id, "tier_insufficient", audit=audit)
    else:
        return _deny(action, viewer, target_id, "invalid_setting", audit=audit)
    if guest_profile_thread:
        owner_privacy = _get_privacy_settings(profile_owner)
        if owner_privacy is None:
            return _deny(action, viewer, target_id, "settings_missing", audit=audit)
        owner_choice = owner_privacy.who_can_post_on_profile
        if owner_choice == UserPrivacySettings.PostOnProfile.NO_ONE:
            return _deny(action, viewer, target_id, "setting_disallows", audit=audit)
        if owner_choice == UserPrivacySettings.PostOnProfile.KNOWN:
            required = Tier.KNOWN
        elif owner_choice == UserPrivacySettings.PostOnProfile.MUTUALS:
            required = Tier.MUTUAL
        elif owner_choice == UserPrivacySettings.PostOnProfile.TRUSTED:
            required = Tier.TRUSTED
        else:
            return _deny(action, viewer, target_id, "invalid_setting", audit=audit)
        if not _tier_at_least(viewer, profile_owner, required):
            return _deny(action, viewer, target_id, "tier_insufficient", audit=audit)
    return True


def can_like(viewer: Any, content_object: Any, *, audit: bool = True) -> bool:
    """Return whether ``viewer`` may like ``content_object``.

    Self-likes and staff pass first. Otherwise the viewer must be signed in,
    the content must resolve to an author (``content_object.author`` or the
    user object itself), and there must be no block in either direction. No
    relationship tier gating is applied beyond blocks.
    """
    action = "like"
    author = _resolve_author(content_object)
    content_pk = _pk(content_object)
    target_id = content_pk if content_pk is not None else _pk(author)
    if _is_self(viewer, author):
        return True
    if _is_staff(viewer):
        return _allow_staff(action, viewer, target_id, audit=audit)
    if not _is_authenticated(viewer):
        return _deny(action, viewer, target_id, "anonymous", audit=audit)
    if author is None:
        return _deny(action, viewer, target_id, "author_missing", audit=audit)
    if is_blocked(viewer, author):
        return _deny(action, viewer, target_id, "blocked", audit=audit)
    return True


def can_report(viewer: Any, content_object: Any, *, audit: bool = True) -> bool:
    """Return whether ``viewer`` may report ``content_object``.

    Self-reporting is always denied, including for staff. Staff/superusers
    may otherwise report audited; other viewers must be signed in, the content
    must resolve to an author, and no block may exist in either direction.
    """
    action = "report"
    author = _resolve_author(content_object)
    content_pk = _pk(content_object)
    target_id = content_pk if content_pk is not None else _pk(author)
    if _is_self(viewer, author):
        return _deny(action, viewer, target_id, "self_report", audit=audit)
    if _is_staff(viewer):
        return _allow_staff(action, viewer, target_id, audit=audit)
    if not _is_authenticated(viewer):
        return _deny(action, viewer, target_id, "anonymous", audit=audit)
    if author is None:
        return _deny(action, viewer, target_id, "author_missing", audit=audit)
    if is_blocked(viewer, author):
        return _deny(action, viewer, target_id, "blocked", audit=audit)
    return True


def action_flags(
    viewer: Any,
    content_object: Any,
    cache: dict[Any, tuple[bool, bool]] | None = None,
) -> tuple[bool, bool]:
    """Return quiet ``(can_like, can_report)`` flags for rendering actions.

    Mirrors ``can_like`` and ``can_report`` without emitting denial telemetry.
    Callers rendering many objects can pass a per-render ``cache`` keyed by
    author id to avoid repeat block lookups.
    """
    author = _resolve_author(content_object)
    author_id = _pk(author)
    if cache is not None and author_id in cache:
        return cache[author_id]
    if _is_self(viewer, author):
        flags = (True, False)
    elif _is_staff(viewer):
        flags = (True, True)
    elif not _is_authenticated(viewer) or author is None or is_blocked(viewer, author):
        flags = (False, False)
    else:
        flags = (True, True)
    if cache is not None:
        cache[author_id] = flags
    return flags


def can_view_activity(viewer: Any, owner: Any, *, audit: bool = True) -> bool:
    """Return whether ``viewer`` may view ``owner``'s activity.

    Self and staff pass first. Otherwise owner settings must exist, no block
    may exist, the viewer must be able to view the profile, and the owner must
    have enabled ``show_activity``.
    """
    action = "view_activity"
    target_id = _pk(owner)
    if _is_self(viewer, owner):
        return True
    if _is_staff(viewer):
        return _allow_staff(action, viewer, target_id, audit=audit)
    privacy = _get_privacy_settings(owner)
    if privacy is None:
        return _deny(action, viewer, target_id, "settings_missing", audit=audit)
    if _is_authenticated(viewer) and is_blocked(viewer, owner):
        return _deny(action, viewer, target_id, "blocked", audit=audit)
    reason = _visibility_denial_reason(viewer, owner, privacy.profile_visibility)
    if reason is not None:
        return _deny(action, viewer, target_id, reason, audit=audit)
    if not privacy.show_activity:
        return _deny(action, viewer, target_id, "activity_hidden", audit=audit)
    return True


def can_mention(viewer: Any, target: Any, *, audit: bool = True) -> bool:
    """Return whether ``viewer`` may mention ``target``.

    Self and staff pass first. Otherwise the target needs privacy settings, no
    block may exist in either direction, the viewer must be signed in, and
    ``who_can_mention_me`` must allow the viewer's tier (``NO_ONE`` denies).
    """
    action = "mention"
    target_id = _pk(target)
    if _is_self(viewer, target):
        return True
    if _is_staff(viewer):
        return _allow_staff(action, viewer, target_id, audit=audit)
    privacy = _get_privacy_settings(target)
    if privacy is None:
        return _deny(action, viewer, target_id, "settings_missing", audit=audit)
    if not _is_authenticated(viewer):
        return _deny(action, viewer, target_id, "anonymous", audit=audit)
    if is_blocked(viewer, target):
        return _deny(action, viewer, target_id, "blocked", audit=audit)
    choice = privacy.who_can_mention_me
    if choice == UserPrivacySettings.MentionChoice.NO_ONE:
        return _deny(action, viewer, target_id, "setting_disallows", audit=audit)
    if choice == UserPrivacySettings.MentionChoice.EVERYONE_AUTHENTICATED:
        return True
    if choice == UserPrivacySettings.MentionChoice.MUTUALS:
        required = Tier.MUTUAL
    elif choice == UserPrivacySettings.MentionChoice.TRUSTED:
        required = Tier.TRUSTED
    else:
        return _deny(action, viewer, target_id, "invalid_setting", audit=audit)
    if not _tier_at_least(viewer, target, required):
        return _deny(action, viewer, target_id, "tier_insufficient", audit=audit)
    return True


def can_manage_profile_thread(viewer: Any, thread: Any, *, audit: bool = True) -> bool:
    """Return whether ``viewer`` may manage ``thread`` in a profile space.

    Only the owning profile user or staff/superusers are allowed. The thread
    must be a profile-space thread whose parent object resolves to a User.
    """
    action = "manage_profile_thread"
    thread_pk = _pk(thread)
    owner = _thread_profile_owner(thread)
    target_id = thread_pk if thread_pk is not None else _pk(owner)
    if owner is None:
        return _deny(action, viewer, target_id, "not_profile_thread", audit=audit)
    if _is_self(viewer, owner):
        return True
    if _is_staff(viewer):
        return _allow_staff(action, viewer, target_id, audit=audit)
    if not _is_authenticated(viewer):
        return _deny(action, viewer, target_id, "anonymous", audit=audit)
    return _deny(action, viewer, target_id, "not_owner", audit=audit)
