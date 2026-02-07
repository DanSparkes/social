from django.shortcuts import render


def home(request):
    posts = []
    return render(request, "home.html", {"posts": posts})


def feed_partial(request):
    # HTMX requests hit this to filter or load more
    filter_type = request.GET.get("filter")
    request.GET.get("page")

    posts = []
    if filter_type == "network":
        posts = posts.filter(type="network")
    elif filter_type == "forums":
        posts = posts.filter(type="forum")

    # Logic for pagination would go here...

    return render(request, "components/feed_list.html", {"posts": posts})


def toggle_like(request, post_id):
    post = {}
    return render(request, "components/like_button.html", {"post": post})


def discover(request):
    return render(request, "discover.html")


def forums(request):
    return render(request, "forum.html")


def profile(request):
    return render(request, "profile.html")


def network(request):
    return render(request, "network.html")


def messages(request):
    return render(request, "messages.html")


def topic(request):
    return render(request, "topic.html")


def trending_widget(request):
    """
    Dedicated endpoint for the sidebar widget.
    It calculates the expensive data and returns ONLY the sidebar HTML.
    """
    # 1. Calculate heavy data (Top 5 threads by replies in last 24h)
    threads = []

    # 2. Render the SAME template, but this time with data
    return render(
        request, "components/sidebar_trending.html", {"trending_threads": threads}
    )
