from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.utils import timezone
from forum.models import Post, Thread
from graph import permissions
from graph.models import Block, Relationship, Status, Tier
from identity.models import UserPrivacySettings

User = get_user_model()
Vis = UserPrivacySettings.Visibility
PostChoice = UserPrivacySettings.PostOnProfile
ReplyChoice = UserPrivacySettings.ReplyChoice
MentionChoice = UserPrivacySettings.MentionChoice


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _make_user(username: str, **extra: Any) -> Any:
    return User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
        **extra,
    )


def _set_privacy(user: Any, **fields: Any) -> None:
    UserPrivacySettings.objects.filter(user=user).update(**fields)
    user.refresh_from_db()


def _delete_privacy(user: Any) -> None:
    UserPrivacySettings.objects.filter(user=user).delete()
    user.refresh_from_db()


def _relate(
    viewer: Any, owner: Any, tier: Tier, *, from_owner: bool = True
) -> Relationship:
    from_user, to_user = (owner, viewer) if from_owner else (viewer, owner)
    return Relationship.objects.create(
        from_user=from_user,
        to_user=to_user,
        requested_by=from_user,
        tier=tier,
        status=Status.ACTIVE,
        accepted_at=timezone.now(),
    )


def _block(blocker: Any, blocked: Any) -> Block:
    return Block.objects.create(blocker=blocker, blocked=blocked)


def _make_thread(
    author: Any,
    *,
    profile_owner: Any = None,
    locked: bool = False,
) -> Thread:
    target = profile_owner if profile_owner is not None else author
    return Thread.objects.create(
        title="Permission test thread",
        author=author,
        is_locked=locked,
        content_type=ContentType.objects.get_for_model(User),
        object_id=target.pk,
    )


def _make_post(thread: Thread, author: Any) -> Post:
    return Post.objects.create(thread=thread, author=author, content="hello")


def _reply_thread(
    author: Any,
    *,
    choice: str = ReplyChoice.EVERYONE_AUTHENTICATED,
    locked: bool = False,
    profile_owner: Any = None,
) -> Thread:
    _set_privacy(author, who_can_reply_to_my_threads=choice)
    return _make_thread(author, profile_owner=profile_owner, locked=locked)


def _records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == "graph.permissions"]


def _extra(record: logging.LogRecord, key: str) -> Any:
    return vars(record).get(key)


@pytest.mark.django_db
class TestCanViewProfile:
    @pytest.mark.parametrize(
        ("visibility", "tier", "expected"),
        [
            (Vis.PUBLIC, None, True),
            (Vis.PUBLIC, Tier.KNOWN, True),
            (Vis.AUTHENTICATED, None, True),
            (Vis.AUTHENTICATED, Tier.KNOWN, True),
            (Vis.MUTUALS, None, False),
            (Vis.MUTUALS, Tier.KNOWN, False),
            (Vis.MUTUALS, Tier.MUTUAL, True),
            (Vis.MUTUALS, Tier.TRUSTED, True),
            (Vis.TRUSTED, None, False),
            (Vis.TRUSTED, Tier.KNOWN, False),
            (Vis.TRUSTED, Tier.MUTUAL, False),
            (Vis.TRUSTED, Tier.TRUSTED, True),
            (Vis.PRIVATE, None, False),
            (Vis.PRIVATE, Tier.TRUSTED, False),
        ],
    )
    def test_authenticated_visibility_matrix(self, visibility, tier, expected):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(owner, profile_visibility=visibility)
        if tier is not None:
            _relate(viewer, owner, tier)
        assert permissions.can_view_profile(viewer, owner) is expected  # nosec B101

    @pytest.mark.parametrize(
        ("visibility", "expected"),
        [
            (Vis.PUBLIC, True),
            (Vis.AUTHENTICATED, False),
            (Vis.MUTUALS, False),
            (Vis.TRUSTED, False),
            (Vis.PRIVATE, False),
        ],
    )
    def test_anonymous_only_public(self, visibility, expected):
        owner = _make_user("owner")
        _set_privacy(owner, profile_visibility=visibility)
        assert (
            permissions.can_view_profile(AnonymousUser(), owner) is expected
        )  # nosec B101

    @pytest.mark.parametrize("viewer", [None, AnonymousUser()])
    def test_none_and_anonymous_viewer_behave_alike(self, viewer):
        owner = _make_user("owner")
        _set_privacy(owner, profile_visibility=Vis.PUBLIC)
        assert permissions.can_view_profile(viewer, owner) is True  # nosec B101
        _set_privacy(owner, profile_visibility=Vis.AUTHENTICATED)
        assert permissions.can_view_profile(viewer, owner) is False  # nosec B101

    @pytest.mark.parametrize("visibility", list(Vis.values))
    def test_self_allowed_for_every_visibility(self, visibility):
        owner = _make_user("owner")
        _set_privacy(owner, profile_visibility=visibility)
        assert permissions.can_view_profile(owner, owner) is True  # nosec B101

    def test_missing_settings_denies_members_but_not_self_or_staff(self, caplog):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        _delete_privacy(owner)
        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            assert permissions.can_view_profile(viewer, owner) is False  # nosec B101
        assert permissions.can_view_profile(owner, owner) is True  # nosec B101
        assert permissions.can_view_profile(staff, owner) is True  # nosec B101
        assert any(  # nosec B101
            _extra(record, "reason_code") == "settings_missing"
            for record in _records(caplog)
        )

    @pytest.mark.parametrize("from_owner", [True, False])
    def test_trusted_visibility_is_direction_agnostic(self, from_owner):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(owner, profile_visibility=Vis.TRUSTED)
        _relate(viewer, owner, Tier.TRUSTED, from_owner=from_owner)
        assert permissions.can_view_profile(viewer, owner) is True  # nosec B101


