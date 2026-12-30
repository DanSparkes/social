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
from forum.models import Post, Thread
from forum.tests.test_forum import FakeRedis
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
    title: str = "Profile thread",
    content: str = "Hello world",
    is_pinned: bool = False,
    pinned_at: Any = None,
) -> tuple[Thread, Post]:
    content_type = ContentType.objects.get_for_model(User)
    thread = Thread.objects.create(
        title=title,
        author=owner,
        content_type=content_type,
        object_id=owner.pk,
        is_pinned=is_pinned,
        pinned_at=pinned_at,
    )
    post = Post.objects.create(thread=thread, author=owner, content=content)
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

    def test_script_html_escaped_and_no_raw_safe(self, owner: Any, db: Any) -> None:
        _make_profile_thread(owner, content="<script>alert(1)</script><b>x</b>")

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "<script>alert(1)</script>" not in content
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in content
        assert "&lt;b&gt;x&lt;/b&gt;" in content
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
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in rendered
        assert '<a class="mention" href="/u/owner/">@owner</a>' in rendered
        assert "|safe" not in rendered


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
        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert reverse("privacy_settings") in content


@pytest.mark.django_db
class TestProfileThreadActionUrl:
    def test_profile_thread_action_url_resolves(self, db: Any) -> None:
        url = reverse(
            "profile_thread_action", kwargs={"thread_pk": 123, "action": "pin"}
        )

        assert url == "/profile-threads/123/pin/"
