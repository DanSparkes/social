"""Search and discovery service for forums, threads, posts, and people.

Phase 1 uses ORM ``icontains`` filters and expresses the permission rules from
``graph.permissions`` as SQL predicates (profile visibility, profile-post
visibility, relationship tiers, and symmetric blocks), so listings stay O(1)
queries instead of per-row checks.

``User.email`` is never matched or returned: people search only matches
username, display name, and bio.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, cast

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.paginator import Paginator
from django.db.models import Count, Max, OuterRef, Q, QuerySet, Subquery
from django.http import HttpRequest
from django.urls import reverse
from django.utils.html import escape, format_html, strip_tags
from django.utils.safestring import SafeString
from graph.models import Block, Relationship, Status, Tier
from identity.models import User, UserPrivacySettings
from identity.throttling import check_rate_limit, rate_limit_key

from .models import ForumCategory, Post, Thread

logger = logging.getLogger(__name__)

SEARCH_TYPES = ("all", "forums", "threads", "posts", "people")
SEARCH_TYPE_LABELS = {
    "forums": "Forums",
    "threads": "Threads",
    "posts": "Posts",
    "people": "People",
}
MAX_QUERY_LENGTH = 200
ALL_GROUP_LIMIT = 8
PER_PAGE = 20

_SNIPPET_CONTEXT_BEFORE = 60
_EXPLORE_ACTIVE_FORUM_LIMIT = 6
_EXPLORE_RECENT_THREAD_LIMIT = 8
_EXPLORE_NEW_MEMBER_LIMIT = 8


@dataclass(frozen=True)
class SearchItem:
    kind: str
    object_id: int
    title: str
    url: str
    snippet: SafeString
    context_label: str
    timestamp: datetime | None
    username: str = ""
    is_subscribed: bool = False
    show_subscribe: bool = False
    content_type_id: int | None = None


@dataclass(frozen=True)
class SearchGroup:
    key: str
    label: str
    items: list[SearchItem]
    total_count: int
    has_more: bool


@dataclass(frozen=True)
class SearchResults:
    query: str
    search_type: str
    groups: list[SearchGroup]
    total_count: int
    page: int = 1
    num_pages: int = 1
    previous_page: int | None = None
    next_page: int | None = None


@dataclass(frozen=True)
class DirectoryPage:
    items: list[SearchItem]
    query: str
    page: int
    num_pages: int
    total_count: int
    previous_page: int | None = None
    next_page: int | None = None


@dataclass(frozen=True)
class ExploreSection:
    key: str
    title: str
    subtitle: str
    items: list[SearchItem]
    more_url: str
    more_label: str


@dataclass(frozen=True)
class _ContentTypes:
    forum_category: int
    user: int
    thread: int


@dataclass(frozen=True)
class _ViewerScope:
    viewer: Any
    authenticated: bool
    staff: bool
    blocked_ids: frozenset[int]
    mutual_ids: frozenset[int]
    trusted_ids: frozenset[int]
    self_id: int | None


@dataclass(frozen=True)
class _SearchEnv:
    scope: _ViewerScope
    content_types: _ContentTypes
    profile_owner_ids: QuerySet[User, int] | None


# ---------------------------------------------------------------------------
# Normalization and snippets
# ---------------------------------------------------------------------------


def normalize_search_type(raw: str | None) -> str:
    """Return ``raw`` when it is a known search type, else ``"all"``."""
    if raw is not None and raw in SEARCH_TYPES:
        return raw
    return "all"


def normalize_query(raw: str | None) -> str:
    """Trim a raw query and cap it at ``MAX_QUERY_LENGTH`` characters."""
    return (raw or "").strip()[:MAX_QUERY_LENGTH]


def _highlight_snippet(window: str, needle: str) -> SafeString:
    if not needle:
        return escape(window)
    pattern = re.compile(re.escape(needle), re.IGNORECASE)
    parts: list[str] = []
    cursor = 0
    for match in pattern.finditer(window):
        match_start = match.start()
        if match_start > cursor:
            parts.append(str(escape(window[cursor:match_start])))
        parts.append(str(format_html("<mark>{}</mark>", match.group(0))))
        cursor = match.end()
    if cursor < len(window):
        parts.append(str(escape(window[cursor:])))
    return SafeString("".join(parts))  # nosec B703


def build_snippet(text: str | None, query: str, *, max_length: int = 200) -> SafeString:
    """Return an HTML-safe snippet with ``<mark>`` around matches.

    Tags are stripped, whitespace is collapsed, and every rendered text
    segment is escaped before assembling a :class:`SafeString`. The window is
    centred near the first case-insensitive match and marked with ``…`` when
    the original text was truncated.
    """
    cleaned = " ".join(strip_tags(text or "").split())
    if not cleaned:
        return SafeString("")
    effective_max = max(1, int(max_length))
    needle = (query or "").strip()
    match_index = cleaned.casefold().find(needle.casefold()) if needle else -1
    if needle and match_index != -1:
        start = max(0, match_index - _SNIPPET_CONTEXT_BEFORE)
        if match_index + len(needle) > start + effective_max:
            start = match_index
        end = min(len(cleaned), start + effective_max)
        if end - start < effective_max:
            start = max(0, end - effective_max)
        window = cleaned[start:end]
        has_prefix = start > 0
        has_suffix = end < len(cleaned)
    else:
        window = cleaned[:effective_max]
        has_prefix = False
        has_suffix = len(cleaned) > effective_max
    highlighted = _highlight_snippet(window, needle)
    prefix = "…" if has_prefix else ""
    suffix = "…" if has_suffix else ""
    # prefix/suffix are literal ellipses and highlighted is already escaped
    return SafeString(f"{prefix}{highlighted}{suffix}")  # nosec B703


# ---------------------------------------------------------------------------
# Permission-aware SQL scopes (mirrors graph.permissions)
# ---------------------------------------------------------------------------


def _is_authenticated(viewer: Any) -> bool:
    return (
        bool(getattr(viewer, "is_authenticated", False))
        and getattr(viewer, "pk", None) is not None
    )


def _is_staff_override(viewer: Any) -> bool:
    if not _is_authenticated(viewer):
        return False
    return bool(
        getattr(viewer, "is_staff", False) or getattr(viewer, "is_superuser", False)
    )


def _active_blocked_user_ids(viewer: Any) -> set[int]:
    """Return ids with an active block in either direction with ``viewer``."""
    if not _is_authenticated(viewer) or _is_staff_override(viewer):
        return set()
    viewer_pk = cast(int, viewer.pk)
    rows = Block.objects.filter(
        Q(blocker_id=viewer_pk) | Q(blocked_id=viewer_pk),
        removed_at__isnull=True,
    ).values_list("blocker_id", "blocked_id")
    blocked: set[int] = set()
    for blocker_id, blocked_id in rows:
        other_id = int(blocked_id if blocker_id == viewer_pk else blocker_id)
        if other_id != viewer_pk:
            blocked.add(other_id)
    return blocked


def _active_tier_map(viewer: Any) -> dict[int, str]:
    """Return ``{other_user_id: tier}`` for active relationships with ``viewer``."""
    if not _is_authenticated(viewer) or _is_staff_override(viewer):
        return {}
    viewer_pk = cast(int, viewer.pk)
    rows = (
        Relationship.objects.filter(
            Q(from_user_id=viewer_pk) | Q(to_user_id=viewer_pk),
            status=Status.ACTIVE,
        )
        .order_by("pk")
        .values_list("from_user_id", "to_user_id", "tier")
    )
    valid_tiers = {Tier.KNOWN.value, Tier.MUTUAL.value, Tier.TRUSTED.value}
    tiers: dict[int, str] = {}
    for from_id, to_id, tier in rows:
        other_id = int(to_id if from_id == viewer_pk else from_id)
        if other_id == viewer_pk or other_id in tiers:
            continue
        tier_value = str(tier)
        if tier_value in valid_tiers:
            tiers[other_id] = tier_value
    return tiers


def _build_scope(viewer: Any) -> _ViewerScope:
    authenticated = _is_authenticated(viewer)
    staff = _is_staff_override(viewer)
    blocked_ids = _active_blocked_user_ids(viewer)
    tier_map = _active_tier_map(viewer)
    mutual: set[int] = set()
    trusted: set[int] = set()
    for other_id, tier in tier_map.items():
        if other_id in blocked_ids:
            continue
        if tier == Tier.TRUSTED.value:
            mutual.add(other_id)
            trusted.add(other_id)
        elif tier == Tier.MUTUAL.value:
            mutual.add(other_id)
    return _ViewerScope(
        viewer=viewer,
        authenticated=authenticated,
        staff=staff,
        blocked_ids=frozenset(blocked_ids),
        mutual_ids=frozenset(mutual),
        trusted_ids=frozenset(trusted),
        self_id=cast(int, viewer.pk) if authenticated else None,
    )


def _content_types() -> _ContentTypes:
    return _ContentTypes(
        forum_category=ContentType.objects.get_for_model(ForumCategory).pk,
        user=ContentType.objects.get_for_model(User).pk,
        thread=ContentType.objects.get_for_model(Thread).pk,
    )


def _visibility_allowed_q(
    field: str,
    *,
    authenticated: bool,
    mutual_ids: frozenset[int],
    trusted_ids: frozenset[int],
) -> Q:
    prefix = f"privacy_settings__{field}"
    if not authenticated:
        return Q(**{prefix: UserPrivacySettings.Visibility.PUBLIC})
    allowed = [
        UserPrivacySettings.Visibility.PUBLIC,
        UserPrivacySettings.Visibility.AUTHENTICATED,
    ]
    query = Q(**{f"{prefix}__in": allowed})
    if mutual_ids:
        query |= Q(
            **{
                prefix: UserPrivacySettings.Visibility.MUTUALS,
                "pk__in": sorted(mutual_ids),
            }
        )
    if trusted_ids:
        query |= Q(
            **{
                prefix: UserPrivacySettings.Visibility.TRUSTED,
                "pk__in": sorted(trusted_ids),
            }
        )
    return query


def _scope_visibility_q(scope: _ViewerScope, fields: tuple[str, ...]) -> Q:
    combined: Q | None = None
    for field in fields:
        clause = _visibility_allowed_q(
            field,
            authenticated=scope.authenticated,
            mutual_ids=scope.mutual_ids,
            trusted_ids=scope.trusted_ids,
        )
        combined = clause if combined is None else combined & clause
    query = combined if combined is not None else Q()
    if scope.authenticated and scope.self_id is not None:
        query |= Q(pk=scope.self_id)
    return query


def _visible_people_queryset_for_scope(
    scope: _ViewerScope, query: str
) -> QuerySet[User]:
    queryset = User.objects.select_related("profile_customization", "privacy_settings")
    if not scope.staff:
        queryset = queryset.filter(_scope_visibility_q(scope, ("profile_visibility",)))
        if scope.blocked_ids:
            queryset = queryset.exclude(pk__in=scope.blocked_ids)
    if query:
        queryset = queryset.filter(
            Q(username__icontains=query)
            | Q(profile_customization__display_name__icontains=query)
            | Q(bio__icontains=query)
        ).distinct()
    return queryset.order_by("-created_at", "-pk")


def visible_people_queryset(viewer: User, query: str = "") -> QuerySet[User]:
    """Return users the viewer may see in people listings.

    Mirrors ``graph.permissions.can_view_profile``: self and staff bypass
    visibility and blocks; otherwise active symmetric blocks are excluded and
    profile visibility (public/authenticated/tier-gated/private) applies.
    Missing privacy settings exclude non-self users. ``email`` is never
    matched.
    """
    scope = _build_scope(viewer)
    return _visible_people_queryset_for_scope(scope, normalize_query(query))


def _visible_profile_owner_ids(scope: _ViewerScope) -> QuerySet[User, int] | None:
    """Return the queryset of profile-post owner ids the viewer may see.

    Returns a lazy queryset so callers embed it as a SQL subquery instead of
    materializing every visible user id in Python. ``None`` means staff (no
    restriction).
    """
    if scope.staff:
        return None
    queryset = User.objects.filter(
        _scope_visibility_q(scope, ("profile_visibility", "profile_posts_visibility"))
    )
    if scope.blocked_ids:
        queryset = queryset.exclude(pk__in=scope.blocked_ids)
    return queryset.values_list("pk", flat=True)


def _visible_threads_queryset_for_scope(
    scope: _ViewerScope,
    content_types: _ContentTypes,
    profile_owner_ids: QuerySet[User, int] | None,
) -> QuerySet[Thread]:
    if profile_owner_ids is None:
        queryset = Thread.objects.filter(
            content_type_id__in=[
                content_types.forum_category,
                content_types.user,
            ]
        )
    else:
        queryset = Thread.objects.filter(
            Q(content_type_id=content_types.forum_category)
            | Q(
                content_type_id=content_types.user,
                object_id__in=profile_owner_ids,
            )
        )
    if not scope.staff:
        queryset = queryset.filter(is_hidden=False)
    if scope.blocked_ids:
        queryset = queryset.exclude(author_id__in=scope.blocked_ids)
    return queryset


def _visible_threads_queryset(viewer: User) -> QuerySet[Thread]:
    scope = _build_scope(viewer)
    content_types = _content_types()
    owner_ids = _visible_profile_owner_ids(scope)
    return _visible_threads_queryset_for_scope(scope, content_types, owner_ids)


def _visible_posts_queryset_for_scope(
    scope: _ViewerScope,
    content_types: _ContentTypes,
    profile_owner_ids: QuerySet[User, int] | None,
) -> QuerySet[Post]:
    threads = _visible_threads_queryset_for_scope(
        scope, content_types, profile_owner_ids
    )
    queryset = Post.objects.filter(thread__in=threads)
    if not scope.staff:
        queryset = queryset.filter(is_hidden=False)
    if scope.blocked_ids:
        queryset = queryset.exclude(author_id__in=scope.blocked_ids)
    return queryset


# ---------------------------------------------------------------------------
# Item builders
# ---------------------------------------------------------------------------


def _display_name(user: User) -> str:
    customization = getattr(user, "profile_customization", None)
    if customization is not None:
        name = (customization.display_name or "").strip()
        if name:
            return name
    return user.username


def _forum_search_queryset(query: str) -> QuerySet[ForumCategory]:
    queryset = ForumCategory.objects.all()
    if query:
        queryset = queryset.filter(
            Q(name__icontains=query) | Q(description__icontains=query)
        )
    return queryset.order_by("pk")


def _forum_items(
    categories: Iterable[ForumCategory],
    query: str,
    content_type_id: int,
    *,
    use_activity_timestamp: bool = False,
) -> list[SearchItem]:
    items: list[SearchItem] = []
    for category in categories:
        timestamp: datetime | None = None
        if use_activity_timestamp:
            timestamp = cast(
                datetime | None, getattr(category, "latest_activity", None)
            )
        items.append(
            SearchItem(
                kind="forum",
                object_id=category.pk,
                title=category.name,
                url=reverse("forum_detail", args=[category.slug]),
                snippet=build_snippet(category.description, query),
                context_label="Forum",
                timestamp=timestamp,
                show_subscribe=True,
                content_type_id=content_type_id,
            )
        )
    return items


def _person_items(
    users: Iterable[User],
    query: str,
    scope: _ViewerScope,
    content_type_id: int,
) -> list[SearchItem]:
    items: list[SearchItem] = []
    for user in users:
        items.append(
            SearchItem(
                kind="person",
                object_id=user.pk,
                title=_display_name(user),
                url=reverse("profile", args=[user.username]),
                snippet=build_snippet(user.bio, query),
                context_label="Person",
                timestamp=user.created_at,
                username=user.username,
                show_subscribe=scope.authenticated and user.pk != scope.self_id,
                content_type_id=content_type_id,
            )
        )
    return items


def _resolve_thread_target(
    thread: Thread,
    content_types: _ContentTypes,
    categories: dict[int, ForumCategory],
    owners: dict[int, User],
) -> tuple[str, str] | None:
    if thread.content_type_id == content_types.forum_category:
        category = categories.get(thread.object_id)
        if category is None:
            return None
        return (
            reverse("thread_detail", args=[category.slug, thread.pk]),
            category.name,
        )
    if thread.content_type_id == content_types.user:
        owner = owners.get(thread.object_id)
        if owner is None:
            return None
        return reverse("profile", args=[owner.username]), owner.username
    return None


def _thread_context_maps(
    threads: Iterable[Thread], content_types: _ContentTypes
) -> tuple[dict[int, ForumCategory], dict[int, User]]:
    category_ids: set[int] = set()
    owner_ids: set[int] = set()
    for thread in threads:
        if thread.content_type_id == content_types.forum_category:
            category_ids.add(thread.object_id)
        elif thread.content_type_id == content_types.user:
            owner_ids.add(thread.object_id)
    categories: dict[int, ForumCategory] = (
        ForumCategory.objects.in_bulk(category_ids) if category_ids else {}
    )
    owners: dict[int, User] = User.objects.in_bulk(owner_ids) if owner_ids else {}
    return categories, owners


def _thread_items(
    threads: Iterable[Thread],
    query: str,
    content_types: _ContentTypes,
) -> list[SearchItem]:
    thread_list = list(threads)
    categories, owners = _thread_context_maps(thread_list, content_types)
    items: list[SearchItem] = []
    for thread in thread_list:
        resolved = _resolve_thread_target(thread, content_types, categories, owners)
        if resolved is None:
            continue
        url, context_label = resolved
        items.append(
            SearchItem(
                kind="thread",
                object_id=thread.pk,
                title=thread.title,
                url=url,
                snippet=build_snippet(thread.title, query),
                context_label=context_label,
                timestamp=thread.created_at,
                show_subscribe=True,
                content_type_id=content_types.thread,
            )
        )
    return items


def _post_items(
    posts: Iterable[Post],
    query: str,
    content_types: _ContentTypes,
) -> list[SearchItem]:
    post_list = list(posts)
    threads = [post.thread for post in post_list]
    categories, owners = _thread_context_maps(threads, content_types)
    items: list[SearchItem] = []
    for post in post_list:
        thread = post.thread
        resolved = _resolve_thread_target(thread, content_types, categories, owners)
        if resolved is None:
            continue
        url, context_label = resolved
        items.append(
            SearchItem(
                kind="post",
                object_id=post.pk,
                title=thread.title,
                url=url,
                snippet=build_snippet(post.content, query),
                context_label=context_label,
                timestamp=post.created_at,
                show_subscribe=False,
                content_type_id=None,
            )
        )
    return items


def _subscription_keys(
    viewer: Any, items: Iterable[SearchItem], *, authenticated: bool
) -> set[tuple[int, int]]:
    if not authenticated:
        return set()
    grouped: dict[int, set[int]] = {}
    for item in items:
        if item.content_type_id is None:
            continue
        grouped.setdefault(item.content_type_id, set()).add(item.object_id)
    if not grouped:
        return set()
    from dashboard.models import Subscription

    keys: set[tuple[int, int]] = set()
    for content_type_id, object_ids in grouped.items():
        rows = Subscription.objects.filter(
            user=viewer,
            content_type_id=content_type_id,
            object_id__in=object_ids,
        ).values_list("object_id", flat=True)
        for object_id in rows:
            keys.add((content_type_id, int(object_id)))
    return keys


def _with_subscriptions(
    items: Iterable[SearchItem], subscribed: set[tuple[int, int]]
) -> list[SearchItem]:
    result: list[SearchItem] = []
    for item in items:
        if (
            item.content_type_id is not None
            and (item.content_type_id, item.object_id) in subscribed
        ):
            result.append(replace(item, is_subscribed=True))
        else:
            result.append(item)
    return result


# ---------------------------------------------------------------------------
# Public search / directory APIs
# ---------------------------------------------------------------------------


def people_directory(
    viewer: User, query: str = "", page: int = 1, per_page: int = 24
) -> DirectoryPage:
    """Return a paginated, permission-aware people directory page."""
    normalized_query = normalize_query(query)
    scope = _build_scope(viewer)
    content_types = _content_types()
    queryset = _visible_people_queryset_for_scope(scope, normalized_query)
    paginator = Paginator(queryset, max(1, per_page))
    page_obj = paginator.get_page(page)
    items = _person_items(
        page_obj.object_list, normalized_query, scope, content_types.user
    )
    subscribed = _subscription_keys(
        scope.viewer, items, authenticated=scope.authenticated
    )
    return DirectoryPage(
        items=_with_subscriptions(items, subscribed),
        query=normalized_query,
        page=page_obj.number,
        num_pages=max(1, paginator.num_pages),
        total_count=paginator.count,
        previous_page=(
            page_obj.previous_page_number() if page_obj.has_previous() else None
        ),
        next_page=page_obj.next_page_number() if page_obj.has_next() else None,
    )


def _paginated_search(
    env: _SearchEnv, search_type: str, query: str, page: int
) -> SearchResults:
    queryset: QuerySet[Any]
    if search_type == "forums":
        queryset = _forum_search_queryset(query)
    elif search_type == "threads":
        queryset = (
            _visible_threads_queryset_for_scope(
                env.scope, env.content_types, env.profile_owner_ids
            )
            .filter(title__icontains=query)
            .order_by("-created_at", "-pk")
        )
    elif search_type == "posts":
        queryset = (
            _visible_posts_queryset_for_scope(
                env.scope, env.content_types, env.profile_owner_ids
            )
            .filter(content__icontains=query)
            .select_related("thread")
            .order_by("-created_at", "-pk")
        )
    else:
        queryset = _visible_people_queryset_for_scope(env.scope, query)
    paginator = Paginator(queryset, PER_PAGE)
    page_obj = paginator.get_page(page)
    total_count = paginator.count
    num_pages = max(1, paginator.num_pages)
    if total_count == 0:
        return SearchResults(
            query=query,
            search_type=search_type,
            groups=[],
            total_count=0,
            page=1,
            num_pages=1,
        )
    objects = list(page_obj.object_list)
    items: list[SearchItem]
    if search_type == "forums":
        items = _forum_items(
            cast(list[ForumCategory], objects),
            query,
            env.content_types.forum_category,
        )
    elif search_type == "threads":
        items = _thread_items(cast(list[Thread], objects), query, env.content_types)
    elif search_type == "posts":
        items = _post_items(cast(list[Post], objects), query, env.content_types)
    else:
        items = _person_items(
            cast(list[User], objects),
            query,
            env.scope,
            env.content_types.user,
        )
    subscribed = _subscription_keys(
        env.scope.viewer, items, authenticated=env.scope.authenticated
    )
    items = _with_subscriptions(items, subscribed)
    group = SearchGroup(
        key=search_type,
        label=SEARCH_TYPE_LABELS[search_type],
        items=items,
        total_count=total_count,
        has_more=page_obj.number < num_pages,
    )
    return SearchResults(
        query=query,
        search_type=search_type,
        groups=[group],
        total_count=total_count,
        page=page_obj.number,
        num_pages=num_pages,
        previous_page=(
            page_obj.previous_page_number() if page_obj.has_previous() else None
        ),
        next_page=page_obj.next_page_number() if page_obj.has_next() else None,
    )


def _search_all(env: _SearchEnv, query: str) -> SearchResults:
    collected: list[tuple[str, list[SearchItem], int]] = []

    forum_queryset = _forum_search_queryset(query)
    forum_total = forum_queryset.count()
    if forum_total:
        forum_categories = list(forum_queryset[:ALL_GROUP_LIMIT])
        collected.append(
            (
                "forums",
                _forum_items(forum_categories, query, env.content_types.forum_category),
                forum_total,
            )
        )

    thread_base = _visible_threads_queryset_for_scope(
        env.scope, env.content_types, env.profile_owner_ids
    ).filter(title__icontains=query)
    thread_total = thread_base.count()
    if thread_total:
        threads = list(thread_base.order_by("-created_at", "-pk")[:ALL_GROUP_LIMIT])
        collected.append(
            (
                "threads",
                _thread_items(threads, query, env.content_types),
                thread_total,
            )
        )

    post_base = _visible_posts_queryset_for_scope(
        env.scope, env.content_types, env.profile_owner_ids
    ).filter(content__icontains=query)
    post_total = post_base.count()
    if post_total:
        posts = list(
            post_base.select_related("thread").order_by("-created_at", "-pk")[
                :ALL_GROUP_LIMIT
            ]
        )
        collected.append(
            ("posts", _post_items(posts, query, env.content_types), post_total)
        )

    people_queryset = _visible_people_queryset_for_scope(env.scope, query)
    people_total = people_queryset.count()
    if people_total:
        users = list(people_queryset[:ALL_GROUP_LIMIT])
        collected.append(
            (
                "people",
                _person_items(users, query, env.scope, env.content_types.user),
                people_total,
            )
        )

    all_items = [item for _, items, _ in collected for item in items]
    subscribed = _subscription_keys(
        env.scope.viewer, all_items, authenticated=env.scope.authenticated
    )
    groups: list[SearchGroup] = []
    for key, items, total_count in collected:
        subscribed_items = _with_subscriptions(items, subscribed)
        groups.append(
            SearchGroup(
                key=key,
                label=SEARCH_TYPE_LABELS[key],
                items=subscribed_items,
                total_count=total_count,
                has_more=total_count > ALL_GROUP_LIMIT,
            )
        )
    return SearchResults(
        query=query,
        search_type="all",
        groups=groups,
        total_count=sum(group.total_count for group in groups),
    )


def search(
    viewer: User, query: str = "", search_type: str = "all", page: int = 1
) -> SearchResults:
    """Search forums, threads, posts, and people for ``viewer``.

    Empty queries return an empty result without issuing queries. ``"all"``
    returns non-empty groups in forums/threads/posts/people order, each capped
    at ``ALL_GROUP_LIMIT``; a specific type paginates with ``PER_PAGE``.
    """
    normalized_type = normalize_search_type(search_type)
    normalized_query = normalize_query(query)
    if not normalized_query:
        return SearchResults(
            query=normalized_query,
            search_type=normalized_type,
            groups=[],
            total_count=0,
        )
    scope = _build_scope(viewer)
    content_types = _content_types()
    env = _SearchEnv(scope, content_types, _visible_profile_owner_ids(scope))
    if normalized_type == "all":
        return _search_all(env, normalized_query)
    return _paginated_search(env, normalized_type, normalized_query, page)


# ---------------------------------------------------------------------------
# Forum categories and explore sections
# ---------------------------------------------------------------------------


def _annotate_forum_activity(
    categories: list[ForumCategory],
    blocked_ids: frozenset[int],
    *,
    staff: bool = False,
) -> list[ForumCategory]:
    if not categories:
        return categories
    content_type = ContentType.objects.get_for_model(ForumCategory)
    thread_queryset = Thread.objects.filter(content_type=content_type)
    if not staff:
        thread_queryset = thread_queryset.filter(is_hidden=False)
    if blocked_ids:
        thread_queryset = thread_queryset.exclude(author_id__in=blocked_ids)
    rows = thread_queryset.values("object_id").annotate(
        topic_count=Count("pk"), latest_activity=Max("created_at")
    )
    activity: dict[int, tuple[int, datetime | None]] = {
        int(row["object_id"]): (
            int(row["topic_count"]),
            cast(datetime | None, row["latest_activity"]),
        )
        for row in rows
    }
    for category in categories:
        topic_count, latest_activity = activity.get(category.pk, (0, None))
        target = cast(Any, category)
        target.topic_count = topic_count
        target.latest_activity = latest_activity
    return categories


def _forum_categories(viewer: User, query: str = "") -> list[ForumCategory]:
    normalized_query = normalize_query(query)
    queryset = ForumCategory.objects.order_by("pk")
    if normalized_query:
        queryset = queryset.filter(
            Q(name__icontains=normalized_query)
            | Q(description__icontains=normalized_query)
        )
    blocked_ids = frozenset(_active_blocked_user_ids(viewer))
    return _annotate_forum_activity(
        list(queryset), blocked_ids, staff=_is_staff_override(viewer)
    )


def forum_categories_for_list(viewer: User) -> list[ForumCategory]:
    """Return all forum categories ordered by pk with activity annotations."""
    return _forum_categories(viewer)


def search_forum_categories(viewer: User, query: str = "") -> list[ForumCategory]:
    """Return visible categories matching name/description, annotated.

    A blank or whitespace-only query returns every category.
    """
    return _forum_categories(viewer, query)


def _section_active_forums(env: _SearchEnv) -> ExploreSection:
    thread_queryset = Thread.objects.filter(
        content_type_id=env.content_types.forum_category
    )
    if not env.scope.staff:
        thread_queryset = thread_queryset.filter(is_hidden=False)
    if env.scope.blocked_ids:
        thread_queryset = thread_queryset.exclude(author_id__in=env.scope.blocked_ids)
    latest_activity = Subquery(
        thread_queryset.filter(object_id=OuterRef("pk"))
        .values("object_id")
        .annotate(latest=Max("created_at"))
        .values("latest")[:1]
    )
    active = list(
        ForumCategory.objects.annotate(latest_activity=latest_activity)
        .filter(latest_activity__isnull=False)
        .order_by("-latest_activity", "pk")[:_EXPLORE_ACTIVE_FORUM_LIMIT]
    )
    items = _forum_items(
        active,
        "",
        env.content_types.forum_category,
        use_activity_timestamp=True,
    )
    return ExploreSection(
        key="active_forums",
        title="Active forums",
        subtitle="Spaces with the most recent conversations.",
        items=items,
        more_url=reverse("forums"),
        more_label="Browse all forums",
    )


def _section_recent_threads(env: _SearchEnv) -> ExploreSection:
    threads = list(
        _visible_threads_queryset_for_scope(
            env.scope, env.content_types, env.profile_owner_ids
        ).order_by("-created_at", "-pk")[:_EXPLORE_RECENT_THREAD_LIMIT]
    )
    items = _thread_items(threads, "", env.content_types)
    return ExploreSection(
        key="recent_threads",
        title="Recent threads",
        subtitle="Latest discussions across the forums.",
        items=items,
        more_url=reverse("forums"),
        more_label="Browse forums",
    )


def _section_new_members(env: _SearchEnv) -> ExploreSection:
    users = list(
        _visible_people_queryset_for_scope(env.scope, "")[:_EXPLORE_NEW_MEMBER_LIMIT]
    )
    items = _person_items(users, "", env.scope, env.content_types.user)
    return ExploreSection(
        key="new_members",
        title="New members",
        subtitle="Recently joined people you can meet.",
        items=items,
        more_url=reverse("people_directory"),
        more_label="Meet more people",
    )


def explore_sections(viewer: User) -> list[ExploreSection]:
    """Return the curated, chronological explore sections (always three)."""
    scope = _build_scope(viewer)
    content_types = _content_types()
    profile_owner_ids = _visible_profile_owner_ids(scope)
    env = _SearchEnv(scope, content_types, profile_owner_ids)
    sections = [
        _section_active_forums(env),
        _section_recent_threads(env),
        _section_new_members(env),
    ]
    all_items = [item for section in sections for item in section.items]
    subscribed = _subscription_keys(
        scope.viewer, all_items, authenticated=scope.authenticated
    )
    return [
        replace(section, items=_with_subscriptions(section.items, subscribed))
        for section in sections
    ]


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


def check_search_rate_limit(
    request: HttpRequest, action: str = "search"
) -> tuple[bool, int]:
    """Return ``(allowed, retry_after_seconds)`` for a discovery endpoint.

    ``action`` namespaces the counter (search, people, explore).
    ``retry_after_seconds`` is always at least 1. Backend failures fail closed
    (denied with the full window) and log only a numeric user id, the action,
    and the exception type.
    """
    limit = max(1, int(getattr(settings, "SEARCH_RATE_LIMIT", 60)))
    window = max(1, int(getattr(settings, "SEARCH_RATE_WINDOW", 60)))
    user_id = getattr(request.user, "pk", None)
    try:
        key = rate_limit_key(request, action, identifier=str(user_id))
        allowed, retry_after = check_rate_limit(key, limit=limit, window=window)
    except Exception as exc:
        logger.error(
            "search.rate_limit.check_failed",
            extra={
                "user_id": user_id,
                "action": action,
                "error_type": type(exc).__name__,
            },
            exc_info=True,
        )
        return False, window
    return bool(allowed), max(1, int(retry_after))