@pytest.mark.django_db
class TestCanViewProfilePosts:
    @pytest.mark.parametrize(
        ("profile_visibility", "posts_visibility", "expected"),
        [
            (Vis.PUBLIC, Vis.PUBLIC, True),
            (Vis.PUBLIC, Vis.AUTHENTICATED, False),
            (Vis.AUTHENTICATED, Vis.PUBLIC, False),
            (Vis.MUTUALS, Vis.PUBLIC, False),
            (Vis.PRIVATE, Vis.PUBLIC, False),
            (Vis.PUBLIC, Vis.MUTUALS, False),
            (Vis.PUBLIC, Vis.TRUSTED, False),
        ],
    )
    def test_anonymous_requires_both_public(
        self, profile_visibility, posts_visibility, expected
    ):
        owner = _make_user("owner")
        _set_privacy(
            owner,
            profile_visibility=profile_visibility,
            profile_posts_visibility=posts_visibility,
        )
        assert (
            permissions.can_view_profile_posts(AnonymousUser(), owner) is expected
        )  # nosec B101

    @pytest.mark.parametrize(
        ("posts_visibility", "tier", "expected"),
        [
            (Vis.PUBLIC, None, True),
            (Vis.AUTHENTICATED, None, True),
            (Vis.MUTUALS, None, False),
            (Vis.MUTUALS, Tier.KNOWN, False),
            (Vis.MUTUALS, Tier.MUTUAL, True),
            (Vis.MUTUALS, Tier.TRUSTED, True),
            (Vis.TRUSTED, Tier.MUTUAL, False),
            (Vis.TRUSTED, Tier.TRUSTED, True),
            (Vis.PRIVATE, Tier.TRUSTED, False),
        ],
    )
    def test_authenticated_posts_visibility_matrix(
        self, posts_visibility, tier, expected
    ):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=posts_visibility,
        )
        if tier is not None:
            _relate(viewer, owner, tier)
        assert (
            permissions.can_view_profile_posts(viewer, owner) is expected
        )  # nosec B101

    @pytest.mark.parametrize(
        ("profile_visibility", "tier", "expected"),
        [
            (Vis.MUTUALS, Tier.KNOWN, False),
            (Vis.MUTUALS, Tier.MUTUAL, True),
            (Vis.TRUSTED, Tier.MUTUAL, False),
            (Vis.TRUSTED, Tier.TRUSTED, True),
            (Vis.PRIVATE, Tier.TRUSTED, False),
        ],
    )
    def test_profile_visibility_is_required_for_posts(
        self, profile_visibility, tier, expected
    ):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(
            owner,
            profile_visibility=profile_visibility,
            profile_posts_visibility=Vis.PUBLIC,
        )
        _relate(viewer, owner, tier)
        assert (
            permissions.can_view_profile_posts(viewer, owner) is expected
        )  # nosec B101

    def test_self_allowed_even_when_private_and_missing_settings(self):
        owner = _make_user("owner")
        _set_privacy(
            owner,
            profile_visibility=Vis.PRIVATE,
            profile_posts_visibility=Vis.PRIVATE,
        )
        assert permissions.can_view_profile_posts(owner, owner) is True  # nosec B101
        _delete_privacy(owner)
        assert permissions.can_view_profile_posts(owner, owner) is True  # nosec B101

    def test_missing_settings_denies_non_self(self):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _delete_privacy(owner)
        assert permissions.can_view_profile_posts(viewer, owner) is False  # nosec B101

    @pytest.mark.parametrize("from_owner", [True, False])
    def test_trusted_posts_direction_agnostic(self, from_owner):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=Vis.TRUSTED,
        )
        _relate(viewer, owner, Tier.TRUSTED, from_owner=from_owner)
        assert permissions.can_view_profile_posts(viewer, owner) is True  # nosec B101


@pytest.mark.django_db
class TestCanPostOnProfile:
    @pytest.mark.parametrize(
        ("choice", "tier", "expected"),
        [
            (PostChoice.KNOWN, None, False),
            (PostChoice.KNOWN, Tier.KNOWN, True),
            (PostChoice.KNOWN, Tier.MUTUAL, True),
            (PostChoice.KNOWN, Tier.TRUSTED, True),
            (PostChoice.MUTUALS, None, False),
            (PostChoice.MUTUALS, Tier.KNOWN, False),
            (PostChoice.MUTUALS, Tier.MUTUAL, True),
            (PostChoice.MUTUALS, Tier.TRUSTED, True),
            (PostChoice.TRUSTED, None, False),
            (PostChoice.TRUSTED, Tier.KNOWN, False),
            (PostChoice.TRUSTED, Tier.MUTUAL, False),
            (PostChoice.TRUSTED, Tier.TRUSTED, True),
            (PostChoice.NO_ONE, None, False),
            (PostChoice.NO_ONE, Tier.KNOWN, False),
            (PostChoice.NO_ONE, Tier.MUTUAL, False),
            (PostChoice.NO_ONE, Tier.TRUSTED, False),
        ],
    )
    def test_post_on_profile_matrix(self, choice, tier, expected):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(owner, who_can_post_on_profile=choice)
        if tier is not None:
            _relate(viewer, owner, tier)
        assert permissions.can_post_on_profile(viewer, owner) is expected  # nosec B101

    @pytest.mark.parametrize("viewer", [None, AnonymousUser()])
    def test_anonymous_denied(self, viewer):
        owner = _make_user("owner")
        _set_privacy(owner, who_can_post_on_profile=PostChoice.KNOWN)
        assert permissions.can_post_on_profile(viewer, owner) is False  # nosec B101

    def test_self_allowed_even_no_one_and_missing_settings(self):
        owner = _make_user("owner")
        _set_privacy(owner, who_can_post_on_profile=PostChoice.NO_ONE)
        assert permissions.can_post_on_profile(owner, owner) is True  # nosec B101
        _delete_privacy(owner)
        assert permissions.can_post_on_profile(owner, owner) is True  # nosec B101

    def test_missing_settings_denies_non_self(self):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _delete_privacy(owner)
        assert permissions.can_post_on_profile(viewer, owner) is False  # nosec B101

    @pytest.mark.parametrize("from_owner", [True, False])
    def test_trusted_posting_direction_agnostic(self, from_owner):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(owner, who_can_post_on_profile=PostChoice.TRUSTED)
        _relate(viewer, owner, Tier.TRUSTED, from_owner=from_owner)
        assert permissions.can_post_on_profile(viewer, owner) is True  # nosec B101


