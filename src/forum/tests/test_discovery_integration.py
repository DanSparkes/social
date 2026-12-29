"""Cross-surface integration tests for discovery, search, and navigation.

Covers the seams between Ticket 009 pieces that unit tests exercise in
isolation:

* Navigation journey across ``/``, ``/forums/``, ``/search/``, ``/people/``,
  and ``/explore/`` including HTMX inner-only fragments and real URLs.
* Visibility/privacy/block matrix cross-checked against the canonical
  ``graph.permissions`` helpers using real ``graph.services`` operations.
* Subscription state written by the real ``toggle_subscription`` view and
  read back by ``forum.search``.
* Rate limiting on the real ``search_view`` (200 -> 429, headers, partials,
  PII-free logs).
* Forums index search regression checks and the home Discover panel in both
  feed states.
"""

from __future__ import annotations

import html as html_module
import logging
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from dashboard.models import Subscription
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client, override_settings
from django.urls import reverse
from forum.models import ForumCategory, Post, Thread
from forum.search import (
    SEARCH_TYPES,
    SearchItem,
    explore_sections,
    people_directory,
    search,
    visible_people_queryset,
)
from graph.models import Block, Tier
from graph.permissions import can_view_profile, can_view_profile_posts
from graph.services import (
    accept_connection,
    block_user,
    request_connection,
    set_tier,
    unblock_user,
)
from identity.models import UserPrivacySettings

User = get_user_model()
Vis = UserPrivacySettings.Visibility

