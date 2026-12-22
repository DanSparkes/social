"""End-to-end integration tests for ticket 003 (subscriptions, mutes, feed)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from dashboard.models import Mute, Subscription
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.http import HttpResponse
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from forum.tests.test_forum import FakeRedis
from graph.models import Block
from graph.services import block_user, unblock_user
from identity.models import User, UserPrivacySettings

Vis = UserPrivacySettings.Visibility


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _fake_redis() -> Iterator[FakeRedis]:
    fake = FakeRedis()
    with patch("forum.templatetags.forum_likes._redis", fake):
        yield fake


def _make_user(username: str) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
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


def _client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _toggle(client: Client, url_name: str, target: Any, **extra: Any) -> HttpResponse:
    content_type = ContentType.objects.get_for_model(target)
    payload: dict[str, Any] = {
        "content_type": content_type.pk,
        "object_id": target.pk,
    }
    payload.update(extra)
    return client.post(reverse(url_name), payload, HTTP_HX_REQUEST="true")


def _subscribe(client: Client, target: Any) -> HttpResponse:
    response = _toggle(client, "toggle_subscription", target)
    assert response.status_code == 200
    assert response["HX-Trigger"] == "subscriptionChanged"
    return response


def _mute(client: Client, target: Any, **extra: Any) -> HttpResponse:
    response = _toggle(client, "toggle_mute", target, **extra)
    assert response.status_code == 200
    assert response["HX-Trigger"] == "muteChanged"
    return response


def _set_thread_time(thread: Thread, timestamp: datetime) -> None:
    Thread.objects.filter(pk=thread.pk).update(created_at=timestamp)


def _set_privacy(user: User, **fields: Any) -> None:
    UserPrivacySettings.objects.update_or_create(user=user, defaults=fields)
    user.refresh_from_db()


def _create_forum_thread(
    client: Client,
    category: ForumCategory,
    title: str,
    content: str = "<p>Thread body</p>",
) -> Thread:
    response = client.post(
        reverse("create_thread", args=[category.slug]),
        {"title": title, "content": content},
    )
    assert response.status_code == 200
    return Thread.objects.get(
        title=title,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )


def _create_profile_thread(
    client: Client,
    owner: User,
    title: str,
    content: str = "<p>Profile body</p>",
) -> Thread:
    response = client.post(
        reverse("create_profile_thread", args=[owner.pk]),
        {"title": title, "content": content},
    )
    assert response.status_code == 200
    return Thread.objects.get(
        title=title,
        content_type=ContentType.objects.get_for_model(User),
        object_id=owner.pk,
    )


def _reply(
    client: Client, category: ForumCategory, thread: Thread, content: str
) -> Post:
    response = client.post(
        reverse("thread_detail", args=[category.slug, thread.pk]),
        {"content": content},
    )
    assert response.status_code == 200
    return Post.objects.filter(thread=thread, content=content).latest("pk")


def _feed_titles(response: Any) -> list[str]:
    return [item.target.title for item in response.context["items"]]


@pytest.mark.django_db
class TestForumSubscriptionFlow:
    def test_subscribe_create_thread_shows_on_home_and_unsubscribe_hides(
        self,
    ) -> None:
        subscriber = _make_user("subscriber")
        author = _make_user("author")
        category = _make_category("integration-forum", "Integration Forum")
        subscriber_client = _client_for(subscriber)
        author_client = _client_for(author)

        _subscribe(subscriber_client, category)

        assert Subscription.objects.filter(
            user=subscriber,
            content_type=ContentType.objects.get_for_model(ForumCategory),
            object_id=category.pk,
        ).exists()

        now = timezone.now()
        older = _create_forum_thread(author_client, category, "Older thread")
        _set_thread_time(older, now - timedelta(hours=2))
        newer = _create_forum_thread(author_client, category, "Newer thread")
        _set_thread_time(newer, now - timedelta(hours=1))

        response = subscriber_client.get(reverse("home"))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Your Nexopia" in content
        assert response.context["has_subscriptions"] is True
        assert _feed_titles(response) == ["Newer thread", "Older thread"]
        assert content.index("Newer thread") < content.index("Older thread")
        assert author.username in content
        assert reverse("profile", args=[author.username]) in content
        assert reverse("thread_detail", args=[category.slug, newer.pk]) in content
        assert reverse("thread_detail", args=[category.slug, older.pk]) in content

        _subscribe(subscriber_client, category)

        assert not Subscription.objects.filter(user=subscriber).exists()

        empty_response = subscriber_client.get(reverse("home"))

        assert empty_response.status_code == 200
        empty_content = empty_response.content.decode()
        assert empty_response.context["has_subscriptions"] is False
        assert list(empty_response.context["items"]) == []
        assert "Your feed starts with subscriptions" in empty_content
        assert "Newer thread" not in empty_content
        assert "Older thread" not in empty_content


@pytest.mark.django_db
class TestReplyAndMuteFlow:
    def test_reply_in_subscribed_thread_appears_then_mute_hides_and_unmute_restores(
        self,
    ) -> None:
        author = _make_user("thread-author")
        replier = _make_user("replier")
        subscriber = _make_user("subscriber")
        category = _make_category("reply-forum", "Reply Forum")
        author_client = _client_for(author)
        replier_client = _client_for(replier)
        subscriber_client = _client_for(subscriber)

        thread = _create_forum_thread(
            author_client,
            category,
            "Thread with replies",
            content="<p>Initial body</p>",
        )
        _subscribe(subscriber_client, thread)
        _reply(replier_client, category, thread, "<p>Fresh reply</p>")

        response = subscriber_client.get(reverse("home"))

        assert response.status_code == 200
        content = response.content.decode()
        items = list(response.context["items"])
        assert len(items) == 1
        item = items[0]
        assert item.type == "thread_post"
        assert item.actor == replier
        assert item.target == thread
        assert item.snippet == "Fresh reply"
        assert item.url == reverse("thread_detail", args=[category.slug, thread.pk])
        assert "New reply" in content
        assert "Fresh reply" in content
        assert "Initial body" not in content

        _mute(subscriber_client, thread)

        assert Mute.objects.filter(
            user=subscriber,
            content_type=ContentType.objects.get_for_model(Thread),
            object_id=thread.pk,
        ).exists()
        assert Subscription.objects.filter(user=subscriber).exists()

        muted_response = subscriber_client.get(reverse("home"))

        assert muted_response.status_code == 200
        muted_content = muted_response.content.decode()
        assert list(muted_response.context["items"]) == []
        assert "Fresh reply" not in muted_content
        assert "Nothing new from your subscriptions yet" in muted_content

        _mute(subscriber_client, thread)

        assert not Mute.objects.filter(user=subscriber).exists()

        restored_response = subscriber_client.get(reverse("home"))

        assert restored_response.status_code == 200
        assert _feed_titles(restored_response) == ["Thread with replies"]
        assert "Fresh reply" in restored_response.content.decode()


@pytest.mark.django_db
class TestMuteAndBlockPrecedence:
    def test_muted_forum_hides_subscribed_forum_until_unmuted(self) -> None:
        viewer = _make_user("viewer")
        author = _make_user("author")
        category = _make_category("muted-integration", "Muted Integration")
        viewer_client = _client_for(viewer)
        author_client = _client_for(author)
        _subscribe(viewer_client, category)
        _mute(viewer_client, category)
        _create_forum_thread(author_client, category, "Hidden forum thread")

        response = viewer_client.get(reverse("home"))

        assert response.status_code == 200
        assert response.context["has_subscriptions"] is True
        assert list(response.context["items"]) == []
        assert "Hidden forum thread" not in response.content.decode()
        assert Subscription.objects.filter(user=viewer).exists()

        _mute(viewer_client, category)

        restored = viewer_client.get(reverse("home"))

        assert restored.status_code == 200
        assert _feed_titles(restored) == ["Hidden forum thread"]

    def test_muted_user_hides_subscribed_person_until_unmuted(self) -> None:
        viewer = _make_user("viewer")
        owner = _make_user("owner")
        viewer_client = _client_for(viewer)
        owner_client = _client_for(owner)
        _subscribe(viewer_client, owner)
        _create_profile_thread(owner_client, owner, "Muted user profile thread")
        _mute(viewer_client, owner)

        response = viewer_client.get(reverse("home"))

        assert response.status_code == 200
        assert list(response.context["items"]) == []
        assert "Muted user profile thread" not in response.content.decode()
        assert Subscription.objects.filter(user=viewer).exists()

        _mute(viewer_client, owner)

        restored = viewer_client.get(reverse("home"))

        assert restored.status_code == 200
        assert _feed_titles(restored) == ["Muted user profile thread"]

    def test_block_hides_blocked_actor_content_and_unblock_restores(self) -> None:
        viewer = _make_user("viewer")
        author = _make_user("blocked-author")
        category = _make_category("block-forum", "Block Forum")
        viewer_client = _client_for(viewer)
        author_client = _client_for(author)
        _subscribe(viewer_client, category)
        _subscribe(viewer_client, author)
        _create_forum_thread(author_client, category, "Blocked forum thread")
        _create_profile_thread(author_client, author, "Blocked profile thread")

        before = viewer_client.get(reverse("home"))

        assert before.status_code == 200
        assert set(_feed_titles(before)) == {
            "Blocked forum thread",
            "Blocked profile thread",
        }

        block_user(viewer, author)

        blocked = viewer_client.get(reverse("home"))

        assert blocked.status_code == 200
        assert list(blocked.context["items"]) == []
        blocked_content = blocked.content.decode()
        assert "Blocked forum thread" not in blocked_content
        assert "Blocked profile thread" not in blocked_content
        assert Subscription.objects.filter(user=viewer).count() == 2

        unblock_user(viewer, author)

        assert not Block.objects.filter(
            blocker=viewer, blocked=author, removed_at__isnull=True
        ).exists()
        assert Block.objects.filter(
            blocker=viewer, blocked=author, removed_at__isnull=False
        ).exists()

        restored = viewer_client.get(reverse("home"))

        assert restored.status_code == 200
        assert set(_feed_titles(restored)) == {
            "Blocked forum thread",
            "Blocked profile thread",
        }


@pytest.mark.django_db
class TestProfileVisibilityInFeed:
    def test_private_profile_space_thread_hidden_from_subscriber_feed(self) -> None:
        owner = _make_user("private-owner")
        subscriber = _make_user("subscriber")
        owner_client = _client_for(owner)
        subscriber_client = _client_for(subscriber)
        _set_privacy(owner, profile_posts_visibility=Vis.PRIVATE)
        _subscribe(subscriber_client, owner)
        thread = _create_profile_thread(
            owner_client, owner, "Private profile thread", "<p>Private body</p>"
        )

        response = subscriber_client.get(reverse("home"))

        assert response.status_code == 200
        content = response.content.decode()
        assert list(response.context["items"]) == []
        assert "Private profile thread" not in content
        assert "Private body" not in content
        assert "Nothing new from your subscriptions yet" in content
        assert Thread.objects.filter(pk=thread.pk).exists()

    def test_public_profile_space_thread_shown_in_subscriber_feed(self) -> None:
        owner = _make_user("public-owner")
        subscriber = _make_user("subscriber")
        owner_client = _client_for(owner)
        subscriber_client = _client_for(subscriber)
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=Vis.PUBLIC,
        )
        _subscribe(subscriber_client, owner)
        _create_profile_thread(owner_client, owner, "Public profile thread")

        response = subscriber_client.get(reverse("home"))

        assert response.status_code == 200
        content = response.content.decode()
        assert _feed_titles(response) == ["Public profile thread"]
        items = list(response.context["items"])
        assert items[0].type == "profile_thread"
        assert items[0].url == reverse("profile", args=[owner.username])
        assert "Public profile thread" in content
        assert reverse("profile", args=[owner.username]) in content


@pytest.mark.django_db
class TestFeedPaginationIntegration:
    def test_htmx_pagination_returns_disjoint_pages_without_overlap(self) -> None:
        viewer = _make_user("viewer")
        author = _make_user("author")
        category = _make_category("paged-integration", "Paged Integration")
        viewer_client = _client_for(viewer)
        author_client = _client_for(author)
        _subscribe(viewer_client, category)
        now = timezone.now()
        oldest = _create_forum_thread(author_client, category, "Paged oldest")
        _set_thread_time(oldest, now - timedelta(hours=3))
        middle = _create_forum_thread(author_client, category, "Paged middle")
        _set_thread_time(middle, now - timedelta(hours=2))
        newest = _create_forum_thread(author_client, category, "Paged newest")
        _set_thread_time(newest, now - timedelta(hours=1))

        first_response = viewer_client.get(
            reverse("feed"), {"limit": "2"}, HTTP_HX_REQUEST="true"
        )

        assert first_response.status_code == 200
        assert "dashboard/partials/feed_page.html" in [
            template.name for template in first_response.templates
        ]
        first_titles = _feed_titles(first_response)
        assert first_titles == ["Paged newest", "Paged middle"]
        first_cursor = first_response.context["next_cursor"]
        assert first_cursor
        first_content = first_response.content.decode()
        assert "Paged newest" in first_content
        assert "Paged middle" in first_content
        assert "Paged oldest" not in first_content
        assert "Load more" in first_content
        assert f'hx-get="{reverse("feed")}?cursor=' in first_content

        second_response = viewer_client.get(
            reverse("feed"),
            {"cursor": first_cursor, "limit": "2"},
            HTTP_HX_REQUEST="true",
        )

        assert second_response.status_code == 200
        second_titles = _feed_titles(second_response)
        assert second_titles == ["Paged oldest"]
        assert second_response.context["next_cursor"] is None
        second_content = second_response.content.decode()
        assert "Paged oldest" in second_content
        assert "Paged newest" not in second_content
        assert "Paged middle" not in second_content
        assert "Load more" not in second_content
        assert set(first_titles).isdisjoint(second_titles)
        assert set(first_titles + second_titles) == {
            "Paged oldest",
            "Paged middle",
            "Paged newest",
        }


@pytest.mark.django_db
class TestOwnerIsolationIntegration:
    def test_settings_shows_only_current_users_subscriptions_and_mutes(self) -> None:
        viewer = _make_user("viewer")
        other = _make_user("other")
        viewer_forum = _make_category("viewer-forum", "Viewer Forum")
        other_forum = _make_category("other-forum", "Other Forum")
        viewer_muted = _make_category("viewer-muted", "Viewer Muted")
        other_muted = _make_category("other-muted", "Other Muted")
        viewer_client = _client_for(viewer)
        other_client = _client_for(other)
        _subscribe(viewer_client, viewer_forum)
        _mute(viewer_client, viewer_muted)
        _subscribe(other_client, other_forum)
        _mute(other_client, other_muted)

        viewer_response = viewer_client.get(reverse("subscription_settings"))

        assert viewer_response.status_code == 200
        viewer_content = viewer_response.content.decode()
        assert "Viewer Forum" in viewer_content
        assert "Viewer Muted" in viewer_content
        assert "Other Forum" not in viewer_content
        assert "Other Muted" not in viewer_content
        assert [
            entry["label"] for entry in viewer_response.context["subscription_entries"]
        ] == ["Viewer Forum"]
        assert [
            entry["label"] for entry in viewer_response.context["mute_entries"]
        ] == ["Viewer Muted"]
        assert viewer_response.context["has_subscriptions"] is True

        other_response = other_client.get(reverse("subscription_settings"))

        assert other_response.status_code == 200
        other_content = other_response.content.decode()
        assert "Other Forum" in other_content
        assert "Other Muted" in other_content
        assert "Viewer Forum" not in other_content
        assert "Viewer Muted" not in other_content
        assert [
            entry["label"] for entry in other_response.context["subscription_entries"]
        ] == ["Other Forum"]
        assert [entry["label"] for entry in other_response.context["mute_entries"]] == [
            "Other Muted"
        ]


@pytest.mark.django_db
class TestEmptyStateIntegration:
    def test_empty_state_shows_copy_and_cta_links_for_new_user(self) -> None:
        viewer = _make_user("newcomer")
        viewer_client = _client_for(viewer)

        response = viewer_client.get(reverse("home"))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Your Nexopia" in content
        assert "Manage subscriptions" in content
        assert reverse("subscription_settings") in content
        assert "Your feed starts with subscriptions" in content
        assert "Browse forums" in content
        assert reverse("forums") in content
        assert "View your profile" in content
        assert reverse("profile", args=[viewer.username]) in content
        assert response.context["has_subscriptions"] is False
        assert list(response.context["items"]) == []
        assert response.context["next_cursor"] is None
        for forbidden in ("Follow", "Boost", "Trending"):
            assert forbidden not in content
