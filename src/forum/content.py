from __future__ import annotations

import html
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Any

from django.utils.html import escape, format_html, strip_tags
from django.utils.safestring import SafeString

if TYPE_CHECKING:
    from identity.models import User

logger = logging.getLogger(__name__)

MENTION_RE = re.compile(r"(?<![\w@.+-])@(?P<username>[\w@+-]+(?:\.[\w@+-]+)*)")
_HTML_TAG_RE = re.compile(r"<[a-zA-Z][^>]*>")
_URL_SCHEME_RE = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):")
_URL_CONTROL_CHARS_RE = re.compile(r"[\x00-\x20\x7f]+")
_ALLOWED_RICH_TEXT_TAGS = frozenset(
    {
        "p",
        "br",
        "strong",
        "b",
        "em",
        "i",
        "u",
        "s",
        "strike",
        "blockquote",
        "pre",
        "code",
        "ol",
        "ul",
        "li",
        "div",
        "span",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "a",
    }
)
_VOID_RICH_TEXT_TAGS = frozenset({"br"})
_DROPPED_CONTENT_TAGS = frozenset(
    {
        "script",
        "style",
        "iframe",
        "object",
        "noscript",
        "template",
        "svg",
        "math",
        "textarea",
        "title",
    }
)
_SAFE_LINK_SCHEMES = frozenset({"http", "https", "mailto"})


def is_empty_rich_text(content: str) -> bool:
    return html.unescape(strip_tags(content or "")).strip() == ""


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


def _is_safe_href(href: str) -> bool:
    canonical = _URL_CONTROL_CHARS_RE.sub("", href)
    if not canonical:
        return False
    match = _URL_SCHEME_RE.match(canonical)
    if match is None:
        return True
    return match.group(1).lower() in _SAFE_LINK_SCHEMES


class _RichTextSanitizer(HTMLParser):
    def __init__(self, users_by_name: dict[str, Any], viewer: Any) -> None:
        super().__init__(convert_charrefs=True)
        self._users_by_name = users_by_name
        self._viewer = viewer
        self._parts: list[str] = []
        self._open_tags: list[str] = []
        self._suppressed_tags: list[str] = []
        self._dropped_anchor_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in _DROPPED_CONTENT_TAGS:
            self._suppressed_tags.append(tag)
            return
        if self._suppressed_tags or tag not in _ALLOWED_RICH_TEXT_TAGS:
            return
        if tag == "a":
            href = next(
                (value for name, value in attrs if name.lower() == "href" and value),
                None,
            )
            if href is None or not _is_safe_href(href):
                self._dropped_anchor_depth += 1
                return
            title = next(
                (value for name, value in attrs if name.lower() == "title"),
                None,
            )
            title_attr = f' title="{escape(title)}"' if title is not None else ""
            self._parts.append(
                f'<a href="{escape(href)}"{title_attr} rel="noopener noreferrer">'
            )
            self._open_tags.append(tag)
            return
        self._parts.append(f"<{tag}>")
        if tag not in _VOID_RICH_TEXT_TAGS:
            self._open_tags.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._suppressed_tags:
            if tag in self._suppressed_tags:
                while self._suppressed_tags:
                    if self._suppressed_tags.pop() == tag:
                        break
            return
        if tag == "a" and self._dropped_anchor_depth > 0:
            self._dropped_anchor_depth -= 1
            return
        if tag not in self._open_tags:
            return
        while self._open_tags:
            open_tag = self._open_tags.pop()
            self._parts.append(f"</{open_tag}>")
            if open_tag == tag:
                break

    def handle_data(self, data: str) -> None:
        if self._suppressed_tags or not data:
            return
        if self._dropped_anchor_depth > 0 or "a" in self._open_tags:
            self._parts.append(str(escape(data)))
            return
        self._parts.append(_render_inline(data, self._users_by_name, self._viewer))

    def rendered(self) -> str:
        while self._open_tags:
            self._parts.append(f"</{self._open_tags.pop()}>")
        return "".join(self._parts)


def _render_plain_text(
    normalized: str,
    users_by_name: dict[str, Any],
    viewer: Any,
) -> SafeString:
    paragraphs = re.split(r"\n{2,}", normalized)
    rendered: list[str] = []
    for paragraph in paragraphs:
        lines = paragraph.split("\n")
        rendered_lines = [_render_inline(line, users_by_name, viewer) for line in lines]
        rendered.append("<p>{}</p>".format("<br>".join(rendered_lines)))
    return SafeString("".join(rendered))  # nosec B703 - parts escaped/format_html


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
    if not _HTML_TAG_RE.search(normalized):
        return _render_plain_text(normalized, users_by_name, viewer)

    sanitizer = _RichTextSanitizer(users_by_name, viewer)
    sanitizer.feed(normalized)
    sanitizer.close()
    return SafeString(
        sanitizer.rendered()
    )  # nosec B703 - allowlisted tags and escaped text


def _numeric_id(value: Any) -> int | None:
    pk = getattr(value, "pk", None)
    if isinstance(pk, int) and not isinstance(pk, bool):
        return pk
    return None


def _target_type(target: Any) -> str:
    meta = getattr(target, "_meta", None)
    label = getattr(meta, "label_lower", None)
    if isinstance(label, str):
        return label
    return type(target).__name__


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

    actor_id = _numeric_id(actor)
    target_type = _target_type(target)
    target_id = _numeric_id(target)
    mentions = extract_mentions(content)
    notified: list[Any] = []
    if not mentions:
        return notified
    for user in mentions:
        user_id = _numeric_id(user)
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
        logger.info(
            "forum.mentions.notified",
            extra={
                "actor_id": actor_id,
                "recipient_id": user_id,
                "target_type": target_type,
                "target_id": target_id,
            },
        )
    logger.info(
        "forum.mentions.processed",
        extra={
            "actor_id": actor_id,
            "target_type": target_type,
            "target_id": target_id,
            "mention_count": len(mentions),
            "notified_count": len(notified),
        },
    )
    return notified
