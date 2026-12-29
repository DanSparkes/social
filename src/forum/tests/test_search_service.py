"""Unit tests for the forum search and discovery service layer."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

import pytest
from dashboard.models import Subscription
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.safestring import SafeString
from forum import search as search_service
from forum.models import ForumCategory, Post, Thread
from forum.search import (
    MAX_QUERY_LENGTH,
    SEARCH_TYPE_LABELS,
    SEARCH_TYPES,
    DirectoryPage,
    ExploreSection,
    SearchGroup,
    SearchItem,
    SearchResults,
    build_snippet,
    check_search_rate_limit,
    explore_sections,
    forum_categories_for_list,
    normalize_query,
    normalize_search_type,
    people_directory,
    search,
    search_forum_categories,
    visible_people_queryset,
)
from graph.models import Block, Relationship, Status, Tier
from identity.models import ProfileCustomization, UserPrivacySettings

User = get_user_model()
Vis = UserPrivacySettings.Visibility


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _make_user(username: str, **extra: Any) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
        **extra,
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


def _set_privacy(user: User, **fields: object) -> None:
    UserPrivacySettings.objects.filter(user=user).update(**fields)
    user.refresh_from_db()


def _set_display_name(user: User, name: str) -> None:
    ProfileCustomization.objects.filter(user=user).update(display_name=name)
    user.refresh_from_db()


def _relate(
    viewer: User,
    owner: User,
    tier: Tier,
    *,
    status: Status = Status.ACTIVE,
    direction: str = "owner_to_viewer",
) -> Relationship:
    if direction == "owner_to_viewer":
        from_user, to_user = owner, viewer
    else:
        from_user, to_user = viewer, owner
    return Relationship.objects.create(
        from_user=from_user,
        to_user=to_user,
        requested_by=from_user,
        tier=tier,
        status=status,
        accepted_at=timezone.now() if status == Status.ACTIVE else None,
    )


def _block(blocker: User, blocked: User, *, removed: bool = False) -> Block:
    block = Block.objects.create(blocker=blocker, blocked=blocked)
    if removed:
        Block.objects.filter(pk=block.pk).update(removed_at=timezone.now())
        block.refresh_from_db()
    return block


def _make_category(
    name: str = "General Discussion",
    slug: str = "general-discussion",
    description: str = "Talk about anything",
) -> ForumCategory:
    return ForumCategory.objects.create(name=name, slug=slug, description=description)


def _make_thread(
    author: User,
    category: ForumCategory,
    *,
    title: str = "Test thread",
    content: str = "<p>Thread body</p>",
) -> tuple[Thread, Post]:
    content_type = ContentType.objects.get_for_model(ForumCategory)
    thread = Thread.objects.create(
        title=title,
        author=author,
        content_type=content_type,
        object_id=category.pk,
    )
    post = Post.objects.create(thread=thread, author=author, content=content)
    return thread, post


def _make_profile_thread(
    author: User,
    owner: User,
    *,
    title: str = "Profile thread",
    content: str = "<p>Profile body</p>",
) -> tuple[Thread, Post]:
    content_type = ContentType.objects.get_for_model(User)
    thread = Thread.objects.create(
        title=title,
        author=author,
        content_type=content_type,
        object_id=owner.pk,
    )
    post = Post.objects.create(thread=thread, author=author, content=content)
    return thread, post


def _set_created_at(model: Any, pk: int, when: datetime) -> None:
    model.objects.filter(pk=pk).update(created_at=when)


def _visible_usernames(viewer: Any, query: str = "") -> set[str]:
    return set(
        visible_people_queryset(viewer, query).values_list("username", flat=True)
    )


def _warm_content_types() -> None:
    for model in (ForumCategory, Thread, Post, User):
        ContentType.objects.get_for_model(model)


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


class TestNormalize:
    @pytest.mark.parametrize("raw", SEARCH_TYPES)
    def test_normalize_search_type_accepts_known_values(self, raw):
        assert normalize_search_type(raw) == raw

    @pytest.mark.parametrize("raw", [None, "", " ", "ALL", "Users", "bogus", "forum"])
    def test_normalize_search_type_falls_back_to_all(self, raw):
        assert normalize_search_type(raw) == "all"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (None, ""),
            ("", ""),
            ("   ", ""),
            ("  hello  ", "hello"),
            ("\n\thello\t", "hello"),
        ],
    )
    def test_normalize_query_trims(self, raw, expected):
        assert normalize_query(raw) == expected

    def test_normalize_query_caps_length(self):
        raw = "a" * 500
        result = normalize_query(raw)
        assert result == "a" * MAX_QUERY_LENGTH
        assert len(result) == MAX_QUERY_LENGTH

    def test_constants(self):
        assert MAX_QUERY_LENGTH == 200
        assert SEARCH_TYPES == ("all", "forums", "threads", "posts", "people")
        assert SEARCH_TYPE_LABELS == {
            "forums": "Forums",
            "threads": "Threads",
            "posts": "Posts",
            "people": "People",
        }


# ---------------------------------------------------------------------------
# build_snippet
# ---------------------------------------------------------------------------


class TestBuildSnippet:
    @pytest.mark.parametrize("text", [None, "", "   ", "\n\t"])
    def test_empty_text_returns_empty_safe_string(self, text):
        snippet = build_snippet(text, "anything")
        assert isinstance(snippet, SafeString)
        assert snippet == ""

    def test_returns_safe_string(self):
        snippet = build_snippet("Hello world", "hello")
        assert isinstance(snippet, SafeString)
        assert snippet.__html__() == str(snippet)

    def test_collapses_whitespace_and_strips_html(self):
        snippet = build_snippet("<p>Hello <b>world</b></p>", "")
        assert snippet == "Hello world"

    def test_highlight_is_case_insensitive_and_multiple(self):
        snippet = build_snippet("The cat sat on the CAT mat", "cat")
        assert "<mark>cat</mark>" in snippet
        assert "<mark>CAT</mark>" in snippet
        assert snippet == "The <mark>cat</mark> sat on the <mark>CAT</mark> mat"

    def test_xss_script_is_stripped(self):
        snippet = build_snippet("<script>alert(1)</script>", "alert")
        assert "<script" not in snippet
        assert "<mark>alert</mark>" in snippet
        assert isinstance(snippet, SafeString)

    def test_xss_img_tag_is_stripped(self):
        snippet = build_snippet("Hello <img src=x onerror=alert(1)> world", "")
        assert snippet == "Hello world"
        assert "<img" not in snippet
        assert "onerror" not in snippet

    def test_query_containing_html_never_injected(self):
        snippet = build_snippet("Hello world", "<b>Hello</b>")
        assert "<b>" not in snippet
        assert "<mark>" not in snippet
        assert snippet == "Hello world"

    def test_query_with_special_regex_characters(self):
        assert "<mark>C++</mark>" in build_snippet("Learn C++ today", "C++")
        assert "<mark>a[b]</mark>" in build_snippet("Range a[b] here", "a[b]")
        assert "<mark>100%</mark>" in build_snippet("It is 100% great", "100%")

    def test_truncates_with_ellipsis_around_match(self):
        text = ("x" * 300) + " needle " + ("y" * 300)
        snippet = build_snippet(text, "needle")
        assert "<mark>needle</mark>" in snippet
        assert snippet.startswith("…")
        assert snippet.endswith("…")
        plain = strip_tags(snippet).replace("…", "")
        assert len(plain) <= 200

    def test_truncates_without_match_from_start(self):
        snippet = build_snippet("x" * 50, "zzz", max_length=10)
        assert snippet == "xxxxxxxxxx…"

    def test_no_ellipsis_when_text_fits(self):
        snippet = build_snippet("short text", "short")
        assert "…" not in snippet
        assert snippet == "<mark>short</mark> text"

    def test_empty_query_highlights_nothing(self):
        snippet = build_snippet("Hello world", "")
        assert "<mark>" not in snippet
        assert snippet == "Hello world"

    def test_escapes_html_entities_and_angle_brackets(self):
        snippet = build_snippet("Tom & Jerry <3", "")
        assert snippet == "Tom &amp; Jerry &lt;3"
        matched = build_snippet("Tom & Jerry", "&")
        assert matched == "Tom <mark>&amp;</mark> Jerry"
        assert isinstance(matched, SafeString)


# ---------------------------------------------------------------------------
# visible_people_queryset
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestVisiblePeopleQueryset:
    @pytest.fixture
    def viewer(self):
        return _make_user("viewer")

    def _target(self, name: str, visibility: str) -> User:
        user = _make_user(name)
        _set_privacy(user, profile_visibility=visibility)
        return user

    @pytest.mark.parametrize(
        ("visibility", "expected"),
        [
            (Vis.PUBLIC, True),
            (Vis.AUTHENTICATED, True),
            (Vis.MUTUALS, False),
            (Vis.TRUSTED, False),
            (Vis.PRIVATE, False),
        ],
    )
    def test_authenticated_stranger_matrix(self, viewer, visibility, expected):
        target = self._target("target", visibility)
        assert (target.username in _visible_usernames(viewer)) is expected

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
    def test_anonymous_viewer_sees_only_public(self, visibility, expected):
        target = self._target("target", visibility)
        assert (target.username in _visible_usernames(AnonymousUser())) is expected

    @pytest.mark.parametrize(
        ("tier", "mutuals_visible", "trusted_visible"),
        [
            (Tier.KNOWN, False, False),
            (Tier.MUTUAL, True, False),
            (Tier.TRUSTED, True, True),
        ],
    )
    @pytest.mark.parametrize("direction", ["owner_to_viewer", "viewer_to_owner"])
    def test_visibility_tier_matrix(
        self, viewer, tier, mutuals_visible, trusted_visible, direction
    ):
        mutual_target = self._target("mutualtarget", Vis.MUTUALS)
        trusted_target = self._target("trustedtarget", Vis.TRUSTED)
        _relate(viewer, mutual_target, tier, direction=direction)
        _relate(viewer, trusted_target, tier, direction=direction)
        names = _visible_usernames(viewer)
        assert (mutual_target.username in names) is mutuals_visible
        assert (trusted_target.username in names) is trusted_visible

    @pytest.mark.parametrize(
        "status", [Status.PENDING, Status.DECLINED, Status.BLOCKED]
    )
    def test_inactive_relationship_does_not_grant_visibility(self, viewer, status):
        target = self._target("target", Vis.MUTUALS)
        _relate(viewer, target, Tier.MUTUAL, status=status)
        assert target.username not in _visible_usernames(viewer)

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_target", "target_blocks_viewer"]
    )
    def test_active_block_excluded_both_directions(self, viewer, direction):
        target = self._target("target", Vis.PUBLIC)
        if direction == "viewer_blocks_target":
            _block(viewer, target)
        else:
            _block(target, viewer)
        assert target.username not in _visible_usernames(viewer)

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_target", "target_blocks_viewer"]
    )
    def test_removed_block_no_longer_excludes(self, viewer, direction):
        target = self._target("target", Vis.PUBLIC)
        if direction == "viewer_blocks_target":
            _block(viewer, target, removed=True)
        else:
            _block(target, viewer, removed=True)
        assert target.username in _visible_usernames(viewer)

    def test_block_overrides_active_trusted_relationship(self, viewer):
        target = self._target("target", Vis.TRUSTED)
        _relate(viewer, target, Tier.TRUSTED)
        _block(target, viewer)
        assert target.username not in _visible_usernames(viewer)

    @pytest.mark.parametrize("flag", ["is_staff", "is_superuser"])
    def test_staff_and_superuser_see_everything(self, flag):
        staff = _make_user("staff", **{flag: True})
        private = self._target("private", Vis.PRIVATE)
        blocked = self._target("blocked", Vis.MUTUALS)
        _block(blocked, staff)
        missing = _make_user("missing")
        UserPrivacySettings.objects.filter(user=missing).delete()
        names = _visible_usernames(staff)
        assert private.username in names
        assert blocked.username in names
        assert missing.username in names

    def test_missing_privacy_settings_excluded_for_others(self, viewer):
        target = _make_user("target")
        UserPrivacySettings.objects.filter(user=target).delete()
        assert target.username not in _visible_usernames(viewer)

    def test_missing_privacy_settings_includes_self(self, viewer):
        UserPrivacySettings.objects.filter(user=viewer).delete()
        assert viewer.username in _visible_usernames(viewer)

    def test_private_self_is_always_visible(self, viewer):
        _set_privacy(viewer, profile_visibility=Vis.PRIVATE)
        assert viewer.username in _visible_usernames(viewer)

    def test_query_matches_username_case_insensitively(self, viewer):
        alice = self._target("AliceWonder", Vis.PUBLIC)
        assert _visible_usernames(viewer, "alice") == {alice.username}

    def test_query_matches_display_name(self, viewer):
        alice = self._target("alice", Vis.PUBLIC)
        _set_display_name(alice, "Wonderland Person")
        assert _visible_usernames(viewer, "wonderland") == {alice.username}

    def test_query_matches_bio(self, viewer):
        alice = self._target("alice", Vis.PUBLIC)
        User.objects.filter(pk=alice.pk).update(bio="Loves fluffy cats")
        assert _visible_usernames(viewer, "fluffy") == {alice.username}

    def test_query_never_matches_email(self, viewer):
        secret = _make_user("plainname")
        User.objects.filter(pk=secret.pk).update(email="secretphrase@example.com")
        _set_privacy(secret, profile_visibility=Vis.PUBLIC)
        assert _visible_usernames(viewer, "secretphrase") == set()

    def test_query_respects_visibility(self, viewer):
        hidden = self._target("hiddenmatch", Vis.PRIVATE)
        assert hidden.username not in _visible_usernames(viewer, "hiddenmatch")

    def test_or_query_does_not_duplicate_rows(self, viewer):
        target = self._target("matchmatch", Vis.PUBLIC)
        _set_display_name(target, "matchmatch display")
        User.objects.filter(pk=target.pk).update(bio="matchmatch bio")
        matches = list(visible_people_queryset(viewer, "matchmatch"))
        assert [user.pk for user in matches] == [target.pk]


# ---------------------------------------------------------------------------
# people_directory
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestPeopleDirectory:
    @pytest.fixture
    def viewer(self):
        return _make_user("viewer")

    def test_returns_directory_page_shape(self, viewer):
        target = _make_user("target")
        result = people_directory(viewer)
        assert isinstance(result, DirectoryPage)
        assert result.query == ""
        assert result.total_count == 2
        assert result.page == 1
        assert result.num_pages == 1
        assert result.previous_page is None
        assert result.next_page is None
        assert {item.username for item in result.items} == {"viewer", "target"}
        target_item = next(
            item for item in result.items if item.username == target.username
        )
        assert target_item.kind == "person"
        assert target_item.object_id == target.pk
        assert target_item.title == target.username
        assert target_item.username == target.username
        assert target_item.context_label == "Person"
        assert target_item.url == reverse("profile", args=[target.username])
        assert target_item.timestamp == target.created_at
        assert target_item.show_subscribe is True
        assert target_item.content_type_id == (
            ContentType.objects.get_for_model(User).pk
        )
        assert target_item.is_subscribed is False

    def test_display_name_used_as_title(self, viewer):
        target = _make_user("target")
        _set_display_name(target, "  Display Person  ")
        result = people_directory(viewer)
        item = next(i for i in result.items if i.username == target.username)
        assert item.title == "Display Person"

    def test_self_item_has_no_subscribe_toggle(self, viewer):
        result = people_directory(viewer)
        self_item = next(i for i in result.items if i.username == viewer.username)
        assert self_item.show_subscribe is False

    def test_pagination(self, viewer):
        base = timezone.now() - timedelta(hours=10)
        _set_created_at(User, viewer.pk, base)
        targets = [_make_user(f"member{i}") for i in range(4)]
        for index, target in enumerate(targets, start=1):
            _set_created_at(User, target.pk, base + timedelta(hours=index))
        result = people_directory(viewer, page=1, per_page=2)
        assert result.total_count == 5
        assert result.num_pages == 3
        assert result.page == 1
        assert result.previous_page is None
        assert result.next_page == 2
        assert [item.username for item in result.items] == ["member3", "member2"]
        page2 = people_directory(viewer, page=2, per_page=2)
        assert page2.page == 2
        assert page2.previous_page == 1
        assert page2.next_page == 3
        assert [item.username for item in page2.items] == ["member1", "member0"]
        page3 = people_directory(viewer, page=3, per_page=2)
        assert page3.page == 3
        assert page3.previous_page == 2
        assert page3.next_page is None
        assert [item.username for item in page3.items] == ["viewer"]
        clamped = people_directory(viewer, page=999, per_page=2)
        assert clamped.page == 3
        assert clamped.next_page is None

    def test_query_filters_and_normalizes(self, viewer):
        match = _make_user("specificuser")
        _make_user("unrelateduser")
        result = people_directory(viewer, query="  specific  ")
        assert result.query == "specific"
        assert [item.username for item in result.items] == [match.username]

    def test_email_never_appears_in_items(self, viewer):
        target = _make_user("target")
        User.objects.filter(pk=target.pk).update(email="hiddenmail@example.com")
        result = people_directory(viewer)
        for item in result.items:
            assert "hiddenmail@example.com" not in str(item)

    def test_is_subscribed_batched(self, viewer):
        subscribed = _make_user("subscribed")
        other = _make_user("other")
        Subscription.objects.create(
            user=viewer,
            content_type=ContentType.objects.get_for_model(User),
            object_id=subscribed.pk,
        )
        result = people_directory(viewer)
        by_name = {item.username: item for item in result.items}
        assert by_name[subscribed.username].is_subscribed is True
        assert by_name[other.username].is_subscribed is False


# ---------------------------------------------------------------------------
# search: common behavior
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSearchCommon:
    @pytest.fixture
    def viewer(self):
        return _make_user("viewer")

    def test_empty_query_runs_no_queries(self, viewer, django_assert_num_queries):
        with django_assert_num_queries(0):
            result = search(viewer, "", "all")
        assert isinstance(result, SearchResults)
        assert result.query == ""
        assert result.search_type == "all"
        assert result.groups == []
        assert result.total_count == 0
        assert result.page == 1
        assert result.num_pages == 1
        assert result.previous_page is None
        assert result.next_page is None

    def test_whitespace_query_runs_no_queries(self, viewer, django_assert_num_queries):
        with django_assert_num_queries(0):
            result = search(viewer, "   \t ", "threads")
        assert result.query == ""
        assert result.search_type == "threads"
        assert result.groups == []
        assert result.total_count == 0

    def test_unknown_search_type_normalizes_to_all(self, viewer):
        _make_category("Something", "something", "desc")
        result = search(viewer, "Some", "bogus")
        assert result.search_type == "all"
        assert [group.key for group in result.groups] == ["forums"]

    def test_query_longer_than_max_is_capped(self, viewer):
        long_description = "a" * 250
        _make_category("Capped", "capped", long_description)
        result = search(viewer, long_description + " ", "forums")
        assert result.query == long_description[:200]
        assert result.total_count == 1


# ---------------------------------------------------------------------------
# search: forums
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSearchForums:
    @pytest.fixture
    def viewer(self):
        return _make_user("viewer")

    def test_matches_name_and_description_case_insensitively(self, viewer):
        tech = _make_category("Technology", "technology", "Latest gadgets")
        _make_category("Music", "music", "Songs and albums")
        by_name = search(viewer, "TECH", "forums")
        assert [item.object_id for item in by_name.groups[0].items] == [tech.pk]
        by_description = search(viewer, "gadgets", "forums")
        assert [item.object_id for item in by_description.groups[0].items] == [tech.pk]
        group = by_name.groups[0]
        assert isinstance(group, SearchGroup)
        assert group.key == "forums"
        assert group.label == "Forums"
        item = group.items[0]
        assert isinstance(item, SearchItem)
        assert item.kind == "forum"
        assert item.title == "Technology"
        assert item.url == reverse("forum_detail", args=["technology"])
        assert item.context_label == "Forum"
        assert isinstance(item.snippet, SafeString)
        assert item.show_subscribe is True
        assert item.content_type_id == (
            ContentType.objects.get_for_model(ForumCategory).pk
        )
        assert item.timestamp is None

    def test_no_results_returns_empty_groups(self, viewer):
        _make_category()
        result = search(viewer, "doesnotexist", "forums")
        assert result.groups == []
        assert result.total_count == 0
        assert result.page == 1
        assert result.num_pages == 1
        assert result.previous_page is None
        assert result.next_page is None

    def test_paginates_with_monkeypatched_per_page(self, viewer, monkeypatch):
        monkeypatch.setattr(search_service, "PER_PAGE", 2)
        for index in range(5):
            _make_category(f"Match {index}", f"match-{index}", "")
        page1 = search(viewer, "Match", "forums", page=1)
        assert page1.total_count == 5
        assert page1.num_pages == 3
        assert page1.page == 1
        assert page1.previous_page is None
        assert page1.next_page == 2
        assert [item.title for item in page1.groups[0].items] == [
            "Match 0",
            "Match 1",
        ]
        assert page1.groups[0].total_count == 5
        assert page1.groups[0].has_more is True
        page2 = search(viewer, "Match", "forums", page=2)
        assert page2.page == 2
        assert page2.previous_page == 1
        assert page2.next_page == 3
        assert [item.title for item in page2.groups[0].items] == [
            "Match 2",
            "Match 3",
        ]
        page3 = search(viewer, "Match", "forums", page=3)
        assert page3.page == 3
        assert page3.previous_page == 2
        assert page3.next_page is None
        assert [item.title for item in page3.groups[0].items] == ["Match 4"]
        assert page3.groups[0].has_more is False
        clamped = search(viewer, "Match", "forums", page=999)
        assert clamped.page == 3
        assert clamped.next_page is None

    def test_all_mode_caps_items_with_all_group_limit(self, viewer, monkeypatch):
        monkeypatch.setattr(search_service, "ALL_GROUP_LIMIT", 3)
        for index in range(5):
            _make_category(f"Captoken {index}", f"captoken-{index}", "")
        result = search(viewer, "Captoken", "all")
        assert result.total_count == 5
        assert result.page == 1
        assert result.num_pages == 1
        assert result.previous_page is None
        assert result.next_page is None
        assert [group.key for group in result.groups] == ["forums"]
        group = result.groups[0]
        assert len(group.items) == 3
        assert group.total_count == 5
        assert group.has_more is True

    def test_all_mode_has_more_false_when_total_within_limit(self, viewer, monkeypatch):
        monkeypatch.setattr(search_service, "ALL_GROUP_LIMIT", 3)
        for index in range(2):
            _make_category(f"Withintoken {index}", f"withintoken-{index}", "")
        result = search(viewer, "Withintoken", "all")
        group = result.groups[0]
        assert len(group.items) == 2
        assert group.total_count == 2
        assert group.has_more is False

    def test_all_mode_has_more_uses_fetched_limit_when_items_unresolvable(
        self, viewer, monkeypatch
    ):
        category = _make_category("Hidden target", "hidden-target", "")
        _make_thread(viewer, category, title="Droppedtoken thread")
        monkeypatch.setattr(
            search_service, "_resolve_thread_target", lambda *a, **k: None
        )
        result = search(viewer, "Droppedtoken", "all")
        assert [group.key for group in result.groups] == ["threads"]
        group = result.groups[0]
        assert group.items == []
        assert group.total_count == 1
        assert group.has_more is False

    def test_all_mode_returns_groups_in_fixed_order(self, viewer):
        _make_category("sharedtoken forum", "sharedtoken-forum", "")
        thread, _ = _make_thread(
            viewer,
            _make_category("Other forum", "other-forum", ""),
            title="sharedtoken thread",
            content="<p>plain body</p>",
        )
        Post.objects.create(
            thread=thread, author=viewer, content="<p>sharedtoken post</p>"
        )
        _make_user("sharedtokenperson")
        result = search(viewer, "sharedtoken", "all")
        assert [group.key for group in result.groups] == [
            "forums",
            "threads",
            "posts",
            "people",
        ]
        assert result.total_count == sum(g.total_count for g in result.groups)
        assert result.total_count == 4
        assert result.page == 1
        assert result.num_pages == 1
        assert result.previous_page is None
        assert result.next_page is None


# ---------------------------------------------------------------------------
# search: threads
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSearchThreads:
    @pytest.fixture
    def viewer(self):
        return _make_user("viewer")

    def test_category_thread_match_fields(self, viewer):
        category = _make_category("Tech", "tech", "Tech talk")
        thread, _ = _make_thread(viewer, category, title="Unique Thread Title")
        result = search(viewer, "unique thread", "threads")
        assert result.total_count == 1
        assert result.num_pages == 1
        group = result.groups[0]
        assert group.key == "threads"
        assert group.label == "Threads"
        assert group.has_more is False
        item = group.items[0]
        assert item.kind == "thread"
        assert item.object_id == thread.pk
        assert item.title == "Unique Thread Title"
        assert item.url == reverse("thread_detail", args=[category.slug, thread.pk])
        assert item.context_label == "Tech"
        assert item.timestamp == thread.created_at
        assert item.show_subscribe is True
        assert item.content_type_id == ContentType.objects.get_for_model(Thread).pk
        assert "<mark>Unique Thread</mark>" in item.snippet

    def test_thread_body_does_not_match_title_search(self, viewer):
        category = _make_category()
        _make_thread(
            viewer,
            category,
            title="Plain title",
            content="<p>unique body phrase</p>",
        )
        assert search(viewer, "unique body phrase", "threads").groups == []
        assert search(viewer, "body", "threads").groups == []

    @pytest.mark.parametrize(
        ("profile_vis", "posts_vis", "tier", "expected"),
        [
            (Vis.PUBLIC, Vis.PUBLIC, None, True),
            (Vis.AUTHENTICATED, Vis.AUTHENTICATED, None, True),
            (Vis.MUTUALS, Vis.PUBLIC, Tier.MUTUAL, True),
            (Vis.MUTUALS, Vis.PUBLIC, None, False),
            (Vis.PUBLIC, Vis.MUTUALS, Tier.MUTUAL, True),
            (Vis.PUBLIC, Vis.TRUSTED, Tier.MUTUAL, False),
            (Vis.PUBLIC, Vis.TRUSTED, Tier.TRUSTED, True),
            (Vis.PRIVATE, Vis.PUBLIC, None, False),
            (Vis.PUBLIC, Vis.PRIVATE, None, False),
            (Vis.AUTHENTICATED, Vis.MUTUALS, None, False),
        ],
    )
    def test_profile_space_thread_visibility_matrix(
        self, viewer, profile_vis, posts_vis, tier, expected
    ):
        owner = _make_user("owner")
        _set_privacy(
            owner,
            profile_visibility=profile_vis,
            profile_posts_visibility=posts_vis,
        )
        if tier is not None:
            _relate(viewer, owner, tier)
        thread, _ = _make_profile_thread(owner, owner, title="profilevis thread")
        result = search(viewer, "profilevis", "threads")
        ids = {item.object_id for group in result.groups for item in group.items}
        assert (thread.pk in ids) is expected

    def test_profile_space_thread_url_and_context(self, viewer):
        owner = _make_user("profileowner")
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=Vis.PUBLIC,
        )
        thread, _ = _make_profile_thread(owner, owner, title="publicprofile thread")
        result = search(viewer, "publicprofile", "threads")
        item = result.groups[0].items[0]
        assert item.object_id == thread.pk
        assert item.url == reverse("profile", args=[owner.username])
        assert item.context_label == owner.username

    def test_profile_owner_missing_privacy_settings_hidden(self, viewer):
        owner = _make_user("noprivacy")
        UserPrivacySettings.objects.filter(user=owner).delete()
        _make_profile_thread(owner, owner, title="missingprivacy thread")
        assert search(viewer, "missingprivacy", "threads").groups == []

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_author", "author_blocks_viewer"]
    )
    def test_blocked_thread_author_excluded(self, viewer, direction):
        author = _make_user("author")
        if direction == "viewer_blocks_author":
            _block(viewer, author)
        else:
            _block(author, viewer)
        category = _make_category()
        _make_thread(author, category, title="blockedauthor thread")
        assert search(viewer, "blockedauthor", "threads").groups == []

    def test_soft_unblocked_author_visible_again(self, viewer):
        author = _make_user("author")
        _block(viewer, author, removed=True)
        category = _make_category()
        thread, _ = _make_thread(author, category, title="unblocked thread")
        result = search(viewer, "unblocked", "threads")
        assert [item.object_id for item in result.groups[0].items] == [thread.pk]

    def test_staff_sees_blocked_author_thread(self):
        staff = _make_user("staff", is_staff=True)
        author = _make_user("author")
        _block(author, staff)
        category = _make_category()
        thread, _ = _make_thread(author, category, title="staffvisible thread")
        result = search(staff, "staffvisible", "threads")
        assert [item.object_id for item in result.groups[0].items] == [thread.pk]

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_owner", "owner_blocks_viewer"]
    )
    def test_profile_space_thread_hidden_when_owner_blocked(self, viewer, direction):
        owner = _make_user("owner")
        author = _make_user("author")
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=Vis.PUBLIC,
        )
        if direction == "viewer_blocks_owner":
            _block(viewer, owner)
        else:
            _block(owner, viewer)
        _make_profile_thread(author, owner, title="blockedowner profile")
        assert search(viewer, "blockedowner", "threads").groups == []

    def test_paginates_threads(self, viewer, monkeypatch):
        monkeypatch.setattr(search_service, "PER_PAGE", 2)
        category = _make_category()
        base = timezone.now() - timedelta(hours=5)
        threads = []
        for index in range(5):
            thread, _ = _make_thread(viewer, category, title=f"pagetoken {index}")
            _set_created_at(Thread, thread.pk, base + timedelta(minutes=index))
            threads.append(thread)
        page1 = search(viewer, "pagetoken", "threads", page=1)
        assert page1.total_count == 5
        assert page1.num_pages == 3
        assert page1.next_page == 2
        assert [item.object_id for item in page1.groups[0].items] == [
            threads[4].pk,
            threads[3].pk,
        ]
        page2 = search(viewer, "pagetoken", "threads", page=2)
        assert page2.previous_page == 1
        assert page2.next_page == 3
        assert [item.object_id for item in page2.groups[0].items] == [
            threads[2].pk,
            threads[1].pk,
        ]
        page3 = search(viewer, "pagetoken", "threads", page=3)
        assert page3.previous_page == 2
        assert page3.next_page is None
        assert [item.object_id for item in page3.groups[0].items] == [threads[0].pk]

    def test_email_not_matched_or_leaked(self, viewer):
        author = _make_user("author")
        User.objects.filter(pk=author.pk).update(email="secretthread@example.com")
        category = _make_category()
        _make_thread(author, category, title="Normal thread title")
        assert search(viewer, "secretthread", "all").groups == []
        result = search(viewer, "Normal thread", "threads")
        for item in result.groups[0].items:
            assert "secretthread@example.com" not in str(item)


# ---------------------------------------------------------------------------
# search: posts
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSearchPosts:
    @pytest.fixture
    def viewer(self):
        return _make_user("viewer")

    def test_matches_post_content_and_fields(self, viewer):
        category = _make_category("Tech", "tech", "Tech talk")
        thread, _ = _make_thread(
            viewer, category, title="Post parent thread", content="<p>x</p>"
        )
        post = Post.objects.create(
            thread=thread,
            author=viewer,
            content="<p>Hello <b>quokka</b> world</p>",
        )
        result = search(viewer, "quokka", "posts")
        assert result.total_count == 1
        group = result.groups[0]
        assert group.key == "posts"
        assert group.label == "Posts"
        item = group.items[0]
        assert item.kind == "post"
        assert item.object_id == post.pk
        assert item.title == thread.title
        assert item.url == reverse("thread_detail", args=[category.slug, thread.pk])
        assert item.context_label == "Tech"
        assert item.timestamp == post.created_at
        assert item.show_subscribe is False
        assert item.content_type_id is None
        assert item.is_subscribed is False
        assert isinstance(item.snippet, SafeString)
        assert "<mark>quokka</mark>" in item.snippet
        assert "<b>" not in item.snippet
        assert "<p>" not in item.snippet

    def test_thread_title_does_not_match_post_search(self, viewer):
        category = _make_category()
        _make_thread(
            viewer,
            category,
            title="threadtitleonly",
            content="<p>unrelated body</p>",
        )
        assert search(viewer, "threadtitleonly", "posts").groups == []

    def test_profile_space_post_url_and_visibility(self, viewer):
        owner = _make_user("profileowner")
        author = _make_user("author")
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=Vis.PUBLIC,
        )
        thread, _ = _make_profile_thread(
            author, owner, title="profile thread", content="<p>p</p>"
        )
        Post.objects.create(
            thread=thread, author=author, content="<p>profilequokka post</p>"
        )
        result = search(viewer, "profilequokka", "posts")
        item = result.groups[0].items[0]
        assert item.url == reverse("profile", args=[owner.username])
        assert item.context_label == owner.username

    def test_private_profile_space_post_hidden(self, viewer):
        owner = _make_user("privateowner")
        _set_privacy(
            owner,
            profile_visibility=Vis.PRIVATE,
            profile_posts_visibility=Vis.PRIVATE,
        )
        _make_profile_thread(owner, owner, title="p", content="<p>privateposttoken</p>")
        assert search(viewer, "privateposttoken", "posts").groups == []

    def test_mutual_profile_space_post_visible(self, viewer):
        owner = _make_user("mutualowner")
        _set_privacy(
            owner,
            profile_visibility=Vis.MUTUALS,
            profile_posts_visibility=Vis.MUTUALS,
        )
        _relate(viewer, owner, Tier.MUTUAL)
        _make_profile_thread(owner, owner, title="p", content="<p>mutualposttoken</p>")
        result = search(viewer, "mutualposttoken", "posts")
        assert result.total_count == 1

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_author", "author_blocks_viewer"]
    )
    def test_blocked_post_author_excluded(self, viewer, direction):
        author = _make_user("author")
        blocked = _make_user("blocked")
        category = _make_category()
        thread, _ = _make_thread(author, category, title="t", content="<p>x</p>")
        if direction == "viewer_blocks_author":
            _block(viewer, blocked)
        else:
            _block(blocked, viewer)
        Post.objects.create(
            thread=thread, author=blocked, content="<p>blockedposttoken</p>"
        )
        assert search(viewer, "blockedposttoken", "posts").groups == []

    def test_soft_unblocked_post_author_visible(self, viewer):
        author = _make_user("author")
        blocked = _make_user("blocked")
        category = _make_category()
        thread, _ = _make_thread(author, category, title="t", content="<p>x</p>")
        _block(viewer, blocked, removed=True)
        post = Post.objects.create(
            thread=thread, author=blocked, content="<p>unblockedposttoken</p>"
        )
        result = search(viewer, "unblockedposttoken", "posts")
        assert [item.object_id for item in result.groups[0].items] == [post.pk]

    def test_post_in_blocked_authors_thread_excluded(self, viewer):
        thread_author = _make_user("threadauthor")
        reply_author = _make_user("replyauthor")
        _block(viewer, thread_author)
        category = _make_category()
        thread, _ = _make_thread(thread_author, category, title="t", content="<p>x</p>")
        Post.objects.create(
            thread=thread,
            author=reply_author,
            content="<p>threadblocktoken</p>",
        )
        assert search(viewer, "threadblocktoken", "posts").groups == []

    def test_staff_sees_blocked_post(self):
        staff = _make_user("staff", is_staff=True)
        author = _make_user("author")
        blocked = _make_user("blocked")
        _block(blocked, staff)
        category = _make_category()
        thread, _ = _make_thread(author, category, title="t", content="<p>x</p>")
        post = Post.objects.create(
            thread=thread, author=blocked, content="<p>staffposttoken</p>"
        )
        result = search(staff, "staffposttoken", "posts")
        assert [item.object_id for item in result.groups[0].items] == [post.pk]

    def test_paginates_posts(self, viewer, monkeypatch):
        monkeypatch.setattr(search_service, "PER_PAGE", 2)
        category = _make_category()
        thread, _ = _make_thread(viewer, category, title="t", content="<p>x</p>")
        base = timezone.now() - timedelta(hours=5)
        posts = []
        for index in range(5):
            post = Post.objects.create(
                thread=thread,
                author=viewer,
                content=f"<p>postpage {index}</p>",
            )
            _set_created_at(Post, post.pk, base + timedelta(minutes=index))
            posts.append(post)
        page1 = search(viewer, "postpage", "posts", page=1)
        assert page1.total_count == 5
        assert page1.num_pages == 3
        assert [item.object_id for item in page1.groups[0].items] == [
            posts[4].pk,
            posts[3].pk,
        ]
        page2 = search(viewer, "postpage", "posts", page=2)
        assert [item.object_id for item in page2.groups[0].items] == [
            posts[2].pk,
            posts[1].pk,
        ]
        page3 = search(viewer, "postpage", "posts", page=3)
        assert [item.object_id for item in page3.groups[0].items] == [posts[0].pk]
        assert page3.next_page is None

    def test_email_not_matched_or_leaked(self, viewer):
        author = _make_user("author")
        User.objects.filter(pk=author.pk).update(email="secretpost@example.com")
        category = _make_category()
        thread, _ = _make_thread(
            author, category, title="t", content="<p>normal post content</p>"
        )
        assert search(viewer, "secretpost", "all").groups == []
        result = search(viewer, "normal post", "posts")
        for item in result.groups[0].items:
            assert "secretpost@example.com" not in str(item)


# ---------------------------------------------------------------------------
# search: people
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSearchPeople:
    @pytest.fixture
    def viewer(self):
        return _make_user("viewer")

    def test_people_match_fields(self, viewer):
        target = _make_user("personmatch")
        _set_privacy(target, profile_visibility=Vis.PUBLIC)
        _set_display_name(target, "Person Match Display")
        User.objects.filter(pk=target.pk).update(bio="Person match bio")
        result = search(viewer, "personmatch", "people")
        group = result.groups[0]
        assert group.key == "people"
        assert group.label == "People"
        item = group.items[0]
        assert item.kind == "person"
        assert item.object_id == target.pk
        assert item.username == target.username
        assert item.title == "Person Match Display"
        assert item.url == reverse("profile", args=[target.username])
        assert item.context_label == "Person"
        assert item.timestamp == target.created_at
        assert item.show_subscribe is True
        assert item.content_type_id == ContentType.objects.get_for_model(User).pk

    def test_email_not_matched_or_leaked(self, viewer):
        target = _make_user("plainperson")
        User.objects.filter(pk=target.pk).update(email="secretperson@example.com")
        _set_privacy(target, profile_visibility=Vis.PUBLIC)
        assert search(viewer, "secretperson", "people").groups == []
        result = search(viewer, "plainperson", "people")
        for item in result.groups[0].items:
            assert "secretperson@example.com" not in str(item)

    def test_private_person_excluded(self, viewer):
        target = _make_user("privateperson")
        _set_privacy(target, profile_visibility=Vis.PRIVATE)
        assert search(viewer, "privateperson", "people").groups == []

    def test_self_person_show_subscribe_false(self, viewer):
        result = search(viewer, "viewer", "people")
        self_item = next(
            item for item in result.groups[0].items if item.username == viewer.username
        )
        assert self_item.show_subscribe is False


# ---------------------------------------------------------------------------
# Subscriptions and query-count guarantees
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSubscriptionState:
    @pytest.fixture
    def viewer(self):
        return _make_user("viewer")

    def test_forum_subscription_state(self, viewer):
        subscribed = _make_category("subtoken one", "subtoken-one", "")
        other = _make_category("subtoken two", "subtoken-two", "")
        Subscription.objects.create(
            user=viewer,
            content_type=ContentType.objects.get_for_model(ForumCategory),
            object_id=subscribed.pk,
        )
        result = search(viewer, "subtoken", "forums")
        by_id = {item.object_id: item for item in result.groups[0].items}
        assert by_id[subscribed.pk].is_subscribed is True
        assert by_id[other.pk].is_subscribed is False

    def test_thread_subscription_state(self, viewer):
        category = _make_category()
        subscribed, _ = _make_thread(viewer, category, title="subthread one")
        other, _ = _make_thread(viewer, category, title="subthread two")
        Subscription.objects.create(
            user=viewer,
            content_type=ContentType.objects.get_for_model(Thread),
            object_id=subscribed.pk,
        )
        result = search(viewer, "subthread", "threads")
        by_id = {item.object_id: item for item in result.groups[0].items}
        assert by_id[subscribed.pk].is_subscribed is True
        assert by_id[other.pk].is_subscribed is False

    def test_post_never_shows_subscribe(self, viewer):
        category = _make_category()
        thread, _ = _make_thread(
            viewer, category, title="t", content="<p>subposttoken</p>"
        )
        Subscription.objects.create(
            user=viewer,
            content_type=ContentType.objects.get_for_model(Thread),
            object_id=thread.pk,
        )
        result = search(viewer, "subposttoken", "posts")
        item = result.groups[0].items[0]
        assert item.show_subscribe is False
        assert item.is_subscribed is False
        assert item.content_type_id is None

    def test_people_subscription_state(self, viewer):
        subscribed = _make_user("subpersonone")
        other = _make_user("subpersontwo")
        for user in (subscribed, other):
            _set_privacy(user, profile_visibility=Vis.PUBLIC)
        Subscription.objects.create(
            user=viewer,
            content_type=ContentType.objects.get_for_model(User),
            object_id=subscribed.pk,
        )
        result = search(viewer, "subperson", "people")
        by_id = {item.object_id: item for item in result.groups[0].items}
        assert by_id[subscribed.pk].is_subscribed is True
        assert by_id[other.pk].is_subscribed is False

    def test_anonymous_viewer_never_queries_subscriptions(self):
        _make_category("anonforum", "anonforum", "")
        result = search(AnonymousUser(), "anonforum", "forums")
        item = result.groups[0].items[0]
        assert item.is_subscribed is False
        assert item.show_subscribe is True


@pytest.mark.django_db
class TestSearchQueryCounts:
    @pytest.fixture
    def viewer(self):
        return _make_user("viewer")

    def _assert_query_count_stable(
        self,
        search_type: str,
        query: str,
        create_more: Any,
    ) -> None:
        threshold = 12
        _warm_content_types()
        with CaptureQueriesContext(connection) as small:
            search(self.viewer, query, search_type)
        small_count = len(small.captured_queries)
        create_more()
        with CaptureQueriesContext(connection) as large:
            search(self.viewer, query, search_type)
        large_count = len(large.captured_queries)
        assert large_count == small_count
        assert small_count <= threshold

    def test_forums_query_count_does_not_grow(self, viewer):
        self.viewer = viewer
        for index in range(3):
            _make_category(f"growthforum {index}", f"growthforum-{index}", "")

        def create_more() -> None:
            for index in range(3, 15):
                _make_category(f"growthforum {index}", f"growthforum-{index}", "")

        self._assert_query_count_stable("forums", "growthforum", create_more)

    def test_threads_query_count_does_not_grow(self, viewer):
        self.viewer = viewer
        category = _make_category()
        for index in range(3):
            _make_thread(viewer, category, title=f"growththread {index}")

        def create_more() -> None:
            for index in range(3, 15):
                _make_thread(viewer, category, title=f"growththread {index}")

        self._assert_query_count_stable("threads", "growththread", create_more)

    def test_posts_query_count_does_not_grow(self, viewer):
        self.viewer = viewer
        category = _make_category()
        thread, _ = _make_thread(viewer, category, title="t", content="<p>x</p>")
        for index in range(3):
            Post.objects.create(
                thread=thread,
                author=viewer,
                content=f"<p>growthpost {index}</p>",
            )

        def create_more() -> None:
            for index in range(3, 15):
                Post.objects.create(
                    thread=thread,
                    author=viewer,
                    content=f"<p>growthpost {index}</p>",
                )

        self._assert_query_count_stable("posts", "growthpost", create_more)

    def test_people_query_count_does_not_grow(self, viewer):
        self.viewer = viewer
        for index in range(3):
            target = _make_user(f"growthperson{index}")
            _set_privacy(target, profile_visibility=Vis.PUBLIC)

        def create_more() -> None:
            for index in range(3, 15):
                target = _make_user(f"growthperson{index}")
                _set_privacy(target, profile_visibility=Vis.PUBLIC)

        self._assert_query_count_stable("people", "growthperson", create_more)

    def test_people_directory_query_count_does_not_grow(self, viewer):
        for index in range(3):
            target = _make_user(f"dirperson{index}")
            _set_privacy(target, profile_visibility=Vis.PUBLIC)
        _warm_content_types()
        with CaptureQueriesContext(connection) as small:
            people_directory(viewer, page=1, per_page=2)
        small_count = len(small.captured_queries)
        for index in range(3, 15):
            target = _make_user(f"dirperson{index}")
            _set_privacy(target, profile_visibility=Vis.PUBLIC)
        with CaptureQueriesContext(connection) as large:
            people_directory(viewer, page=1, per_page=2)
        large_count = len(large.captured_queries)
        assert large_count == small_count
        assert small_count <= 10


# ---------------------------------------------------------------------------
# forum_categories_for_list / search_forum_categories
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestForumCategories:
    @pytest.fixture
    def viewer(self):
        return _make_user("viewer")

    def test_lists_categories_ordered_with_activity(self, viewer):
        first = _make_category("First", "first", "")
        second = _make_category("Second", "second", "")
        third = _make_category("Third", "third", "")
        base = timezone.now() - timedelta(hours=3)
        thread1, _ = _make_thread(viewer, second, title="a")
        thread2, _ = _make_thread(viewer, second, title="b")
        _set_created_at(Thread, thread1.pk, base)
        _set_created_at(Thread, thread2.pk, base + timedelta(hours=1))
        categories = forum_categories_for_list(viewer)
        assert [c.pk for c in categories] == [first.pk, second.pk, third.pk]
        by_id = {c.pk: c for c in categories}
        assert by_id[first.pk].topic_count == 0
        assert by_id[first.pk].latest_activity is None
        assert by_id[second.pk].topic_count == 2
        assert by_id[second.pk].latest_activity == base + timedelta(hours=1)
        assert by_id[third.pk].topic_count == 0
        assert by_id[third.pk].latest_activity is None

    @pytest.mark.parametrize(
        "direction", ["viewer_blocks_author", "author_blocks_viewer"]
    )
    def test_blocked_author_threads_excluded_from_counts(self, viewer, direction):
        blocked_author = _make_user("blockedauthor")
        allowed_author = _make_user("allowedauthor")
        category = _make_category()
        base = timezone.now() - timedelta(hours=2)
        allowed_thread, _ = _make_thread(allowed_author, category, title="ok")
        blocked_thread, _ = _make_thread(blocked_author, category, title="no")
        _set_created_at(Thread, allowed_thread.pk, base)
        _set_created_at(Thread, blocked_thread.pk, base + timedelta(hours=1))
        if direction == "viewer_blocks_author":
            _block(viewer, blocked_author)
        else:
            _block(blocked_author, viewer)
        categories = forum_categories_for_list(viewer)
        target = next(c for c in categories if c.pk == category.pk)
        assert target.topic_count == 1
        assert target.latest_activity == base

    def test_staff_counts_include_blocked_authors(self):
        staff = _make_user("staff", is_staff=True)
        author = _make_user("author")
        _block(author, staff)
        category = _make_category()
        _make_thread(author, category, title="staff thread")
        categories = forum_categories_for_list(staff)
        target = next(c for c in categories if c.pk == category.pk)
        assert target.topic_count == 1

    def test_search_blank_query_returns_all_categories(self, viewer):
        first = _make_category("Alpha", "alpha", "first")
        second = _make_category("Beta", "beta", "second")
        for query in ("", "   "):
            categories = search_forum_categories(viewer, query)
            assert [c.pk for c in categories] == [first.pk, second.pk]
            for category in categories:
                assert isinstance(category.topic_count, int)
                assert hasattr(category, "latest_activity")

    def test_search_matches_name_and_description(self, viewer):
        tech = _make_category("Technology", "technology", "latest gadgets")
        _make_category("Music", "music", "songs")
        by_name = search_forum_categories(viewer, "tech")
        assert [c.pk for c in by_name] == [tech.pk]
        by_description = search_forum_categories(viewer, "GADGETS")
        assert [c.pk for c in by_description] == [tech.pk]
        assert search_forum_categories(viewer, "nomatch") == []

    def test_category_list_query_count_does_not_grow(self, viewer):
        _warm_content_types()
        for index in range(2):
            category = _make_category(f"Count {index}", f"count-{index}", "")
            _make_thread(viewer, category, title=f"t{index}")
        with CaptureQueriesContext(connection) as small:
            forum_categories_for_list(viewer)
        small_count = len(small.captured_queries)
        for index in range(2, 20):
            category = _make_category(f"Count {index}", f"count-{index}", "")
            _make_thread(viewer, category, title=f"t{index}")
        with CaptureQueriesContext(connection) as large:
            forum_categories_for_list(viewer)
        large_count = len(large.captured_queries)
        assert large_count == small_count
        assert small_count <= 6


# ---------------------------------------------------------------------------
# explore_sections
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestExploreSections:
    @pytest.fixture
    def viewer(self):
        return _make_user("viewer")

    def test_always_returns_three_sections_in_order(self, viewer):
        sections = explore_sections(viewer)
        assert all(isinstance(section, ExploreSection) for section in sections)
        assert [section.key for section in sections] == [
            "active_forums",
            "recent_threads",
            "new_members",
        ]
        assert [section.more_url for section in sections] == [
            reverse("forums"),
            reverse("forums"),
            "/people/",
        ]
        for section in sections:
            assert section.title
            assert section.subtitle
            assert section.more_label
        assert sections[0].items == []
        assert sections[1].items == []
        assert [item.username for item in sections[2].items] == ["viewer"]

    def test_active_forums_sorted_capped_and_excludes_empty(self, viewer):
        base = timezone.now() - timedelta(hours=10)
        categories = []
        for index in range(8):
            category = _make_category(
                f"Activity {index}", f"activity-{index}", f"Desc {index}"
            )
            thread, _ = _make_thread(viewer, category, title=f"t{index}")
            _set_created_at(Thread, thread.pk, base + timedelta(hours=index))
            categories.append(category)
        _make_category("Empty forum", "empty-forum", "no threads")
        sections = explore_sections(viewer)
        active = sections[0].items
        assert len(active) == 6
        assert [item.title for item in active] == [
            "Activity 7",
            "Activity 6",
            "Activity 5",
            "Activity 4",
            "Activity 3",
            "Activity 2",
        ]
        for item in active:
            assert item.kind == "forum"
            assert item.show_subscribe is True
            assert isinstance(item.snippet, SafeString)
            assert item.timestamp is not None
            assert item.context_label == "Forum"
        assert all(item.title != "Empty forum" for item in active)

    def test_active_forums_excludes_blocked_authors_and_breaks_ties_by_pk(self, viewer):
        first = _make_category("Tie A", "tie-a", "a")
        second = _make_category("Tie B", "tie-b", "b")
        tied_at = timezone.now() - timedelta(hours=2)
        thread_a, _ = _make_thread(viewer, first, title="tie a thread")
        thread_b, _ = _make_thread(viewer, second, title="tie b thread")
        _set_created_at(Thread, thread_a.pk, tied_at)
        _set_created_at(Thread, thread_b.pk, tied_at)
        blocked = _make_user("blockedactivityauthor")
        _block(viewer, blocked)
        blocked_category = _make_category("Blocked activity", "blocked-activity", "c")
        blocked_thread, _ = _make_thread(blocked, blocked_category, title="blocked")
        _set_created_at(Thread, blocked_thread.pk, timezone.now())
        active = explore_sections(viewer)[0].items
        assert [item.title for item in active] == ["Tie A", "Tie B"]

    def test_recent_threads_capped_and_filters_hidden(self, viewer):
        category = _make_category()
        base = timezone.now() - timedelta(hours=20)
        for index in range(10):
            thread, _ = _make_thread(viewer, category, title=f"Recent {index}")
            _set_created_at(Thread, thread.pk, base + timedelta(minutes=index))
        blocked_author = _make_user("blockedauthor")
        _block(viewer, blocked_author)
        blocked_thread, _ = _make_thread(
            blocked_author, category, title="Blocked recent"
        )
        _set_created_at(Thread, blocked_thread.pk, base + timedelta(hours=5))
        private_owner = _make_user("privateowner")
        _set_privacy(
            private_owner,
            profile_visibility=Vis.PRIVATE,
            profile_posts_visibility=Vis.PRIVATE,
        )
        private_thread, _ = _make_profile_thread(
            private_owner, private_owner, title="Private recent"
        )
        _set_created_at(Thread, private_thread.pk, base + timedelta(hours=6))
        sections = explore_sections(viewer)
        recent = sections[1].items
        assert len(recent) == 8
        assert [item.title for item in recent] == [
            f"Recent {index}" for index in range(9, 1, -1)
        ]
        assert all(item.kind == "thread" for item in recent)
        assert all(item.show_subscribe is True for item in recent)
        titles = {item.title for item in recent}
        assert "Blocked recent" not in titles
        assert "Private recent" not in titles

    def test_new_members_capped_and_privacy_aware(self, viewer):
        base = timezone.now() - timedelta(hours=30)
        _set_created_at(User, viewer.pk, base)
        visible_users = []
        for index in range(1, 11):
            target = _make_user(f"visible{index}")
            _set_privacy(target, profile_visibility=Vis.PUBLIC)
            _set_created_at(User, target.pk, base + timedelta(hours=index))
            visible_users.append(target)
        hidden_private = _make_user("hiddenprivate")
        _set_privacy(hidden_private, profile_visibility=Vis.PRIVATE)
        _set_created_at(User, hidden_private.pk, base + timedelta(hours=20))
        hidden_mutuals = _make_user("hiddenmutuals")
        _set_privacy(hidden_mutuals, profile_visibility=Vis.MUTUALS)
        _set_created_at(User, hidden_mutuals.pk, base + timedelta(hours=21))
        hidden_blocked = _make_user("hiddenblocked")
        _set_privacy(hidden_blocked, profile_visibility=Vis.PUBLIC)
        _block(viewer, hidden_blocked)
        _set_created_at(User, hidden_blocked.pk, base + timedelta(hours=22))
        sections = explore_sections(viewer)
        members = sections[2].items
        assert len(members) == 8
        assert [item.username for item in members] == [
            f"visible{index}" for index in range(10, 2, -1)
        ]
        assert all(item.kind == "person" for item in members)
        assert all(item.show_subscribe is True for item in members)
        names = {item.username for item in members}
        assert "hiddenprivate" not in names
        assert "hiddenmutuals" not in names
        assert "hiddenblocked" not in names

    def test_marks_subscriptions_on_explore_items(self, viewer):
        category = _make_category("Subscribed forum", "subscribed-forum", "desc")
        thread, _ = _make_thread(viewer, category, title="Subscribed thread")
        member = _make_user("subscribedmember")
        _set_privacy(member, profile_visibility=Vis.PUBLIC)
        Subscription.objects.create(
            user=viewer,
            content_type=ContentType.objects.get_for_model(ForumCategory),
            object_id=category.pk,
        )
        Subscription.objects.create(
            user=viewer,
            content_type=ContentType.objects.get_for_model(Thread),
            object_id=thread.pk,
        )
        Subscription.objects.create(
            user=viewer,
            content_type=ContentType.objects.get_for_model(User),
            object_id=member.pk,
        )
        sections = explore_sections(viewer)
        assert sections[0].items[0].is_subscribed is True
        assert sections[1].items[0].is_subscribed is True
        member_item = next(
            item for item in sections[2].items if item.username == "subscribedmember"
        )
        assert member_item.is_subscribed is True


# ---------------------------------------------------------------------------
# check_search_rate_limit
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCheckSearchRateLimit:
    @pytest.fixture
    def viewer(self):
        return _make_user("viewer")

    def _request(self, user: Any):
        request = RequestFactory().get("/search/")
        request.user = user
        return request

    def test_allows_within_limit_and_blocks_over(self, viewer):
        request = self._request(viewer)
        with override_settings(SEARCH_RATE_LIMIT=2, SEARCH_RATE_WINDOW=60):
            first_allowed, first_retry = check_search_rate_limit(request)
            second_allowed, second_retry = check_search_rate_limit(request)
            third_allowed, third_retry = check_search_rate_limit(request)
        assert first_allowed is True
        assert second_allowed is True
        assert first_retry >= 1
        assert second_retry >= 1
        assert third_allowed is False
        assert third_retry > 0

    def test_fails_closed_and_logs_when_backend_raises(
        self, viewer, monkeypatch, caplog
    ):
        request = self._request(viewer)

        def boom(*args: object, **kwargs: object) -> tuple[bool, int]:
            raise RuntimeError("cache down")

        monkeypatch.setattr(search_service, "check_rate_limit", boom)
        with (
            override_settings(SEARCH_RATE_LIMIT=5, SEARCH_RATE_WINDOW=30),
            caplog.at_level(logging.ERROR, logger="forum.search"),
        ):
            allowed, retry_after = check_search_rate_limit(request)
        assert (allowed, retry_after) == (False, 30)
        records = [r for r in caplog.records if r.name == "forum.search"]
        assert records
        record = records[-1]
        assert record.getMessage() == "search.rate_limit.check_failed"
        assert getattr(record, "user_id", None) == viewer.pk
        assert getattr(record, "error_type", None) == "RuntimeError"
        assert record.exc_info is not None

    def test_action_namespaces_counter_and_reaches_rate_limit_key(
        self, viewer, monkeypatch
    ):
        request = self._request(viewer)
        captured: dict[str, object] = {}

        def fake_key(req: Any, action: str, **kwargs: Any) -> str:
            captured["action"] = action
            captured["identifier"] = kwargs.get("identifier")
            return f"key-{action}"

        monkeypatch.setattr(search_service, "rate_limit_key", fake_key)
        monkeypatch.setattr(
            search_service, "check_rate_limit", lambda *a, **k: (True, 1)
        )
        assert check_search_rate_limit(request, action="people") == (True, 1)
        assert captured == {"action": "people", "identifier": str(viewer.pk)}

    def test_returns_normalized_backend_tuple(self, viewer, monkeypatch):
        request = self._request(viewer)
        monkeypatch.setattr(
            search_service, "check_rate_limit", lambda *a, **k: (False, 12)
        )
        assert check_search_rate_limit(request) == (False, 12)
        monkeypatch.setattr(
            search_service, "check_rate_limit", lambda *a, **k: (False, 0)
        )
        assert check_search_rate_limit(request) == (False, 1)

    def test_uses_settings_defaults(self, viewer):
        request = self._request(viewer)
        with override_settings(SEARCH_RATE_LIMIT=1, SEARCH_RATE_WINDOW=15):
            first_allowed, _ = check_search_rate_limit(request)
            second_allowed, retry = check_search_rate_limit(request)
        assert first_allowed is True
        assert second_allowed is False
        assert 0 < retry <= 15
