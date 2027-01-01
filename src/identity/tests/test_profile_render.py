from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.template.loader import render_to_string
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from forum.tests.test_forum import FakeRedis
from graph.models import Block
from identity.models import UserPrivacySettings

User = get_user_model()

Vis = UserPrivacySettings.Visibility


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _fake_redis() -> Any:
    fake = FakeRedis()
    with patch("forum.templatetags.forum_likes._redis", fake):
        yield fake


@pytest.fixture
def owner(db: Any) -> Any:
    return _make_user("owner")


def _make_user(username: str, **extra: Any) -> Any:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
        **extra,
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


def _client_for(user: Any) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _profile_url(user: Any) -> str:
    return reverse("profile", kwargs={"username": user.username})


def _set_privacy(user: Any, **fields: Any) -> None:
    UserPrivacySettings.objects.filter(user=user).update(**fields)
    user.refresh_from_db()


def _make_profile_thread(
    owner: Any,
    *,
    author: Any | None = None,
    title: str = "Profile thread",
    content: str = "Hello world",
    is_pinned: bool = False,
    pinned_at: Any = None,
) -> tuple[Thread, Post]:
    content_type = ContentType.objects.get_for_model(User)
    thread_author = author or owner
    thread = Thread.objects.create(
        title=title,
        author=thread_author,
        content_type=content_type,
        object_id=owner.pk,
        is_pinned=is_pinned,
        pinned_at=pinned_at,
    )
    post = Post.objects.create(thread=thread, author=thread_author, content=content)
    return thread, post


@pytest.mark.django_db
class TestProfileSections:
    def test_pinned_section_before_recent_section(self, owner: Any, db: Any) -> None:
        _make_profile_thread(
            owner,
            title="Pinned one",
            content="Pinned body",
            is_pinned=True,
            pinned_at=timezone.now(),
        )
        _make_profile_thread(owner, title="Recent one", content="Recent body")

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Pinned Posts" in content
        assert "Recent Posts" in content
        assert content.index("Pinned Posts") < content.index("Recent Posts")
        assert content.index("Pinned body") < content.index("Recent body")

    def test_pinned_badge_and_actions_for_owner_not_other(
        self, owner: Any, db: Any
    ) -> None:
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(
            owner,
            title="Pinned one",
            content="Pinned body",
            is_pinned=True,
            pinned_at=timezone.now(),
        )

        owner_response = _client_for(owner).get(_profile_url(owner))
        assert owner_response.status_code == 200
        owner_content = owner_response.content.decode()
        assert "Pinned" in owner_content
        assert (
            reverse(
                "profile_thread_action",
                kwargs={"thread_pk": thread.pk, "action": "unpin"},
            )
            in owner_content
        )
        assert (
            reverse(
                "profile_thread_action",
                kwargs={"thread_pk": thread.pk, "action": "hide"},
            )
            in owner_content
        )
        assert (
            reverse(
                "profile_thread_action",
                kwargs={"thread_pk": thread.pk, "action": "lock"},
            )
            in owner_content
        )

        viewer_response = _client_for(viewer).get(_profile_url(owner))
        assert viewer_response.status_code == 200
        viewer_content = viewer_response.content.decode()
        assert "Pinned body" in viewer_content
        assert (
            reverse(
                "profile_thread_action",
                kwargs={"thread_pk": thread.pk, "action": "unpin"},
            )
            not in viewer_content
        )
        assert (
            reverse(
                "profile_thread_action",
                kwargs={"thread_pk": thread.pk, "action": "hide"},
            )
            not in viewer_content
        )
        assert (
            reverse(
                "profile_thread_action",
                kwargs={"thread_pk": thread.pk, "action": "lock"},
            )
            not in viewer_content
        )


@pytest.mark.django_db
class TestProfilePostRendering:
    def test_mention_link_rendered_for_permitted_viewer(
        self, owner: Any, db: Any
    ) -> None:
        viewer = _make_user("alice")
        _make_profile_thread(owner, content="hello @alice")

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert '<a class="mention" href="/u/alice/">@alice</a>' in content

    def test_script_html_removed_and_safe_markup_preserved(
        self, owner: Any, db: Any
    ) -> None:
        _make_profile_thread(owner, content="<script>alert(1)</script><b>x</b>")

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "<script>alert(1)</script>" not in content
        assert "alert(1)" not in content
        assert "<b>x</b>" in content
        assert "{{ post.content|safe }}" not in content

    def test_post_card_template_renders_safe_content(self, owner: Any, db: Any) -> None:
        post = _make_profile_thread(
            owner, content="<script>alert(1)</script> hi @owner"
        )[1]
        request = RequestFactory().get("/")
        request.user = owner

        rendered = render_to_string(
            "forum/partials/post_card.html",
            {"post": post, "request": request},
            request=request,
        )

        assert "<script>alert(1)</script>" not in rendered
        assert "alert(1)" not in rendered
        assert '<a class="mention" href="/u/owner/">@owner</a>' in rendered
        assert "|safe" not in rendered

    def test_quill_html_renders_formatting_safely(self, owner: Any, db: Any) -> None:
        _make_profile_thread(
            owner, content="<p>Hello <strong>world</strong> &amp; friends</p>"
        )

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "<p>Hello <strong>world</strong> &amp; friends</p>" in content
        assert "<p><p>" not in content