@pytest.mark.django_db
class TestCanReplyToThread:
    @pytest.mark.parametrize(
        ("choice", "tier", "expected"),
        [
            (ReplyChoice.EVERYONE_AUTHENTICATED, None, True),
            (ReplyChoice.EVERYONE_AUTHENTICATED, Tier.KNOWN, True),
            (ReplyChoice.EVERYONE_AUTHENTICATED, Tier.MUTUAL, True),
            (ReplyChoice.EVERYONE_AUTHENTICATED, Tier.TRUSTED, True),
            (ReplyChoice.MUTUALS, None, False),
            (ReplyChoice.MUTUALS, Tier.KNOWN, False),
            (ReplyChoice.MUTUALS, Tier.MUTUAL, True),
            (ReplyChoice.MUTUALS, Tier.TRUSTED, True),
            (ReplyChoice.TRUSTED, None, False),
            (ReplyChoice.TRUSTED, Tier.KNOWN, False),
            (ReplyChoice.TRUSTED, Tier.MUTUAL, False),
            (ReplyChoice.TRUSTED, Tier.TRUSTED, True),
        ],
    )
    def test_reply_choice_matrix(self, choice, tier, expected):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread = _reply_thread(author, choice=choice)
        if tier is not None:
            _relate(viewer, author, tier)
        assert permissions.can_reply_to_thread(viewer, thread) is expected  # nosec B101

    @pytest.mark.parametrize("viewer", [None, AnonymousUser()])
    def test_anonymous_denied(self, viewer):
        author = _make_user("author")
        thread = _reply_thread(author, choice=ReplyChoice.EVERYONE_AUTHENTICATED)
        assert permissions.can_reply_to_thread(viewer, thread) is False  # nosec B101

    @pytest.mark.parametrize("locked", [False, True])
    def test_author_can_reply_to_own_thread_even_locked_and_without_settings(
        self, locked
    ):
        author = _make_user("author")
        thread = _make_thread(author, locked=locked)
        _delete_privacy(author)
        assert permissions.can_reply_to_thread(author, thread) is True  # nosec B101

    @pytest.mark.parametrize(
        "thread",
        [None, SimpleNamespace(author=None, is_locked=False)],
    )
    def test_missing_author_or_thread_denied_for_member_but_allowed_for_staff(
        self, thread
    ):
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        assert permissions.can_reply_to_thread(viewer, thread) is False  # nosec B101
        assert permissions.can_reply_to_thread(staff, thread) is True  # nosec B101

    def test_locked_thread_denies_others_with_locked_reason(self, caplog):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread = _reply_thread(
            author,
            choice=ReplyChoice.EVERYONE_AUTHENTICATED,
            locked=True,
        )
        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            assert (
                permissions.can_reply_to_thread(viewer, thread) is False
            )  # nosec B101
        records = [
            record
            for record in _records(caplog)
            if _extra(record, "reason_code") == "locked"
        ]
        assert len(records) == 1  # nosec B101
        assert _extra(records[0], "action") == "reply_to_thread"  # nosec B101
        assert _extra(records[0], "actor_id") == viewer.pk  # nosec B101
        assert _extra(records[0], "target_id") == thread.pk  # nosec B101

    def test_unlocked_thread_allows_member(self):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread = _reply_thread(
            author,
            choice=ReplyChoice.EVERYONE_AUTHENTICATED,
            locked=False,
        )
        assert permissions.can_reply_to_thread(viewer, thread) is True  # nosec B101

    def test_missing_author_settings_denies_member(self):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread = _make_thread(author)
        _delete_privacy(author)
        assert permissions.can_reply_to_thread(viewer, thread) is False  # nosec B101

    @pytest.mark.parametrize("blocker_is_viewer", [True, False])
    def test_block_with_profile_owner_denies_until_removed(self, blocker_is_viewer):
        author = _make_user("author")
        profile_owner = _make_user("profile_owner")
        viewer = _make_user("viewer")
        _set_privacy(profile_owner, who_can_post_on_profile=PostChoice.KNOWN)
        _relate(viewer, profile_owner, Tier.KNOWN)
        thread = _reply_thread(
            author,
            choice=ReplyChoice.EVERYONE_AUTHENTICATED,
            profile_owner=profile_owner,
        )
        block = _block(
            viewer if blocker_is_viewer else profile_owner,
            profile_owner if blocker_is_viewer else viewer,
        )
        assert permissions.can_reply_to_thread(viewer, thread) is False  # nosec B101
        block.removed_at = timezone.now()
        block.removed_by = block.blocker
        block.save(update_fields=["removed_at", "removed_by"])
        assert permissions.can_reply_to_thread(viewer, thread) is True  # nosec B101

    @pytest.mark.parametrize(
        ("owner_choice", "tier", "expected"),
        [
            (PostChoice.KNOWN, None, False),
            (PostChoice.KNOWN, Tier.KNOWN, True),
            (PostChoice.MUTUALS, Tier.KNOWN, False),
            (PostChoice.MUTUALS, Tier.MUTUAL, True),
            (PostChoice.TRUSTED, Tier.MUTUAL, False),
            (PostChoice.TRUSTED, Tier.TRUSTED, True),
            (PostChoice.NO_ONE, Tier.TRUSTED, False),
        ],
    )
    def test_profile_owner_post_policy_governs_guest_thread(
        self, owner_choice, tier, expected
    ):
        author = _make_user("author")
        profile_owner = _make_user("profile_owner")
        viewer = _make_user("viewer")
        _set_privacy(profile_owner, who_can_post_on_profile=owner_choice)
        if tier is not None:
            _relate(viewer, profile_owner, tier)
        thread = _reply_thread(
            author,
            choice=ReplyChoice.EVERYONE_AUTHENTICATED,
            profile_owner=profile_owner,
        )
        assert permissions.can_reply_to_thread(viewer, thread) is expected  # nosec B101

    def test_profile_owner_self_allowed_even_when_space_post_disallowed(self):
        author = _make_user("author")
        profile_owner = _make_user("profile_owner")
        _set_privacy(profile_owner, who_can_post_on_profile=PostChoice.NO_ONE)
        thread = _reply_thread(
            author,
            choice=ReplyChoice.MUTUALS,
            profile_owner=profile_owner,
        )
        assert (
            permissions.can_reply_to_thread(profile_owner, thread) is True
        )  # nosec B101

    def test_guest_thread_author_self_allowed_when_space_post_disallowed(self):
        author = _make_user("author")
        profile_owner = _make_user("profile_owner")
        _set_privacy(profile_owner, who_can_post_on_profile=PostChoice.NO_ONE)
        thread = _reply_thread(
            author,
            choice=ReplyChoice.MUTUALS,
            profile_owner=profile_owner,
        )
        assert permissions.can_reply_to_thread(author, thread) is True  # nosec B101

    @pytest.mark.parametrize("locked", [False, True])
    def test_guest_thread_author_self_allowed_even_when_locked(self, locked):
        author = _make_user("author")
        profile_owner = _make_user("profile_owner")
        _set_privacy(profile_owner, who_can_post_on_profile=PostChoice.NO_ONE)
        thread = _reply_thread(
            author,
            choice=ReplyChoice.MUTUALS,
            profile_owner=profile_owner,
            locked=locked,
        )
        assert permissions.can_reply_to_thread(author, thread) is True  # nosec B101

    def test_profile_owner_denied_on_locked_guest_thread(self, caplog):
        author = _make_user("author")
        profile_owner = _make_user("profile_owner")
        thread = _reply_thread(
            author,
            choice=ReplyChoice.EVERYONE_AUTHENTICATED,
            profile_owner=profile_owner,
            locked=True,
        )
        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            assert (
                permissions.can_reply_to_thread(profile_owner, thread) is False
            )  # nosec B101
        records = [
            record
            for record in _records(caplog)
            if _extra(record, "reason_code") == "locked"
        ]
        assert len(records) == 1  # nosec B101
        assert _extra(records[0], "action") == "reply_to_thread"  # nosec B101
        assert _extra(records[0], "actor_id") == profile_owner.pk  # nosec B101

    def test_guest_profile_thread_missing_owner_settings_denies(self):
        author = _make_user("author")
        profile_owner = _make_user("profile_owner")
        viewer = _make_user("viewer")
        thread = _reply_thread(
            author,
            choice=ReplyChoice.EVERYONE_AUTHENTICATED,
            profile_owner=profile_owner,
        )
        _delete_privacy(profile_owner)
        assert permissions.can_reply_to_thread(viewer, thread) is False  # nosec B101

    @pytest.mark.parametrize("from_owner", [True, False])
    def test_trusted_reply_direction_agnostic(self, from_owner):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread = _reply_thread(author, choice=ReplyChoice.TRUSTED)
        _relate(viewer, author, Tier.TRUSTED, from_owner=from_owner)
        assert permissions.can_reply_to_thread(viewer, thread) is True  # nosec B101


