"""View tests for the personal feed, subscriptions, and mutes."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from dashboard import services
from dashboard.models import Mute, Subscription
from dashboard.views import _parse_toggle_target, _resolve_thread_urls, _safe_next_url
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from identity.models import User, UserPrivacySettings

Vis = UserPrivacySettings.Visibility


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def viewer(db: Any) -> User:
    return _make_user("viewer")


@pytest.fixture
def other(db: Any) -> User:
    return _make_user("other")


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


def _make_category(slug: str, name: str | None = None) -> ForumCategory:
    return ForumCategory.objects.create(
        name=name or slug.title(),
        slug=slug,
        description="",
    )


def _set_thread_time(thread: Thread, timestamp: datetime) -> None:
    Thread.objects.filter(pk=thread.pk).update(created_at=timestamp)
    thread.refresh_from_db()


def _set_post_time(post: Post, timestamp: datetime) -> None:
    Post.objects.filter(pk=post.pk).update(created_at=timestamp)
    post.refresh_from_db()


def _make_forum_thread(
    author: User,
    category: ForumCategory,
    *,
    title: str = "Forum thread",
    created_at: datetime | None = None,
    content: str | None = None,
) -> Thread:
    thread = Thread.objects.create(
        title=title,
        author=author,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )
    if created_at is not None:
        _set_thread_time(thread, created_at)
    if content is not None:
        Post.objects.create(thread=thread, author=author, content=content)
    return thread


def _make_profile_thread(
    owner: User,
    *,
    author: User | None = None,
    title: str = "Profile thread",
    created_at: datetime | None = None,
    content: str | None = None,
) -> Thread:
    thread_author = author or owner
    thread = Thread.objects.create(
        title=title,
        author=thread_author,
        content_type=ContentType.objects.get_for_model(User),
        object_id=owner.pk,
    )
    if created_at is not None:
        _set_thread_time(thread, created_at)
    if content is not None:
        Post.objects.create(thread=thread, author=thread_author, content=content)
    return thread


def _add_post(
    thread: Thread,
    author: User,
    content: str,
    *,
    created_at: datetime | None = None,
) -> Post:
    post = Post.objects.create(thread=thread, author=author, content=content)
    if created_at is not None:
        _set_post_time(post, created_at)
    return post


def _subscribe(user: User, target: Any) -> bool:
    content_type = ContentType.objects.get_for_model(target)
    return services.toggle_subscription(user, content_type.pk, target.pk)


def _mute(user: User, target: Any) -> bool:
    content_type = ContentType.objects.get_for_model(target)
    return services.toggle_mute(user, content_type.pk, target.pk)


def _client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _set_privacy(user: User, **fields: Any) -> None:
    UserPrivacySettings.objects.update_or_create(user=user, defaults=fields)
    user.refresh_from_db()


class TestUrlNames:
    def test_dashboard_url_names(self) -> None:
        assert reverse("home") == "/"
        assert reverse("feed") == "/feed/"
        assert reverse("toggle_subscription") == "/subscriptions/toggle/"
        assert reverse("toggle_mute") == "/mutes/toggle/"
        assert reverse("subscription_settings") == "/settings/subscriptions/"


@pytest.mark.django_db
class TestAuthentication:
    @pytest.mark.parametrize(
        "url_name",
        ["home", "feed", "subscription_settings"],
    )
    def test_anonymous_get_redirects_to_login(
        self, client: Client, url_name: str
    ) -> None:
        response = client.get(reverse(url_name))

        assert response.status_code == 302
        assert response.url.startswith("/login/")

    @pytest.mark.parametrize(
        "url_name",
        ["toggle_subscription", "toggle_mute"],
    )
    def test_anonymous_post_redirects_to_login(
        self, client: Client, url_name: str
    ) -> None:
        response = client.post(
            reverse(url_name), {"content_type": "1", "object_id": "1"}
        )

        assert response.status_code == 302
        assert response.url.startswith("/login/")

    @pytest.mark.parametrize(
        "url_name",
        ["toggle_subscription", "toggle_mute"],
    )
    def test_get_on_toggle_endpoints_returns_405(
        self, viewer: User, url_name: str
    ) -> None:
        response = _client_for(viewer).get(reverse(url_name))

        assert response.status_code == 405


@pytest.mark.django_db
class TestHomeFeed:
    def test_home_without_subscriptions_shows_empty_state_and_ctas(
        self, viewer: User
    ) -> None:
        response = _client_for(viewer).get(reverse("home"))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Your Nexopia" in content
        assert reverse("subscription_settings") in content
        assert "Manage subscriptions" in content
        assert reverse("forums") in content
        assert reverse("profile", args=[viewer.username]) in content
        assert "Browse forums" in content
        assert "View your profile" in content
        assert "Welcome back" not in content
        assert "A friendly community for creators" not in content
        assert response.context["has_subscriptions"] is False
        assert list(response.context["items"]) == []
        assert response.context["next_cursor"] is None

    def test_home_with_subscriptions_orders_items_newest_first(
        self, viewer: User
    ) -> None:
        author = _make_user("author")
        category = _make_category("feed-forum", "Feed Forum")
        _subscribe(viewer, category)
        now = timezone.now()
        oldest = _make_forum_thread(
            author,
            category,
            title="Oldest thread",
            created_at=now - timedelta(hours=3),
        )
        middle = _make_forum_thread(
            author,
            category,
            title="Middle thread",
            created_at=now - timedelta(hours=2),
        )
        newest = _make_forum_thread(
            author,
            category,
            title="Newest thread",
            created_at=now - timedelta(hours=1),
        )

        response = _client_for(viewer).get(reverse("home"))

        assert response.status_code == 200
        content = response.content.decode()
        assert response.context["has_subscriptions"] is True
        items = list(response.context["items"])
        assert [item.target.title for item in items] == [
            "Newest thread",
            "Middle thread",
            "Oldest thread",
        ]
        assert content.index("Newest thread") < content.index("Middle thread")
        assert content.index("Middle thread") < content.index("Oldest thread")
        assert "author" in content
        assert reverse("profile", args=[author.username]) in content
        assert reverse("thread_detail", args=[category.slug, newest.pk]) in content
        assert reverse("thread_detail", args=[category.slug, middle.pk]) in content
        assert reverse("thread_detail", args=[category.slug, oldest.pk]) in content
        assert "Welcome back" not in content

    def test_home_reply_item_shows_plain_snippet_and_actor(self, viewer: User) -> None:
        author = _make_user("author")
        replier = _make_user("replier")
        category = _make_category("reply-forum", "Reply Forum")
        now = timezone.now()
        thread = _make_forum_thread(
            author,
            category,
            title="Thread with reply",
            created_at=now - timedelta(hours=3),
            content="<p>Initial body</p>",
        )
        initial_post = Post.objects.get(thread=thread)
        _set_post_time(initial_post, now - timedelta(hours=2))
        _subscribe(viewer, thread)
        reply = _add_post(
            thread,
            replier,
            "<p>Reply <strong>body</strong> text</p>",
            created_at=now - timedelta(hours=1),
        )

        response = _client_for(viewer).get(reverse("home"))

        assert response.status_code == 200
        content = response.content.decode()
        items = list(response.context["items"])
        assert len(items) == 1
        item = items[0]
        assert item.type == "thread_post"
        assert item.actor == replier
        assert item.target == thread
        assert item.snippet == "Reply body text"
        assert item.url == reverse("thread_detail", args=[category.slug, thread.pk])
        assert "New reply" in content
        assert "Reply body text" in content
        assert "Initial body" not in content
        assert "<strong>" not in content
        assert reverse("profile", args=[replier.username]) in content
        assert thread.title in content
        assert item.event_key == f"post:{reply.pk}"

    def test_home_hides_private_profile_activity(self, viewer: User) -> None:
        owner = _make_user("owner")
        _set_privacy(owner, profile_posts_visibility=Vis.PRIVATE)
        _make_profile_thread(
            owner,
            title="Private profile thread",
            content="<p>Private profile body</p>",
        )
        _subscribe(viewer, owner)

        response = _client_for(viewer).get(reverse("home"))

        assert response.status_code == 200
        content = response.content.decode()
        assert list(response.context["items"]) == []
        assert "Private profile thread" not in content
        assert "Private profile body" not in content
        assert "Nothing new from your subscriptions yet" in content

    def test_home_with_subscriptions_but_no_activity_shows_secondary_empty_state(
        self, viewer: User
    ) -> None:
        category = _make_category("quiet-forum", "Quiet Forum")
        _subscribe(viewer, category)

        response = _client_for(viewer).get(reverse("home"))

        assert response.status_code == 200
        content = response.content.decode()
        assert response.context["has_subscriptions"] is True
        assert list(response.context["items"]) == []
        assert "Nothing new from your subscriptions yet" in content
        assert reverse("forums") in content
        assert reverse("subscription_settings") in content

    def test_home_excludes_muted_source(self, viewer: User) -> None:
        author = _make_user("author")
        category = _make_category("muted-forum", "Muted Forum")
        _subscribe(viewer, category)
        _mute(viewer, category)
        _make_forum_thread(author, category, title="Muted thread")

        response = _client_for(viewer).get(reverse("home"))

        assert response.status_code == 200
        assert list(response.context["items"]) == []
        assert "Muted thread" not in response.content.decode()

    def test_home_shows_load_more_when_more_than_default_limit(
        self, viewer: User
    ) -> None:
        author = _make_user("author")
        category = _make_category("many-forum", "Many Forum")
        _subscribe(viewer, category)
        for index in range(21):
            _make_forum_thread(author, category, title=f"Thread {index}")

        response = _client_for(viewer).get(reverse("home"))

        assert response.status_code == 200
        content = response.content.decode()
        assert len(response.context["items"]) == 20
        assert response.context["next_cursor"]
        assert "Load more" in content
        assert 'id="feed-load-more"' in content
        assert f'hx-get="{reverse("feed")}?cursor=' in content

    def test_home_handles_invalid_feed_state_gracefully(self, viewer: User) -> None:
        with patch(
            "dashboard.views.services.get_feed_for_user",
            side_effect=ValueError("bad cursor"),
        ):
            response = _client_for(viewer).get(reverse("home"))

        assert response.status_code == 200
        assert list(response.context["items"]) == []
        assert "Your Nexopia" in response.content.decode()


@pytest.mark.django_db
class TestFeedEndpoint:
    def test_feed_pagination_returns_unique_items_and_updates_load_more(
        self, viewer: User
    ) -> None:
        author = _make_user("author")
        category = _make_category("paged-forum", "Paged Forum")
        _subscribe(viewer, category)
        now = timezone.now()
        _make_forum_thread(
            author,
            category,
            title="Third newest",
            created_at=now - timedelta(hours=3),
        )
        _make_forum_thread(
            author,
            category,
            title="Second newest",
            created_at=now - timedelta(hours=2),
        )
        _make_forum_thread(
            author,
            category,
            title="Newest thread",
            created_at=now - timedelta(hours=1),
        )
        client = _client_for(viewer)
        url = reverse("feed")

        first_response = client.get(url, {"limit": "2"}, HTTP_HX_REQUEST="true")

        assert first_response.status_code == 200
        assert "dashboard/partials/feed_page.html" in [
            template.name for template in first_response.templates
        ]
        first_items = list(first_response.context["items"])
        first_titles = [item.target.title for item in first_items]
        assert first_titles == ["Newest thread", "Second newest"]
        first_cursor = first_response.context["next_cursor"]
        assert first_cursor
        first_content = first_response.content.decode()
        assert "Newest thread" in first_content
        assert "Second newest" in first_content
        assert "Third newest" not in first_content
        assert "Load more" in first_content
        assert 'id="feed-load-more"' in first_content
        assert 'hx-swap-oob="true"' in first_content
        assert f'hx-get="{reverse("feed")}?cursor=' in first_content

        second_response = client.get(
            url,
            {"cursor": first_cursor, "limit": "2"},
            HTTP_HX_REQUEST="true",
        )

        assert second_response.status_code == 200
        second_items = list(second_response.context["items"])
        second_titles = [item.target.title for item in second_items]
        assert second_titles == ["Third newest"]
        assert second_response.context["next_cursor"] is None
        second_content = second_response.content.decode()
        assert "Third newest" in second_content
        assert "Newest thread" not in second_content
        assert "Second newest" not in second_content
        assert "Load more" not in second_content
        assert 'id="feed-load-more"' in second_content
        assert 'hx-swap-oob="true"' in second_content
        assert set(first_titles).isdisjoint(second_titles)
        assert set(first_titles + second_titles) == {
            "Newest thread",
            "Second newest",
            "Third newest",
        }

    def test_feed_empty_page_renders_empty_oob_container(self, viewer: User) -> None:
        response = _client_for(viewer).get(reverse("feed"))

        assert response.status_code == 200
        content = response.content.decode()
        assert list(response.context["items"]) == []
        assert response.context["next_cursor"] is None
        assert "Load more" not in content
        assert 'id="feed-load-more"' in content
        assert 'hx-swap-oob="true"' in content

    def test_feed_invalid_cursor_returns_400(self, viewer: User) -> None:
        response = _client_for(viewer).get(
            reverse("feed"), {"cursor": "not-a-valid-cursor"}
        )

        assert response.status_code == 400
        assert "Invalid feed request" in response.content.decode()

    @pytest.mark.parametrize("limit", ["abc", "0", "-1", "1.5"])
    def test_feed_invalid_limit_returns_400(self, viewer: User, limit: str) -> None:
        response = _client_for(viewer).get(reverse("feed"), {"limit": limit})

        assert response.status_code == 400
        assert "Invalid feed request" in response.content.decode()

    def test_feed_non_get_returns_405(self, viewer: User) -> None:
        response = _client_for(viewer).post(reverse("feed"))

        assert response.status_code == 405


@pytest.mark.django_db
class TestToggleSubscription:
    def test_htmx_toggle_creates_then_removes_subscription(self, viewer: User) -> None:
        category = _make_category("toggle-forum", "Toggle Forum")
        content_type = ContentType.objects.get_for_model(ForumCategory)
        client = _client_for(viewer)
        url = reverse("toggle_subscription")
        payload = {"content_type": content_type.pk, "object_id": category.pk}

        response = client.post(url, payload, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        assert "dashboard/partials/toggle_button.html" in [
            template.name for template in response.templates
        ]
        assert response["HX-Trigger"] == "subscriptionChanged"
        assert Subscription.objects.filter(
            user=viewer, content_type=content_type, object_id=category.pk
        ).exists()
        content = response.content.decode()
        assert "Unsubscribe" in content
        assert "Subscribe<" not in content
        assert 'aria-pressed="true"' in content
        assert f'hx-post="{url}"' in content
        assert (
            f'hx-vals=\'{{"content_type": {content_type.pk}, '
            f'"object_id": {category.pk} }}\''
        ) in content
        assert 'hx-target="this"' in content
        assert 'hx-swap="outerHTML"' in content
        assert 'type="button"' in content

        response = client.post(url, payload, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        assert response["HX-Trigger"] == "subscriptionChanged"
        assert not Subscription.objects.filter(
            user=viewer, content_type=content_type, object_id=category.pk
        ).exists()
        content = response.content.decode()
        assert "Subscribe" in content
        assert "Unsubscribe" not in content
        assert 'aria-pressed="false"' in content

    @pytest.mark.parametrize("target_kind", ["user", "thread"])
    def test_htmx_toggle_works_for_other_target_kinds(
        self, viewer: User, target_kind: str
    ) -> None:
        if target_kind == "user":
            target: Any = _make_user("followed")
        else:
            category = _make_category("thread-forum", "Thread Forum")
            target = _make_forum_thread(_make_user("author"), category)
        content_type = ContentType.objects.get_for_model(target)

        response = _client_for(viewer).post(
            reverse("toggle_subscription"),
            {"content_type": content_type.pk, "object_id": target.pk},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert Subscription.objects.filter(
            user=viewer, content_type=content_type, object_id=target.pk
        ).exists()
        assert "Unsubscribe" in response.content.decode()

    def test_two_users_toggle_same_target_independently(
        self, viewer: User, other: User
    ) -> None:
        category = _make_category("shared-forum", "Shared Forum")
        content_type = ContentType.objects.get_for_model(ForumCategory)
        payload = {"content_type": content_type.pk, "object_id": category.pk}
        url = reverse("toggle_subscription")
        viewer_client = _client_for(viewer)
        other_client = _client_for(other)

        viewer_client.post(url, payload, HTTP_HX_REQUEST="true")
        other_client.post(url, payload, HTTP_HX_REQUEST="true")

        assert Subscription.objects.filter(
            user=viewer, content_type=content_type, object_id=category.pk
        ).exists()
        assert Subscription.objects.filter(
            user=other, content_type=content_type, object_id=category.pk
        ).exists()

        viewer_client.post(url, payload, HTTP_HX_REQUEST="true")

        assert not Subscription.objects.filter(
            user=viewer, content_type=content_type, object_id=category.pk
        ).exists()
        assert Subscription.objects.filter(
            user=other, content_type=content_type, object_id=category.pk
        ).exists()


@pytest.mark.django_db
class TestToggleMute:
    def test_htmx_toggle_creates_then_removes_mute_and_stores_reason(
        self, viewer: User
    ) -> None:
        category = _make_category("mute-forum", "Mute Forum")
        content_type = ContentType.objects.get_for_model(ForumCategory)
        client = _client_for(viewer)
        url = reverse("toggle_mute")
        payload = {
            "content_type": content_type.pk,
            "object_id": category.pk,
            "reason": "too noisy",
        }

        response = client.post(url, payload, HTTP_HX_REQUEST="true")

        assert response.status_code == 200
        assert "dashboard/partials/toggle_button.html" in [
            template.name for template in response.templates
        ]
        assert response["HX-Trigger"] == "muteChanged"
        mute = Mute.objects.get(
            user=viewer, content_type=content_type, object_id=category.pk
        )
        assert mute.reason == "too noisy"
        content = response.content.decode()
        assert "Unmute" in content
        assert 'aria-pressed="true"' in content
        assert f'hx-post="{url}"' in content
        assert (
            f'hx-vals=\'{{"content_type": {content_type.pk}, '
            f'"object_id": {category.pk} }}\''
        ) in content

        response = client.post(
            url,
            {"content_type": content_type.pk, "object_id": category.pk},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert response["HX-Trigger"] == "muteChanged"
        assert not Mute.objects.filter(
            user=viewer, content_type=content_type, object_id=category.pk
        ).exists()
        content = response.content.decode()
        assert "Mute" in content
        assert "Unmute" not in content
        assert 'aria-pressed="false"' in content

    def test_mute_reason_too_long_returns_400(self, viewer: User) -> None:
        category = _make_category("long-reason", "Long Reason")
        content_type = ContentType.objects.get_for_model(ForumCategory)

        response = _client_for(viewer).post(
            reverse("toggle_mute"),
            {
                "content_type": content_type.pk,
                "object_id": category.pk,
                "reason": "x" * 201,
            },
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 400
        assert not Mute.objects.filter(user=viewer).exists()


@pytest.mark.django_db
class TestToggleValidation:
    @pytest.mark.parametrize(
        ("url_name", "model"),
        [("toggle_subscription", Subscription), ("toggle_mute", Mute)],
    )
    @pytest.mark.parametrize(
        "case",
        [
            "missing_all",
            "missing_object_id",
            "missing_content_type",
            "blank_content_type",
            "non_int_content_type",
            "non_int_object_id",
            "disallowed_content_type",
            "nonexistent_object",
            "nonexistent_content_type",
        ],
    )
    def test_invalid_toggle_returns_400_and_creates_nothing(
        self,
        viewer: User,
        url_name: str,
        model: type[Subscription | Mute],
        case: str,
    ) -> None:
        author = _make_user("author")
        category = _make_category("validation-forum", "Validation Forum")
        thread = _make_forum_thread(author, category)
        post = Post.objects.create(thread=thread, author=author, content="Hi")
        category_ct = ContentType.objects.get_for_model(ForumCategory)
        post_ct = ContentType.objects.get_for_model(Post)
        payloads: dict[str, dict[str, Any]] = {
            "missing_all": {},
            "missing_object_id": {"content_type": category_ct.pk},
            "missing_content_type": {"object_id": category.pk},
            "blank_content_type": {
                "content_type": "",
                "object_id": category.pk,
            },
            "non_int_content_type": {
                "content_type": "abc",
                "object_id": category.pk,
            },
            "non_int_object_id": {
                "content_type": category_ct.pk,
                "object_id": "abc",
            },
            "disallowed_content_type": {
                "content_type": post_ct.pk,
                "object_id": post.pk,
            },
            "nonexistent_object": {
                "content_type": category_ct.pk,
                "object_id": 999999,
            },
            "nonexistent_content_type": {
                "content_type": 999999,
                "object_id": category.pk,
            },
        }

        response = _client_for(viewer).post(
            reverse(url_name),
            payloads[case],
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 400
        assert not model.objects.filter(user=viewer).exists()


@pytest.mark.django_db
class TestToggleRedirects:
    @pytest.mark.parametrize(
        ("url_name", "model"),
        [("toggle_subscription", Subscription), ("toggle_mute", Mute)],
    )
    def test_non_htmx_post_redirects_to_safe_next(
        self,
        viewer: User,
        url_name: str,
        model: type[Subscription | Mute],
    ) -> None:
        category = _make_category("redirect-forum", "Redirect Forum")
        content_type = ContentType.objects.get_for_model(ForumCategory)

        response = _client_for(viewer).post(
            reverse(url_name),
            {
                "content_type": content_type.pk,
                "object_id": category.pk,
                "next": "/forums/",
            },
        )

        assert response.status_code == 302
        assert response.url == "/forums/"
        assert model.objects.filter(user=viewer).exists()

    @pytest.mark.parametrize(
        ("url_name", "model"),
        [("toggle_subscription", Subscription), ("toggle_mute", Mute)],
    )
    def test_non_htmx_post_without_next_redirects_home(
        self,
        viewer: User,
        url_name: str,
        model: type[Subscription | Mute],
    ) -> None:
        category = _make_category("home-redirect", "Home Redirect")
        content_type = ContentType.objects.get_for_model(ForumCategory)

        response = _client_for(viewer).post(
            reverse(url_name),
            {"content_type": content_type.pk, "object_id": category.pk},
        )

        assert response.status_code == 302
        assert response.url == reverse("home")
        assert model.objects.filter(user=viewer).exists()

    @pytest.mark.parametrize(
        "next_url",
        ["https://evil.example/steal", "//evil.example/steal", "javascript:alert(1)"],
    )
    @pytest.mark.parametrize(
        ("url_name", "model"),
        [("toggle_subscription", Subscription), ("toggle_mute", Mute)],
    )
    def test_non_htmx_post_rejects_unsafe_next(
        self,
        viewer: User,
        url_name: str,
        model: type[Subscription | Mute],
        next_url: str,
    ) -> None:
        category = _make_category("unsafe-next", "Unsafe Next")
        content_type = ContentType.objects.get_for_model(ForumCategory)

        response = _client_for(viewer).post(
            reverse(url_name),
            {
                "content_type": content_type.pk,
                "object_id": category.pk,
                "next": next_url,
            },
        )

        assert response.status_code == 302
        assert response.url == reverse("home")
        assert model.objects.filter(user=viewer).exists()

    def test_non_htmx_post_allows_same_host_absolute_next(self, viewer: User) -> None:
        category = _make_category("same-host", "Same Host")
        content_type = ContentType.objects.get_for_model(ForumCategory)

        response = _client_for(viewer).post(
            reverse("toggle_subscription"),
            {
                "content_type": content_type.pk,
                "object_id": category.pk,
                "next": "http://testserver/forums/",
            },
        )

        assert response.status_code == 302
        assert response.url == "http://testserver/forums/"
        assert Subscription.objects.filter(user=viewer).exists()


@pytest.mark.django_db
class TestCsrfProtection:
    @pytest.mark.parametrize(
        ("url_name", "model"),
        [("toggle_subscription", Subscription), ("toggle_mute", Mute)],
    )
    def test_toggle_requires_csrf_token(
        self,
        viewer: User,
        url_name: str,
        model: type[Subscription | Mute],
    ) -> None:
        category = _make_category("csrf-forum", "CSRF Forum")
        content_type = ContentType.objects.get_for_model(ForumCategory)
        client = Client(enforce_csrf_checks=True)
        client.force_login(viewer)
        url = reverse(url_name)
        payload = {"content_type": content_type.pk, "object_id": category.pk}

        response = client.post(url, payload)

        assert response.status_code == 403
        assert not model.objects.filter(user=viewer).exists()

        get_response = client.get(reverse("home"))
        assert get_response.status_code == 200
        token = client.cookies["csrftoken"].value
        response = client.post(url, payload, HTTP_X_CSRFTOKEN=token)

        assert response.status_code == 302
        assert model.objects.filter(user=viewer).exists()


@pytest.mark.django_db
class TestSubscriptionSettings:
    def test_settings_lists_only_own_subscriptions_and_mutes_with_buttons(
        self, viewer: User, other: User
    ) -> None:
        owner_forum = _make_category("owner-forum", "Owner Forum")
        other_forum = _make_category("other-forum", "Other Forum")
        muted_forum = _make_category("muted-forum", "Muted Forum")
        other_muted = _make_category("other-muted", "Other Muted")
        owner_thread = _make_forum_thread(other, owner_forum, title="Owner Thread")
        followed = _make_user("followed")
        _subscribe(viewer, owner_forum)
        _subscribe(viewer, owner_thread)
        _subscribe(viewer, followed)
        _mute(viewer, muted_forum)
        _subscribe(other, other_forum)
        _mute(other, other_muted)

        response = _client_for(viewer).get(reverse("subscription_settings"))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Manage subscriptions" in content
        assert reverse("home") in content
        assert "Owner Forum" in content
        assert "Owner Thread" in content
        assert followed.username in content
        assert "Muted Forum" in content
        assert "Other Forum" not in content
        assert "Other Muted" not in content
        assert "Unsubscribe" in content
        assert "Unmute" in content
        assert content.count(f'hx-post="{reverse("toggle_subscription")}"') == 3
        assert content.count(f'hx-post="{reverse("toggle_mute")}"') == 1
        subscription_entries = response.context["subscription_entries"]
        mute_entries = response.context["mute_entries"]
        assert len(subscription_entries) == 3
        assert len(mute_entries) == 1
        for entry in subscription_entries + mute_entries:
            assert set(entry) == {
                "target",
                "content_type_id",
                "object_id",
                "label",
                "created_at",
                "target_url",
            }
        urls = {entry["label"]: entry["target_url"] for entry in subscription_entries}
        assert urls["Owner Forum"] == reverse("forum_detail", args=[owner_forum.slug])
        assert urls["Owner Thread"] == reverse(
            "thread_detail", args=[owner_forum.slug, owner_thread.pk]
        )
        assert urls[followed.username] == reverse("profile", args=[followed.username])

        other_response = _client_for(other).get(reverse("subscription_settings"))

        assert other_response.status_code == 200
        other_content = other_response.content.decode()
        assert "Other Forum" in other_content
        assert "Other Muted" in other_content
        assert "Owner Forum" not in other_content
        assert "Muted Forum" not in other_content

    def test_settings_empty_states_and_ctas(self, viewer: User) -> None:
        response = _client_for(viewer).get(reverse("subscription_settings"))

        assert response.status_code == 200
        content = response.content.decode()
        assert "You are not subscribed to anything yet." in content
        assert "You have not muted anything." in content
        assert reverse("forums") in content
        assert reverse("profile", args=[viewer.username]) in content
        assert f'hx-post="{reverse("toggle_subscription")}"' not in content
        assert f'hx-post="{reverse("toggle_mute")}"' not in content
        assert response.context["subscription_entries"] == []
        assert response.context["mute_entries"] == []
        assert response.context["has_subscriptions"] is False

    def test_settings_skips_orphan_and_disallowed_targets(self, viewer: User) -> None:
        author = _make_user("author")
        category = _make_category("orphan-forum", "Orphan Forum")
        _subscribe(viewer, category)
        thread = _make_forum_thread(author, category, title="Deleted thread")
        _subscribe(viewer, thread)
        thread.delete()
        other_category = _make_category("other-post-forum", "Other Post Forum")
        post = Post.objects.create(
            thread=_make_forum_thread(author, other_category, title="Other thread"),
            author=author,
            content="Hi",
        )
        Subscription.objects.create(
            user=viewer,
            content_type=ContentType.objects.get_for_model(Post),
            object_id=post.pk,
        )

        response = _client_for(viewer).get(reverse("subscription_settings"))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Orphan Forum" in content
        assert "Deleted thread" not in content
        assert "Other thread" not in content
        entries = response.context["subscription_entries"]
        assert [entry["label"] for entry in entries] == ["Orphan Forum"]
        assert response.context["has_subscriptions"] is True

        home_response = _client_for(viewer).get(reverse("home"))

        assert home_response.status_code == 200
        assert (
            "Nothing new from your subscriptions yet" in home_response.content.decode()
        )

    def test_settings_orders_newest_first(self, viewer: User) -> None:
        old_category = _make_category("old-forum", "Old Forum")
        new_category = _make_category("new-forum", "New Forum")
        _subscribe(viewer, old_category)
        _subscribe(viewer, new_category)
        now = timezone.now()
        Subscription.objects.filter(user=viewer, object_id=old_category.pk).update(
            created_at=now - timedelta(hours=2)
        )
        Subscription.objects.filter(user=viewer, object_id=new_category.pk).update(
            created_at=now - timedelta(hours=1)
        )

        response = _client_for(viewer).get(reverse("subscription_settings"))

        assert response.status_code == 200
        labels = [entry["label"] for entry in response.context["subscription_entries"]]
        assert labels == ["New Forum", "Old Forum"]


@pytest.mark.django_db
class TestRegression:
    def test_forums_page_still_renders(self, viewer: User) -> None:
        response = _client_for(viewer).get(reverse("forums"))

        assert response.status_code == 200

    def test_htmx_hello_still_works(self, viewer: User) -> None:
        response = _client_for(viewer).get(reverse("htmx_hello"))

        assert response.status_code == 200
        assert "Hello from the server" in response.content.decode()


class TestToggleRequestHelpers:
    def test_safe_next_url_rejects_http_on_secure_request(self) -> None:
        factory = RequestFactory()
        insecure = factory.post("/", {"next": "http://testserver/forums/"}, secure=True)
        secure = factory.post("/", {"next": "https://testserver/forums/"}, secure=True)

        assert _safe_next_url(insecure) is None
        assert _safe_next_url(secure) == "https://testserver/forums/"

    @pytest.mark.parametrize(
        "data",
        [
            {"content_type": "1"},
            {"object_id": "2"},
            {"content_type": "1", "object_id": ""},
        ],
    )
    def test_parse_toggle_target_rejects_missing_fields(
        self, data: dict[str, str]
    ) -> None:
        request = RequestFactory().post("/", data)

        with pytest.raises(ValueError, match="^Missing target\\.$"):
            _parse_toggle_target(request)


@pytest.mark.django_db
class TestResolveThreadUrls:
    def test_resolves_user_profile_thread(self) -> None:
        owner = _make_user("owner")
        thread = Thread.objects.create(
            title="Profile thread",
            author=owner,
            content_type=ContentType.objects.get_for_model(User),
            object_id=owner.pk,
        )
        entries: list[dict[str, Any]] = [{"target": thread}]

        _resolve_thread_urls(entries)

        assert entries[0]["target_url"] == reverse("profile", args=[owner.username])
