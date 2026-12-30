from __future__ import annotations

from typing import Any

from django import template
from forum.content import MentionRenderContext
from forum.content import render_post_content as _render_post_content

register = template.Library()


@register.filter
def render_post_content(content: str, context: Any = None) -> str:
    if isinstance(context, MentionRenderContext):
        return _render_post_content(
            content, context.viewer, users_by_name=context.users_by_name
        )
    return _render_post_content(content, context)


@register.filter
def get_item(mapping: Any, key: Any) -> Any:
    if mapping is None:
        return None
    try:
        return mapping.get(key)
    except AttributeError:
        return None