MATRIX_TOKEN = "matrixtoken"
EMAIL_TOKEN = "matrixemailsecret"
SEARCH_PATHS = ("/search/", "/people/", "/explore/")
SCENARIOS = (
    "anonymous",
    "unrelated",
    "self",
    "staff",
    "mutual",
    "trusted",
    "viewer_blocks",
    "target_blocks",
)
EMAIL_SCENARIOS = ("anonymous", "unrelated", "self", "staff")
VISIBILITY_VALUES = tuple(Vis.values)


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    """Isolate cache-backed rate limit counters between tests."""
    cache.clear()
    yield
    cache.clear()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_user(username: str, **extra: Any) -> User:
    email = extra.pop("email", f"{username}@example.com")
    user = User.objects.create_user(
        username=username,
        email=email,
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


def _set_privacy(user: User, **fields: object) -> None:
    UserPrivacySettings.objects.filter(user=user).update(**fields)
    user.refresh_from_db()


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


def _search_items(
    viewer: Any, query: str, search_type: str = "all"
) -> list[SearchItem]:
    results = search(viewer, query=query, search_type=search_type)
    return [item for group in results.groups for item in group.items]


def _template_names(response: Any) -> list[str]:
    return [template.name for template in response.templates]


def _query_params(url: str) -> dict[str, list[str]]:
    return parse_qs(urlparse(url).query, keep_blank_values=True)


def _extract_tag(content: str, tag_id: str) -> str:
    match = re.search(
        rf'<[a-z]+[^>]*id="{re.escape(tag_id)}"[^>]*>',
        content,
        flags=re.IGNORECASE | re.DOTALL,
    )
    assert match is not None, f"missing element with id={tag_id!r}"
    return match.group(0)


def _extract_tab_urls(content: str) -> dict[str, str]:
    nav_match = re.search(
        r'<nav aria-label="Search filters".*?</nav>',
        content,
        flags=re.DOTALL,
    )
    assert nav_match is not None, "search filter tabs nav missing"
    urls: dict[str, str] = {}
    for tag in re.findall(r"<a\b[^>]*>", nav_match.group(0), flags=re.DOTALL):
        hx_get = re.search(r'hx-get="([^"]+)"', tag)
        if hx_get is None:
            continue
        url = html_module.unescape(hx_get.group(1))
        params = _query_params(url)
        urls[params["type"][0]] = url
    return urls


def _discover_section(content: str) -> str:
    start = content.index('id="discover-panel"')
    end = content.index("</section>", start)
    return content[start:end]


def _setup_scenario(scene: str) -> tuple[Any, User]:
    """Create ``(viewer, target)`` using real ``graph.services`` calls."""
    if scene == "self":
        target = _make_user("target")
        return target, target
    target = _make_user("target")
    if scene == "anonymous":
        return AnonymousUser(), target
    if scene == "staff":
        return _make_user("staffviewer", is_staff=True), target
    viewer = _make_user("viewer")
    if scene == "unrelated":
        return viewer, target
    if scene == "mutual":
        request_connection(viewer, target)
        accept_connection(target, viewer)
        return viewer, target
    if scene == "trusted":
        request_connection(viewer, target)
        accept_connection(target, viewer)
        set_tier(target, viewer, Tier.TRUSTED)
        return viewer, target
    if scene == "viewer_blocks":
        block_user(viewer, target)
        return viewer, target
    if scene == "target_blocks":
        block_user(target, viewer)
        return viewer, target
    raise ValueError(f"Unknown scenario: {scene}")


def _viewer_for_email_scene(scene: str, target: User) -> Any:
    if scene == "anonymous":
        return AnonymousUser()
    if scene == "self":
        return target
    if scene == "staff":
        return _make_user("emailstaff", is_staff=True)
    return _make_user("emailviewer")


# ---------------------------------------------------------------------------
# a. Cross-surface navigation journey
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCrossSurfaceNavigationJourney:
    @pytest.fixture
    def journey(self) -> dict[str, Any]:
        viewer = _make_user("journeyviewer")
        _set_privacy(viewer, profile_visibility=Vis.PUBLIC)
        category = _make_category(
            "Journeytoken Forum",
            "journeytoken-forum",
            "journeytoken forum description",
        )
        thread, post = _make_thread(
            viewer,
            category,
            title="journeytoken thread title",
            content="<p>journeytoken post body</p>",
        )
        person = _make_user("journeyperson", bio="journeytoken bio")
        _set_privacy(person, profile_visibility=Vis.PUBLIC)
        return {
            "viewer": viewer,
            "category": category,
            "thread": thread,
            "post": post,
            "person": person,
            "client": _client_for(viewer),
        }

    def test_home_has_discover_panel_and_discovery_links(
        self, journey: dict[str, Any]
    ) -> None:
        response = journey["client"].get(reverse("home"))

        assert response.status_code == 200
        content = response.content.decode()
        assert 'id="discover-panel"' in content
        for href in ("/search/", "/explore/", "/people/", "/forums/"):
            assert f'href="{href}"' in content
        section = _discover_section(content)
        for href in ("/search/", "/explore/", "/people/", "/forums/"):
            assert f'href="{href}"' in section

    def test_forums_index_renders_counts_and_discovery_links(
        self, journey: dict[str, Any]
    ) -> None:
        response = journey["client"].get(reverse("forums"))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Journeytoken Forum" in content
        assert 'data-topic-count="1"' in content
        assert ">1</strong> topic" in content
        for href in ("/search/", "/explore/", "/people/"):
            assert f'href="{href}"' in content

    def test_full_search_page_has_single_targets(self, journey: dict[str, Any]) -> None:
        response = journey["client"].get("/search/?q=journeytoken")

        assert response.status_code == 200
        content = response.content.decode()
        assert content.count('id="search-results"') == 1
        assert content.count('id="search-type-input"') == 1
        assert 'id="search-input"' in content
        assert 'action="/search/"' in content

    def test_htmx_thread_tab_is_inner_only_with_oob_type_input(
        self, journey: dict[str, Any]
    ) -> None:
        response = journey["client"].get(
            "/search/?q=journeytoken&type=threads", HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert "<html" not in content
        assert 'id="search-results"' not in content
        type_input = _extract_tag(content, "search-type-input")
        assert 'value="threads"' in type_input
        assert 'hx-swap-oob="true"' in type_input
        thread_url = reverse(
            "thread_detail",
            args=[journey["category"].slug, journey["thread"].pk],
        )
        assert f'href="{thread_url}"' in content
        assert "journeytoken thread title" in content
        assert reverse("profile", args=["journeyperson"]) not in content

    def test_each_tab_returns_valid_fragment_with_matching_results(
        self, journey: dict[str, Any]
    ) -> None:
        client = journey["client"]
        full = client.get("/search/?q=journeytoken")
        assert full.status_code == 200
        tab_urls = _extract_tab_urls(full.content.decode())
        assert set(tab_urls) == set(SEARCH_TYPES)
        assert set(tab_urls) == {"all", "forums", "threads", "posts", "people"}

        forum_url = reverse("forum_detail", args=[journey["category"].slug])
        thread_url = reverse(
            "thread_detail",
            args=[journey["category"].slug, journey["thread"].pk],
        )
        person_url = reverse("profile", args=["journeyperson"])

        expected_groups = {
            "all": ["forums", "threads", "posts", "people"],
            "forums": ["forums"],
            "threads": ["threads"],
            "posts": ["posts"],
            "people": ["people"],
        }
        for tab_type, url in tab_urls.items():
            params = _query_params(url)
            assert params["q"] == ["journeytoken"]
            assert params["type"] == [tab_type]
            response = client.get(url, HTTP_HX_REQUEST="true")
            assert response.status_code == 200
            content = response.content.decode()
            assert "<html" not in content
            assert 'id="search-results"' not in content
            assert "<mark>journeytoken</mark>" in content
            results = response.context["results"]
            assert results.search_type == tab_type
            assert [group.key for group in results.groups] == expected_groups[tab_type]
            type_input = _extract_tag(content, "search-type-input")
            assert f'value="{tab_type}"' in type_input
            assert 'hx-swap-oob="true"' in type_input
            if tab_type in ("all", "forums"):
                assert f'href="{forum_url}"' in content
            else:
                assert f'href="{forum_url}"' not in content
            if tab_type in ("all", "threads", "posts"):
                assert f'href="{thread_url}"' in content
            else:
                assert f'href="{thread_url}"' not in content
            if tab_type in ("all", "posts"):
                assert "post body" in content
            else:
                assert "post body" not in content
            if tab_type in ("all", "people"):
                assert f'href="{person_url}"' in content
            else:
                assert f'href="{person_url}"' not in content

    def test_every_search_result_url_resolves_200(
        self, journey: dict[str, Any]
    ) -> None:
        viewer = journey["viewer"]
        clients = journey["client"]
        all_items = _search_items(viewer, "journeytoken", "all")
        assert {item.kind for item in all_items} == {
            "forum",
            "thread",
            "post",
            "person",
        }
        items = list(all_items)
        for search_type in ("forums", "threads", "posts", "people"):
            items.extend(_search_items(viewer, "journeytoken", search_type))
        urls = {item.url for item in items}
        assert reverse("forum_detail", args=[journey["category"].slug]) in urls
        assert (
            reverse(
                "thread_detail",
                args=[journey["category"].slug, journey["thread"].pk],
            )
            in urls
        )
        assert reverse("profile", args=["journeyperson"]) in urls
        for url in sorted(urls):
            response = clients.get(url)
            assert response.status_code == 200, url

    def test_people_directory_full_and_htmx(self, journey: dict[str, Any]) -> None:
        client = journey["client"]
        full = client.get("/people/")
        assert full.status_code == 200
        full_content = full.content.decode()
        assert full_content.count('id="people-results"') == 1
        assert "journeyperson" in full_content
        assert "journeyviewer" in full_content

        filtered = client.get("/people/?q=journeyperson")
        assert filtered.status_code == 200
        filtered_content = filtered.content.decode()
        assert "journeyperson" in filtered_content
        assert [item.username for item in filtered.context["page_data"].items] == [
            "journeyperson"
        ]
        assert filtered.context["page_data"].total_count == 1

        htmx = client.get("/people/?q=journeyperson", HTTP_HX_REQUEST="true")
        assert htmx.status_code == 200
        names = _template_names(htmx)
        assert "forum/partials/people_results.html" in names
        assert "people.html" not in names
        htmx_content = htmx.content.decode()
        assert "<html" not in htmx_content
        assert 'id="people-results"' not in htmx_content
        assert 'id="people-search"' not in htmx_content
        assert "journeyperson" in htmx_content
        assert "journeyviewer" not in htmx_content
        assert reverse("profile", args=["journeyperson"]) in htmx_content

    def test_people_directory_pagination_service_and_view(
        self, journey: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        viewer = journey["viewer"]
        for index in range(3):
            extra = _make_user(f"journeyextra{index}")
            _set_privacy(extra, profile_visibility=Vis.PUBLIC)

        page_one = people_directory(viewer, per_page=2)
        assert page_one.num_pages == 3
        assert page_one.page == 1
        assert page_one.previous_page is None
        assert page_one.next_page == 2
        assert len(page_one.items) == 2
        page_two = people_directory(viewer, per_page=2, page=2)
        assert page_two.page == 2
        assert page_two.previous_page == 1
        assert page_two.next_page == 3
        assert {item.object_id for item in page_one.items}.isdisjoint(
            {item.object_id for item in page_two.items}
        )

        real_people_directory = people_directory
        monkeypatch.setattr(
            "forum.discovery_views.people_directory",
            lambda viewer_arg, query="", page=1: real_people_directory(
                viewer_arg, query=query, page=page, per_page=2
            ),
        )
        response = journey["client"].get("/people/?page=2")
        assert response.status_code == 200
        assert response.context["page_data"].page == 2
        assert response.context["page_data"].num_pages == 3
        assert _query_params(response.context["prev_url"]) == {
            "q": [""],
            "page": ["1"],
        }
        assert _query_params(response.context["next_url"]) == {
            "q": [""],
            "page": ["3"],
        }
        content = response.content.decode()
        assert "Page 2 of 3" in content
        assert 'hx-target="#people-results"' in content
        assert 'hx-push-url="true"' in content

    def test_explore_sections_and_more_links(self, journey: dict[str, Any]) -> None:
        expected = explore_sections(journey["viewer"])
        assert [section.key for section in expected] == [
            "active_forums",
            "recent_threads",
            "new_members",
        ]
        response = journey["client"].get(reverse("explore"))
        assert response.status_code == 200
        content = response.content.decode()
        for section in expected:
            assert section.title in content
            assert section.subtitle in content
            assert f'href="{section.more_url}"' in content
            more_response = journey["client"].get(section.more_url)
            assert more_response.status_code == 200, section.more_url
        assert "Journeytoken Forum" in content
        assert "journeytoken thread title" in content
        assert "journeyperson" in content

    @pytest.mark.parametrize("path", SEARCH_PATHS)
    def test_anonymous_redirects_to_login(self, path: str) -> None:
        response = Client().get(path)

        assert response.status_code == 302
        assert response["Location"].startswith("/login/")


# ---------------------------------------------------------------------------
# b. Permission matrix cross-checked against graph.permissions
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("scene", SCENARIOS)
@pytest.mark.parametrize("profile_visibility", VISIBILITY_VALUES)
def test_people_surfaces_match_can_view_profile(
    scene: str, profile_visibility: str
) -> None:
    viewer, target = _setup_scenario(scene)
    _set_privacy(target, profile_visibility=profile_visibility)
    expected = can_view_profile(viewer, target, audit=False)

    queryset_names = set(
        visible_people_queryset(viewer, target.username).values_list(
            "username", flat=True
        )
    )
    assert (target.username in queryset_names) is expected

    directory_names = {
        item.username
        for item in people_directory(viewer, query=target.username, per_page=100).items
    }
    assert (target.username in directory_names) is expected

    search_names = {
        item.username for item in _search_items(viewer, target.username, "people")
    }
    assert (target.username in search_names) is expected


@pytest.mark.django_db
@pytest.mark.parametrize("scene", SCENARIOS)
@pytest.mark.parametrize("profile_visibility", VISIBILITY_VALUES)
@pytest.mark.parametrize("posts_visibility", VISIBILITY_VALUES)
def test_profile_space_threads_and_posts_match_can_view_profile_posts(
    scene: str, profile_visibility: str, posts_visibility: str
) -> None:
    viewer, target = _setup_scenario(scene)
    _set_privacy(
        target,
        profile_visibility=profile_visibility,
        profile_posts_visibility=posts_visibility,
    )
    profile_thread, profile_post = _make_profile_thread(
        target,
        target,
        title=f"{MATRIX_TOKEN} profile thread",
        content=f"<p>{MATRIX_TOKEN} profile post</p>",
    )
    expected = can_view_profile_posts(viewer, target, audit=False)

    thread_ids = {
        item.object_id
        for item in _search_items(viewer, MATRIX_TOKEN, "threads")
        if item.kind == "thread"
    }
    assert (profile_thread.pk in thread_ids) is expected

    post_ids = {item.object_id for item in _search_items(viewer, MATRIX_TOKEN, "posts")}
    assert (profile_post.pk in post_ids) is expected


@pytest.mark.django_db
@pytest.mark.parametrize("scene", SCENARIOS)
def test_category_threads_and_posts_follow_forum_block_rules(scene: str) -> None:
    viewer, target = _setup_scenario(scene)
    # Profile privacy must not restrict forum-space content.
    _set_privacy(
        target,
        profile_visibility=Vis.PRIVATE,
        profile_posts_visibility=Vis.PRIVATE,
    )
    category = _make_category("Matrix Forum", "matrix-forum", "matrix description")
    thread, post = _make_thread(
        target,
        category,
        title=f"{MATRIX_TOKEN} category thread",
        content=f"<p>{MATRIX_TOKEN} category post</p>",
    )
    expected_visible = scene not in ("viewer_blocks", "target_blocks")

    thread_ids = {
        item.object_id
        for item in _search_items(viewer, MATRIX_TOKEN, "threads")
        if item.kind == "thread"
    }
    assert (thread.pk in thread_ids) is expected_visible

    post_ids = {item.object_id for item in _search_items(viewer, MATRIX_TOKEN, "posts")}
    assert (post.pk in post_ids) is expected_visible

    if getattr(viewer, "is_authenticated", False):
        response = _client_for(viewer).get(
            reverse("thread_detail", args=[category.slug, thread.pk])
        )
        if expected_visible:
            assert response.status_code == 200
        else:
            assert response.status_code == 404


@pytest.mark.django_db
@pytest.mark.parametrize("scene", SCENARIOS)
def test_missing_privacy_settings_hidden_except_self_and_staff(scene: str) -> None:
    viewer, target = _setup_scenario(scene)
    UserPrivacySettings.objects.filter(user=target).delete()
    # Reverse one-to-one relations are cached on the instance created by the
    # post_save signal; reload so permission helpers see the missing row.
    target = User.objects.get(pk=target.pk)
    profile_thread, profile_post = _make_profile_thread(
        target,
        target,
        title=f"{MATRIX_TOKEN} missing profile thread",
        content=f"<p>{MATRIX_TOKEN} missing profile post</p>",
    )

    expected_profile = can_view_profile(viewer, target, audit=False)
    assert expected_profile is (scene in ("self", "staff"))
    queryset_names = set(
        visible_people_queryset(viewer, target.username).values_list(
            "username", flat=True
        )
    )
    assert (target.username in queryset_names) is expected_profile
    directory_names = {
        item.username
        for item in people_directory(viewer, query=target.username, per_page=100).items
    }
    assert (target.username in directory_names) is expected_profile

    expected_posts = can_view_profile_posts(viewer, target, audit=False)
    thread_ids = {
        item.object_id
        for item in _search_items(viewer, MATRIX_TOKEN, "threads")
        if item.kind == "thread"
    }
    post_ids = {item.object_id for item in _search_items(viewer, MATRIX_TOKEN, "posts")}
    assert (profile_thread.pk in thread_ids) is expected_posts
    assert (profile_post.pk in post_ids) is expected_posts


@pytest.mark.django_db
@pytest.mark.parametrize("scene", EMAIL_SCENARIOS)
def test_people_surfaces_never_match_or_render_email(scene: str) -> None:
    target = _make_user("emailtarget", email=f"{EMAIL_TOKEN}@private.example")
    _set_privacy(target, profile_visibility=Vis.PUBLIC)
    viewer = _viewer_for_email_scene(scene, target)

    assert list(visible_people_queryset(viewer, EMAIL_TOKEN)) == []
    assert _search_items(viewer, EMAIL_TOKEN, "people") == []
    assert list(visible_people_queryset(viewer, "emailtarget")) == [target]

    if not getattr(viewer, "is_authenticated", False):
        return
    client = _client_for(viewer)
    directory_html = client.get("/people/").content.decode()
    assert EMAIL_TOKEN not in directory_html
    assert "private.example" not in directory_html
    assert "emailtarget" in directory_html

    for path in (
        f"/people/?q={EMAIL_TOKEN}",
        f"/search/?q={EMAIL_TOKEN}&type=people",
        f"/search/?q={EMAIL_TOKEN}",
    ):
        response = client.get(path)
        assert response.status_code == 200
        content = response.content.decode()
        assert "private.example" not in content
        # The query itself is echoed safely; the email is never stored in it.
        assert EMAIL_TOKEN in content
        if "/people/" in path:
            assert response.context["page_data"].total_count == 0
        else:
            assert response.context["results"].total_count == 0
        if scene != "self":
            # Self owns the navbar "Your Space" link to /u/emailtarget/.
            assert "emailtarget" not in content

    explore_content = client.get("/explore/").content.decode()
    assert EMAIL_TOKEN not in explore_content
    assert "private.example" not in explore_content

    htmx_response = client.get("/people/", HTTP_HX_REQUEST="true")
    assert htmx_response.status_code == 200
    htmx_content = htmx_response.content.decode()
    assert EMAIL_TOKEN not in htmx_content
    assert "private.example" not in htmx_content

    search_html = client.get("/search/?q=emailtarget&type=people").content.decode()
    assert "emailtarget" in search_html
    assert "private.example" not in search_html


@pytest.mark.django_db
def test_blocks_in_both_directions_hide_person_and_all_content() -> None:
    viewer = _make_user("blockviewer")
    _set_privacy(viewer, profile_visibility=Vis.PUBLIC)
    target = _make_user("blocktarget")
    _set_privacy(
        target,
        profile_visibility=Vis.PUBLIC,
        profile_posts_visibility=Vis.PUBLIC,
    )
    User.objects.filter(pk=target.pk).update(bio=f"{MATRIX_TOKEN} bio")
    category = _make_category(
        f"{MATRIX_TOKEN} Forum",
        f"{MATRIX_TOKEN}-forum",
        f"{MATRIX_TOKEN} description",
    )
    category_thread, category_post = _make_thread(
        target,
        category,
        title=f"{MATRIX_TOKEN} category thread",
        content=f"<p>{MATRIX_TOKEN} category post</p>",
    )
    profile_thread, profile_post = _make_profile_thread(
        target,
        target,
        title=f"{MATRIX_TOKEN} profile thread",
        content=f"<p>{MATRIX_TOKEN} profile post</p>",
    )
    client = _client_for(viewer)

    def _assert_excluded() -> None:
        assert target not in list(visible_people_queryset(viewer))
        assert target.pk not in {
            item.object_id for item in people_directory(viewer).items
        }
        excluded_pairs = {
            ("thread", category_thread.pk),
            ("thread", profile_thread.pk),
            ("post", category_post.pk),
            ("post", profile_post.pk),
            ("person", target.pk),
        }
        for search_type in ("people", "threads", "posts", "all"):
            items = _search_items(viewer, MATRIX_TOKEN, search_type)
            assert not {(item.kind, item.object_id) for item in items} & excluded_pairs
            assert all(
                item.url != reverse("profile", args=[target.username]) for item in items
            )
        sections = {section.key: section for section in explore_sections(viewer)}
        assert category.pk not in {
            item.object_id for item in sections["active_forums"].items
        }
        recent_ids = {item.object_id for item in sections["recent_threads"].items}
        assert category_thread.pk not in recent_ids
        assert profile_thread.pk not in recent_ids
        member_ids = {item.object_id for item in sections["new_members"].items}
        assert target.pk not in member_ids
        assert target.username not in {
            item.username for item in sections["new_members"].items
        }
        for path in (
            f"/search/?q={MATRIX_TOKEN}",
            "/people/",
            "/explore/",
        ):
            response = client.get(path)
            assert response.status_code == 200
            content = response.content.decode()
            assert "blocktarget" not in content
            assert f"{MATRIX_TOKEN} profile thread" not in content
            assert f"{MATRIX_TOKEN} category thread" not in content

    block_user(viewer, target)
    assert Block.objects.filter(
        blocker=viewer, blocked=target, removed_at__isnull=True
    ).exists()
    _assert_excluded()

    block_user(target, viewer)
    assert Block.objects.filter(
        blocker=target, blocked=viewer, removed_at__isnull=True
    ).exists()
    _assert_excluded()

    # Removing only one direction still excludes while the other block is active.
    unblock_user(viewer, target)
    assert not Block.objects.filter(
        blocker=viewer, blocked=target, removed_at__isnull=True
    ).exists()
    _assert_excluded()

    unblock_user(target, viewer)
    assert (
        not Block.objects.filter(removed_at__isnull=True)
        .filter(blocker__in=[viewer, target], blocked__in=[viewer, target])
        .exists()
    )

    assert target in list(visible_people_queryset(viewer))
    assert target.pk in {item.object_id for item in people_directory(viewer).items}
    sections = {section.key: section for section in explore_sections(viewer)}
    assert target.pk in {item.object_id for item in sections["new_members"].items}
    assert category_thread.pk in {
        item.object_id for item in sections["recent_threads"].items
    }
    assert category.pk in {item.object_id for item in sections["active_forums"].items}
    all_items = _search_items(viewer, MATRIX_TOKEN, "all")
    all_pairs = {(item.kind, item.object_id) for item in all_items}
    assert {
        ("thread", category_thread.pk),
        ("thread", profile_thread.pk),
        ("post", category_post.pk),
        ("post", profile_post.pk),
        ("person", target.pk),
    } <= all_pairs


# ---------------------------------------------------------------------------
# c. Subscription state integration (real toggle_subscription view)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSubscriptionIntegration:
    def test_forum_and_thread_toggle_updates_search_state_and_card(self) -> None:
        viewer = _make_user("subviewer")
        category = _make_category(
            "subforumtoken Forum",
            "subforumtoken-forum",
            "subforumtoken description",
        )
        thread, _ = _make_thread(
            viewer,
            category,
            title="subthreadtoken Thread",
            content="<p>subthreadtoken body</p>",
        )
        client = _client_for(viewer)
        forum_ct_id = ContentType.objects.get_for_model(ForumCategory).pk
        thread_ct_id = ContentType.objects.get_for_model(Thread).pk
        toggle_url = reverse("toggle_subscription")

        forum_item = _search_items(viewer, "subforumtoken", "forums")[0]
        assert forum_item.kind == "forum"
        assert forum_item.content_type_id == forum_ct_id
        assert forum_item.object_id == category.pk
        assert forum_item.is_subscribed is False
        assert forum_item.show_subscribe is True
        threads_item = _search_items(viewer, "subthreadtoken", "threads")[0]
        assert threads_item.content_type_id == thread_ct_id
        assert threads_item.object_id == thread.pk
        assert threads_item.is_subscribed is False

        before_html = client.get(
            "/search/?q=subforumtoken&type=forums", HTTP_HX_REQUEST="true"
        ).content.decode()
        assert "Unsubscribe" not in before_html
        assert "Subscribe" in before_html
        assert 'aria-pressed="false"' in before_html

        for item in (forum_item, threads_item):
            toggle = client.post(
                toggle_url,
                {
                    "content_type": str(item.content_type_id),
                    "object_id": str(item.object_id),
                },
                HTTP_HX_REQUEST="true",
            )
            assert toggle.status_code == 200
            assert Subscription.objects.filter(
                user=viewer,
                content_type_id=item.content_type_id,
                object_id=item.object_id,
            ).exists()

        refreshed_forum = _search_items(viewer, "subforumtoken", "forums")[0]
        assert refreshed_forum.is_subscribed is True
        refreshed_thread = _search_items(viewer, "subthreadtoken", "threads")[0]
        assert refreshed_thread.is_subscribed is True

        subscribed_html = client.get(
            "/search/?q=subforumtoken&type=forums", HTTP_HX_REQUEST="true"
        ).content.decode()
        assert "Unsubscribe" in subscribed_html
        assert 'aria-pressed="true"' in subscribed_html
        thread_html = client.get(
            "/search/?q=subthreadtoken&type=threads", HTTP_HX_REQUEST="true"
        ).content.decode()
        assert "Unsubscribe" in thread_html

        unsubscribed = client.post(
            toggle_url,
            {
                "content_type": str(forum_item.content_type_id),
                "object_id": str(forum_item.object_id),
            },
            HTTP_HX_REQUEST="true",
        )
        assert unsubscribed.status_code == 200
        assert not Subscription.objects.filter(
            user=viewer,
            content_type_id=forum_item.content_type_id,
            object_id=forum_item.object_id,
        ).exists()
        after_unsubscribe = _search_items(viewer, "subforumtoken", "forums")[0]
        assert after_unsubscribe.is_subscribed is False
        after_html = client.get(
            "/search/?q=subforumtoken&type=forums", HTTP_HX_REQUEST="true"
        ).content.decode()
        assert "Unsubscribe" not in after_html
        assert 'aria-pressed="false"' in after_html
        assert "Subscribe" in after_html

    def test_people_subscription_toggle_updates_search_state_and_card(self) -> None:
        viewer = _make_user("personviewer")
        target = _make_user("subpersonlink", bio="subpersontoken bio")
        leader = _make_user("subpersonleader", bio="subpersontoken bio")
        _set_privacy(target, profile_visibility=Vis.PUBLIC)
        _set_privacy(leader, profile_visibility=Vis.PUBLIC)
        client = _client_for(viewer)
        user_ct_id = ContentType.objects.get_for_model(User).pk
        toggle_url = reverse("toggle_subscription")

        items = {
            item.username: item
            for item in _search_items(viewer, "subpersontoken", "people")
        }
        item = items["subpersonlink"]
        assert item.content_type_id == user_ct_id
        assert item.object_id == target.pk
        assert item.show_subscribe is True
        assert item.is_subscribed is False
        assert items["subpersonleader"].is_subscribed is False

        before_html = client.get(
            "/search/?q=subpersontoken&type=people", HTTP_HX_REQUEST="true"
        ).content.decode()
        assert before_html.count("Subscribe") >= 2
        assert "Unsubscribe" not in before_html

        toggle = client.post(
            toggle_url,
            {
                "content_type": str(item.content_type_id),
                "object_id": str(item.object_id),
            },
            HTTP_HX_REQUEST="true",
        )
        assert toggle.status_code == 200
        assert Subscription.objects.filter(
            user=viewer,
            content_type_id=user_ct_id,
            object_id=target.pk,
        ).exists()
        refreshed = {
            entry.username: entry
            for entry in _search_items(viewer, "subpersontoken", "people")
        }
        assert refreshed["subpersonlink"].is_subscribed is True
        assert refreshed["subpersonleader"].is_subscribed is False

        subscribed_html = client.get(
            "/search/?q=subpersontoken&type=people", HTTP_HX_REQUEST="true"
        ).content.decode()
        assert "Unsubscribe" in subscribed_html
        assert 'aria-pressed="true"' in subscribed_html

        toggle_off = client.post(
            toggle_url,
            {
                "content_type": str(item.content_type_id),
                "object_id": str(item.object_id),
            },
            HTTP_HX_REQUEST="true",
        )
        assert toggle_off.status_code == 200
        assert not Subscription.objects.filter(
            user=viewer,
            content_type_id=user_ct_id,
            object_id=target.pk,
        ).exists()
        after = {
            entry.username: entry
            for entry in _search_items(viewer, "subpersontoken", "people")
        }
        assert after["subpersonlink"].is_subscribed is False
        after_html = client.get(
            "/search/?q=subpersontoken&type=people", HTTP_HX_REQUEST="true"
        ).content.decode()
        assert "Unsubscribe" not in after_html
        assert 'aria-pressed="false"' in after_html

    def test_self_and_anonymous_cannot_subscribe_to_self_in_people(
        self,
    ) -> None:
        viewer = _make_user("selfviewer")
        _set_privacy(viewer, profile_visibility=Vis.PUBLIC)
        self_item = _search_items(viewer, "selfviewer", "people")[0]
        assert self_item.object_id == viewer.pk
        assert self_item.show_subscribe is False
        html = (
            _client_for(viewer)
            .get("/search/?q=selfviewer&type=people", HTTP_HX_REQUEST="true")
            .content.decode()
        )
        assert reverse("toggle_subscription") not in html

        anonymous_items = _search_items(AnonymousUser(), "selfviewer", "people")
        assert anonymous_items
        assert all(item.show_subscribe is False for item in anonymous_items)


# ---------------------------------------------------------------------------
# d. Rate limit integration on the real search_view
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestSearchRateLimitIntegration:
    def test_within_limit_200_over_limit_429_and_per_viewer_quota(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        viewer = _make_user("rateviewer")
        other = _make_user("rateother")
        client = _client_for(viewer)
        other_client = _client_for(other)
        raw_token = "ratelimitrawtoken"

        with override_settings(SEARCH_RATE_LIMIT=2, SEARCH_RATE_WINDOW=60):
            first = client.get("/search/?q=first")
            second = client.get("/search/?q=second")
            assert first.status_code == 200
            assert second.status_code == 200

            with caplog.at_level(logging.INFO, logger="forum.discovery_views"):
                limited = client.get(f"/search/?q={raw_token}")

            assert limited.status_code == 429
            retry_after = limited["Retry-After"]
            assert retry_after.isdigit()
            assert int(retry_after) >= 1
            assert raw_token not in caplog.text
            records = [
                record
                for record in caplog.records
                if record.name == "forum.discovery_views"
                and record.getMessage() == "search.rate_limited"
            ]
            assert records
            record = records[-1]
            assert getattr(record, "user_id", None) == viewer.pk
            assert getattr(record, "query_length", None) == len(raw_token)
            assert getattr(record, "search_type", None) == "all"
            assert getattr(record, "retry_after", None) == int(retry_after)

            other_response = other_client.get("/search/?q=other")
            assert other_response.status_code == 200

    def test_htmx_rate_limited_returns_429_inner_fragment(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        viewer = _make_user("ratehtmxviewer")
        client = _client_for(viewer)
        raw_token = "ratehtmxrawtoken"

        with override_settings(SEARCH_RATE_LIMIT=1, SEARCH_RATE_WINDOW=60):
            allowed = client.get("/search/?q=warmup")
            assert allowed.status_code == 200
            with caplog.at_level(logging.INFO, logger="forum.discovery_views"):
                limited = client.get(f"/search/?q={raw_token}", HTTP_HX_REQUEST="true")

        assert limited.status_code == 429
        retry_after = limited["Retry-After"]
        assert retry_after.isdigit()
        assert int(retry_after) >= 1
        names = _template_names(limited)
        assert "forum/partials/search_rate_limited.html" in names
        assert "search.html" not in names
        content = limited.content.decode()
        assert "<html" not in content
        assert 'id="search-results"' not in content
        assert 'id="search-type-input"' not in content
        assert raw_token not in content
        assert "Search is on a short break" in content
        assert "Too many searches" in content
        assert f"{int(retry_after)} seconds" in content
        assert "search-rate-limited-heading" in content
        assert raw_token not in caplog.text

    def test_full_page_rate_limited_returns_429_search_page(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        viewer = _make_user("ratefullviewer")
        client = _client_for(viewer)

        with override_settings(SEARCH_RATE_LIMIT=1, SEARCH_RATE_WINDOW=60):
            allowed = client.get("/search/?q=warmup")
            assert allowed.status_code == 200
            with caplog.at_level(logging.INFO, logger="forum.discovery_views"):
                limited = client.get("/search/?q=fullpagerawtoken")

        assert limited.status_code == 429
        retry_after = limited["Retry-After"]
        assert retry_after.isdigit()
        assert int(retry_after) >= 1
        names = _template_names(limited)
        assert "search.html" in names
        content = limited.content.decode()
        assert "<html" in content
        assert 'id="search-rate-limited-heading"' in content
        assert "Search is on a short break" in content
        assert "Too many searches" in content
        assert limited.context["rate_limited"] is True
        assert limited.context["results"] is None
        assert len(limited.context["tabs"]) == len(SEARCH_TYPES)
        assert "fullpagerawtoken" not in caplog.text

    def test_people_and_explore_have_independent_quotas(self) -> None:
        viewer = _make_user("ratequota")
        client = _client_for(viewer)

        with override_settings(SEARCH_RATE_LIMIT=1, SEARCH_RATE_WINDOW=60):
            assert client.get("/search/?q=quota").status_code == 200
            assert client.get("/search/?q=quota").status_code == 429

            first_people = client.get("/people/")
            second_people = client.get("/people/")
            assert first_people.status_code == 200
            assert second_people.status_code == 429
            people_retry = second_people["Retry-After"]
            assert people_retry.isdigit()
            assert int(people_retry) >= 1
            assert "Search is on a short break" in second_people.content.decode()

            first_explore = client.get("/explore/")
            second_explore = client.get("/explore/")
            assert first_explore.status_code == 200
            assert second_explore.status_code == 429
            explore_retry = second_explore["Retry-After"]
            assert explore_retry.isdigit()
            assert int(explore_retry) >= 1
            content = second_explore.content.decode()
            assert "Explore is on a short break" in content
            assert "Too many requests right now" in content
            assert 'id="explore-active_forums-heading"' not in content


# ---------------------------------------------------------------------------
# e. Regression checks on forum search and home states
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestForumSearchAndHomeRegression:
    def test_forums_search_matches_description_and_shows_topic_count(
        self,
    ) -> None:
        viewer = _make_user("forumsearchviewer")
        category = _make_category(
            "Gardening", "gardening", "Grow your own vegetables at home"
        )
        _make_category("Music", "music", "Songs and bands")
        _make_thread(viewer, category, title="Tomatoes", content="<p>seed</p>")
        _make_thread(viewer, category, title="Beans", content="<p>seed</p>")

        response = _client_for(viewer).get(
            reverse("search_forums"), {"q": "vegetables"}
        )

        assert response.status_code == 200
        categories = list(response.context["categories"])
        assert [entry.pk for entry in categories] == [category.pk]
        assert getattr(categories[0], "topic_count", None) == 2
        content = response.content.decode()
        assert "Gardening" in content
        assert "Music" not in content
        assert 'data-topic-count="2"' in content
        assert ">2</strong> topics" in content

    def test_forums_search_no_match_and_long_query(self) -> None:
        viewer = _make_user("forumsearchviewer")
        _make_category("General Discussion", "general-discussion", "Anything")
        client = _client_for(viewer)

        no_match = client.get(reverse("search_forums"), {"q": "NonexistentTopic"})
        assert no_match.status_code == 200
        assert "No forums yet" in no_match.content.decode()
        assert list(no_match.context["categories"]) == []

        long_query = client.get(reverse("search_forums"), {"q": "a" * 1000})
        assert long_query.status_code == 200
        assert "No forums yet" in long_query.content.decode()

    @pytest.mark.parametrize("has_subscription", [False, True])
    def test_home_discover_panel_renders_in_both_feed_states(
        self, has_subscription: bool
    ) -> None:
        viewer = _make_user("homeviewer")
        if has_subscription:
            category = _make_category("Feed Forum", "feed-forum", "Feed talk")
            Subscription.objects.create(
                user=viewer,
                content_type=ContentType.objects.get_for_model(ForumCategory),
                object_id=category.pk,
            )

        response = _client_for(viewer).get(reverse("home"))

        assert response.status_code == 200
        assert response.context["has_subscriptions"] is has_subscription
        content = response.content.decode()
        assert content.count('id="discover-panel"') == 1
        section = _discover_section(content)
        assert "Discover" in section
        for href in ("/search/", "/explore/", "/people/", "/forums/"):
            assert f'href="{href}"' in section
