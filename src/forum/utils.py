from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Exists, OuterRef, Prefetch, Q
from django.urls import reverse
from django.utils.html import strip_tags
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


RECENT_ACTIVITY_LIMIT = 10
_ACTIVITY_SNIPPET_LENGTH = 140


def _activity_snippet(content: str) -> str:
    from forum.content import render_post_content

    rendered = render_post_content(content, None, users_by_name={})
    plain = " ".join(strip_tags(str(rendered)).split())
    return plain[:_ACTIVITY_SNIPPET_LENGTH]


def get_recent_activity_for_user(
    viewer: Any, user: Any, *, limit: int = RECENT_ACTIVITY_LIMIT
) -> list[dict[str, Any]]:
    """Return permission-filtered recent activity items for a profile user."""
    from django.contrib.auth import get_user_model
    from forum.views import can_view_thread

    user_model = get_user_model()
    viewer_is_authenticated = bool(
        getattr(viewer, "is_authenticated", False)
        and getattr(viewer, "pk", None) is not None
    )
    viewer_is_staff = bool(
        getattr(viewer, "is_staff", False) or getattr(viewer, "is_superuser", False)
    )
    viewer_is_owner = bool(
        viewer_is_authenticated and getattr(viewer, "pk", None) == user.pk
    )
    can_see_hidden_posts = viewer_is_staff or viewer_is_owner

    user_ct_id = ContentType.objects.get_for_model(user_model).pk
    forum_ct_id = ContentType.objects.get_for_model(ForumCategory).pk

    earlier_posts = Post.objects.filter(thread_id=OuterRef("thread_id")).filter(
        Q(created_at__lt=OuterRef("created_at"))
        | Q(created_at=OuterRef("created_at"), pk__lt=OuterRef("pk"))
    )
    if not can_see_hidden_posts:
        earlier_posts = earlier_posts.filter(is_hidden=False)
    earlier_posts = earlier_posts.order_by()
    posts = (
        Post.objects.filter(author=user)
        .select_related("thread", "thread__author", "thread__content_type")
        .annotate(has_earlier_post=Exists(earlier_posts))
        .order_by("-created_at", "-pk")
    )
    if not can_see_hidden_posts:
        posts = posts.filter(is_hidden=False)

    activity: list[dict[str, Any]] = []
    thread_visibility: dict[int, bool] = {}
    parent_users: dict[int, Any] = {}
    categories: dict[int, Any] = {}

    for post in posts.iterator():
        if len(activity) >= limit:
            break
        if post.is_hidden and not can_see_hidden_posts:
            continue
        thread = post.thread
        profile_owner: Any = None
        category: ForumCategory | None = None
        if thread.content_type_id == user_ct_id:
            is_forum_thread = False
            if thread.object_id not in parent_users:
                parent_users[thread.object_id] = user_model.objects.filter(
                    pk=thread.object_id
                ).first()
            profile_owner = parent_users[thread.object_id]
        elif thread.content_type_id == forum_ct_id:
            is_forum_thread = True
            if thread.object_id not in categories:
                categories[thread.object_id] = ForumCategory.objects.filter(
                    pk=thread.object_id
                ).first()
            category = categories[thread.object_id]
        else:
            continue

        visible = thread_visibility.get(thread.pk)
        if visible is None:
            if is_forum_thread:
                visible = category is not None and can_view_thread(
                    viewer, thread, parent=category, audit=False
                )
            else:
                visible = profile_owner is not None and can_view_thread(
                    viewer,
                    thread,
                    allow_hidden=can_see_hidden_posts,
                    parent=profile_owner,
                    audit=False,
                )
            thread_visibility[thread.pk] = visible
        if not visible:
            continue

        if is_forum_thread:
            if category is None:
                continue
            context_label = category.name
            url = reverse(
                "thread_detail",
                kwargs={"slug": category.slug, "thread_pk": thread.pk},
            )
        else:
            if profile_owner is None:
                continue
            context_label = f"{profile_owner.username}'s space"
            url = reverse(
                "profile_thread_detail",
                kwargs={"username": profile_owner.username, "thread_pk": thread.pk},
            )

        is_thread_start = not post.has_earlier_post
        if is_thread_start and is_forum_thread:
            kind = "thread_start"
            action_label = "Started a thread"
        elif is_thread_start:
            kind = "post"
            action_label = "Posted"
        else:
            kind = "reply"
            action_label = "Replied"

        activity.append(
            {
                "kind": kind,
                "action_label": action_label,
                "thread_start": is_thread_start,
                "context": "forum" if is_forum_thread else "profile",
                "context_label": context_label,
                "title": thread.title,
                "snippet": _activity_snippet(post.content),
                "url": url,
                "created_at": post.created_at,
                "thread": thread,
                "post": post,
            }
        )
    return activity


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
