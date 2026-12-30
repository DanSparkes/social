from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from forum.models import Post, Thread
from forum.tests.test_forum import FakeRedis

User = get_user_model()


@pytest.fixture(autouse=True)
def _clear_cache() -> Any:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _fake_redis() -> Any:
    fake = FakeRedis()
    with patch("forum.templatetags.forum_likes._redis", fake):
        yield fake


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


def _reply_url(thread: Thread) -> str:
    return reverse("profile_thread_reply", kwargs={"thread_pk": thread.pk})


def _make_profile_thread(
    owner: Any,
    *,
    author: Any | None = None,
    title: str = "Profile post",
    content: str = "<p>Body</p>",
) -> tuple[Thread, Post]:
    content_type = ContentType.objects.get_for_model(User)
    thread = Thread.objects.create(
        title=title,
        author=author or owner,
        content_type=content_type,
        object_id=owner.pk,
    )
    post = Post.objects.create(thread=thread, author=thread.author, content=content)
    return thread, post


@pytest.mark.django_db
class TestProfileRepliesRendering:
    def test_profile_shows_replies_in_order_and_inline_reply_form(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)
        earlier = Post.objects.create(
            thread=thread, author=viewer, content="<p>Earlier reply</p>"
        )
        later = Post.objects.create(
            thread=thread, author=owner, content="<p>Later reply</p>"
        )
        Post.objects.filter(pk=earlier.pk).update(
            created_at=timezone.now() - timezone.timedelta(minutes=5)
        )
        Post.objects.filter(pk=later.pk).update(created_at=timezone.now())

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert content.index("Earlier reply") < content.index("Later reply")
        assert f'id="thread-{thread.pk}"' in content
        reply_url = _reply_url(thread)
        assert f'action="{reply_url}"' in content
        assert f'hx-post="{reply_url}"' in content
        assert response.context["can_reply_threads"][thread.pk] is True

    def test_profile_hides_reply_form_when_thread_is_locked(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)
        Post.objects.create(
            thread=thread, author=viewer, content="<p>Existing reply</p>"
        )
        Thread.objects.filter(pk=thread.pk).update(is_locked=True)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert _reply_url(thread) not in content
        assert "data-reply-to" not in content
        assert response.context["can_reply_threads"][thread.pk] is False

    def test_profile_reply_cards_render_reply_button_for_allowed_viewer(
        self,
    ) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)
        Post.objects.create(thread=thread, author=viewer, content="<p>Reply body</p>")

        content = _client_for(viewer).get(_profile_url(owner)).content.decode()

        assert content.count('data-reply-to="viewer"') == 1
        assert content.count(">Reply</button>") == 1
        assert "data-reply-input" in content

    def test_profile_hides_hidden_replies_from_viewers_but_shows_to_owner_and_staff(
        self,
    ) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        thread, _ = _make_profile_thread(owner)
        Post.objects.create(
            thread=thread,
            author=viewer,
            content="<p>secret reply</p>",
            is_hidden=True,
        )

        viewer_content = _client_for(viewer).get(_profile_url(owner)).content.decode()
        owner_content = _client_for(owner).get(_profile_url(owner)).content.decode()
        staff_content = _client_for(staff).get(_profile_url(owner)).content.decode()

        assert "secret reply" not in viewer_content
        assert "secret reply" in owner_content
        assert "secret reply" in staff_content


