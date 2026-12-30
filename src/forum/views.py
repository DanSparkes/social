import json
import logging
from typing import Any, cast

import redis
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import models, transaction
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, render
from django.utils.text import slugify
from graph.models import Block
from graph.permissions import (
    action_flags,
    can_like,
    can_reply_to_thread,
    can_view_profile_posts,
)
from graph.services import is_blocked
from identity.models import User

from .content import MentionRenderContext, resolve_mention_users
from .integrity import content_type_target_exists
from .models import ForumCategory, Like, Post, Thread
from .search import (
    forum_categories_for_list,
    normalize_query,
    search_forum_categories,
)
from .utils import create_reply

_redis = redis.Redis.from_url(settings.CELERY_BROKER_URL, decode_responses=True)


def _is_staff_override(viewer: Any) -> bool:
    return bool(
        getattr(viewer, "is_staff", False) or getattr(viewer, "is_superuser", False)
    )


def _can_view_thread(viewer: Any, thread: Thread) -> bool:
    """Return whether ``viewer`` may view ``thread``.

    Existing-thread visibility decision: hidden threads are invisible to
    non-staff (staff retain access for moderation). A thread authored by a
    user who has an active block in either direction with the viewer is hidden
    from that viewer (excluded from category listings and 404 on direct detail
    URLs, so block state never leaks). Profile-space threads (``parent_object``
    is a ``User``) additionally require profile-post visibility via
    ``can_view_profile_posts``; self and staff overrides come from that helper,
    and staff also bypass the author-block rule for moderation.
    """
    if not _is_staff_override(viewer) and thread.is_hidden:
        return False
    if not _is_staff_override(viewer) and is_blocked(viewer, thread.author):
        return False
    parent = thread.parent_object
    if isinstance(parent, get_user_model()):
        return can_view_profile_posts(viewer, parent)
    return True


def _blocked_user_ids(viewer: Any) -> set[int]:
    """Return ids of users with an active block in either direction with ``viewer``."""
    if not getattr(viewer, "is_authenticated", False) or _is_staff_override(viewer):
        return set()
    rows = Block.objects.filter(
        models.Q(blocker_id=viewer.pk) | models.Q(blocked_id=viewer.pk),
        removed_at__isnull=True,
    ).values_list("blocker_id", "blocked_id")
    return {
        blocked_id if blocker_id == viewer.pk else blocker_id
        for blocker_id, blocked_id in rows
    }


def _annotate_action_flags(
    viewer: Any,
    obj: Thread | Post,
    cache: dict[Any, tuple[bool, bool]] | None = None,
) -> None:
    target = cast(Any, obj)
    target.can_like, target.can_report = action_flags(viewer, obj, cache)


@login_required
def forum_list_view(request: HttpRequest) -> HttpResponse:
    """
    List of forums.
    """
    viewer = cast(User, request.user)
    categories = forum_categories_for_list(viewer)
    return render(
        request,
        "forum/forums.html",
        {"categories": categories, "query": ""},
    )


@login_required
def forum_detail_view(request, slug):
    from dashboard.services import is_muted, is_subscribed

    category = get_object_or_404(ForumCategory, slug=slug)
    content_type = ContentType.objects.get_for_model(ForumCategory)
    threads = Thread.objects.filter(
        content_type=content_type, object_id=category.pk
    ).select_related("author")
    blocked_ids = _blocked_user_ids(request.user)
    if blocked_ids:
        threads = threads.exclude(author_id__in=blocked_ids)
    if not _is_staff_override(request.user):
        threads = threads.filter(is_hidden=False)

    context = {
        "category": category,
        "threads": threads,
        "is_subscribed": is_subscribed(request.user, category),
        "is_muted": is_muted(request.user, category),
        "content_type_id": content_type.pk,
    }

    return render(request, "forum/forum_detail.html", context)


@login_required
def create_forum_category(request):
    """
    GET:  Return the create-category modal form partial.
    POST: Validate, save, and return the new category card partial.
    """
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        description = request.POST.get("description", "").strip()

        errors = {}
        if not name:
            errors["name"] = "Name is required."
        elif ForumCategory.objects.filter(slug=slugify(name)).exists():
            errors["name"] = "A category with this name already exists."

        if errors:
            return render(
                request,
                "forum/partials/create_category_form.html",
                {"errors": errors, "name": name, "description": description},
            )

        category = ForumCategory.objects.create(
            name=name,
            slug=slugify(name),
            description=description,
        )
        response = render(
            request,
            "forum/partials/category_card.html",
            {"category": category},
        )
        response["HX-Trigger"] = json.dumps({"close-modal": True})
        return response

    return render(request, "forum/partials/create_category_form.html")


