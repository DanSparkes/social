from collections import OrderedDict

from django.contrib.contenttypes.models import ContentType
from django.db.models import Prefetch
from forum.models import ForumCategory, Post, Thread


def get_threads_for_parent(content_type: ContentType, object_id: int):
    """Return threads belonging to the provided parent reference."""
    return Thread.objects.filter(
        content_type=content_type, object_id=object_id
    ).select_related("author")


def create_thread_for_parent(
    author,
    content_type: ContentType,
    object_id: int,
    title: str,
    content: str,
):
    thread = Thread.objects.create(
        title=title,
        author=author,
        content_type=content_type,
        object_id=object_id,
    )
    post = Post.objects.create(thread=thread, author=author, content=content)
    return thread, post


def prefetch_thread_posts(queryset):
    return queryset.prefetch_related(
        Prefetch(
            "forum_posts",
            queryset=Post.objects.select_related("author").order_by("created_at"),
        )
    )


def get_recent_forums_for_user(user, limit: int = 5):
    content_type = ContentType.objects.get_for_model(ForumCategory)
    posts = (
        Post.objects.filter(author=user, thread__content_type=content_type)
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
