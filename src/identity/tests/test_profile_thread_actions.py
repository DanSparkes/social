from __future__ import annotations

import logging
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from forum.tests.test_forum import FakeRedis
from graph.models import Block
from graph.permissions import can_manage_profile_thread
from graph.services import is_blocked
from identity.models import UserPrivacySettings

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


def _make_profile_thread(
    owner: Any, *, author: Any | None = None, title: str = "Profile post"
) -> Thread:
    content_type = ContentType.objects.get_for_model(User)
    thread = Thread.objects.create(
        title=title,
        author=author or owner,
        content_type=content_type,
        object_id=owner.pk,
    )
    Post.objects.create(thread=thread, author=thread.author, content="<p>Body</p>")
    return thread


def _action_url(thread: Thread, action: str) -> str:
    return reverse(
        "profile_thread_action", kwargs={"thread_pk": thread.pk, "action": action}
    )


@pytest.mark.django_db
class TestProfileThreadActions:
    @pytest.mark.parametrize(
        ("action", "field", "value"),
        [
            ("pin", "is_pinned", True),
            ("unpin", "is_pinned", False),
            ("hide", "is_hidden", True),
            ("unhide", "is_hidden", False),
            ("lock", "is_locked", True),
            ("unlock", "is_locked", False),
        ],
    )
    def test_owner_can_perform_action(
        self, action: str, field: str, value: bool
    ) -> None:
        owner = _make_user("owner")
        thread = _make_profile_thread(owner)
        if action == "unpin":
            thread.is_pinned = True
            thread.pinned_at = timezone.now()
        if action == "unhide":
            thread.is_hidden = True
            thread.hidden_at = timezone.now()
            thread.hidden_by = owner
        if action == "unlock":
            thread.is_locked = True
        thread.save()

        response = _client_for(owner).post(_action_url(thread, action))

        assert response.status_code == 302
        assert response["Location"] == _profile_url(owner)
        thread.refresh_from_db()
        assert getattr(thread, field) is value
        if action == "pin":
            assert thread.pinned_at is not None
        if action == "unpin":
            assert thread.pinned_at is None
        if action == "hide":
            assert thread.hidden_by_id == owner.pk
            assert thread.hidden_at is not None
        if action == "unhide":
            assert thread.hidden_by_id is None
            assert thread.hidden_at is None

    @pytest.mark.parametrize(
        "action", ["pin", "unpin", "hide", "unhide", "lock", "unlock"]
    )
    def test_staff_can_perform_action(self, action: str) -> None:
        owner = _make_user("owner")
        staff = _make_user("staff", is_staff=True)
        thread = _make_profile_thread(owner)

        response = _client_for(staff).post(_action_url(thread, action))

        assert response.status_code == 302
        assert response["Location"] == _profile_url(owner)

    @pytest.mark.parametrize(
        "action", ["pin", "unpin", "hide", "unhide", "lock", "unlock"]
    )
    def test_other_user_cannot_manage_thread(self, action: str) -> None:
        owner = _make_user("owner")
        other = _make_user("other")
        thread = _make_profile_thread(owner)
        before = (
            thread.is_pinned,
            thread.is_hidden,
            thread.is_locked,
            thread.pinned_at,
            thread.hidden_at,
            thread.hidden_by_id,
        )

        response = _client_for(other).post(_action_url(thread, action))

        assert response.status_code == 404
        thread.refresh_from_db()
        assert (
            thread.is_pinned,
            thread.is_hidden,
            thread.is_locked,
            thread.pinned_at,
            thread.hidden_at,
            thread.hidden_by_id,
        ) == before

    def test_forum_category_thread_is_not_found_even_when_permission_allows(
        self,
    ) -> None:
        owner = _make_user("owner")
        category = ForumCategory.objects.create(
            name="Forum", slug="forum", description="desc"
        )
        thread = Thread.objects.create(
            title="Forum thread",
            author=owner,
            content_type=ContentType.objects.get_for_model(ForumCategory),
            object_id=category.pk,
        )
        Post.objects.create(thread=thread, author=owner, content="<p>Body</p>")

        with patch(
            "identity.views.can_manage_profile_thread", return_value=True
        ) as can_manage:
            response = _client_for(owner).post(_action_url(thread, "pin"))

        assert response.status_code == 404
        can_manage.assert_not_called()
        thread.refresh_from_db()
        assert thread.is_pinned is False

    def test_anonymous_cannot_manage_thread(self) -> None:
        owner = _make_user("owner")
        thread = _make_profile_thread(owner)

        response = Client().post(_action_url(thread, "pin"))

        assert response.status_code in {302, 404}
        thread.refresh_from_db()
        assert thread.is_pinned is False

    def test_invalid_action_returns_400(self) -> None:
        owner = _make_user("owner")
        thread = _make_profile_thread(owner)

        response = _client_for(owner).post(_action_url(thread, "nope"))

        assert response.status_code == 400
        thread.refresh_from_db()
        assert thread.is_pinned is False

    def test_invalid_action_logs_rejection(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        owner = _make_user("owner")
        thread = _make_profile_thread(owner)

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = _client_for(owner).post(_action_url(thread, "nope"))

        assert response.status_code == 400
        assert any(
            record.message == "identity.profile_thread.invalid_action"
            and getattr(record, "user_id", None) == owner.pk
            and getattr(record, "thread_id", None) == thread.pk
            and getattr(record, "action", None) == "nope"
            for record in caplog.records
        )

    def test_action_locks_row_and_preserves_concurrent_changes(self) -> None:
        owner = _make_user("owner")
        thread = _make_profile_thread(owner)

        def concurrent_update(
            viewer: Any, target_thread: Any, *, audit: bool = True
        ) -> bool:
            Thread.objects.filter(pk=target_thread.pk).update(is_locked=True)
            return can_manage_profile_thread(viewer, target_thread, audit=audit)

        with (
            CaptureQueriesContext(connection) as queries,
            patch(
                "identity.views.can_manage_profile_thread",
                side_effect=concurrent_update,
            ),
        ):
            response = _client_for(owner).post(_action_url(thread, "pin"))

        assert response.status_code == 302
        assert any("FOR UPDATE" in query["sql"] for query in queries.captured_queries)
        thread.refresh_from_db()
        assert thread.is_pinned is True
        assert thread.pinned_at is not None
        assert thread.is_locked is True

    def test_get_not_allowed(self) -> None:
        owner = _make_user("owner")
        thread = _make_profile_thread(owner)

        response = _client_for(owner).get(_action_url(thread, "pin"))

        assert response.status_code == 405

    def test_htmx_returns_204_with_refresh(self) -> None:
        owner = _make_user("owner")
        thread = _make_profile_thread(owner)

        response = _client_for(owner).post(
            _action_url(thread, "lock"), HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 204
        assert response["HX-Refresh"] == "true"
        thread.refresh_from_db()
        assert thread.is_locked is True

    def test_delete_action_is_not_supported(self) -> None:
        owner = _make_user("owner")
        thread = _make_profile_thread(owner)

        response = _client_for(owner).post(_action_url(thread, "delete"))

        assert response.status_code == 400
        thread.refresh_from_db()
        assert thread.is_hidden is False


@pytest.mark.django_db
class TestProfileViewThreadContext:
    def test_profile_view_splits_pinned_and_unpinned_threads(self) -> None:
        owner = _make_user("owner")
        older = _make_profile_thread(owner, title="older")
        pinned = _make_profile_thread(owner, title="pinned")
        newer = _make_profile_thread(owner, title="newer")
        Thread.objects.filter(pk=pinned.pk).update(
            is_pinned=True, pinned_at=timezone.now()
        )
        Thread.objects.filter(pk=older.pk).update(
            created_at=timezone.now() - timezone.timedelta(days=2)
        )
        Thread.objects.filter(pk=newer.pk).update(created_at=timezone.now())

        client = _client_for(_make_user("viewer"))
        response = client.get(_profile_url(owner))

        assert response.status_code == 200
        assert "pinned_threads" in response.context
        assert "threads" in response.context
        pinned_threads = list(response.context["pinned_threads"])
        threads = list(response.context["threads"])
        assert [thread.pk for thread in pinned_threads] == [pinned.pk]
        assert [thread.pk for thread in threads] == [newer.pk, older.pk]

    def test_profile_view_excludes_hidden_threads_for_viewers(self) -> None:
        owner = _make_user("owner")
        visible = _make_profile_thread(owner, title="visible")
        hidden = _make_profile_thread(owner, title="hidden")
        Thread.objects.filter(pk=hidden.pk).update(
            is_hidden=True, hidden_at=timezone.now(), hidden_by=owner
        )

        client = _client_for(_make_user("viewer"))
        response = client.get(_profile_url(owner))

        thread_ids = {t.pk for t in response.context["threads"]} | {
            t.pk for t in response.context["pinned_threads"]
        }
        assert visible.pk in thread_ids
        assert hidden.pk not in thread_ids

    @pytest.mark.parametrize("blocker_is_viewer", [True, False])
    def test_profile_view_excludes_threads_from_blocked_authors(
        self, blocker_is_viewer: bool
    ) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        blocked = _make_user("blocked")
        allowed = _make_user("allowed")
        first_blocked = _make_profile_thread(owner, author=blocked, title="first")
        second_blocked = _make_profile_thread(owner, author=blocked, title="second")
        allowed_thread = _make_profile_thread(owner, author=allowed, title="allowed")
        Block.objects.create(
            blocker=viewer if blocker_is_viewer else blocked,
            blocked=blocked if blocker_is_viewer else viewer,
        )

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        thread_ids = {thread.pk for thread in response.context["threads"]} | {
            thread.pk for thread in response.context["pinned_threads"]
        }
        assert thread_ids == {allowed_thread.pk}
        assert first_blocked.pk not in thread_ids
        assert second_blocked.pk not in thread_ids

    def test_profile_view_checks_blocks_once_per_distinct_author(self) -> None:
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        blocked = _make_user("blocked")
        allowed = _make_user("allowed")
        for index in range(3):
            _make_profile_thread(owner, author=blocked, title=f"blocked-{index}")
            _make_profile_thread(owner, author=allowed, title=f"allowed-{index}")
        Block.objects.create(blocker=viewer, blocked=blocked)

        with patch("identity.views.is_blocked", wraps=is_blocked) as block_check:
            response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        checked_author_ids = {call.args[1].pk for call in block_check.call_args_list}
        assert checked_author_ids == {blocked.pk, allowed.pk}
        assert block_check.call_count == 2

    def test_profile_view_owner_sees_hidden_threads_with_manage_map(self) -> None:
        owner = _make_user("owner")
        hidden = _make_profile_thread(owner, title="hidden")
        Thread.objects.filter(pk=hidden.pk).update(
            is_hidden=True, hidden_at=timezone.now(), hidden_by=owner
        )

        response = _client_for(owner).get(_profile_url(owner))

        all_threads = list(response.context["threads"]) + list(
            response.context["pinned_threads"]
        )
        assert hidden.pk in {thread.pk for thread in all_threads}
        can_manage = response.context["can_manage_threads"]
        assert can_manage[hidden.pk] is True

    def test_profile_view_non_owner_cannot_manage(self) -> None:
        owner = _make_user("owner")
        thread = _make_profile_thread(owner)
        viewer = _make_user("viewer")

        response = _client_for(viewer).get(_profile_url(owner))

        can_manage = response.context["can_manage_threads"]
        assert can_manage[thread.pk] is False

    def test_profile_view_resolves_mentions_once_for_all_posts(self) -> None:
        from forum.content import _users_by_name

        owner = _make_user("owner")
        alice = _make_user("alice")
        bob = _make_user("bob")
        UserPrivacySettings.objects.filter(user__in=[alice, bob]).update(
            who_can_mention_me=UserPrivacySettings.MentionChoice.EVERYONE_AUTHENTICATED
        )
        first = _make_profile_thread(owner, title="first")
        second = _make_profile_thread(owner, title="second")
        first.forum_posts.update(content="hi @alice")
        second.forum_posts.update(content="hey @bob")

        with patch("forum.content._users_by_name", wraps=_users_by_name) as resolver:
            response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        assert resolver.call_count == 1
        content = response.content.decode()
        assert '<a class="mention" href="/u/alice/">@alice</a>' in content
        assert '<a class="mention" href="/u/bob/">@bob</a>' in content

    def test_profile_view_excludes_hidden_posts_for_viewer(self) -> None:
        owner = _make_user("owner")
        _make_profile_thread(owner, title="visible")
        hidden = _make_profile_thread(owner, title="hidden")
        hidden.forum_posts.update(content="<p>secret body</p>", is_hidden=True)
        viewer = _make_user("viewer")

        response = _client_for(viewer).get(_profile_url(owner))

        content = response.content.decode()
        assert "secret body" not in content
        assert "<p>Body</p>" in content

    @pytest.mark.parametrize("viewer_kind", ["owner", "staff"])
    def test_profile_view_shows_hidden_posts_to_owner_and_staff(
        self, viewer_kind: str
    ) -> None:
        owner = _make_user("owner")
        hidden = _make_profile_thread(owner, title="hidden")
        hidden.forum_posts.update(content="<p>secret body</p>", is_hidden=True)
        viewer = owner if viewer_kind == "owner" else _make_user("staff", is_staff=True)

        response = _client_for(viewer).get(_profile_url(owner))

        assert "secret body" in response.content.decode()


@pytest.mark.django_db
class TestMentionNotificationHook:
    def test_create_reply_triggers_mentions(self) -> None:
        owner = _make_user("owner")
        _make_user("alice")
        thread = _make_profile_thread(owner)
        from forum.utils import create_reply

        with patch("forum.content.notify_mentions") as notify_mentions:
            notify_mentions.return_value = []
            post = create_reply(thread, owner, "hello @alice")

        notify_mentions.assert_called_once_with(
            actor=owner,
            content="hello @alice",
            target=post,
            viewer=owner,
        )
        assert post.pk is not None

    def test_create_thread_for_parent_triggers_mentions(self) -> None:
        owner = _make_user("owner")
        _make_user("alice")
        content_type = ContentType.objects.get_for_model(User)
        from forum.utils import create_thread_for_parent

        with patch("forum.content.notify_mentions") as notify_mentions:
            notify_mentions.return_value = []
            _thread, post = create_thread_for_parent(
                owner,
                content_type,
                owner.pk,
                "title",
                "hello @alice",
            )

        notify_mentions.assert_called_once_with(
            actor=owner,
            content="hello @alice",
            target=post,
            viewer=owner,
        )