@pytest.mark.django_db
class TestCanLike:
    def test_authenticated_member_can_like_other_content_without_settings(self):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread = _make_thread(author)
        post = _make_post(thread, author)
        _delete_privacy(author)
        assert permissions.can_like(viewer, post) is True  # nosec B101
        assert permissions.can_like(viewer, thread) is True  # nosec B101
        assert permissions.can_like(viewer, author) is True  # nosec B101

    @pytest.mark.parametrize("content_kind", ["post", "thread", "user", "none"])
    def test_anonymous_denied(self, content_kind):
        author = _make_user("author")
        thread = _make_thread(author)
        post = _make_post(thread, author)
        content = {
            "post": post,
            "thread": thread,
            "user": author,
            "none": None,
        }[content_kind]
        assert permissions.can_like(AnonymousUser(), content) is False  # nosec B101

    @pytest.mark.parametrize("content_kind", ["post", "thread", "user"])
    def test_self_like_allowed(self, content_kind):
        author = _make_user("author")
        thread = _make_thread(author)
        post = _make_post(thread, author)
        content = {"post": post, "thread": thread, "user": author}[content_kind]
        assert permissions.can_like(author, content) is True  # nosec B101

    @pytest.mark.parametrize(
        "content",
        [None, SimpleNamespace(author=None)],
    )
    def test_missing_author_denied_for_members_but_allowed_for_staff(self, content):
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        assert permissions.can_like(viewer, content) is False  # nosec B101
        assert permissions.can_like(staff, content) is True  # nosec B101