@login_required
def search_forums(request: HttpRequest) -> HttpResponse:
    """
    Search forum categories by name or description.
    Returns filtered category list partial for HTMX.
    """
    query = request.GET.get("q", "")
    viewer = cast(User, request.user)
    categories = search_forum_categories(viewer, query)
    return render(
        request,
        "forum/partials/category_list.html",
        {"categories": categories, "query": normalize_query(query)},
    )


@login_required
def create_thread(request, slug):
    """
    GET:  Return the create-thread modal form partial.
    POST: Validate title & content, then atomically create a Thread
          and its first Post. Returns partial HTML in both cases.
    """
    category = get_object_or_404(ForumCategory, slug=slug)
    content_type = ContentType.objects.get_for_model(ForumCategory)

    if request.method == "POST":
        title = request.POST.get("title", "").strip()
        content = request.POST.get("content", "").strip()

        # Strip Quill's empty-editor markup so we can treat it as blank
        empty_quill = {"<p><br></p>", "<p></p>", ""}
        logging.info(f"Received thread creation request with content: '{content}'")
        content_is_empty = content in empty_quill

        errors = {}
        if not title:
            errors["title"] = "Title is required."
        if content_is_empty:
            errors["content"] = "Post content is required."

        if errors:
            return render(
                request,
                "forum/partials/create_thread_form.html",
                {
                    "errors": errors,
                    "title": title,
                    "content": content,
                    "category": category,
                },
            )

        with transaction.atomic():
            thread = Thread.objects.create(
                title=title,
                author=request.user,
                content_type=content_type,
                object_id=category.pk,
            )
            create_reply(thread, request.user, content)

        response = render(
            request,
            "forum/partials/thread_created_response.html",
            {"thread": thread, "category": category},
        )
        response["HX-Trigger"] = json.dumps(
            {"threadCreated": {"id": thread.pk}, "close-modal": True}
        )
        return response

    return render(
        request,
        "forum/partials/create_thread_form.html",
        {"category": category},
    )


@login_required
def thread_detail_view(request, slug, thread_pk):
    """
    Display a thread and its posts.

    GET:  Render the full page (or replies partial for HTMX sort requests).
    POST: Create a new reply and return the replies list partial.
    """
    from dashboard.services import is_muted, is_subscribed

    category = get_object_or_404(ForumCategory, slug=slug)
    content_type = ContentType.objects.get_for_model(ForumCategory)
    thread = get_object_or_404(
        Thread.objects.select_related("author"),
        pk=thread_pk,
        content_type=content_type,
        object_id=category.pk,
    )
    if not _can_view_thread(request.user, thread):
        raise Http404

    is_staff = _is_staff_override(request.user)
    thread_content_type_id = ContentType.objects.get_for_model(Thread).pk
    thread_is_subscribed = is_subscribed(request.user, thread)
    thread_is_muted = is_muted(request.user, thread)

    order = request.GET.get("order", "asc")
    order_field = "created_at" if order == "asc" else "-created_at"

    # OP is always the earliest post, regardless of the current sort order.
    op_qs = thread.forum_posts.select_related("author").order_by("created_at")
    if not is_staff:
        op_qs = op_qs.filter(is_hidden=False)
    op = op_qs.first()

    def get_ordered_replies():
        replies_qs = thread.forum_posts.select_related("author").order_by(order_field)
        if not is_staff:
            replies_qs = replies_qs.filter(is_hidden=False)
        return replies_qs.exclude(pk=op.pk) if op else replies_qs

    action_cache: dict[Any, tuple[bool, bool]] = {}

    def build_context(extra_errors=None):
        replies = list(get_ordered_replies())
        visible_posts = thread.forum_posts.all()
        if not is_staff:
            visible_posts = visible_posts.filter(is_hidden=False)
        reply_count = visible_posts.count() - (1 if op else 0)
        _annotate_action_flags(request.user, thread, action_cache)
        if op is not None:
            _annotate_action_flags(request.user, op, action_cache)
        for reply in replies:
            _annotate_action_flags(request.user, reply, action_cache)
        contents = [op.content] if op is not None else []
        contents.extend(reply.content for reply in replies)
        return {
            "mention_context": MentionRenderContext(
                request.user, resolve_mention_users(contents)
            ),
            "category": category,
            "thread": thread,
            "op": op,
            "replies": replies,
            "order": order,
            "reply_count": reply_count,
            "errors": extra_errors or {},
            "can_reply": can_reply_to_thread(request.user, thread, audit=False),
            "is_subscribed": thread_is_subscribed,
            "is_muted": thread_is_muted,
            "content_type_id": thread_content_type_id,
        }

    errors: dict = {}

    if request.method == "POST":
        if not can_reply_to_thread(request.user, thread):
            raise PermissionDenied
        content = request.POST.get("content", "").strip()
        if not content:
            errors["content"] = "Reply content cannot be empty."
        else:
            post = create_reply(thread, request.user, content)
            if request.htmx:
                context = build_context()
                response = render(request, "forum/partials/reply_list.html", context)
                response["HX-Trigger"] = json.dumps({"replyCreated": {"id": post.pk}})
                return response
            return render(request, "forum/thread_detail.html", build_context())

        if errors:
            if request.htmx:
                context = build_context(errors)
                response = render(request, "forum/partials/reply_list.html", context)
                response["HX-Trigger"] = json.dumps(
                    {"replyError": {"message": errors["content"]}}
                )
                response.status_code = 400
                return response
            return render(request, "forum/thread_detail.html", build_context(errors))
    context = build_context(errors)

    if request.htmx:
        return render(request, "forum/partials/reply_list.html", context)

    return render(request, "forum/thread_detail.html", context)


