from __future__ import annotations

from collections import OrderedDict
from typing import TYPE_CHECKING, Any, cast

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Prefetch
from forum.models import ForumCategory, Post, Thread

if TYPE_CHECKING:
    from identity.models import User


def get_threads_for_parent(content_type: ContentType, object_id: int):
    """Return threads belonging to the provided parent reference."""
    return Thread.objects.filter(
        content_type=content_type, object_id=object_id
    ).select_related("author")


def create_reply(thread: Thread, author: User, content: str) -> Post:
    """Create a reply post and notify the thread author (self-suppressed)."""
    from dashboard.models import Notification
    from dashboard.notifications import notify_best_effort as notify
    from forum.content import notify_mentions

    with transaction.atomic():
        post = Post.objects.create(thread=thread, author=author, content=content)
        notify(
            cast("User", thread.author),
            Notification.Verb.REPLY,
            actor=author,
            target=post,
        )
        notify_mentions(actor=author, content=content, target=post, viewer=author)
    return post


def _notify_profile_post(
    content_type: ContentType,
    object_id: int,
    author: User,
    thread: Thread,
) -> None:
    from dashboard.models import Notification
    from dashboard.notifications import notify_best_effort as notify
    from identity.models import User as UserModel

    if content_type.model_class() is not UserModel:
        return
    owner = UserModel._base_manager.filter(pk=object_id).first()
    if owner is None:
        return
    notify(
        owner,
        Notification.Verb.PROFILE_POST,
        actor=author,
        target=thread,
    )


def create_thread_for_parent(
    author: User,
    content_type: ContentType,
    object_id: int,
    title: str,
    content: str,
) -> tuple[Thread, Post]:
    from forum.content import notify_mentions

    with transaction.atomic():
        thread = Thread.objects.create(
            title=title,
            author=author,
            content_type=content_type,
            object_id=object_id,
        )
        post = Post.objects.create(thread=thread, author=author, content=content)
        _notify_profile_post(content_type, object_id, author, thread)
        notify_mentions(actor=author, content=content, target=post, viewer=author)
    return thread, post


def prefetch_thread_posts(queryset: Any, *, include_hidden: bool = False) -> Any:
    post_queryset = Post.objects.select_related("author").order_by("created_at")
    if not include_hidden:
        post_queryset = post_queryset.filter(is_hidden=False)
    return queryset.prefetch_related(Prefetch("forum_posts", queryset=post_queryset))


def get_recent_forums_for_user(user, limit: int = 5):
    content_type = ContentType.objects.get_for_model(ForumCategory)
    posts = (
        Post.objects.filter(
            author=user,
            thread__content_type=content_type,
            is_hidden=False,
            thread__is_hidden=False,
        )
        .select_related("thread")
        .order_by("-created_at")
    )

    seen = OrderedDict()
    for post in posts:
        obj_id = post.thread.object_id
        if obj_id not in seen:
            seen[obj_id] = post.created_at
            if len(seen) >= limit:
                break

    if not seen:
        return []

    categories = ForumCategory.objects.in_bulk(seen.keys())
    results = []
    for obj_id, last_post in seen.items():
        category = categories.get(obj_id)
        if category:
            results.append({"category": category, "last_post": last_post})

    return results