@pytest.mark.django_db
class TestCanReport:
    def test_authenticated_member_can_report_other_content(self):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread = _make_thread(author)
        post = _make_post(thread, author)
        assert permissions.can_report(viewer, post) is True  # nosec B101
        assert permissions.can_report(viewer, thread) is True  # nosec B101
        assert permissions.can_report(viewer, author) is True  # nosec B101

    @pytest.mark.parametrize("content_kind", ["post", "thread", "user", "none"])
    def test_anonymous_denied(self, content_kind):
        author = _make_user("author")
        thread = _make_thread(author)
        post = _make_post(thread, author)
        content = {
            "post": post,
            "thread": thread,
            "user": author,
            "none": None,
        }[content_kind]
        assert permissions.can_report(AnonymousUser(), content) is False  # nosec B101

    @pytest.mark.parametrize(
        ("is_staff", "is_superuser"),
        [(False, False), (True, False), (False, True)],
    )
    @pytest.mark.parametrize("content_kind", ["post", "thread", "user"])
    def test_self_report_always_denied(
        self, is_staff, is_superuser, content_kind, caplog
    ):
        viewer = _make_user("viewer", is_staff=is_staff, is_superuser=is_superuser)
        thread = _make_thread(viewer)
        post = _make_post(thread, viewer)
        content = {"post": post, "thread": thread, "user": viewer}[content_kind]
        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            assert permissions.can_report(viewer, content) is False  # nosec B101
        assert any(  # nosec B101
            _extra(record, "reason_code") == "self_report"
            for record in _records(caplog)
        )

    @pytest.mark.parametrize(
        "content",
        [None, SimpleNamespace(author=None)],
    )
    def test_missing_author_denied_for_member_but_staff_override_allowed(self, content):
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        assert permissions.can_report(viewer, content) is False  # nosec B101
        assert permissions.can_report(staff, content) is True  # nosec B101


@pytest.mark.django_db
class TestCanViewActivity:
    @pytest.mark.parametrize("visibility", list(Vis.values))
    @pytest.mark.parametrize("show_activity", [False, True])
    def test_self_allowed_regardless_of_settings(self, visibility, show_activity):
        owner = _make_user("owner")
        _set_privacy(
            owner,
            profile_visibility=visibility,
            show_activity=show_activity,
        )
        assert permissions.can_view_activity(owner, owner) is True  # nosec B101

    def test_self_allowed_when_settings_missing(self):
        owner = _make_user("owner")
        _delete_privacy(owner)
        assert permissions.can_view_activity(owner, owner) is True  # nosec B101

    @pytest.mark.parametrize(
        ("visibility", "show_activity", "expected"),
        [
            (Vis.PUBLIC, True, True),
            (Vis.PUBLIC, False, False),
            (Vis.AUTHENTICATED, True, False),
            (Vis.MUTUALS, True, False),
            (Vis.TRUSTED, True, False),
            (Vis.PRIVATE, True, False),
        ],
    )
    def test_anonymous_requires_public_profile_and_enabled_activity(
        self, visibility, show_activity, expected
    ):
        owner = _make_user("owner")
        _set_privacy(
            owner,
            profile_visibility=visibility,
            show_activity=show_activity,
        )
        assert (
            permissions.can_view_activity(AnonymousUser(), owner) is expected
        )  # nosec B101

    @pytest.mark.parametrize(
        ("visibility", "tier", "show_activity", "expected"),
        [
            (Vis.PUBLIC, None, True, True),
            (Vis.PUBLIC, None, False, False),
            (Vis.AUTHENTICATED, None, True, True),
            (Vis.AUTHENTICATED, None, False, False),
            (Vis.MUTUALS, None, True, False),
            (Vis.MUTUALS, Tier.KNOWN, True, False),
            (Vis.MUTUALS, Tier.MUTUAL, True, True),
            (Vis.MUTUALS, Tier.TRUSTED, True, True),
            (Vis.TRUSTED, Tier.MUTUAL, True, False),
            (Vis.TRUSTED, Tier.TRUSTED, True, True),
            (Vis.PRIVATE, Tier.TRUSTED, True, False),
        ],
    )
    def test_authenticated_activity_matrix(
        self, visibility, tier, show_activity, expected
    ):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(
            owner,
            profile_visibility=visibility,
            show_activity=show_activity,
        )
        if tier is not None:
            _relate(viewer, owner, tier)
        assert permissions.can_view_activity(viewer, owner) is expected  # nosec B101

    def test_missing_settings_denies_member(self):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _delete_privacy(owner)
        assert permissions.can_view_activity(viewer, owner) is False  # nosec B101

    @pytest.mark.parametrize("from_owner", [True, False])
    def test_trusted_activity_direction_agnostic(self, from_owner):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(
            owner,
            profile_visibility=Vis.TRUSTED,
            show_activity=True,
        )
        _relate(viewer, owner, Tier.TRUSTED, from_owner=from_owner)
        assert permissions.can_view_activity(viewer, owner) is True  # nosec B101

    def test_hidden_activity_logs_reason(self, caplog):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            show_activity=False,
        )
        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            assert permissions.can_view_activity(viewer, owner) is False  # nosec B101
        records = [
            record
            for record in _records(caplog)
            if _extra(record, "reason_code") == "activity_hidden"
        ]
        assert len(records) == 1  # nosec B101
        assert _extra(records[0], "action") == "view_activity"  # nosec B101
        assert _extra(records[0], "actor_id") == viewer.pk  # nosec B101
        assert _extra(records[0], "target_id") == owner.pk  # nosec B101


