"""Profile-space thread detail, reply permissions, and logging tests."""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from forum.tests.test_forum import FakeRedis
from graph.models import Block, Relationship, Status, Tier
from identity.models import UserPrivacySettings

User = get_user_model()
PostChoice = UserPrivacySettings.PostOnProfile
Vis = UserPrivacySettings.Visibility


@pytest.fixture(autouse=True)
def _clear_cache() -> Any:
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _fake_redis() -> Any:
    fake = FakeRedis()
    with (
        patch("forum.views._redis", fake),
        patch("forum.templatetags.forum_likes._redis", fake),
    ):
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


def _set_privacy(user: Any, **fields: Any) -> None:
    UserPrivacySettings.objects.filter(user=user).update(**fields)
    user.refresh_from_db()


def _relate(viewer: Any, owner: Any, tier: Tier) -> Relationship:
    return Relationship.objects.create(
        from_user=owner,
        to_user=viewer,
        requested_by=owner,
        tier=tier,
        status=Status.ACTIVE,
        accepted_at=timezone.now(),
    )


def _block(blocker: Any, blocked: Any) -> Block:
    return Block.objects.create(blocker=blocker, blocked=blocked)


def _make_profile_thread(
    profile_owner: Any,
    *,
    author: Any | None = None,
    title: str = "Profile thread",
    content: str = "<p>Profile post</p>",
) -> tuple[Thread, Post]:
    thread_author = author or profile_owner
    content_type = ContentType.objects.get_for_model(User)
    thread = Thread.objects.create(
        title=title,
        author=thread_author,
        content_type=content_type,
        object_id=profile_owner.pk,
    )
    post = Post.objects.create(thread=thread, author=thread_author, content=content)
    return thread, post


def _profile_thread_url(owner: Any, thread: Thread) -> str:
    return reverse(
        "profile_thread_detail",
        kwargs={"username": owner.username, "thread_pk": thread.pk},
    )


