"""Privacy and visibility enforcement tests for forum views and templates."""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.template.loader import render_to_string
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone
from forum.models import ForumCategory, Like, Post, Thread
from forum.tests.test_forum import FakeRedis
from forum.views import _can_view_thread
from graph.models import Block, Relationship, Status, Tier
from identity.models import UserPrivacySettings

User = get_user_model()
ReplyChoice = UserPrivacySettings.ReplyChoice
Vis = UserPrivacySettings.Visibility


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def fake_redis():
    return FakeRedis()


@pytest.fixture
def patched_redis(fake_redis):
    with (
        patch("forum.views._redis", fake_redis),
        patch("forum.templatetags.forum_likes._redis", fake_redis),
    ):
        yield fake_redis


@pytest.fixture
def category(db):
    return ForumCategory.objects.create(
        name="Technology", slug="technology", description="Tech talk"
    )


def _make_user(username: str, **extra: object) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
        **extra,
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


def _client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _set_privacy(user: User, **fields: object) -> None:
    UserPrivacySettings.objects.filter(user=user).update(**fields)
    user.refresh_from_db()


def _relate(viewer: User, owner: User, tier: Tier) -> Relationship:
    return Relationship.objects.create(
        from_user=owner,
        to_user=viewer,
        requested_by=owner,
        tier=tier,
        status=Status.ACTIVE,
        accepted_at=timezone.now(),
    )


def _block(blocker: User, blocked: User) -> Block:
    return Block.objects.create(blocker=blocker, blocked=blocked)


def _make_thread(
    author: User,
    category: ForumCategory,
    *,
    title: str = "Test thread",
    locked: bool = False,
) -> tuple[Thread, Post]:
    content_type = ContentType.objects.get_for_model(ForumCategory)
    thread = Thread.objects.create(
        title=title,
        author=author,
        is_locked=locked,
        content_type=content_type,
        object_id=category.pk,
    )
    op = Post.objects.create(thread=thread, author=author, content="<p>Original</p>")
    return thread, op


def _make_profile_thread(author: User, profile_owner: User) -> Thread:
    content_type = ContentType.objects.get_for_model(User)
    thread = Thread.objects.create(
        title="Profile thread",
        author=author,
        content_type=content_type,
        object_id=profile_owner.pk,
    )
    Post.objects.create(thread=thread, author=author, content="<p>Profile post</p>")
    return thread


def _snapshot(redis_client: FakeRedis) -> dict[str, set[str]]:
    return {key: set(values) for key, values in redis_client._data.items()}


def _thread_url(category: ForumCategory, thread: Thread) -> str:
    return reverse("thread_detail", args=[category.slug, thread.pk])


def _post_reply(
    client: Client,
    category: ForumCategory,
    thread: Thread,
    content: str = "<p>Reply</p>",
    **extra: object,
):
    return client.post(_thread_url(category, thread), {"content": content}, **extra)


