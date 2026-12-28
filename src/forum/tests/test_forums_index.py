"""Tests for the forums index, live search, navbar discovery links, and home panel.

Covers the ``topic_count`` regression in ``search_forums`` (the view previously
returned unannotated categories, so cards rendered an empty count) and the
forum list count drift for blocked authors, plus the new discovery entry
points in the navbar and home feed.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from dashboard.models import Subscription
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.template.loader import render_to_string
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from graph.models import Block

User = get_user_model()


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def viewer(db: Any) -> User:
    return _make_user("viewer")


def _make_user(username: str, **extra: Any) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
        **extra,
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save(update_fields=["onboarding_step"])
    return user


def _client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _make_category(name: str, slug: str, description: str = "") -> ForumCategory:
    return ForumCategory.objects.create(name=name, slug=slug, description=description)


def _make_thread(
    author: User,
    category: ForumCategory,
    title: str = "Thread",
    *,
    posts: int = 1,
) -> Thread:
    content_type = ContentType.objects.get_for_model(ForumCategory)
    thread = Thread.objects.create(
        title=title,
        author=author,
        content_type=content_type,
        object_id=category.pk,
    )
    for index in range(posts):
        Post.objects.create(
            thread=thread,
            author=author,
            content=f"<p>Post {index}</p>",
        )
    return thread


def _set_thread_time(thread: Thread, timestamp: datetime) -> None:
    Thread.objects.filter(pk=thread.pk).update(created_at=timestamp)


def _block(blocker: User, blocked: User) -> Block:
    return Block.objects.create(blocker=blocker, blocked=blocked)


@pytest.mark.django_db
class TestForumListView:
    def test_topic_count_and_latest_activity_per_category(self, viewer: User) -> None:
        empty = _make_category("Empty Forum", "empty-forum", "Nothing here yet")
        populated = _make_category("Gaming", "gaming", "All things gaming")
        base = timezone.now() - timedelta(hours=3)
        first = _make_thread(viewer, populated, "First thread", posts=3)
        second = _make_thread(viewer, populated, "Second thread", posts=2)
        _set_thread_time(first, base)
        _set_thread_time(second, base + timedelta(hours=1))
        # A profile-space thread sharing this pk must not inflate forum counts.
        Thread.objects.create(
            title="Profile thread",
            author=viewer,
            content_type=ContentType.objects.get_for_model(User),
            object_id=populated.pk,
        )

        response = _client_for(viewer).get(reverse("forums"))

        assert response.status_code == 200
        categories = {
            category.pk: category for category in response.context["categories"]
        }
        assert categories[empty.pk].topic_count == 0
        assert categories[empty.pk].latest_activity is None
        assert categories[populated.pk].topic_count == 2
        assert categories[populated.pk].latest_activity == base + timedelta(hours=1)
        content = response.content.decode()
        assert "Nothing here yet" in content
        assert "All things gaming" in content
        assert 'data-topic-count="0"' in content
        assert 'data-topic-count="2"' in content
        assert "No threads yet" in content
        assert "Active " in content
        assert " ago" in content

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_author", "author_blocks_viewer"]
    )
    def test_blocked_author_threads_excluded_from_counts(
        self, viewer: User, direction: str
    ) -> None:
        blocked_author = _make_user("blockedauthor")
        allowed_author = _make_user("allowedauthor")
        category = _make_category("General Discussion", "general-discussion", "Talk")
        base = timezone.now() - timedelta(hours=3)
        allowed = _make_thread(allowed_author, category, "Allowed thread", posts=2)
        blocked = _make_thread(blocked_author, category, "Blocked thread", posts=2)
        _set_thread_time(allowed, base)
        _set_thread_time(blocked, base + timedelta(hours=1))
        if direction == "viewer_blocks_author":
            block = _block(viewer, blocked_author)
        else:
            block = _block(blocked_author, viewer)
        client = _client_for(viewer)

        response = client.get(reverse("forums"))

        assert response.status_code == 200
        target = next(
            category_
            for category_ in response.context["categories"]
            if category_.pk == category.pk
        )
        assert target.topic_count == 1
        assert target.latest_activity == base
        content = response.content.decode()
        assert 'data-topic-count="1"' in content
        assert 'data-topic-count="2"' not in content

        Block.objects.filter(pk=block.pk).update(removed_at=timezone.now())
        restored = client.get(reverse("forums"))
        assert restored.status_code == 200
        target = next(
            category_
            for category_ in restored.context["categories"]
            if category_.pk == category.pk
        )
        assert target.topic_count == 2
        assert target.latest_activity == base + timedelta(hours=1)

    def test_query_count_does_not_grow_with_categories(self, viewer: User) -> None:
        author = _make_user("author")
        client = _client_for(viewer)
        for index in range(2):
            category = _make_category(f"Base {index}", f"base-{index}", "desc")
            _make_thread(author, category, f"Base thread {index}", posts=2)
        client.get(reverse("forums"))

        with CaptureQueriesContext(connection) as small:
            response = client.get(reverse("forums"))
        assert response.status_code == 200
        baseline = len(small.captured_queries)

        for index in range(2, 16):
            category = _make_category(f"More {index}", f"more-{index}", "desc")
            _make_thread(author, category, f"More thread {index}", posts=3)

        with CaptureQueriesContext(connection) as large:
            response = client.get(reverse("forums"))
        assert response.status_code == 200
        assert len(large.captured_queries) == baseline
        assert baseline <= 15

        blocked_author = _make_user("blockedauthor")
        _block(viewer, blocked_author)
        _make_thread(blocked_author, category, "Blocked thread", posts=1)
        with CaptureQueriesContext(connection) as blocked_queries:
            response = client.get(reverse("forums"))
        assert response.status_code == 200
        assert len(blocked_queries.captured_queries) <= baseline + 1


@pytest.mark.django_db
class TestSearchForums:
    def test_search_annotates_topic_count_and_latest_activity(
        self, viewer: User
    ) -> None:
        category = _make_category("Tech Talk", "tech-talk", "Gadgets and code")
        _make_category("Music", "music", "Songs and bands")
        base = timezone.now() - timedelta(hours=2)
        first = _make_thread(viewer, category, "First thread", posts=3)
        second = _make_thread(viewer, category, "Second thread", posts=2)
        _set_thread_time(first, base)
        _set_thread_time(second, base + timedelta(hours=1))

        response = _client_for(viewer).get(reverse("search_forums"), {"q": "Tech"})

        assert response.status_code == 200
        categories = list(response.context["categories"])
        assert len(categories) == 1
        assert getattr(categories[0], "topic_count", None) == 2
        assert categories[0].latest_activity == base + timedelta(hours=1)
        content = response.content.decode()
        assert "Tech Talk" in content
        assert "Music" not in content
        assert "window-panel" in content
        assert "hx-get=" in content
        assert 'data-topic-count="2"' in content
        assert ">2</strong> topics" in content
        assert "Active " in content
        assert " ago" in content

    def test_search_by_description_includes_topic_count(self, viewer: User) -> None:
        category = _make_category("Technology", "technology", "Gadgets and code")
        _make_thread(viewer, category, "Thread", posts=4)

        response = _client_for(viewer).get(reverse("search_forums"), {"q": "GADGETS"})

        assert response.status_code == 200
        categories = list(response.context["categories"])
        assert [category_.pk for category_ in categories] == [category.pk]
        assert getattr(categories[0], "topic_count", None) == 1
        assert 'data-topic-count="1"' in response.content.decode()

    def test_topic_count_counts_threads_not_posts(self, viewer: User) -> None:
        category = _make_category("Busy", "busy", "Lots of replies")
        thread = _make_thread(viewer, category, "Busy thread", posts=5)
        for index in range(5):
            Post.objects.create(
                thread=thread, author=viewer, content=f"<p>Reply {index}</p>"
            )

        response = _client_for(viewer).get(reverse("search_forums"), {"q": "Busy"})

        assert response.status_code == 200
        categories = list(response.context["categories"])
        assert getattr(categories[0], "topic_count", None) == 1
        assert 'data-topic-count="1"' in response.content.decode()

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_author", "author_blocks_viewer"]
    )
    def test_search_topic_count_excludes_blocked_authors(
        self, viewer: User, direction: str
    ) -> None:
        blocked_author = _make_user("blockedauthor")
        allowed_author = _make_user("allowedauthor")
        category = _make_category("Gaming", "gaming", "Games and more")
        base = timezone.now() - timedelta(hours=2)
        allowed = _make_thread(allowed_author, category, "Allowed", posts=2)
        blocked = _make_thread(blocked_author, category, "Blocked", posts=2)
        _set_thread_time(allowed, base)
        _set_thread_time(blocked, base + timedelta(hours=1))
        if direction == "viewer_blocks_author":
            _block(viewer, blocked_author)
        else:
            _block(blocked_author, viewer)

        response = _client_for(viewer).get(reverse("search_forums"), {"q": "Gaming"})

        assert response.status_code == 200
        categories = list(response.context["categories"])
        assert len(categories) == 1
        assert getattr(categories[0], "topic_count", None) == 1
        assert categories[0].latest_activity == base
        content = response.content.decode()
        assert 'data-topic-count="1"' in content
        assert 'data-topic-count="2"' not in content

    @pytest.mark.parametrize("params", [{}, {"q": ""}, {"q": "   "}])
    def test_blank_queries_return_all_categories_annotated(
        self, viewer: User, params: dict[str, str]
    ) -> None:
        first = _make_category("Alpha", "alpha", "First")
        second = _make_category("Beta", "beta", "Second")
        _make_thread(viewer, first, "Thread", posts=2)

        response = _client_for(viewer).get(reverse("search_forums"), params)

        assert response.status_code == 200
        categories = list(response.context["categories"])
        assert [category_.pk for category_ in categories] == [first.pk, second.pk]
        counts = {category_.pk: category_.topic_count for category_ in categories}
        assert counts == {first.pk: 1, second.pk: 0}

    @pytest.mark.parametrize("query", ["NonexistentTopic", "a" * 1000])
    def test_unmatched_and_long_queries_render_no_forums_yet(
        self, viewer: User, query: str
    ) -> None:
        _make_category("General Discussion", "general-discussion", "Anything")

        response = _client_for(viewer).get(reverse("search_forums"), {"q": query})

        assert response.status_code == 200
        assert "No forums yet" in response.content.decode()
        assert list(response.context["categories"]) == []

    def test_htmx_request_returns_card_partial(self, viewer: User) -> None:
        gaming = _make_category("Gaming", "gaming", "All things gaming")
        _make_category("Music", "music", "Songs")
        for index in range(3):
            _make_thread(viewer, gaming, f"Thread {index}", posts=2)

        response = _client_for(viewer).get(
            reverse("search_forums"), {"q": "Gaming"}, HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        template_names = [template.name for template in response.templates]
        assert "forum/partials/category_list.html" in template_names
        assert "forum/forums.html" not in template_names
        content = response.content.decode()
        assert "Gaming" in content
        assert "Music" not in content
        assert "window-panel" in content
        assert "hx-get=" in content
        assert 'data-topic-count="3"' in content
        assert ">3</strong> topics" in content

    def test_search_escapes_category_html(self, viewer: User) -> None:
        _make_category("<script>alert('cat')</script>", "xss-cat", "desc")
        _make_category("Safe", "safe", "ok")

        response = _client_for(viewer).get(reverse("search_forums"), {"q": "cat"})

        assert response.status_code == 200
        content = response.content.decode()
        assert "<script>" not in content
        assert "&lt;script&gt;" in content

    def test_search_does_not_reflect_raw_query_html(self, viewer: User) -> None:
        _make_category("Gaming", "gaming", "Games")

        response = _client_for(viewer).get(
            reverse("search_forums"), {"q": "<script>alert(1)</script>"}
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert "<script>" not in content
        assert "alert(1)" not in content
        assert "No forums yet" in content

    @pytest.mark.parametrize("url_name", ["forums", "search_forums"])
    def test_anonymous_redirects_to_login(self, client: Client, url_name: str) -> None:
        response = client.get(reverse(url_name))

        assert response.status_code == 302
        assert "/login" in response.url


@pytest.mark.django_db
class TestNavbarDiscoveryLinks:
    @pytest.mark.parametrize("path", ["/search/", "/explore/", "/people/"])
    def test_authenticated_navbar_links_in_desktop_and_mobile(
        self, viewer: User, path: str
    ) -> None:
        response = _client_for(viewer).get(reverse("forums"))

        assert response.status_code == 200
        content = response.content.decode()
        assert content.count(f'href="{path}"') >= 2

    def test_authenticated_navbar_keeps_forums_and_has_labels(
        self, viewer: User
    ) -> None:
        content = _client_for(viewer).get(reverse("forums")).content.decode()

        assert 'href="/forums/"' in content
        for label in ("Search", "Explore", "People"):
            assert content.count(f">{label}</a>") >= 2

    def test_anonymous_navbar_omits_discovery_links(self) -> None:
        request = RequestFactory().get("/")
        request.user = AnonymousUser()

        content = render_to_string("partials/navbar.html", {"request": request})

        assert 'href="/forums/"' in content
        for path in ("/search/", "/explore/", "/people/"):
            assert f'href="{path}"' not in content


@pytest.mark.django_db
class TestHomeDiscoverPanel:
    @staticmethod
    def _discover_section(content: str) -> str:
        start = content.index('id="discover-panel"')
        end = content.index("</section>", start)
        return content[start:end]

    @pytest.mark.parametrize("with_subscription", [False, True])
    def test_discover_panel_renders_links_in_both_feed_states(
        self, viewer: User, with_subscription: bool
    ) -> None:
        if with_subscription:
            category = _make_category("Feed Forum", "feed-forum", "Feed talk")
            Subscription.objects.create(
                user=viewer,
                content_type=ContentType.objects.get_for_model(ForumCategory),
                object_id=category.pk,
            )

        response = _client_for(viewer).get(reverse("home"))

        assert response.status_code == 200
        assert response.context["has_subscriptions"] is with_subscription
        section = self._discover_section(response.content.decode())
        assert "Discover" in section
        assert 'href="/search/"' in section
        assert 'href="/explore/"' in section
        assert 'href="/people/"' in section
        assert 'href="/forums/"' in section


@pytest.mark.django_db
class TestCreateCategoryCard:
    def test_created_category_partial_renders_card_with_safe_defaults(
        self, viewer: User
    ) -> None:
        response = _client_for(viewer).post(
            reverse("create_forum_category"),
            {"name": "Brand New", "description": "Fresh forum"},
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert "Brand New" in content
        assert "window-panel" in content
        assert 'data-topic-count="0"' in content
        assert ">0</strong> topics" in content
        assert "No threads yet" in content
