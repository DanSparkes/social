import json
import logging

from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.db import models, transaction
from django.shortcuts import get_object_or_404, render
from django.utils.text import slugify

from .models import ForumCategory, Post, Thread


@login_required
def forum_list_view(request):
    """
    List of forums.
    """
    content_type = ContentType.objects.get_for_model(ForumCategory)
    thread_counts = (
        Thread.objects.filter(content_type=content_type)
        .values("object_id")
        .annotate(topic_count=models.Count("pk"))
    )
    thread_count_by_category = {
        item["object_id"]: item["topic_count"] for item in thread_counts
    }

    categories = list(ForumCategory.objects.all())
    for category in categories:
        category.topic_count = thread_count_by_category.get(category.pk, 0)

    return render(
        request,
        "forum/forums.html",
        {"categories": categories},
    )


@login_required
def forum_detail_view(request, slug):
    category = get_object_or_404(ForumCategory, slug=slug)
    content_type = ContentType.objects.get_for_model(ForumCategory)
    threads = Thread.objects.filter(content_type=content_type, object_id=category.pk)

    context = {"category": category, "threads": threads}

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
def search_forums(request):
    """
    Search forum categories by name or description.
    Returns filtered category list partial for HTMX.
    """
    query = request.GET.get("q", "").strip()

    if query:
        categories = ForumCategory.objects.filter(
            models.Q(name__icontains=query) | models.Q(description__icontains=query)
        )
    else:
        categories = ForumCategory.objects.all()

    return render(
        request, "forum/partials/category_list.html", {"categories": categories}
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
            Post.objects.create(
                thread=thread,
                author=request.user,
                content=content,
            )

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
    category = get_object_or_404(ForumCategory, slug=slug)
    content_type = ContentType.objects.get_for_model(ForumCategory)
    thread = get_object_or_404(
        Thread,
        pk=thread_pk,
        content_type=content_type,
        object_id=category.pk,
    )

    order = request.GET.get("order", "asc")
    order_field = "created_at" if order == "asc" else "-created_at"

    # OP is always the earliest post, regardless of the current sort order.
    op = thread.forum_posts.select_related("author").order_by("created_at").first()

    def get_ordered_replies():
        replies_qs = thread.forum_posts.select_related("author").order_by(order_field)
        return replies_qs.exclude(pk=op.pk) if op else replies_qs

    def build_context(extra_errors=None):
        replies = get_ordered_replies()
        reply_count = thread.forum_posts.count() - (1 if op else 0)
        return {
            "category": category,
            "thread": thread,
            "op": op,
            "replies": replies,
            "order": order,
            "reply_count": reply_count,
            "errors": extra_errors or {},
        }

    errors: dict = {}

    if request.method == "POST":
        content = request.POST.get("content", "").strip()
        if not content:
            errors["content"] = "Reply content cannot be empty."
        else:
            post = Post.objects.create(
                thread=thread,
                author=request.user,
                content=content,
            )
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