@pytest.mark.django_db
class TestProfileActivityGating:
    def test_activity_section_respects_visibility_settings(
        self, owner: Any, db: Any
    ) -> None:
        viewer = _make_user("viewer")
        _set_privacy(owner, show_activity=False)

        hidden = _client_for(viewer).get(_profile_url(owner))
        assert hidden.status_code == 200
        hidden_content = hidden.content.decode()
        assert "Active Forums" not in hidden_content
        assert hidden.context["can_view_activity"] is False

        _set_privacy(owner, show_activity=True)
        shown = _client_for(viewer).get(_profile_url(owner))
        assert shown.status_code == 200
        shown_content = shown.content.decode()
        assert shown.context["can_view_activity"] is True
        assert "Active Forums" in shown_content

    def test_owner_sees_privacy_settings_link_for_activity(
        self, owner: Any, db: Any
    ) -> None:
        viewer = _make_user("viewer")
        owner_client = _client_for(owner)
        payload = {
            "profile_visibility": Vis.AUTHENTICATED,
            "profile_posts_visibility": Vis.AUTHENTICATED,
            "who_can_post_on_profile": "known",
            "who_can_reply_to_my_threads": "everyone_authenticated",
            "who_can_mention_me": "everyone_authenticated",
        }

        hidden = owner_client.post(reverse("privacy_settings"), payload)
        assert hidden.status_code == 302
        hidden_response = _client_for(viewer).get(_profile_url(owner))
        assert hidden_response.status_code == 200
        assert hidden_response.context["can_view_activity"] is False
        assert "Active Forums" not in hidden_response.content.decode()

        shown = owner_client.post(
            reverse("privacy_settings"), {**payload, "show_activity": "on"}
        )
        assert shown.status_code == 302
        shown_response = _client_for(viewer).get(_profile_url(owner))
        assert shown_response.status_code == 200
        assert shown_response.context["can_view_activity"] is True
        assert "Active Forums" in shown_response.content.decode()


@pytest.mark.django_db
class TestRecentActivitySection:
    def test_recent_activity_visible_when_allowed(self, owner: Any, db: Any) -> None:
        viewer = _make_user("viewer")
        _set_privacy(owner, show_activity=True)
        _make_profile_thread(
            owner,
            title="Profile post title",
            content="<p>Profile activity body</p>",
        )

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Recent activity" in content
        assert 'id="recent-activity-list"' in content
        items = response.context["recent_activity"]
        assert len(items) == 1
        assert items[0]["kind"] == "post"
        assert items[0]["action_label"] == "Posted"
        assert items[0]["title"] == "Profile post title"
        assert items[0]["snippet"] == "Profile activity body"

    def test_recent_activity_lists_posts_replies_and_thread_starts(
        self, owner: Any, db: Any
    ) -> None:
        viewer = _make_user("viewer")
        _set_privacy(owner, show_activity=True)
        _make_profile_thread(
            owner, title="Profile post", content="<p>Profile post body</p>"
        )
        category = ForumCategory.objects.create(name="Tech", slug="tech")
        forum_thread = Thread.objects.create(
            title="Forum thread",
            author=owner,
            content_type=ContentType.objects.get_for_model(ForumCategory),
            object_id=category.pk,
        )
        Post.objects.create(
            thread=forum_thread, author=owner, content="<p>Forum start</p>"
        )
        Post.objects.create(
            thread=forum_thread, author=owner, content="<p>Forum reply</p>"
        )

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        assert {item["kind"] for item in response.context["recent_activity"]} == {
            "post",
            "thread_start",
            "reply",
        }
        content = response.content.decode()
        assert "Posted in owner&#x27;s space" in content
        assert "Started a thread in Tech" in content
        assert "Replied in Tech" in content

    def test_recent_activity_hidden_when_show_activity_disabled(
        self, owner: Any, db: Any
    ) -> None:
        viewer = _make_user("viewer")
        _set_privacy(owner, show_activity=False)
        _make_profile_thread(
            owner,
            title="Profile post title",
            content="<p>Profile activity body</p>",
        )

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Recent activity" not in content
        assert 'id="recent-activity-list"' not in content
        assert response.context["recent_activity"] == []

    def test_recent_activity_hidden_when_permission_denied(
        self, owner: Any, db: Any
    ) -> None:
        viewer = _make_user("viewer")
        _set_privacy(owner, show_activity=True)
        _make_profile_thread(
            owner,
            title="Profile post title",
            content="<p>Profile activity body</p>",
        )
        Block.objects.create(blocker=owner, blocked=viewer)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 404
        assert "Recent activity" not in response.content.decode()