@pytest.mark.django_db
class TestCanMention:
    @pytest.mark.parametrize(
        ("choice", "tier", "expected"),
        [
            (MentionChoice.EVERYONE_AUTHENTICATED, None, True),
            (MentionChoice.EVERYONE_AUTHENTICATED, Tier.KNOWN, True),
            (MentionChoice.EVERYONE_AUTHENTICATED, Tier.MUTUAL, True),
            (MentionChoice.EVERYONE_AUTHENTICATED, Tier.TRUSTED, True),
            (MentionChoice.MUTUALS, None, False),
            (MentionChoice.MUTUALS, Tier.KNOWN, False),
            (MentionChoice.MUTUALS, Tier.MUTUAL, True),
            (MentionChoice.MUTUALS, Tier.TRUSTED, True),
            (MentionChoice.TRUSTED, None, False),
            (MentionChoice.TRUSTED, Tier.KNOWN, False),
            (MentionChoice.TRUSTED, Tier.MUTUAL, False),
            (MentionChoice.TRUSTED, Tier.TRUSTED, True),
            (MentionChoice.NO_ONE, None, False),
            (MentionChoice.NO_ONE, Tier.KNOWN, False),
            (MentionChoice.NO_ONE, Tier.MUTUAL, False),
            (MentionChoice.NO_ONE, Tier.TRUSTED, False),
        ],
    )
    def test_mention_choice_matrix(self, choice, tier, expected):
        target = _make_user("target")
        viewer = _make_user("viewer")
        _set_privacy(target, who_can_mention_me=choice)
        if tier is not None:
            _relate(viewer, target, tier)
        assert permissions.can_mention(viewer, target) is expected  # nosec B101

    @pytest.mark.parametrize("viewer", [None, AnonymousUser()])
    def test_anonymous_denied(self, viewer):
        target = _make_user("target")
        _set_privacy(
            target,
            who_can_mention_me=MentionChoice.EVERYONE_AUTHENTICATED,
        )
        assert permissions.can_mention(viewer, target) is False  # nosec B101

    def test_self_allowed_even_no_one_and_missing_settings(self):
        target = _make_user("target")
        _set_privacy(target, who_can_mention_me=MentionChoice.NO_ONE)
        assert permissions.can_mention(target, target) is True  # nosec B101
        _delete_privacy(target)
        assert permissions.can_mention(target, target) is True  # nosec B101

    def test_missing_settings_denies_member(self):
        target = _make_user("target")
        viewer = _make_user("viewer")
        _delete_privacy(target)
        assert permissions.can_mention(viewer, target) is False  # nosec B101

    @pytest.mark.parametrize("from_owner", [True, False])
    def test_trusted_mention_direction_agnostic(self, from_owner):
        target = _make_user("target")
        viewer = _make_user("viewer")
        _set_privacy(target, who_can_mention_me=MentionChoice.TRUSTED)
        _relate(viewer, target, Tier.TRUSTED, from_owner=from_owner)
        assert permissions.can_mention(viewer, target) is True  # nosec B101


@pytest.mark.django_db
class TestStaffOverrideMatrix:
    @pytest.mark.parametrize(
        ("is_staff", "is_superuser"),
        [(True, False), (False, True)],
    )
    def test_staff_and_superuser_bypass_restrictions_with_audit_log(
        self, is_staff, is_superuser, caplog
    ):
        owner = _make_user("owner")
        moderator = _make_user(
            "moderator", is_staff=is_staff, is_superuser=is_superuser
        )
        _set_privacy(
            owner,
            profile_visibility=Vis.PRIVATE,
            profile_posts_visibility=Vis.PRIVATE,
            who_can_post_on_profile=PostChoice.NO_ONE,
            who_can_reply_to_my_threads=ReplyChoice.TRUSTED,
            who_can_mention_me=MentionChoice.NO_ONE,
            show_activity=False,
        )
        thread = _make_thread(owner, locked=True)
        post = _make_post(thread, owner)
        _block(owner, moderator)
        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            assert permissions.can_view_profile(moderator, owner) is True  # nosec B101
            assert (
                permissions.can_view_profile_posts(moderator, owner) is True
            )  # nosec B101
            assert (
                permissions.can_post_on_profile(moderator, owner) is True
            )  # nosec B101
            assert (
                permissions.can_reply_to_thread(moderator, thread) is True
            )  # nosec B101
            assert permissions.can_like(moderator, post) is True  # nosec B101
            assert permissions.can_report(moderator, post) is True  # nosec B101
            assert permissions.can_view_activity(moderator, owner) is True  # nosec B101
            assert permissions.can_mention(moderator, owner) is True  # nosec B101
        override_records = [
            record
            for record in _records(caplog)
            if _extra(record, "reason_code") == "staff_override"
        ]
        assert len(override_records) == 8  # nosec B101
        assert {
            _extra(record, "action") for record in override_records
        } == {  # nosec B101
            "view_profile",
            "view_profile_posts",
            "post_on_profile",
            "reply_to_thread",
            "like",
            "report",
            "view_activity",
            "mention",
        }
        for record in override_records:
            assert _extra(record, "actor_id") == moderator.pk  # nosec B101
            assert _extra(record, "target_id") is not None  # nosec B101

        caplog.clear()
        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            assert permissions.can_report(moderator, moderator) is False  # nosec B101
        self_report_records = [
            record
            for record in _records(caplog)
            if _extra(record, "reason_code") == "self_report"
        ]
        assert len(self_report_records) == 1  # nosec B101
        assert _extra(self_report_records[0], "action") == "report"  # nosec B101
        assert _extra(self_report_records[0], "actor_id") == moderator.pk  # nosec B101


