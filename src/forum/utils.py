from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Prefetch
from forum.models import ForumCategory, Like, Post, Thread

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


class PostDeletionError(Exception):
    """Raised when a post cannot be deleted by its author."""


class PostNotFound(PostDeletionError):
    pass


class PostDeletionForbidden(PostDeletionError):
    pass


class PostDeletionHidden(PostDeletionError):
    pass


class PostHasReplies(PostDeletionError):
    pass


@dataclass(frozen=True)
class DeletePostResult:
    thread_deleted: bool
    thread_id: int
    content_type_id: int
    object_id: int


def can_delete_post(
    viewer: Any,
    post: Post,
    *,
    thread: Thread,
    is_op: bool,
    thread_has_replies: bool,
) -> bool:
    if not getattr(viewer, "is_authenticated", False):
        return False
    if getattr(viewer, "pk", None) != post.author_id:
        return False
    if post.is_hidden or thread.is_hidden:
        return False
    if is_op and thread_has_replies:
        return False
    return True


def delete_own_post(*, viewer: User, post_pk: int) -> DeletePostResult:
    post_content_type = ContentType.objects.get_for_model(Post)
    thread_content_type = ContentType.objects.get_for_model(Thread)
    with transaction.atomic():
        post = Post.objects.filter(pk=post_pk).first()
        if post is None:
            raise PostNotFound
        thread = (
            Thread.objects.select_for_update()
            .select_related("content_type")
            .get(pk=post.thread_id)
        )
        post = Post.objects.select_for_update().get(pk=post.pk)
        if not getattr(viewer, "is_authenticated", False) or post.author_id != getattr(
            viewer, "pk", None
        ):
            raise PostDeletionForbidden
        if post.is_hidden or thread.is_hidden:
            raise PostDeletionHidden
        op_pk = (
            Post.objects.filter(thread=thread)
            .order_by("created_at", "pk")
            .values_list("pk", flat=True)
            .first()
        )
        if op_pk == post.pk:
            if Post.objects.filter(thread=thread).exclude(pk=post.pk).exists():
                raise PostHasReplies
            Like.objects.filter(
                content_type=post_content_type, object_id=post.pk
            ).delete()
            Like.objects.filter(
                content_type=thread_content_type, object_id=thread.pk
            ).delete()
            thread_id = thread.pk
            content_type_id = thread.content_type_id
            object_id = thread.object_id
            thread.delete()
            return DeletePostResult(
                thread_deleted=True,
                thread_id=thread_id,
                content_type_id=content_type_id,
                object_id=object_id,
            )
        Like.objects.filter(content_type=post_content_type, object_id=post.pk).delete()
        post.delete()
        return DeletePostResult(
            thread_deleted=False,
            thread_id=thread.pk,
            content_type_id=thread.content_type_id,
            object_id=thread.object_id,
        )