@pytest.mark.django_db
class TestProfileVisibilityFiltering:
    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_author", "author_blocks_viewer"]
    )
    def test_blocked_author_thread_excluded_from_profile_listing(
        self, owner: Any, db: Any, direction: str
    ) -> None:
        viewer = _make_user("viewer")
        author = _make_user("author")
        thread, _ = _make_profile_thread(
            owner,
            author=author,
            title="Blocked author thread",
            content="Blocked body",
        )
        if direction == "viewer_blocks_author":
            Block.objects.create(blocker=viewer, blocked=author)
        else:
            Block.objects.create(blocker=author, blocked=viewer)
        visible_thread, _ = _make_profile_thread(
            owner, title="Visible thread", content="Visible body"
        )

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        listed = {thread.pk for thread in response.context["threads"]} | {
            thread.pk for thread in response.context["pinned_threads"]
        }
        assert thread.pk not in listed
        assert visible_thread.pk in listed
        content = response.content.decode()
        assert "Blocked body" not in content
        assert "Visible body" in content

    def test_staff_sees_blocked_author_thread_in_profile_listing(
        self, owner: Any, db: Any
    ) -> None:
        staff = _make_user("staff", is_staff=True)
        author = _make_user("author")
        Block.objects.create(blocker=staff, blocked=author)
        thread, _ = _make_profile_thread(
            owner, author=author, content="Staff visible body"
        )

        response = _client_for(staff).get(_profile_url(owner))

        assert response.status_code == 200
        assert thread.pk in {thread.pk for thread in response.context["threads"]}
        assert "Staff visible body" in response.content.decode()

    def test_hidden_post_absent_from_profile_preview_for_visitor(
        self, owner: Any, db: Any
    ) -> None:
        viewer = _make_user("viewer")
        thread, hidden_post = _make_profile_thread(
            owner, title="Hidden preview thread", content="Hidden preview body"
        )
        Post.objects.filter(pk=hidden_post.pk).update(is_hidden=True)
        Post.objects.create(thread=thread, author=owner, content="Visible reply body")

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Hidden preview body" not in content
        assert "Visible reply body" in content

    def test_all_hidden_posts_hide_profile_preview_for_visitor(
        self, owner: Any, db: Any
    ) -> None:
        viewer = _make_user("viewer")
        thread, hidden_post = _make_profile_thread(owner, content="Only hidden body")
        Post.objects.filter(pk=hidden_post.pk).update(is_hidden=True)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Only hidden body" not in content
        assert (
            reverse(
                "profile_thread_detail",
                kwargs={"username": owner.username, "thread_pk": thread.pk},
            )
            in content
        )

    @pytest.mark.parametrize("viewer_kind", ["owner", "staff"])
    def test_hidden_post_visible_to_owner_and_staff_in_profile_preview(
        self, owner: Any, db: Any, viewer_kind: str
    ) -> None:
        viewer = owner if viewer_kind == "owner" else _make_user("staff", is_staff=True)
        _, hidden_post = _make_profile_thread(
            owner, content="Hidden owner visible body"
        )
        Post.objects.filter(pk=hidden_post.pk).update(is_hidden=True)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        assert "Hidden owner visible body" in response.content.decode()

    def test_profile_listing_links_to_profile_thread_detail(
        self, owner: Any, db: Any
    ) -> None:
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner, content="Profile body")

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        assert (
            reverse(
                "profile_thread_detail",
                kwargs={"username": owner.username, "thread_pk": thread.pk},
            )
            in response.content.decode()
        )


@pytest.mark.django_db
class TestProfileThreadActionUrl:
    def test_profile_thread_action_url_resolves(self, db: Any) -> None:
        url = reverse(
            "profile_thread_action", kwargs={"thread_pk": 123, "action": "pin"}
        )

        assert url == "/profile-threads/123/pin/"