@pytest.mark.django_db
class TestThreadVisibility:
    @pytest.fixture(autouse=True)
    def _mock_redis(self, patched_redis):
        yield patched_redis

    def test_self_can_view_thread(self, category):
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        response = _client_for(author).get(_thread_url(category, thread))
        assert response.status_code == 200
        assert response.context["can_reply"] is True

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_author", "author_blocks_viewer"]
    )
    def test_blocked_thread_detail_returns_404(self, category, direction):
        author = _make_user("author")
        viewer = _make_user("viewer")
        if direction == "viewer_blocks_author":
            _block(viewer, author)
        else:
            _block(author, viewer)
        thread, _ = _make_thread(author, category, title="Hidden thread")
        response = _client_for(viewer).get(_thread_url(category, thread))
        assert response.status_code == 404
        assert b"Hidden thread" not in response.content

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_author", "author_blocks_viewer"]
    )
    def test_blocked_thread_post_returns_404_without_creating_post(
        self, category, direction
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        if direction == "viewer_blocks_author":
            _block(viewer, author)
        else:
            _block(author, viewer)
        thread, _ = _make_thread(author, category)
        before = Post.objects.filter(thread=thread).count()
        response = _post_reply(
            _client_for(viewer), category, thread, content="<p>Sneaky reply</p>"
        )
        assert response.status_code == 404
        assert Post.objects.filter(thread=thread).count() == before
        assert not Post.objects.filter(content="<p>Sneaky reply</p>").exists()

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_author", "author_blocks_viewer"]
    )
    def test_blocked_authors_threads_excluded_from_category_listing(
        self, category, direction
    ):
        author = _make_user("author")
        allowed = _make_user("allowed")
        viewer = _make_user("viewer")
        if direction == "viewer_blocks_author":
            _block(viewer, author)
        else:
            _block(author, viewer)
        blocked_thread, _ = _make_thread(
            author, category, title="Blocked author thread"
        )
        allowed_thread, _ = _make_thread(
            allowed, category, title="Allowed author thread"
        )
        response = _client_for(viewer).get(
            reverse("forum_detail", args=[category.slug])
        )
        assert response.status_code == 200
        listed = list(response.context["threads"])
        assert blocked_thread not in listed
        assert allowed_thread in listed
        content = response.content.decode()
        assert "Blocked author thread" not in content
        assert "Allowed author thread" in content

    def test_forum_listing_author_links_to_profile_space(self, category):
        author = _make_user("author")
        thread, _ = _make_thread(author, category, title="Linked thread")
        response = _client_for(author).get(
            reverse("forum_detail", args=[category.slug])
        )

        assert response.status_code == 200
        content = response.content.decode()
        profile_url = reverse("profile", args=["author"])
        thread_url = reverse("thread_detail", args=[category.slug, thread.pk])
        assert f'href="{profile_url}"' in content
        assert ">author</a>" in content
        assert f'href="{thread_url}"' in content
        assert ">Linked thread</a>" in content

    def test_staff_override_sees_blocked_thread_and_listing(self, category):
        author = _make_user("author")
        staff = _make_user("staff", is_staff=True)
        _block(author, staff)
        thread, _ = _make_thread(author, category, title="Blocked author thread")
        client = _client_for(staff)
        detail = client.get(_thread_url(category, thread))
        assert detail.status_code == 200
        listing = client.get(reverse("forum_detail", args=[category.slug]))
        assert thread in list(listing.context["threads"])

    @pytest.mark.parametrize(
        ("visibility_field", "visibility", "tier", "expected"),
        [
            ("profile_visibility", Vis.PRIVATE, None, False),
            ("profile_visibility", Vis.MUTUALS, None, False),
            ("profile_visibility", Vis.MUTUALS, Tier.MUTUAL, True),
            ("profile_posts_visibility", Vis.MUTUALS, None, False),
            ("profile_posts_visibility", Vis.TRUSTED, Tier.MUTUAL, False),
            ("profile_posts_visibility", Vis.TRUSTED, Tier.TRUSTED, True),
            ("profile_posts_visibility", Vis.AUTHENTICATED, None, True),
        ],
    )
    def test_profile_space_thread_visibility_matrix(
        self, visibility_field, visibility, tier, expected
    ):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(owner, **{visibility_field: visibility})
        if tier is not None:
            _relate(viewer, owner, tier)
        thread = _make_profile_thread(owner, owner)
        assert _can_view_thread(viewer, thread) is expected

    @pytest.mark.parametrize("is_superuser", [False, True])
    def test_profile_space_thread_staff_override(self, is_superuser):
        owner = _make_user("owner")
        staff = _make_user(
            "staff", is_staff=not is_superuser, is_superuser=is_superuser
        )
        _set_privacy(
            owner,
            profile_visibility=Vis.PRIVATE,
            profile_posts_visibility=Vis.PRIVATE,
        )
        thread = _make_profile_thread(owner, owner)
        assert _can_view_thread(staff, thread) is True

    def test_profile_space_thread_self_allowed(self):
        owner = _make_user("owner")
        _set_privacy(
            owner,
            profile_visibility=Vis.PRIVATE,
            profile_posts_visibility=Vis.PRIVATE,
        )
        thread = _make_profile_thread(owner, owner)
        assert _can_view_thread(owner, thread) is True

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_author", "author_blocks_viewer"]
    )
    def test_profile_space_thread_hidden_when_blocked_with_author(self, direction):
        owner = _make_user("owner")
        author = _make_user("author")
        viewer = _make_user("viewer")
        if direction == "viewer_blocks_author":
            _block(viewer, author)
        else:
            _block(author, viewer)
        thread = _make_profile_thread(author, owner)
        assert _can_view_thread(viewer, thread) is False

    def test_profile_space_thread_not_exposed_via_forum_detail_url(self, category):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(
            owner,
            profile_visibility=Vis.PRIVATE,
            profile_posts_visibility=Vis.PRIVATE,
        )
        thread = _make_profile_thread(owner, owner)
        response = _client_for(viewer).get(_thread_url(category, thread))
        assert response.status_code == 404
        assert b"Profile thread" not in response.content