@pytest.mark.django_db
class TestProfileReplySubmission:
    def test_non_htmx_reply_redirects_to_thread_anchor(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)

        response = _client_for(viewer).post(
            _reply_url(thread), {"content": "<p>My reply</p>"}
        )

        assert response.status_code == 302
        assert response["Location"] == f"{_profile_url(owner)}#thread-{thread.pk}"
        assert Post.objects.filter(
            thread=thread, author=viewer, content="<p>My reply</p>"
        ).exists()

    def test_htmx_reply_returns_updated_thread_partial(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)

        response = _client_for(viewer).post(
            _reply_url(thread),
            {"content": "<p>Fresh reply</p>"},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert f'id="thread-{thread.pk}"' in content
        assert "Fresh reply" in content
        assert "Recent Posts" not in content
        assert Post.objects.filter(
            thread=thread, author=viewer, content="<p>Fresh reply</p>"
        ).exists()

    def test_htmx_empty_reply_shows_inline_error_and_creates_no_post(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)
        before = thread.forum_posts.count()

        response = _client_for(viewer).post(
            _reply_url(thread),
            {"content": "   "},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert "Reply content cannot be empty." in content
        assert 'role="alert"' in content
        assert thread.forum_posts.count() == before

    def test_htmx_invalid_quill_reply_preserves_submitted_content(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)

        response = _client_for(viewer).post(
            _reply_url(thread),
            {"content": "<p><br></p>"},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert "Reply content cannot be empty." in content
        assert "&lt;p&gt;&lt;br&gt;&lt;/p&gt;" in content

    @pytest.mark.parametrize(
        "content",
        ["<p> </p>", "<p>&nbsp;</p>", "<p><br></p><p></p>"],
    )
    def test_htmx_blank_markup_reply_shows_inline_error_and_creates_no_post(
        self, content: str
    ) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)
        before = thread.forum_posts.count()

        response = _client_for(viewer).post(
            _reply_url(thread),
            {"content": content},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert "Reply content cannot be empty." in response.content.decode()
        assert thread.forum_posts.count() == before

    def test_locked_thread_reply_is_forbidden_and_creates_no_post(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)
        Thread.objects.filter(pk=thread.pk).update(is_locked=True)
        before = thread.forum_posts.count()

        response = _client_for(viewer).post(
            _reply_url(thread), {"content": "<p>Nope</p>"}
        )

        assert response.status_code == 403
        assert thread.forum_posts.count() == before

    def test_hidden_thread_reply_is_404_for_viewer_and_allowed_for_owner(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)
        Thread.objects.filter(pk=thread.pk).update(
            is_hidden=True, hidden_at=timezone.now(), hidden_by=owner
        )

        denied = _client_for(viewer).post(
            _reply_url(thread), {"content": "<p>Nope</p>"}
        )
        assert denied.status_code == 404
        assert not Post.objects.filter(content="<p>Nope</p>").exists()

        allowed = _client_for(owner).post(
            _reply_url(thread), {"content": "<p>Owner reply</p>"}
        )
        assert allowed.status_code == 302
        assert Post.objects.filter(
            thread=thread, author=owner, content="<p>Owner reply</p>"
        ).exists()

    def test_htmx_partial_hides_hidden_replies_for_viewer_and_shows_for_owner(
        self,
    ) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)
        Post.objects.create(
            thread=thread,
            author=owner,
            content="<p>secret reply</p>",
            is_hidden=True,
        )

        viewer_response = _client_for(viewer).post(
            _reply_url(thread),
            {"content": "<p>Viewer reply</p>"},
            HTTP_HX_REQUEST="true",
        )
        owner_response = _client_for(owner).post(
            _reply_url(thread),
            {"content": "<p>Owner reply</p>"},
            HTTP_HX_REQUEST="true",
        )

        assert "secret reply" not in viewer_response.content.decode()
        assert "secret reply" in owner_response.content.decode()

    def test_anonymous_reply_redirects_to_login_and_creates_no_post(self) -> None:
        owner = _make_user("owner")
        thread, _ = _make_profile_thread(owner)
        before = thread.forum_posts.count()

        response = Client().post(_reply_url(thread), {"content": "<p>Nope</p>"})

        assert response.status_code == 302
        assert "/login/" in response["Location"]
        assert thread.forum_posts.count() == before

    def test_get_reply_endpoint_is_not_allowed(self) -> None:
        owner = _make_user("owner")
        thread, _ = _make_profile_thread(owner)

        response = _client_for(owner).get(_reply_url(thread))

        assert response.status_code == 405

    def test_profile_reply_url_resolves(self) -> None:
        assert _reply_url(Thread(pk=123)) == "/profile-threads/123/replies/"
