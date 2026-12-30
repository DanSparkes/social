from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from django.utils.html import escape, format_html
from django.utils.safestring import SafeString

if TYPE_CHECKING:
    from identity.models import User

MENTION_RE = re.compile(r"(?<![\w@.+-])@(?P<username>[\w.@+-]+)")


@dataclass(frozen=True)
class MentionRenderContext:
    viewer: Any = None
    users_by_name: dict[str, Any] = field(default_factory=dict)


def _usernames_in(content: str) -> list[str]:
    usernames: list[str] = []
    seen: set[str] = set()
    for match in MENTION_RE.finditer(content):
        key = match.group("username").lower()
        if key in seen:
            continue
        seen.add(key)
        usernames.append(match.group("username"))
    return usernames


def _users_by_name(usernames: Iterable[str]) -> dict[str, Any]:
    unique = {username.lower() for username in usernames}
    if not unique:
        return {}
    from django.contrib.auth import get_user_model
    from django.db.models import Q

    query = Q()
    for username in unique:
        query |= Q(username__iexact=username)
    return {
        user.username.lower(): user
        for user in get_user_model()._default_manager.filter(query)
    }


def resolve_mention_users(contents: Iterable[str]) -> dict[str, Any]:
    return _users_by_name(
        username
        for content in contents
        if content
        for username in _usernames_in(content)
    )


def extract_mentions(content: str) -> list[User]:
    usernames = _usernames_in(content)
    users_by_name = _users_by_name(usernames)
    result: list[Any] = []
    for username in usernames:
        user = users_by_name.get(username.lower())
        if user is not None:
            result.append(user)
    return result


def _can_link_mention(viewer: Any, user: Any) -> bool:
    if viewer is None:
        return True
    from graph.permissions import can_mention

    return can_mention(viewer, user, audit=False)


def _mention_href(user: Any) -> str:
    username = getattr(user, "username", "")
    return f"/u/{username}/"


def _render_mention(username: str, users_by_name: dict[str, Any], viewer: Any) -> str:
    user = users_by_name.get(username.lower())
    if user is None:
        return escape(f"@{username}")
    if not _can_link_mention(viewer, user):
        return escape(f"@{username}")
    return format_html(
        '<a class="mention" href="{}">@{}</a>',
        _mention_href(user),
        user.username,
    )


def _render_inline(content: str, users_by_name: dict[str, Any], viewer: Any) -> str:
    parts: list[str] = []
    last = 0
    for match in MENTION_RE.finditer(content):
        start, end = last, match.start()
        parts.append(escape(content[start:end]))
        parts.append(_render_mention(match.group("username"), users_by_name, viewer))
        last = match.end()
    parts.append(escape(content[last:]))
    return "".join(parts)


def render_post_content(
    content: str,
    viewer: Any = None,
    *,
    users_by_name: dict[str, Any] | None = None,
) -> SafeString:
    if not content:
        return SafeString("")

    if users_by_name is None:
        users_by_name = _users_by_name(_usernames_in(content))

    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = re.split(r"\n{2,}", normalized)
    rendered: list[str] = []
    for paragraph in paragraphs:
        lines = paragraph.split("\n")
        rendered_lines = [_render_inline(line, users_by_name, viewer) for line in lines]
        rendered.append("<p>{}</p>".format("<br>".join(rendered_lines)))
    return SafeString("".join(rendered))  # nosec B703 - parts escaped/format_html


def notify_mentions(
    *,
    actor: Any,
    content: str,
    target: Any,
    viewer: Any = None,
) -> list[Any]:
    from dashboard.models import Notification

    if not hasattr(Notification, "Verb") or not hasattr(Notification.Verb, "MENTION"):
        return []

    mentions = extract_mentions(content)
    notified: list[Any] = []
    for user in mentions:
        user_id = getattr(user, "pk", None)
        actor_id = getattr(actor, "pk", None)
        if user_id is None or (actor_id is not None and user_id == actor_id):
            continue
        if viewer is not None and not _can_link_mention(viewer, user):
            continue
        from dashboard.notifications import notify_best_effort

        notify_best_effort(
            user,
            Notification.Verb.MENTION,
            actor=actor,
            target=target,
        )
        notified.append(user)
    return notified