def _redis_like_key(content_type_id: int, object_id: int) -> str:
    return f"likes:{content_type_id}:{object_id}"


def _redis_unlike_key(content_type_id: int, object_id: int) -> str:
    return f"unlikes:{content_type_id}:{object_id}"


def _get_like_count(content_type_id: int, object_id: int) -> int:
    """Return the current like count combining DB + Redis delta."""
    like_key = _redis_like_key(content_type_id, object_id)
    unlike_key = _redis_unlike_key(content_type_id, object_id)

    redis_likes = {int(uid) for uid in cast(set[str], _redis.smembers(like_key))}
    redis_unlikes = {int(uid) for uid in cast(set[str], _redis.smembers(unlike_key))}

    db_user_ids = set(
        Like.objects.filter(
            content_type_id=content_type_id, object_id=object_id
        ).values_list("user_id", flat=True)
    )
    return len((db_user_ids | redis_likes) - redis_unlikes)


@login_required
def toggle_like(request, content_type_id: int, object_id: int):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    content_type = get_object_or_404(ContentType, pk=content_type_id)
    # Verify the target object exists before any Redis write.
    # Note: race condition exists between this check and Redis writes;
    # reap_orphaned_likes is the authoritative cleanup mechanism.
    if not content_type_target_exists(content_type, object_id):
        raise Http404("Target object does not exist.")
    model_class = content_type.model_class()
    target = (
        model_class._base_manager.filter(pk=object_id).first()
        if model_class is not None
        else None
    )
    if target is None:
        raise Http404("Target object does not exist.")
    if not _is_staff_override(request.user):
        if isinstance(target, (Thread, Post)) and target.is_hidden:
            raise Http404("Target object does not exist.")
        if isinstance(target, Post) and target.thread.is_hidden:
            raise Http404("Target object does not exist.")
    if not can_like(request.user, target):
        raise PermissionDenied

    like_key = _redis_like_key(content_type_id, object_id)
    unlike_key = _redis_unlike_key(content_type_id, object_id)
    user_id_str = str(request.user.pk)

    if _redis.sismember(like_key, user_id_str):
        # Undo a pending like
        _redis.srem(like_key, user_id_str)
        _redis.sadd(unlike_key, user_id_str)
        liked = False
    elif _redis.sismember(unlike_key, user_id_str):
        # Undo a pending unlike
        _redis.srem(unlike_key, user_id_str)
        _redis.sadd(like_key, user_id_str)
        liked = True
    else:
        # Check DB to decide whether this is a like or unlike
        db_liked = Like.objects.filter(
            content_type_id=content_type_id,
            object_id=object_id,
            user_id=request.user.pk,
        ).exists()
        if db_liked:
            _redis.sadd(unlike_key, user_id_str)
            liked = False
        else:
            _redis.sadd(like_key, user_id_str)
            liked = True

    like_count = _get_like_count(content_type_id, object_id)

    return render(
        request,
        "forum/partials/like_button.html",
        {
            "liked": liked,
            "like_count": like_count,
            "content_type_id": content_type_id,
            "object_id": object_id,
        },
    )