@pytest.mark.django_db
class TestProfileThreadDetail:
    def test_detail_loads_with_profile_breadcrumb_and_reply_composer(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(
            owner, title="Hello profile", content="<p>Opening body</p>"
        )
        url = _profile_thread_url(owner, thread)

        response = _client_for(viewer).get(url)

        assert response.status_code == 200
        assert "forum/thread_detail.html" in [
            template.name for template in response.templates
        ]
        assert response.context["profile_owner"] == owner
        assert response.context["category"] is None
        assert response.context["thread_detail_url"] == url
        content = response.content.decode()
        assert (
            f'href="{reverse("profile", kwargs={"username": owner.username})}"'
            in content
        )
        assert "Hello profile" in content
        assert "Opening body" in content
        assert 'id="reply-form"' in content
        assert f'hx-post="{url}"' in content

    def test_htmx_sort_uses_profile_thread_url(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)
        url = _profile_thread_url(owner, thread)

        response = _client_for(viewer).get(
            url, {"order": "desc"}, HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        assert "forum/partials/reply_list.html" in [
            template.name for template in response.templates
        ]
        assert "forum/thread_detail.html" not in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert f'hx-get="{url}?order=asc"' in content
        assert f'hx-get="{url}?order=desc"' in content

    def test_thread_from_other_profile_returns_404(self) -> None:
        owner = _make_user("owner")
        other = _make_user("other")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(other)

        response = _client_for(viewer).get(_profile_thread_url(owner, thread))

        assert response.status_code == 404

    @pytest.mark.parametrize("visibility", [Vis.PRIVATE, Vis.MUTUALS])
    def test_restricted_profile_posts_return_404(self, visibility: str) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(owner, profile_posts_visibility=visibility)
        thread, _ = _make_profile_thread(owner)

        response = _client_for(viewer).get(_profile_thread_url(owner, thread))

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "direction",
        [
            "viewer_blocks_author",
            "author_blocks_viewer",
            "viewer_blocks_owner",
            "owner_blocks_viewer",
        ],
    )
    def test_blocked_thread_returns_404(self, direction: str) -> None:
        owner = _make_user("owner")
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner, author=author)
        if direction == "viewer_blocks_author":
            _block(viewer, author)
        elif direction == "author_blocks_viewer":
            _block(author, viewer)
        elif direction == "viewer_blocks_owner":
            _block(viewer, owner)
        else:
            _block(owner, viewer)

        response = _client_for(viewer).get(_profile_thread_url(owner, thread))

        assert response.status_code == 404

    def test_blocked_post_returns_404_without_creating_post(self) -> None:
        owner = _make_user("owner")
        author = _make_user("author")
        viewer = _make_user("viewer")
        _block(author, viewer)
        thread, _ = _make_profile_thread(owner, author=author)
        before = Post.objects.filter(thread=thread).count()

        response = _client_for(viewer).post(
            _profile_thread_url(owner, thread), {"content": "<p>Blocked reply</p>"}
        )

        assert response.status_code == 404
        assert Post.objects.filter(thread=thread).count() == before
        assert not Post.objects.filter(content="<p>Blocked reply</p>").exists()

    def test_hidden_thread_visible_to_owner_and_staff_not_visitor(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        thread, _ = _make_profile_thread(owner, content="<p>Hidden thread body</p>")
        Thread.objects.filter(pk=thread.pk).update(
            is_hidden=True, hidden_at=timezone.now(), hidden_by=owner
        )
        url = _profile_thread_url(owner, thread)

        assert _client_for(viewer).get(url).status_code == 404
        owner_response = _client_for(owner).get(url)
        assert owner_response.status_code == 200
        assert "Hidden thread body" in owner_response.content.decode()
        assert _client_for(staff).get(url).status_code == 200

    def test_hidden_post_excluded_for_visitors_visible_to_owner_and_staff(
        self,
    ) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        thread, _ = _make_profile_thread(owner, content="<p>Visible op</p>")
        hidden_reply = Post.objects.create(
            thread=thread, author=owner, content="<p>Hidden reply secret</p>"
        )
        Post.objects.filter(pk=hidden_reply.pk).update(is_hidden=True)
        Post.objects.create(thread=thread, author=owner, content="<p>Visible reply</p>")
        url = _profile_thread_url(owner, thread)

        visitor_content = _client_for(viewer).get(url).content.decode()
        assert "Visible op" in visitor_content
        assert "Visible reply" in visitor_content
        assert "Hidden reply secret" not in visitor_content
        owner_content = _client_for(owner).get(url).content.decode()
        assert "Hidden reply secret" in owner_content
        staff_content = _client_for(staff).get(url).content.decode()
        assert "Hidden reply secret" in staff_content

    def test_hidden_op_excluded_for_visitor(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, op = _make_profile_thread(owner, content="<p>Hidden op secret</p>")
        Post.objects.filter(pk=op.pk).update(is_hidden=True)
        url = _profile_thread_url(owner, thread)

        response = _client_for(viewer).get(url)

        assert response.status_code == 200
        content = response.content.decode()
        assert "Hidden op secret" not in content
        assert response.context["op"] is None
        assert response.context["reply_count"] == 0
        assert "Hidden op secret" in _client_for(owner).get(url).content.decode()


@pytest.mark.django_db
class TestProfileThreadReplies:
    def test_reply_allowed_when_owner_policy_permits_and_returns_htmx_partial(
        self,
    ) -> None:
        owner = _make_user("owner")
        author = _make_user("author")
        viewer = _make_user("viewer")
        _relate(viewer, owner, Tier.MUTUAL)
        thread, _ = _make_profile_thread(owner, author=author)
        url = _profile_thread_url(owner, thread)

        response = _client_for(viewer).post(
            url, {"content": "<p>Nice post</p>"}, HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        reply = Post.objects.get(thread=thread, author=viewer)
        assert reply.content == "<p>Nice post</p>"
        assert "forum/partials/reply_list.html" in [
            template.name for template in response.templates
        ]
        assert "forum/thread_detail.html" not in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert "<html" not in content
        assert "Nice post" in content
        assert '<span id="reply-count">1</span>' in content
        assert json.loads(response["HX-Trigger"]) == {"replyCreated": {"id": reply.pk}}

    @pytest.mark.parametrize(
        ("owner_choice", "tier"),
        [
            (PostChoice.KNOWN, Tier.KNOWN),
            (PostChoice.MUTUALS, Tier.MUTUAL),
            (PostChoice.TRUSTED, Tier.TRUSTED),
        ],
    )
    def test_reply_allowed_by_owner_policy_tiers(
        self, owner_choice: str, tier: Tier
    ) -> None:
        owner = _make_user("owner")
        author = _make_user("author")
        viewer = _make_user("viewer")
        _set_privacy(owner, who_can_post_on_profile=owner_choice)
        _relate(viewer, owner, tier)
        thread, _ = _make_profile_thread(owner, author=author)

        response = _client_for(viewer).post(
            _profile_thread_url(owner, thread), {"content": "<p>Allowed reply</p>"}
        )

        assert response.status_code == 200
        assert Post.objects.filter(
            thread=thread, author=viewer, content="<p>Allowed reply</p>"
        ).exists()

    @pytest.mark.parametrize(
        ("owner_choice", "tier"),
        [
            (PostChoice.NO_ONE, Tier.TRUSTED),
            (PostChoice.MUTUALS, None),
            (PostChoice.MUTUALS, Tier.KNOWN),
            (PostChoice.TRUSTED, Tier.MUTUAL),
        ],
    )
    def test_reply_denied_by_owner_policy_writes_nothing(
        self, owner_choice: str, tier: Tier | None
    ) -> None:
        owner = _make_user("owner")
        author = _make_user("author")
        viewer = _make_user("viewer")
        _set_privacy(owner, who_can_post_on_profile=owner_choice)
        if tier is not None:
            _relate(viewer, owner, tier)
        thread, _ = _make_profile_thread(owner, author=author)
        before = Post.objects.filter(thread=thread).count()

        response = _client_for(viewer).post(
            _profile_thread_url(owner, thread), {"content": "<p>Denied reply</p>"}
        )

        assert response.status_code == 403
        assert Post.objects.filter(thread=thread).count() == before
        assert not Post.objects.filter(content="<p>Denied reply</p>").exists()

    def test_denied_htmx_reply_returns_403_without_partial(self) -> None:
        owner = _make_user("owner")
        author = _make_user("author")
        viewer = _make_user("viewer")
        _set_privacy(owner, who_can_post_on_profile=PostChoice.MUTUALS)
        thread, _ = _make_profile_thread(owner, author=author)
        before = Post.objects.filter(thread=thread).count()

        response = _client_for(viewer).post(
            _profile_thread_url(owner, thread),
            {"content": "<p>Denied reply</p>"},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 403
        assert Post.objects.filter(thread=thread).count() == before

    def test_profile_owner_can_reply_even_when_space_post_is_owner_only(
        self,
    ) -> None:
        owner = _make_user("owner")
        author = _make_user("author")
        _set_privacy(owner, who_can_post_on_profile=PostChoice.NO_ONE)
        thread, _ = _make_profile_thread(owner, author=author)

        response = _client_for(owner).post(
            _profile_thread_url(owner, thread), {"content": "<p>Owner reply</p>"}
        )

        assert response.status_code == 200
        assert Post.objects.filter(
            thread=thread, author=owner, content="<p>Owner reply</p>"
        ).exists()

    def test_locked_thread_hides_reply_form_and_denies_post(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        thread, _ = _make_profile_thread(owner)
        Thread.objects.filter(pk=thread.pk).update(is_locked=True)
        url = _profile_thread_url(owner, thread)
        before = Post.objects.filter(thread=thread).count()

        get_response = _client_for(viewer).get(url)
        assert get_response.status_code == 200
        assert get_response.context["can_reply"] is False
        assert 'id="reply-form"' not in get_response.content.decode()

        post_response = _client_for(viewer).post(
            url, {"content": "<p>Locked reply</p>"}
        )
        assert post_response.status_code == 403
        assert Post.objects.filter(thread=thread).count() == before

    def test_profile_reply_logs_structured_ids_without_pii(self, caplog) -> None:
        owner = _make_user("owner")
        author = _make_user("author")
        viewer = _make_user("viewer")
        _relate(viewer, owner, Tier.MUTUAL)
        thread, _ = _make_profile_thread(owner, author=author)
        url = _profile_thread_url(owner, thread)

        with caplog.at_level(logging.INFO):
            response = _client_for(viewer).post(
                url,
                {"content": "<p>private reply body</p>"},
                HTTP_HX_REQUEST="true",
            )

        assert response.status_code == 200
        reply = Post.objects.get(thread=thread, author=viewer)
        records = [
            record
            for record in caplog.records
            if record.name == "forum.views"
            and record.getMessage() == "forum.profile_reply.created"
        ]
        assert len(records) == 1
        record = records[0]
        assert getattr(record, "actor_id", None) == viewer.pk
        assert getattr(record, "profile_owner_id", None) == owner.pk
        assert getattr(record, "thread_id", None) == thread.pk
        assert getattr(record, "reply_id", None) == reply.pk
        rendered = " ".join(
            str(value) for entry in caplog.records for value in vars(entry).values()
        )
        assert "private reply body" not in rendered
        assert "viewer@example.com" not in rendered


@pytest.mark.django_db
class TestCreateThreadLogging:
    def test_create_thread_logs_ids_without_raw_content(self, caplog) -> None:
        user = _make_user("poster")
        category = ForumCategory.objects.create(name="Tech", slug="tech")
        url = reverse("create_thread", args=[category.slug])

        with caplog.at_level(logging.INFO):
            response = _client_for(user).post(
                url,
                {
                    "title": "secret topic title",
                    "content": "<p>secret post body</p>",
                },
            )

        assert response.status_code == 200
        thread = Thread.objects.get()
        post = Post.objects.get(thread=thread)
        records = [
            record
            for record in caplog.records
            if record.name == "forum.views"
            and record.getMessage() == "forum.thread.created"
        ]
        assert len(records) == 1
        record = records[0]
        assert getattr(record, "actor_id", None) == user.pk
        assert getattr(record, "thread_id", None) == thread.pk
        assert getattr(record, "post_id", None) == post.pk
        rendered = " ".join(
            str(value) for entry in caplog.records for value in vars(entry).values()
        )
        assert "secret post body" not in rendered
        assert "secret topic title" not in rendered
        assert "poster@example.com" not in rendered
