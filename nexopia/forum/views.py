from django.core.paginator import Paginator
from django.shortcuts import render


def create_post(request):
    return render(request, "components/create_post.html")


def feed_partial(request):
    return render(request, "components/feed_list.html")


def feed_view(request):
    # 1. Get QuerySet (e.g., from a Service)
    threads = []

    # 2. Paginate (10 items per page)
    paginator = Paginator(threads, 10)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    # 3. Render
    context = {"page_obj": page_obj}

    # HTMX Optimization:
    # If HTMX is asking (scrolling), render ONLY the partial list.
    if request.htmx:
        return render(request, "forum/partials/feed_list.html", context)

    # If full browser refresh, render the full page (which INCLUDES the partial)
    return render(request, "home.html", context)


def thread_detail(request, thread_id):
    return render(request, "thread_card.html")