@pytest.mark.django_db
class TestBlockMatrix:
    @pytest.mark.parametrize("blocker_is_viewer", [True, False])
    def test_block_denies_every_helper_in_either_direction(
        self, blocker_is_viewer, caplog
    ):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=Vis.PUBLIC,
            who_can_post_on_profile=PostChoice.KNOWN,
            who_can_reply_to_my_threads=ReplyChoice.EVERYONE_AUTHENTICATED,
            who_can_mention_me=MentionChoice.EVERYONE_AUTHENTICATED,
            show_activity=True,
        )
        thread = _make_thread(owner)
        post = _make_post(thread, owner)
        _block(
            viewer if blocker_is_viewer else owner,
            owner if blocker_is_viewer else viewer,
        )
        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            assert permissions.can_view_profile(viewer, owner) is False  # nosec B101
            assert (
                permissions.can_view_profile_posts(viewer, owner) is False
            )  # nosec B101
            assert permissions.can_post_on_profile(viewer, owner) is False  # nosec B101
            assert (
                permissions.can_reply_to_thread(viewer, thread) is False
            )  # nosec B101
            assert permissions.can_like(viewer, post) is False  # nosec B101
            assert permissions.can_report(viewer, post) is False  # nosec B101
            assert permissions.can_view_activity(viewer, owner) is False  # nosec B101
            assert permissions.can_mention(viewer, owner) is False  # nosec B101
        denied_records = [
            record
            for record in _records(caplog)
            if _extra(record, "reason_code") == "blocked"
        ]
        actions = {
            "view_profile",
            "view_profile_posts",
            "post_on_profile",
            "reply_to_thread",
            "like",
            "report",
            "view_activity",
            "mention",
        }
        assert len(denied_records) == len(actions)  # nosec B101
        assert {
            _extra(record, "action") for record in denied_records
        } == actions  # nosec B101
        for record in denied_records:
            assert _extra(record, "actor_id") == viewer.pk  # nosec B101
            assert _extra(record, "target_id") is not None  # nosec B101
        assert (
            cache.get(f"{permissions.DENIED_COUNTER_PREFIX}:blocked") == 8
        )  # nosec B101
        for action in actions:
            assert (  # nosec B101
                cache.get(f"{permissions.DENIED_COUNTER_PREFIX}:{action}:blocked") == 1
            )
        forbidden = {owner.username, viewer.username, owner.email, viewer.email}
        for record in denied_records:
            rendered = (
                record.getMessage()
                + " "
                + " ".join(
                    str(getattr(record, key, ""))
                    for key in ("action", "actor_id", "target_id", "reason_code")
                )
            )
            for token in forbidden:
                assert token not in rendered  # nosec B101


@pytest.mark.django_db
class TestObservability:
    def test_denial_logs_structured_fields_and_increments_counters(self, caplog):
        owner = _make_user("owner")
        _set_privacy(owner, profile_visibility=Vis.AUTHENTICATED)
        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            assert (
                permissions.can_view_profile(AnonymousUser(), owner) is False
            )  # nosec B101
            assert (
                permissions.can_view_profile(AnonymousUser(), owner) is False
            )  # nosec B101
        records = [
            record
            for record in _records(caplog)
            if _extra(record, "reason_code") == "anonymous"
        ]
        assert len(records) == 2  # nosec B101
        for record in records:
            assert _extra(record, "action") == "view_profile"  # nosec B101
            assert _extra(record, "actor_id") is None  # nosec B101
            assert _extra(record, "target_id") == owner.pk  # nosec B101
        assert (
            cache.get(f"{permissions.DENIED_COUNTER_PREFIX}:anonymous") == 2
        )  # nosec B101
        assert (  # nosec B101
            cache.get(f"{permissions.DENIED_COUNTER_PREFIX}:view_profile:anonymous")
            == 2
        )

    def test_cache_failure_does_not_change_decision(self, monkeypatch):
        class _BrokenCache:
            def add(self, *args: Any, **kwargs: Any) -> bool:
                raise RuntimeError("cache unavailable")

            def incr(self, *args: Any, **kwargs: Any) -> int:
                raise RuntimeError("cache unavailable")

        owner = _make_user("owner")
        viewer = _make_user("viewer")
        _set_privacy(owner, profile_visibility=Vis.PRIVATE)
        monkeypatch.setattr(permissions, "cache", _BrokenCache())
        assert permissions.can_view_profile(viewer, owner) is False  # nosec B101


@pytest.mark.django_db
class TestAuditFlag:
    def test_audit_false_is_quiet_for_denials_and_staff_override(self, caplog):
        owner = _make_user("owner")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        blocked = _make_user("blocked")
        _block(viewer, blocked)
        _set_privacy(
            owner,
            profile_visibility=Vis.PRIVATE,
            who_can_reply_to_my_threads=ReplyChoice.MUTUALS,
        )
        thread = _make_thread(owner)
        post = _make_post(thread, blocked)
        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            assert (
                permissions.can_view_profile(viewer, owner, audit=False) is False
            )  # nosec B101
            assert (
                permissions.can_view_profile(staff, owner, audit=False) is True
            )  # nosec B101
            assert (
                permissions.can_view_profile_posts(viewer, owner, audit=False) is False
            )  # nosec B101
            assert (
                permissions.can_post_on_profile(viewer, owner, audit=False) is False
            )  # nosec B101
            assert (
                permissions.can_reply_to_thread(viewer, thread, audit=False) is False
            )  # nosec B101
            assert (
                permissions.can_like(viewer, post, audit=False) is False
            )  # nosec B101
            assert (
                permissions.can_like(AnonymousUser(), post, audit=False) is False
            )  # nosec B101
            assert (
                permissions.can_report(blocked, post, audit=False) is False
            )  # nosec B101
            assert (
                permissions.can_view_activity(viewer, owner, audit=False) is False
            )  # nosec B101
            assert (
                permissions.can_mention(viewer, owner, audit=False) is False
            )  # nosec B101
        assert _records(caplog) == []
        for key in (
            f"{permissions.DENIED_COUNTER_PREFIX}:blocked",
            f"{permissions.DENIED_COUNTER_PREFIX}:private",
            f"{permissions.DENIED_COUNTER_PREFIX}:anonymous",
            f"{permissions.DENIED_COUNTER_PREFIX}:staff_override",
            f"{permissions.DENIED_COUNTER_PREFIX}:view_profile:staff_override",
        ):
            assert cache.get(key) is None  # nosec B101


