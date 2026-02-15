from django.contrib.auth.decorators import login_required
from django.db import models
from django.shortcuts import get_object_or_404, render
from django.utils.text import slugify

from .models import ForumCategory


@login_required
def forum_list_view(request):
    """
    List of forums.
    """
    categories = ForumCategory.objects.all()
    return render(request, "forum/forums.html", {"categories": categories})


@login_required
def forum_detail_view(request, slug):
    """
    Forum category detail page.

    If the request came from HTMX, return only the inner content so it can
    be swapped into `#main-content` without duplicating the navbar.
    """
    category = get_object_or_404(ForumCategory, slug=slug)

    # HTMX sends the `HX-Request: true` header
    if request.headers.get("HX-Request"):
        return render(
            request, "forum/partials/forum_detail_content.html", {"category": category}
        )

    return render(request, "forum/forum_detail.html", {"category": category})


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
        return render(
            request,
            "forum/partials/category_card.html",
            {"category": category},
        )

    # GET – return the modal form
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