@pytest.mark.django_db
class TestReplyPermissions:
    @pytest.fixture(autouse=True)
    def _mock_redis(self, patched_redis):
        yield patched_redis

    def test_author_can_reply_to_own_thread(self, category):
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        response = _post_reply(_client_for(author), category, thread)
        assert response.status_code == 200
        assert Post.objects.filter(
            thread=thread, author=author, content="<p>Reply</p>"
        ).exists()

    def test_default_authenticated_non_mutual_can_reply(self, category):
        author = _make_user("author")
        viewer = _make_user("viewer")
        assert (
            author.privacy_settings.who_can_reply_to_my_threads
            == ReplyChoice.EVERYONE_AUTHENTICATED
        )
        thread, _ = _make_thread(author, category)
        response = _post_reply(_client_for(viewer), category, thread)
        assert response.status_code == 200
        assert Post.objects.filter(
            thread=thread, author=viewer, content="<p>Reply</p>"
        ).exists()

    @pytest.mark.parametrize("tier", [None, Tier.KNOWN])
    def test_mutuals_setting_denies_non_mutual_and_known(self, category, tier):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _set_privacy(author, who_can_reply_to_my_threads=ReplyChoice.MUTUALS)
        if tier is not None:
            _relate(viewer, author, tier)
        thread, _ = _make_thread(author, category)
        before = Post.objects.filter(thread=thread).count()
        response = _post_reply(_client_for(viewer), category, thread)
        assert response.status_code == 403
        assert Post.objects.filter(thread=thread).count() == before

    def test_mutuals_setting_allows_mutual(self, category):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _set_privacy(author, who_can_reply_to_my_threads=ReplyChoice.MUTUALS)
        _relate(viewer, author, Tier.MUTUAL)
        thread, _ = _make_thread(author, category)
        response = _post_reply(_client_for(viewer), category, thread)
        assert response.status_code == 200
        assert Post.objects.filter(
            thread=thread, author=viewer, content="<p>Reply</p>"
        ).exists()

    @pytest.mark.parametrize(
        ("tier", "expected_status"), [(Tier.MUTUAL, 403), (Tier.TRUSTED, 200)]
    )
    def test_trusted_setting_denies_mutual_and_allows_trusted(
        self, category, tier, expected_status
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _set_privacy(author, who_can_reply_to_my_threads=ReplyChoice.TRUSTED)
        _relate(viewer, author, tier)
        thread, _ = _make_thread(author, category)
        before = Post.objects.filter(thread=thread).count()
        response = _post_reply(_client_for(viewer), category, thread)
        assert response.status_code == expected_status
        if expected_status == 200:
            assert Post.objects.filter(
                thread=thread, author=viewer, content="<p>Reply</p>"
            ).exists()
        else:
            assert Post.objects.filter(thread=thread).count() == before

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_author", "author_blocks_viewer"]
    )
    def test_blocked_either_direction_denied_without_creating_post(
        self, category, direction
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        if direction == "viewer_blocks_author":
            _block(viewer, author)
        else:
            _block(author, viewer)
        thread, _ = _make_thread(author, category)
        before = Post.objects.filter(thread=thread).count()
        response = _post_reply(_client_for(viewer), category, thread)
        # Visibility hides blocked authors' threads before reply policy runs.
        assert response.status_code == 404
        assert Post.objects.filter(thread=thread).count() == before

    def test_locked_thread_denies_reply(self, category):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread, _ = _make_thread(author, category, locked=True)
        before = Post.objects.filter(thread=thread).count()
        response = _post_reply(_client_for(viewer), category, thread)
        assert response.status_code == 403
        assert Post.objects.filter(thread=thread).count() == before

    @pytest.mark.parametrize("flag", ["is_staff", "is_superuser"])
    def test_staff_and_superuser_can_reply(self, category, flag):
        author = _make_user("author")
        staff = _make_user("staff", **{flag: True})
        thread, _ = _make_thread(author, category)
        response = _post_reply(_client_for(staff), category, thread)
        assert response.status_code == 200
        assert Post.objects.filter(
            thread=thread, author=staff, content="<p>Reply</p>"
        ).exists()

    def test_anonymous_reply_redirects_to_login(self, category):
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        before = Post.objects.filter(thread=thread).count()
        response = _post_reply(Client(), category, thread)
        assert response.status_code == 302
        assert "/login" in response["Location"]
        assert Post.objects.filter(thread=thread).count() == before

    def test_denied_htmx_reply_returns_403_without_partial(self, category):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _set_privacy(author, who_can_reply_to_my_threads=ReplyChoice.MUTUALS)
        thread, _ = _make_thread(author, category)
        before = Post.objects.filter(thread=thread).count()
        response = _post_reply(
            _client_for(viewer), category, thread, HTTP_HX_REQUEST="true"
        )
        assert response.status_code == 403
        assert Post.objects.filter(thread=thread).count() == before


@pytest.mark.django_db
class TestLikePermissions:
    @pytest.fixture(autouse=True)
    def _mock_redis(self, patched_redis):
        yield patched_redis

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_author", "author_blocks_viewer"]
    )
    def test_blocked_like_returns_403_and_redis_unchanged(
        self, category, fake_redis, direction
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        if direction == "viewer_blocks_author":
            _block(viewer, author)
        else:
            _block(author, viewer)
        _, post = _make_thread(author, category)
        content_type = ContentType.objects.get_for_model(Post)
        like_key = f"likes:{content_type.pk}:{post.pk}"
        fake_redis.sadd(like_key, "999999")
        before = _snapshot(fake_redis)
        response = _client_for(viewer).post(
            reverse("toggle_like", args=[content_type.pk, post.pk])
        )
        assert response.status_code == 403
        assert _snapshot(fake_redis) == before
        assert not Like.objects.filter(
            user=viewer, content_type=content_type, object_id=post.pk
        ).exists()

    def test_allowed_like_succeeds(self, category, fake_redis):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _, post = _make_thread(author, category)
        content_type = ContentType.objects.get_for_model(Post)
        response = _client_for(viewer).post(
            reverse("toggle_like", args=[content_type.pk, post.pk])
        )
        assert response.status_code == 200
        like_key = f"likes:{content_type.pk}:{post.pk}"
        assert fake_redis.sismember(like_key, str(viewer.pk))
        assert 'fill="currentColor"' in response.content.decode()
        assert "text-[#b03060]" in response.content.decode()

    def test_self_like_succeeds(self, category, fake_redis):
        author = _make_user("author")
        _, post = _make_thread(author, category)
        content_type = ContentType.objects.get_for_model(Post)
        response = _client_for(author).post(
            reverse("toggle_like", args=[content_type.pk, post.pk])
        )
        assert response.status_code == 200
        like_key = f"likes:{content_type.pk}:{post.pk}"
        assert fake_redis.sismember(like_key, str(author.pk))

    @pytest.mark.parametrize("flag", ["is_staff", "is_superuser"])
    def test_staff_and_superuser_can_like_blocked_author(
        self, category, fake_redis, flag
    ):
        author = _make_user("author")
        staff = _make_user("staff", **{flag: True})
        _block(author, staff)
        _, post = _make_thread(author, category)
        content_type = ContentType.objects.get_for_model(Post)
        response = _client_for(staff).post(
            reverse("toggle_like", args=[content_type.pk, post.pk])
        )
        assert response.status_code == 200
        like_key = f"likes:{content_type.pk}:{post.pk}"
        assert fake_redis.sismember(like_key, str(staff.pk))

    def test_get_rejected_without_redis_change(self, category, fake_redis):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _, post = _make_thread(author, category)
        content_type = ContentType.objects.get_for_model(Post)
        before = _snapshot(fake_redis)
        response = _client_for(viewer).get(
            reverse("toggle_like", args=[content_type.pk, post.pk])
        )
        assert response.status_code == 405
        assert _snapshot(fake_redis) == before

    def test_invalid_targets_return_404_without_redis_change(
        self, category, fake_redis
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _, post = _make_thread(author, category)
        content_type = ContentType.objects.get_for_model(Post)
        client = _client_for(viewer)
        before = _snapshot(fake_redis)
        assert (
            client.post(reverse("toggle_like", args=[99999, post.pk])).status_code
            == 404
        )
        assert (
            client.post(
                reverse("toggle_like", args=[content_type.pk, 99999])
            ).status_code
            == 404
        )
        assert _snapshot(fake_redis) == before


@pytest.mark.django_db
class TestTemplateGating:
    @pytest.fixture(autouse=True)
    def _mock_redis(self, patched_redis):
        yield patched_redis

    def _thread_with_replies(self, category, viewer):
        author = _make_user("author")
        allowed_replier = _make_user("allowed_replier")
        blocked_replier = _make_user("blocked_replier")
        _block(viewer, blocked_replier)
        thread, op = _make_thread(author, category)
        allowed_reply = Post.objects.create(
            thread=thread, author=allowed_replier, content="<p>Allowed reply</p>"
        )
        blocked_reply = Post.objects.create(
            thread=thread, author=blocked_replier, content="<p>Blocked reply</p>"
        )
        return thread, op, allowed_reply, blocked_reply

    def test_reply_form_hidden_when_not_allowed(self, category):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _set_privacy(author, who_can_reply_to_my_threads=ReplyChoice.MUTUALS)
        thread, _ = _make_thread(author, category)
        response = _client_for(viewer).get(_thread_url(category, thread))
        assert response.status_code == 200
        assert response.context["can_reply"] is False
        content = response.content.decode()
        assert 'id="reply-form"' not in content
        assert "Post a Reply" not in content

    def test_reply_form_shown_when_allowed(self, category):
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        response = _client_for(author).get(_thread_url(category, thread))
        assert response.status_code == 200
        assert response.context["can_reply"] is True
        assert 'id="reply-form"' in response.content.decode()

    def test_post_cards_gate_like_and_report_per_object(self, category):
        viewer = _make_user("viewer")
        thread, op, allowed_reply, blocked_reply = self._thread_with_replies(
            category, viewer
        )
        response = _client_for(viewer).get(_thread_url(category, thread))
        assert response.status_code == 200
        rendered_op = response.context["op"]
        replies = {reply.pk: reply for reply in response.context["replies"]}
        rendered_allowed = replies[allowed_reply.pk]
        rendered_blocked = replies[blocked_reply.pk]
        assert rendered_op.can_like is True
        assert rendered_op.can_report is True
        assert rendered_allowed.can_like is True
        assert rendered_allowed.can_report is True
        assert rendered_blocked.can_like is False
        assert rendered_blocked.can_report is False
        assert response.context["thread"].can_like is True
        content = response.content.decode()
        content_type = ContentType.objects.get_for_model(Post)
        assert reverse("toggle_like", args=[content_type.pk, op.pk]) in content
        assert (
            reverse("toggle_like", args=[content_type.pk, allowed_reply.pk]) in content
        )
        assert (
            reverse("toggle_like", args=[content_type.pk, blocked_reply.pk])
            not in content
        )
        # op and the allowed reply are reportable; the blocked reply is not.
        assert content.count("Report</button>") == 2

    def test_report_hidden_for_self_authored_posts(self, category):
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        response = _client_for(author).get(_thread_url(category, thread))
        assert response.status_code == 200
        rendered_op = response.context["op"]
        assert rendered_op.can_like is True
        assert rendered_op.can_report is False
        content = response.content.decode()
        assert "Report</button>" not in content
        content_type = ContentType.objects.get_for_model(Post)
        assert reverse("toggle_like", args=[content_type.pk, rendered_op.pk]) in content

    def test_render_annotations_do_not_emit_denial_telemetry(self, category, caplog):
        viewer = _make_user("viewer")
        thread, op, allowed_reply, blocked_reply = self._thread_with_replies(
            category, viewer
        )
        _set_privacy(thread.author, who_can_reply_to_my_threads=ReplyChoice.MUTUALS)

        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            response = _client_for(viewer).get(_thread_url(category, thread))

        assert response.status_code == 200
        assert response.context["can_reply"] is False
        replies = {reply.pk: reply for reply in response.context["replies"]}
        assert replies[blocked_reply.pk].can_like is False
        assert replies[allowed_reply.pk].can_like is True
        assert [
            record for record in caplog.records if record.name == "graph.permissions"
        ] == []
        for key in (
            "permissions:denied:blocked",
            "permissions:denied:tier_insufficient",
            "permissions:denied:reply_to_thread:tier_insufficient",
        ):
            assert cache.get(key) is None

    def test_unannotated_post_card_hides_like_and_report_actions(self, category):
        author = _make_user("author")
        _, post = _make_thread(author, category)
        content_type = ContentType.objects.get_for_model(Post)
        like_url = reverse("toggle_like", args=[content_type.pk, post.pk])
        request = RequestFactory().get("/")
        request.user = author

        html = render_to_string(
            "forum/partials/post_card.html",
            {"post": post, "is_op": False, "request": request},
        )

        assert like_url not in html
        assert "Report</button>" not in html

        post.can_like = True
        post.can_report = True
        annotated_html = render_to_string(
            "forum/partials/post_card.html",
            {"post": post, "is_op": False, "request": request},
        )
        assert like_url in annotated_html
        assert "Report</button>" in annotated_html

    def test_htmx_reply_partial_respects_flags(self, category):
        viewer = _make_user("viewer")
        thread, _op, allowed_reply, blocked_reply = self._thread_with_replies(
            category, viewer
        )
        response = _client_for(viewer).get(
            _thread_url(category, thread), {"order": "asc"}, HTTP_HX_REQUEST="true"
        )
        assert response.status_code == 200
        assert "forum/partials/reply_list.html" in [
            template.name for template in response.templates
        ]
        assert "forum/thread_detail.html" not in [
            template.name for template in response.templates
        ]
        replies = {reply.pk: reply for reply in response.context["replies"]}
        assert replies[allowed_reply.pk].can_like is True
        assert replies[allowed_reply.pk].can_report is True
        assert replies[blocked_reply.pk].can_like is False
        assert replies[blocked_reply.pk].can_report is False
        content = response.content.decode()
        content_type = ContentType.objects.get_for_model(Post)
        assert (
            reverse("toggle_like", args=[content_type.pk, allowed_reply.pk]) in content
        )
        assert (
            reverse("toggle_like", args=[content_type.pk, blocked_reply.pk])
            not in content
        )
        assert content.count("Report</button>") == 1

    def test_empty_replies_prompt_hidden_when_cannot_reply(self, category):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _set_privacy(author, who_can_reply_to_my_threads=ReplyChoice.MUTUALS)
        thread, _ = _make_thread(author, category)
        response = _client_for(viewer).get(_thread_url(category, thread))
        content = response.content.decode()
        assert "No replies yet." in content
        assert "Be the first to reply!" not in content

    def test_empty_replies_prompt_shown_when_can_reply(self, category):
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        response = _client_for(author).get(_thread_url(category, thread))
        assert "Be the first to reply!" in response.content.decode()


@pytest.mark.django_db
class TestDirectPostBypass:
    @pytest.fixture(autouse=True)
    def _mock_redis(self, patched_redis):
        yield patched_redis

    def test_direct_reply_post_to_restricted_thread_changes_nothing(self, category):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _set_privacy(author, who_can_reply_to_my_threads=ReplyChoice.MUTUALS)
        thread, _ = _make_thread(author, category)
        before = Post.objects.filter(thread=thread).count()
        response = _post_reply(
            _client_for(viewer), category, thread, content="<p>Bypass attempt</p>"
        )
        assert response.status_code == 403
        assert Post.objects.filter(thread=thread).count() == before
        assert not Post.objects.filter(content="<p>Bypass attempt</p>").exists()

    def test_direct_reply_post_to_hidden_thread_changes_nothing(self, category):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _block(author, viewer)
        thread, _ = _make_thread(author, category)
        before = Post.objects.filter(thread=thread).count()
        response = _post_reply(
            _client_for(viewer), category, thread, content="<p>Bypass attempt</p>"
        )
        assert response.status_code == 404
        assert Post.objects.filter(thread=thread).count() == before
        assert not Post.objects.filter(content="<p>Bypass attempt</p>").exists()

    def test_direct_like_post_on_blocked_target_changes_nothing(
        self, category, fake_redis
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _block(viewer, author)
        _, post = _make_thread(author, category)
        content_type = ContentType.objects.get_for_model(Post)
        before = _snapshot(fake_redis)
        response = _client_for(viewer).post(
            reverse("toggle_like", args=[content_type.pk, post.pk])
        )
        assert response.status_code == 403
        assert _snapshot(fake_redis) == before
        assert not Like.objects.filter(user=viewer).exists()