@pytest.mark.django_db
class TestActionFlags:
    def test_matches_can_like_and_can_report_across_viewer_states(self, caplog):
        author = _make_user("author")
        member = _make_user("member")
        staff = _make_user("staff", is_staff=True)
        blocked = _make_user("blocked")
        _block(member, blocked)
        _block(author, blocked)
        thread = _make_thread(author)
        post = _make_post(thread, author)
        blocked_post = _make_post(thread, blocked)
        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            for viewer, obj in (
                (author, post),
                (member, post),
                (staff, post),
                (AnonymousUser(), post),
                (member, blocked_post),
                (blocked, post),
            ):
                expected = (
                    permissions.can_like(viewer, obj, audit=False),
                    permissions.can_report(viewer, obj, audit=False),
                )
                assert permissions.action_flags(viewer, obj) == expected  # nosec B101
            assert permissions.action_flags(  # nosec B101
                member, SimpleNamespace(author=None)
            ) == (False, False)
            assert permissions.action_flags(  # nosec B101
                staff, SimpleNamespace(author=None)
            ) == (True, True)
        assert _records(caplog) == []
        for key in (
            f"{permissions.DENIED_COUNTER_PREFIX}:anonymous",
            f"{permissions.DENIED_COUNTER_PREFIX}:blocked",
            f"{permissions.DENIED_COUNTER_PREFIX}:self_report",
        ):
            assert cache.get(key) is None  # nosec B101

    def test_action_flags_caches_by_author_pk(self):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread = _make_thread(author)
        first = _make_post(thread, author)
        second = _make_post(thread, author)
        action_cache: dict[Any, tuple[bool, bool]] = {}

        assert permissions.action_flags(viewer, first, action_cache) == (  # nosec B101
            True,
            True,
        )
        assert permissions.action_flags(viewer, second, action_cache) == (  # nosec B101
            True,
            True,
        )
        assert action_cache == {author.pk: (True, True)}  # nosec B101

        action_cache[author.pk] = (False, False)
        assert permissions.action_flags(viewer, second, action_cache) == (  # nosec B101
            False,
            False,
        )


@pytest.mark.django_db
class TestCanManageProfileThread:
    def test_owner_allowed(self) -> None:
        owner = _make_user("owner")
        thread = _make_thread(owner, profile_owner=owner)

        assert (
            permissions.can_manage_profile_thread(owner, thread) is True
        )  # nosec B101

    def test_other_user_denied(self) -> None:
        owner = _make_user("owner")
        other = _make_user("other")
        thread = _make_thread(owner, profile_owner=owner)

        assert (
            permissions.can_manage_profile_thread(other, thread) is False
        )  # nosec B101

    def test_staff_allowed(self) -> None:
        owner = _make_user("owner")
        staff = _make_user("staff", is_staff=True)
        thread = _make_thread(owner, profile_owner=owner)

        assert (
            permissions.can_manage_profile_thread(staff, thread) is True
        )  # nosec B101

    def test_anonymous_denied(self) -> None:
        owner = _make_user("owner")
        thread = _make_thread(owner, profile_owner=owner)

        assert (
            permissions.can_manage_profile_thread(AnonymousUser(), thread) is False
        )  # nosec B101

    def test_non_profile_thread_denied_even_for_author(self) -> None:
        author = _make_user("author")
        category = type("Category", (), {"pk": 1})()
        thread = SimpleNamespace(
            pk=10,
            author=author,
            parent_object=category,
            content_type=SimpleNamespace(model="forumcategory"),
        )

        assert (
            permissions.can_manage_profile_thread(author, thread) is False
        )  # nosec B101

    def test_denial_emits_audit_log(self, caplog: pytest.LogCaptureFixture) -> None:
        owner = _make_user("owner")
        other = _make_user("other")
        thread = _make_thread(owner, profile_owner=owner)

        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            result = permissions.can_manage_profile_thread(other, thread)

        assert result is False  # nosec B101
        record = _records(caplog)[-1]
        assert _extra(record, "action") == "manage_profile_thread"
        assert _extra(record, "actor_id") == other.pk
        assert _extra(record, "target_id") == thread.pk
        assert _extra(record, "reason_code") == "not_owner"

    def test_no_audit_when_disabled(self, caplog: pytest.LogCaptureFixture) -> None:
        owner = _make_user("owner")
        other = _make_user("other")
        thread = _make_thread(owner, profile_owner=owner)

        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            result = permissions.can_manage_profile_thread(other, thread, audit=False)

        assert result is False  # nosec B101
        assert _records(caplog) == []

    def test_staff_override_audited(self, caplog: pytest.LogCaptureFixture) -> None:
        owner = _make_user("owner")
        staff = _make_user("staff", is_staff=True)
        thread = _make_thread(owner, profile_owner=owner)

        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            result = permissions.can_manage_profile_thread(staff, thread)

        assert result is True  # nosec B101
        record = _records(caplog)[-1]
        assert record.message == "permissions.staff_override"
        assert _extra(record, "action") == "manage_profile_thread"
        assert _extra(record, "actor_id") == staff.pk
