"""View tests for global search, people directory, and Explore."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client
from django.urls import resolve, reverse
from forum.models import ForumCategory, Post, Thread
from forum.search import (
    SEARCH_TYPES,
    explore_sections,
    people_directory,
    search,
)
from graph.models import Block
from identity.models import UserPrivacySettings

User = get_user_model()
Vis = UserPrivacySettings.Visibility


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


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


def _client_for(user: User) -> Client:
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


def _block(blocker: User, blocked: User) -> Block:
    return Block.objects.create(blocker=blocker, blocked=blocked)


def _template_names(response: Any) -> list[str]:
    return [template.name for template in response.templates]


def _query_params(url: str) -> dict[str, list[str]]:
    return parse_qs(urlparse(url).query, keep_blank_values=True)


class TestDiscoveryUrls:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("search", "/search/"),
            ("people_directory", "/people/"),
            ("explore", "/explore/"),
        ],
    )
    def test_named_routes_reverse(self, name: str, expected: str) -> None:
        assert reverse(name) == expected
        assert resolve(expected).url_name == name

    @pytest.mark.django_db
    def test_unknown_type_falls_back_to_all(self) -> None:
        viewer = _make_user("viewer")

        response = _client_for(viewer).get("/search/?q=anything&type=whatever")

        assert response.status_code == 200
        assert response.context["results"].search_type == "all"
        assert response.context["search_type"] == "all"
        active = [tab["key"] for tab in response.context["tabs"] if tab["active"]]
        assert active == ["all"]


@pytest.mark.django_db
class TestAuthAndMethodGuards:
    @pytest.mark.parametrize("path", ["/search/", "/people/", "/explore/"])
    def test_anonymous_redirects_to_login(self, path: str) -> None:
        response = Client().get(path)

        assert response.status_code == 302
        assert response["Location"].startswith("/login/")

    @pytest.mark.parametrize("path", ["/search/", "/people/", "/explore/"])
    def test_post_not_allowed(self, path: str) -> None:
        viewer = _make_user("viewer")

        response = _client_for(viewer).post(path)

        assert response.status_code == 405


@pytest.mark.django_db
class TestSearchViewModes:
    @pytest.fixture
    def viewer(self) -> User:
        return _make_user("viewer")

    @pytest.fixture
    def shared_content(self, viewer: User) -> dict[str, Any]:
        category = _make_category(
            "sharedtoken Forum",
            "sharedtoken-forum",
            "sharedtoken description",
        )
        thread, post = _make_thread(
            viewer,
            category,
            title="sharedtoken Thread",
            content="<p>sharedtoken Post body</p>",
        )
        person = _make_user("sharedtokenuser", bio="sharedtoken bio")
        return {
            "category": category,
            "thread": thread,
            "post": post,
            "person": person,
        }

    def test_full_get_renders_page_with_single_results_target(
        self, viewer: User, shared_content: dict[str, Any]
    ) -> None:
        response = _client_for(viewer).get("/search/?q=sharedtoken")

        assert response.status_code == 200
        assert "search.html" in _template_names(response)
        content = response.content.decode()
        assert content.count('id="search-results"') == 1
        assert content.count('id="search-type-input"') == 1
        assert 'id="search-input"' in content
        assert len(response.context["tabs"]) == len(SEARCH_TYPES) == 5

    def test_htmx_get_renders_partial_without_duplicate_target(
        self, viewer: User, shared_content: dict[str, Any]
    ) -> None:
        response = _client_for(viewer).get(
            "/search/?q=sharedtoken", HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        names = _template_names(response)
        assert "forum/partials/search_results.html" in names
        assert "search.html" not in names
        content = response.content.decode()
        assert 'id="search-type-input"' in content
        assert 'hx-swap-oob="true"' in content
        assert 'id="search-results"' not in content

    @pytest.mark.parametrize(
        ("search_type", "expected_kind", "expected_title"),
        [
            ("forums", "forum", "sharedtoken Forum"),
            ("threads", "thread", "sharedtoken Thread"),
            ("posts", "post", "sharedtoken Thread"),
            ("people", "person", "sharedtokenuser"),
        ],
    )
    def test_type_filters_and_tabs(
        self,
        viewer: User,
        shared_content: dict[str, Any],
        search_type: str,
        expected_kind: str,
        expected_title: str,
    ) -> None:
        response = _client_for(viewer).get(
            f"/search/?q=sharedtoken&type={search_type}", HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        results = response.context["results"]
        assert results.search_type == search_type
        assert [group.key for group in results.groups] == [search_type]
        items = results.groups[0].items
        assert items
        assert all(item.kind == expected_kind for item in items)
        assert any(item.title == expected_title for item in items)

        tabs = response.context["tabs"]
        assert [tab["key"] for tab in tabs] == list(SEARCH_TYPES)
        assert [tab["key"] for tab in tabs if tab["active"]] == [search_type]
        for tab in tabs:
            assert _query_params(tab["url"]) == {
                "q": ["sharedtoken"],
                "type": [tab["key"]],
            }
        content = response.content.decode()
        assert 'aria-current="page"' in content
        assert expected_title in content

    def test_type_people_only_matches_people(
        self, viewer: User, shared_content: dict[str, Any]
    ) -> None:
        response = _client_for(viewer).get(
            "/search/?q=sharedtoken&type=people", HTTP_HX_REQUEST="true"
        )

        items = response.context["results"].groups[0].items
        assert [item.username for item in items] == ["sharedtokenuser"]
        assert all(item.kind == "person" for item in items)
        assert "@sharedtokenuser" in response.content.decode()

    def test_empty_query_shows_prompt_not_no_results(self, viewer: User) -> None:
        response = _client_for(viewer).get("/search/")

        assert response.status_code == 200
        content = response.content.decode()
        assert 'href="/forums/"' in content
        assert 'href="/explore/"' in content
        assert 'href="/people/"' in content
        assert "No results" not in content
        assert "Clear filters" not in content
        assert response.context["results"].total_count == 0

    def test_no_results_shows_clear_filters(self, viewer: User) -> None:
        response = _client_for(viewer).get(
            "/search/?q=zzzznomatch&type=forums", HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert "No results" in content
        assert "Clear filters" in content
        assert 'href="/search/?q=zzzznomatch"' in content
        assert response.context["results"].total_count == 0

    def test_specific_type_pagination_preserves_query_and_type(
        self, viewer: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("forum.search.PER_PAGE", 2)
        category = _make_category()
        for index in range(3):
            _make_thread(viewer, category, title=f"pagetoken Thread {index}")

        client = _client_for(viewer)
        first = client.get("/search/?q=pagetoken&type=threads&page=1")
        assert first.status_code == 200
        results = first.context["results"]
        assert results.page == 1
        assert results.num_pages == 2
        assert results.previous_page is None
        assert results.next_page == 2
        next_url = first.context["next_url"]
        assert _query_params(next_url) == {
            "q": ["pagetoken"],
            "type": ["threads"],
            "page": ["2"],
        }
        assert first.context["prev_url"] is None
        content = first.content.decode()
        assert "Page 1 of 2" in content
        assert f'hx-get="{next_url.replace("&", "&amp;")}"' in content

        second = client.get("/search/?q=pagetoken&type=threads&page=2")
        assert second.status_code == 200
        results_page_two = second.context["results"]
        assert results_page_two.page == 2
        assert results_page_two.previous_page == 1
        assert results_page_two.next_page is None
        prev_url = second.context["prev_url"]
        assert _query_params(prev_url) == {
            "q": ["pagetoken"],
            "type": ["threads"],
            "page": ["1"],
        }
        assert second.context["next_url"] is None

    def test_all_mode_group_cap_sets_has_more(
        self, viewer: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("forum.search.ALL_GROUP_LIMIT", 2)
        for index in range(4):
            _make_category(
                f"capgroup Forum {index}",
                f"capgroup-forum-{index}",
                f"capgroup description {index}",
            )

        response = _client_for(viewer).get("/search/?q=capgroup")

        assert response.status_code == 200
        group_views = response.context["group_views"]
        forum_view = next(view for view in group_views if view["group"].key == "forums")
        group = forum_view["group"]
        assert group.total_count == 4
        assert len(group.items) == 2
        assert group.has_more is True
        assert _query_params(forum_view["more_url"]) == {
            "q": ["capgroup"],
            "type": ["forums"],
        }
        expected_href = f'href="{forum_view["more_url"].replace("&", "&amp;")}"'
        assert expected_href in response.content.decode()

    def test_text_query_not_logged_on_success(
        self, viewer: User, caplog: pytest.LogCaptureFixture
    ) -> None:
        token = "alphacapturetoken"
        with caplog.at_level(logging.INFO, logger="forum.discovery_views"):
            response = _client_for(viewer).get(f"/search/?q={token}")

        assert response.status_code == 200
        assert "search.query.completed" in caplog.text
        assert token not in caplog.text
        records = [
            record
            for record in caplog.records
            if record.name == "forum.discovery_views"
            and record.getMessage() == "search.query.completed"
        ]
        assert records
        record = records[-1]
        assert getattr(record, "user_id", None) == viewer.pk
        assert getattr(record, "query_length", None) == len(token)
        assert getattr(record, "zero_results", None) is True


@pytest.mark.django_db
class TestSnippetRendering:
    def test_snippet_escapes_script_and_renders_mark(self) -> None:
        viewer = _make_user("viewer")
        category = _make_category()
        _make_thread(
            viewer,
            category,
            title="XSS checking thread",
            content='<script>alert("xss9")</script> secretmarker',
        )
        client = _client_for(viewer)

        htmx_response = client.get(
            "/search/?q=secretmarker&type=posts", HTTP_HX_REQUEST="true"
        )
        assert htmx_response.status_code == 200
        htmx_content = htmx_response.content.decode()
        assert "<script>alert" not in htmx_content
        assert '<script>alert("xss9")</script>' not in htmx_content
        assert "<mark>secretmarker</mark>" in htmx_content
        assert "&lt;mark&gt;" not in htmx_content
        snippet = htmx_response.context["results"].groups[0].items[0].snippet
        assert "<mark>secretmarker</mark>" in str(snippet)

        full_response = client.get("/search/?q=secretmarker&type=posts")
        assert '<script>alert("xss9")</script>' not in full_response.content.decode()


@pytest.mark.django_db
class TestPeoplePrivacyAndEmailSafety:
    @pytest.fixture
    def viewer(self) -> User:
        return _make_user("viewer")

    def test_email_never_rendered_or_matched(self, viewer: User) -> None:
        target = _make_user("emailtarget", email="secret-email-token@private.example")
        client = _client_for(viewer)

        search_page = client.get("/search/?q=emailtarget")
        assert search_page.status_code == 200
        search_content = search_page.content.decode()
        assert "secret-email-token" not in search_content
        assert "private.example" not in search_content
        assert "emailtarget" in search_content

        people_page = client.get("/people/")
        assert people_page.status_code == 200
        people_content = people_page.content.decode()
        assert "secret-email-token" not in people_content
        assert "private.example" not in people_content

        email_search = client.get("/search/?q=secret-email-token")
        email_content = email_search.content.decode()
        assert email_search.context["results"].total_count == 0
        assert "No results" in email_content
        assert "emailtarget" not in email_content

        email_people = client.get("/people/?q=secret-email-token")
        people_result_content = email_people.content.decode()
        assert email_people.context["page_data"].total_count == 0
        assert "No results" in people_result_content
        assert "emailtarget" not in people_result_content
        assert target.pk is not None

    def test_private_profile_hidden_from_non_friends_but_visible_to_self_and_staff(
        self, viewer: User
    ) -> None:
        target = _make_user("privtarget")
        _set_privacy(target, profile_visibility=Vis.PRIVATE)
        client = _client_for(viewer)

        directory = client.get("/people/")
        assert directory.status_code == 200
        assert "privtarget" not in directory.content.decode()

        people_search = client.get(
            "/search/?q=privtarget&type=people", HTTP_HX_REQUEST="true"
        )
        assert people_search.context["results"].total_count == 0
        assert "No results" in people_search.content.decode()
        assert (
            reverse("profile", args=["privtarget"])
            not in people_search.content.decode()
        )

        self_client = _client_for(target)
        self_directory = self_client.get("/people/")
        assert "privtarget" in self_directory.content.decode()
        self_search = self_client.get(
            "/search/?q=privtarget&type=people", HTTP_HX_REQUEST="true"
        )
        assert self_search.context["results"].total_count == 1
        assert reverse("profile", args=["privtarget"]) in self_search.content.decode()

        staff = _make_user("staffer", is_staff=True)
        staff_client = _client_for(staff)
        staff_directory = staff_client.get("/people/")
        assert "privtarget" in staff_directory.content.decode()
        staff_search = staff_client.get(
            "/search/?q=privtarget&type=people", HTTP_HX_REQUEST="true"
        )
        assert staff_search.context["results"].total_count == 1
        assert reverse("profile", args=["privtarget"]) in staff_search.content.decode()

    def test_symmetric_block_hides_people_and_content_each_way(
        self, viewer: User
    ) -> None:
        other = _make_user("blockeduser")
        _block(viewer, other)
        _block(other, viewer)
        category = _make_category()
        forum_thread, _ = _make_thread(
            viewer,
            category,
            title="blockedspacetoken thread",
            content="<p>unrelated body</p>",
        )
        _make_profile_thread(
            viewer,
            viewer,
            title="blockedprofiletitle",
            content="<p>blockedprofileposttoken</p>",
        )

        other_client = _client_for(other)
        directory = other_client.get("/people/")
        assert "viewer" not in directory.content.decode()
        people_search = other_client.get(
            "/search/?q=viewer&type=people", HTTP_HX_REQUEST="true"
        )
        assert people_search.context["results"].total_count == 0
        assert "No results" in people_search.content.decode()
        assert reverse("profile", args=["viewer"]) not in people_search.content.decode()

        thread_search = other_client.get(
            "/search/?q=blockedspacetoken", HTTP_HX_REQUEST="true"
        )
        assert thread_search.context["results"].total_count == 0
        assert "No results" in thread_search.content.decode()
        assert (
            reverse("thread_detail", args=[category.slug, forum_thread.pk])
            not in thread_search.content.decode()
        )

        post_search = other_client.get(
            "/search/?q=blockedprofileposttoken", HTTP_HX_REQUEST="true"
        )
        assert post_search.context["results"].total_count == 0
        assert "No results" in post_search.content.decode()
        assert reverse("profile", args=["viewer"]) not in post_search.content.decode()

        viewer_directory = _client_for(viewer).get("/people/")
        assert "blockeduser" not in viewer_directory.content.decode()


@pytest.mark.django_db
class TestSubscribeWiring:
    def test_forum_result_renders_subscribe_and_toggle_flips_state(self) -> None:
        viewer = _make_user("viewer")
        category = _make_category("subforumlink Forum", "subforumlink-forum")
        client = _client_for(viewer)

        response = client.get(
            "/search/?q=subforumlink&type=forums", HTTP_HX_REQUEST="true"
        )
        assert response.status_code == 200
        content = response.content.decode()
        assert reverse("toggle_subscription") in content
        item = response.context["results"].groups[0].items[0]
        assert item.show_subscribe is True
        assert item.is_subscribed is False
        assert item.content_type_id is not None

        toggle = client.post(
            reverse("toggle_subscription"),
            {
                "content_type": item.content_type_id,
                "object_id": item.object_id,
            },
            HTTP_HX_REQUEST="true",
        )
        assert toggle.status_code == 200
        refreshed = search(viewer, query="subforumlink", search_type="forums")
        assert refreshed.groups[0].items[0].is_subscribed is True
        assert refreshed.groups[0].items[0].object_id == category.pk

    def test_thread_and_person_results_render_subscribe(self) -> None:
        viewer = _make_user("viewer")
        category = _make_category()
        _make_thread(viewer, category, title="subthreadlink Thread")
        _make_user("subpersonlink", bio="friendly")
        client = _client_for(viewer)

        thread_response = client.get(
            "/search/?q=subthreadlink&type=threads", HTTP_HX_REQUEST="true"
        )
        assert thread_response.status_code == 200
        assert reverse("toggle_subscription") in thread_response.content.decode()
        assert thread_response.context["results"].groups[0].items[0].show_subscribe

        person_response = client.get(
            "/search/?q=subpersonlink&type=people", HTTP_HX_REQUEST="true"
        )
        assert person_response.status_code == 200
        assert reverse("toggle_subscription") in person_response.content.decode()
        person_item = person_response.context["results"].groups[0].items[0]
        assert person_item.show_subscribe is True
        assert person_item.username == "subpersonlink"
        person_content = person_response.content.decode()
        profile_url = reverse("profile", args=["subpersonlink"])
        assert f'href="{profile_url}"' in person_content
        assert ">@subpersonlink</a>" in person_content

    def test_post_results_render_no_subscribe_button(self) -> None:
        viewer = _make_user("viewer")
        category = _make_category()
        _make_thread(
            viewer,
            category,
            title="Post link thread",
            content="<p>subpostlink body</p>",
        )

        response = _client_for(viewer).get(
            "/search/?q=subpostlink&type=posts", HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        items = response.context["results"].groups[0].items
        assert items
        assert all(item.show_subscribe is False for item in items)
        assert all(item.content_type_id is None for item in items)
        assert reverse("toggle_subscription") not in response.content.decode()


@pytest.mark.django_db
class TestSearchRateLimiting:
    @pytest.fixture
    def viewer(self) -> User:
        return _make_user("viewer")

    def test_htmx_rate_limited_returns_429_fragment_without_raw_query(
        self, viewer: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "forum.discovery_views.check_search_rate_limit",
            lambda request: (False, 37),
        )

        response = _client_for(viewer).get(
            "/search/?q=uniquerawquerytoken", HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 429
        assert response["Retry-After"] == "37"
        names = _template_names(response)
        assert "forum/partials/search_rate_limited.html" in names
        assert "search.html" not in names
        content = response.content.decode()
        assert "uniquerawquerytoken" not in content
        assert "Search is on a short break" in content
        assert "Too many searches" in content
        assert "37 seconds" in content
        assert response.context["retry_after"] == 37

    def test_full_page_rate_limited_returns_429_and_header(
        self, viewer: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "forum.discovery_views.check_search_rate_limit",
            lambda request: (False, 37),
        )

        response = _client_for(viewer).get("/search/?q=uniquerawquerytoken")

        assert response.status_code == 429
        assert response["Retry-After"] == "37"
        assert "search.html" in _template_names(response)
        content = response.content.decode()
        assert "Search is on a short break" in content
        assert "37 seconds" in content
        assert "No results" not in content
        assert response.context["rate_limited"] is True
        assert response.context["results"] is None
        assert len(response.context["tabs"]) == len(SEARCH_TYPES)

    def test_rate_limit_backend_failure_fails_closed_and_logs_without_query(
        self,
        viewer: User,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from django.test import override_settings

        def _boom(*args: object, **kwargs: object) -> tuple[bool, int]:
            raise RuntimeError("cache down")

        monkeypatch.setattr("forum.search.check_rate_limit", _boom)
        monkeypatch.setattr("forum.search.rate_limit_key", lambda *a, **k: "k")
        token = "failclosedrawtoken"

        with (
            override_settings(SEARCH_RATE_LIMIT=5, SEARCH_RATE_WINDOW=45),
            caplog.at_level(logging.ERROR, logger="forum.search"),
        ):
            response = _client_for(viewer).get(f"/search/?q={token}")

        assert response.status_code == 429
        assert response["Retry-After"] == "45"
        assert "search.rate_limit.check_failed" in caplog.text
        assert token not in caplog.text
        records = [
            record
            for record in caplog.records
            if record.name == "forum.search"
            and record.getMessage() == "search.rate_limit.check_failed"
        ]
        assert records
        assert getattr(records[-1], "error_type", None) == "RuntimeError"

    def test_people_htmx_rate_limited_returns_429_fragment(
        self, viewer: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def deny(request: object, **kwargs: object) -> tuple[bool, int]:
            return False, 23

        monkeypatch.setattr("forum.discovery_views.check_search_rate_limit", deny)
        response = _client_for(viewer).get(
            "/people/?q=secretpeoplequery", HTTP_HX_REQUEST="true"
        )
        assert response.status_code == 429
        assert response["Retry-After"] == "23"
        names = _template_names(response)
        assert "forum/partials/search_rate_limited.html" in names
        assert "people.html" not in names
        content = response.content.decode()
        assert "Search is on a short break" in content
        assert "23 seconds" in content
        assert "secretpeoplequery" not in content
        assert 'id="people-results"' not in content
        assert response.context["retry_after"] == 23

    def test_people_full_page_rate_limited_returns_429(
        self, viewer: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def deny(request: object, **kwargs: object) -> tuple[bool, int]:
            return False, 23

        monkeypatch.setattr("forum.discovery_views.check_search_rate_limit", deny)
        response = _client_for(viewer).get("/people/?q=secretpeoplequery")
        assert response.status_code == 429
        assert response["Retry-After"] == "23"
        assert "people.html" in _template_names(response)
        content = response.content.decode()
        assert "Search is on a short break" in content
        assert "23 seconds" in content
        assert "No results" not in content
        assert response.context["rate_limited"] is True
        assert response.context["page_data"] is None
        assert response.context["items"] == []

    def test_explore_rate_limited_returns_429(
        self, viewer: User, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def deny(request: object, **kwargs: object) -> tuple[bool, int]:
            return False, 19

        monkeypatch.setattr("forum.discovery_views.check_search_rate_limit", deny)
        response = _client_for(viewer).get("/explore/")
        assert response.status_code == 429
        assert response["Retry-After"] == "19"
        assert "explore.html" in _template_names(response)
        content = response.content.decode()
        assert "Explore is on a short break" in content
        assert "Too many requests right now" in content
        assert "19 seconds" in content
        assert response.context["rate_limited"] is True
        assert response.context["sections"] == []

    def test_people_directory_logs_completion_without_raw_query(
        self, viewer: User, caplog: pytest.LogCaptureFixture
    ) -> None:
        _make_user("peoplecapture")
        with caplog.at_level(logging.INFO, logger="forum.discovery_views"):
            response = _client_for(viewer).get("/people/?q=peoplecapture")

        assert response.status_code == 200
        assert "peoplecapture" not in caplog.text
        records = [
            record
            for record in caplog.records
            if record.name == "forum.discovery_views"
            and record.getMessage() == "people.directory.completed"
        ]
        assert records
        record = records[-1]
        assert getattr(record, "user_id", None) == viewer.pk
        assert getattr(record, "query_length", None) == len("peoplecapture")
        assert getattr(record, "page", None) == 1
        assert (
            getattr(record, "result_count", None)
            == response.context["page_data"].total_count
        )

    def test_explore_logs_completion_summary(
        self, viewer: User, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="forum.discovery_views"):
            response = _client_for(viewer).get("/explore/")

        assert response.status_code == 200
        records = [
            record
            for record in caplog.records
            if record.name == "forum.discovery_views"
            and record.getMessage() == "explore.viewed"
        ]
        assert records
        record = records[-1]
        sections = response.context["sections"]
        assert getattr(record, "user_id", None) == viewer.pk
        assert getattr(record, "section_count", None) == len(sections)
        assert getattr(record, "item_count", None) == sum(
            len(section.items) for section in sections
        )


@pytest.mark.django_db
class TestPeopleDirectoryView:
    def test_full_get_wraps_results_and_htmx_returns_inner_only(self) -> None:
        viewer = _make_user("viewer")
        client = _client_for(viewer)

        full = client.get("/people/")
        assert full.status_code == 200
        assert "people.html" in _template_names(full)
        full_content = full.content.decode()
        assert full_content.count('id="people-results"') == 1
        assert 'id="people-search"' in full_content

        htmx = client.get("/people/", HTTP_HX_REQUEST="true")
        assert htmx.status_code == 200
        names = _template_names(htmx)
        assert "forum/partials/people_results.html" in names
        assert "people.html" not in names
        assert 'id="people-results"' not in htmx.content.decode()

    def test_query_filters_people_directory(self) -> None:
        viewer = _make_user("viewer")
        _make_user("findmeperson")
        _set_privacy(_make_user("otherperson"), profile_visibility=Vis.PUBLIC)

        response = _client_for(viewer).get(
            "/people/?q=findmeperson", HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert "findmeperson" in content
        assert "otherperson" not in content
        usernames = [item.username for item in response.context["items"]]
        assert usernames == ["findmeperson"]

    def test_pagination_links_use_people_urls(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        viewer = _make_user("viewer")
        for index in range(4):
            _set_privacy(_make_user(f"pager{index}"), profile_visibility=Vis.PUBLIC)
        real_people_directory = people_directory
        monkeypatch.setattr(
            "forum.discovery_views.people_directory",
            lambda viewer, query="", page=1: real_people_directory(
                viewer, query=query, page=page, per_page=2
            ),
        )

        response = _client_for(viewer).get("/people/?page=2")

        assert response.status_code == 200
        page_data = response.context["page_data"]
        assert page_data.page == 2
        assert page_data.num_pages == 3
        prev_url = response.context["prev_url"]
        next_url = response.context["next_url"]
        assert _query_params(prev_url) == {"q": [""], "page": ["1"]}
        assert _query_params(next_url) == {"q": [""], "page": ["3"]}
        content = response.content.decode()
        assert "Page 2 of 3" in content
        assert 'hx-target="#people-results"' in content
        assert 'hx-push-url="true"' in content


@pytest.mark.django_db
class TestExploreView:
    def test_renders_sections_links_and_visible_items(self) -> None:
        viewer = _make_user("exploreviewer")
        _set_privacy(viewer, profile_visibility=Vis.PUBLIC)
        category = _make_category(
            "exploreforum", "exploreforum", "exploreforum description"
        )
        _make_thread(viewer, category, title="Explore recent thread")
        _make_user("explorevisible")
        hidden = _make_user("explorehidden")
        _set_privacy(hidden, profile_visibility=Vis.PRIVATE)
        blocked = _make_user("exploreblocked")
        _set_privacy(blocked, profile_visibility=Vis.PUBLIC)
        _block(viewer, blocked)

        expected = explore_sections(viewer)
        response = _client_for(viewer).get("/explore/")

        assert response.status_code == 200
        assert "explore.html" in _template_names(response)
        content = response.content.decode()
        assert "<h1" in content
        assert "Explore" in content
        for section in expected:
            assert section.title in content
            assert section.subtitle in content
            assert f'href="{section.more_url}"' in content
        assert 'href="/forums/"' in content
        assert 'href="/people/"' in content
        assert "exploreforum" in content
        assert "Explore recent thread" in content
        assert "explorehidden" not in content
        assert "exploreblocked" not in content
        assert [section.key for section in expected] == [
            "active_forums",
            "recent_threads",
            "new_members",
        ]

    def test_empty_sections_render_gentle_empty_state(self) -> None:
        viewer = _make_user("soloviewer")

        response = _client_for(viewer).get("/explore/")

        assert response.status_code == 200
        content = response.content.decode()
        assert content.count("Nothing here yet") == 2
        assert "soloviewer" in content
