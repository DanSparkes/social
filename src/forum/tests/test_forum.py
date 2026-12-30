import json
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from django.urls import reverse
from django.utils.text import slugify
from forum.models import ForumCategory, Like, Post, Thread

User = get_user_model()


@pytest.fixture
def client():
    """Provide a Django test client."""
    return Client()


@pytest.fixture
def test_user(db):
    """Create a test user with completed onboarding."""
    user = User.objects.create_user(
        username="testuser", email="test@example.com", password="password123"
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


@pytest.fixture
def authenticated_client(client, test_user):
    """Provide an authenticated client."""
    client.force_login(test_user)
    return client


@pytest.mark.django_db
class TestCreateForumCategoryView:
    def test_get_returns_modal_form(self, authenticated_client):
        url = reverse("create_forum_category")
        response = authenticated_client.get(url)
        assert response.status_code == 200
        # Check for form element and expected fields
        assert b"<form" in response.content
        assert b"name" in response.content
        assert b"description" in response.content

    def test_post_valid_data_creates_category(self, authenticated_client):
        url = reverse("create_forum_category")
        data = {"name": "General Discussion", "description": "Talk about anything"}
        response = authenticated_client.post(url, data)
        assert response.status_code == 200
        assert ForumCategory.objects.filter(name="General Discussion").exists()
        # Check for card element and category name
        assert b"<div" in response.content
        assert b"General Discussion" in response.content

    def test_post_missing_name_returns_error(self, authenticated_client):
        url = reverse("create_forum_category")
        data = {"name": "", "description": "No name"}
        response = authenticated_client.post(url, data)
        assert response.status_code == 200
        assert b"Name is required" in response.content

    def test_post_name_spaces_returns_error(self, authenticated_client):
        url = reverse("create_forum_category")
        data = {"name": "   ", "description": "Spaces only"}
        response = authenticated_client.post(url, data)
        assert response.status_code == 200
        assert b"Name is required" in response.content

    def test_post_max_length_name(self, authenticated_client):
        url = reverse("create_forum_category")
        max_name = "a" * 50  # Match model max_length
        data = {"name": max_name, "description": "Max length name"}
        response = authenticated_client.post(url, data)
        assert response.status_code == 200
        assert ForumCategory.objects.filter(name=max_name).exists()

    def test_post_duplicate_name_returns_error(self, authenticated_client):
        url = reverse("create_forum_category")
        ForumCategory.objects.create(
            name="Duplicate", slug=slugify("Duplicate"), description="First"
        )
        data = {"name": "Duplicate", "description": "Second"}
        response = authenticated_client.post(url, data)
        assert response.status_code == 200
        assert b"already exists" in response.content

    def test_post_max_length_description(self, authenticated_client):
        url = reverse("create_forum_category")
        max_desc = "a" * 10000  # Arbitrary large text
        data = {"name": "Long Desc", "description": max_desc}
        response = authenticated_client.post(url, data)
        assert response.status_code == 200
        assert ForumCategory.objects.filter(name="Long Desc").exists()

    def test_unauthenticated_user_redirects(self, client):
        url = reverse("create_forum_category")
        response = client.get(url)
        assert response.status_code in (302, 403)
        # If redirected, should go to login
        if response.status_code == 302:
            assert "/login" in response.url

    def test_post_unauthenticated_user_redirects(self, client):
        url = reverse("create_forum_category")
        data = {"name": "NoAuth", "description": "Should fail"}
        response = client.post(url, data)
        assert response.status_code in (302, 403)
        if response.status_code == 302:
            assert "/login" in response.url


@pytest.fixture
def sample_categories(db):
    """Create sample forum categories for testing (module-level fixture)."""
    return [
        ForumCategory.objects.create(
            name="General Discussion",
            slug="general-discussion",
            description="Talk about anything and everything",
        ),
        ForumCategory.objects.create(
            name="Technology",
            slug="technology",
            description="Discuss the latest tech trends and gadgets",
        ),
        ForumCategory.objects.create(
            name="Gaming",
            slug="gaming",
            description="All things gaming related",
        ),
        ForumCategory.objects.create(
            name="Music",
            slug="music",
            description="Share and discuss your favorite music",
        ),
    ]


@pytest.mark.django_db
class TestCreateThreadView:
    def test_get_returns_modal_form(self, authenticated_client, db):
        category = ForumCategory.objects.create(
            name="Test", slug="test", description="desc"
        )
        url = reverse("create_thread", args=[category.slug])
        response = authenticated_client.get(url)
        assert response.status_code == 200
        assert b"<form" in response.content
        assert b"Create Topic" in response.content
        # form should mount the quillEditor Alpine component (wrapper is allowed)
        assert b'x-data="quillEditor' in response.content
        assert b'x-ref="editor"' in response.content
        assert b'x-ref="content"' in response.content

    def test_post_valid_creates_thread_and_returns_oob(
        self, authenticated_client, db, test_user
    ):
        category = ForumCategory.objects.create(
            name="Test", slug="test", description="desc"
        )
        url = reverse("create_thread", args=[category.slug])
        data = {"title": "New Topic", "content": "<p>Hello world</p>"}
        response = authenticated_client.post(url, data)
        assert response.status_code == 200
        # Thread should be created
        from forum.models import Thread

        assert Thread.objects.filter(title="New Topic").exists()
        # HX-Trigger header should be present and indicate success
        assert response["HX-Trigger"]
        payload = json.loads(response["HX-Trigger"])
        assert "threadCreated" in payload
        # ensure the server explicitly requested the modal close
        assert payload.get("close-modal") is True
        # Response should return the out-of-band partial, updated counts, and a fresh form
        assert any(
            tmpl.name.endswith("thread_card_oob.html") for tmpl in response.templates
        )
        assert any(
            tmpl.name.endswith("create_thread_form.html") for tmpl in response.templates
        )
        # The response should contain OOB swaps for the header counts so the
        # forum detail header updates without a full reload.
        content = response.content.decode()
        assert "hx-swap-oob" in content
        assert "#thread-count" in content
        assert "#post-count" in content
        assert b"New Topic" in response.content

    def test_post_invalid_returns_form_with_errors_and_no_trigger(
        self, authenticated_client, db, test_user
    ):
        category = ForumCategory.objects.create(
            name="Test", slug="test", description="desc"
        )
        url = reverse("create_thread", args=[category.slug])
        data = {"title": "", "content": "<p><br></p>"}
        response = authenticated_client.post(url, data)
        assert response.status_code == 200
        assert (
            b"Title is required" in response.content
            or b"Post content is required" in response.content
        )
        assert response.get("HX-Trigger") is None

    @pytest.mark.parametrize(
        "content",
        ["<p> </p>", "<p>&nbsp;</p>", "<p><br></p><p></p>"],
    )
    def test_post_blank_rich_text_content_returns_error(
        self, authenticated_client, db, test_user, content
    ):
        category = ForumCategory.objects.create(
            name="Test", slug="test", description="desc"
        )
        url = reverse("create_thread", args=[category.slug])

        response = authenticated_client.post(
            url, {"title": "Hello", "content": content}
        )

        assert response.status_code == 200
        assert b"Post content is required" in response.content
        assert Thread.objects.count() == 0

    def test_unauthenticated_user_redirects(self, client):
        """Search requires authentication."""
        url = reverse("search_forums")
        response = client.get(url)
        assert response.status_code in (302, 403)
        if response.status_code == 302:
            assert "/login" in response.url

    def test_search_no_query_returns_all_categories(
        self, authenticated_client, sample_categories
    ):
        """When no query is provided, all categories should be returned."""
        url = reverse("search_forums")
        response = authenticated_client.get(url)
        assert response.status_code == 200
        content = response.content.decode()
        # All categories should appear in response
        assert "General Discussion" in content
        assert "Technology" in content
        assert "Gaming" in content
        assert "Music" in content

    def test_search_empty_query_returns_all_categories(
        self, authenticated_client, sample_categories
    ):
        """Empty query string should return all categories."""
        url = reverse("search_forums")
        response = authenticated_client.get(url, {"q": ""})
        assert response.status_code == 200
        content = response.content.decode()
        assert "General Discussion" in content
        assert "Technology" in content
        assert "Gaming" in content
        assert "Music" in content

    def test_search_whitespace_query_returns_all_categories(
        self, authenticated_client, sample_categories
    ):
        """Whitespace-only query should return all categories."""
        url = reverse("search_forums")
        response = authenticated_client.get(url, {"q": "   "})
        assert response.status_code == 200
        content = response.content.decode()
        assert "General Discussion" in content
        assert "Technology" in content

    def test_search_by_name_exact_match(self, authenticated_client, sample_categories):
        """Search should find category by exact name match."""
        url = reverse("search_forums")
        response = authenticated_client.get(url, {"q": "Gaming"})
        assert response.status_code == 200
        content = response.content.decode()
        assert "Gaming" in content
        assert "All things gaming related" in content

    def test_search_by_name_partial_match(
        self, authenticated_client, sample_categories
    ):
        """Search should find category by partial name match."""
        url = reverse("search_forums")
        response = authenticated_client.get(url, {"q": "Tech"})
        assert response.status_code == 200
        content = response.content.decode()
        assert "Technology" in content
        # Other categories should not appear
        assert "Gaming" not in content
        assert "Music" not in content

    def test_search_by_name_case_insensitive(
        self, authenticated_client, sample_categories
    ):
        """Search should be case-insensitive."""
        url = reverse("search_forums")
        response = authenticated_client.get(url, {"q": "GAMING"})
        assert response.status_code == 200
        content = response.content.decode()
        assert "Gaming" in content

        # Try lowercase
        response = authenticated_client.get(url, {"q": "gaming"})
        assert response.status_code == 200
        content = response.content.decode()
        assert "Gaming" in content

        # Try mixed case
        response = authenticated_client.get(url, {"q": "GaMiNg"})
        assert response.status_code == 200
        content = response.content.decode()
        assert "Gaming" in content

    def test_search_by_description(self, authenticated_client, sample_categories):
        """Search should find category by description content."""
        url = reverse("search_forums")
        response = authenticated_client.get(url, {"q": "gadgets"})
        assert response.status_code == 200
        content = response.content.decode()
        assert "Technology" in content
        assert "Discuss the latest tech trends and gadgets" in content

    def test_search_by_description_partial(
        self, authenticated_client, sample_categories
    ):
        """Search should find category by partial description match."""
        url = reverse("search_forums")
        response = authenticated_client.get(url, {"q": "favorite"})
        assert response.status_code == 200
        content = response.content.decode()
        assert "Music" in content
        # Other categories should not appear
        assert "Gaming" not in content
        assert "Technology" not in content

    def test_search_matches_multiple_categories(
        self, authenticated_client, sample_categories
    ):
        """Search should return multiple matching categories."""
        url = reverse("search_forums")
        response = authenticated_client.get(url, {"q": "Disc"})
        assert response.status_code == 200
        content = response.content.decode()
        # Should match "General Discussion" and "Discuss" in Technology description
        assert "General Discussion" in content
        assert "Technology" in content

    def test_search_no_results(self, authenticated_client, sample_categories):
        """Search with no matches should show empty state message."""
        url = reverse("search_forums")
        response = authenticated_client.get(url, {"q": "NonexistentTopic"})
        assert response.status_code == 200
        content = response.content.decode()
        assert "No forums yet" in content
        # None of the categories should appear
        assert "General Discussion" not in content
        assert "Technology" not in content
        assert "Gaming" not in content
        assert "Music" not in content

    def test_search_returns_correct_template(self, authenticated_client):
        """Search should use the category_list partial template."""
        url = reverse("search_forums")
        response = authenticated_client.get(url)
        assert response.status_code == 200
        # Check that it's using the partial template
        assert "forum/partials/category_list.html" in [
            t.name for t in response.templates
        ]

    def test_search_special_characters(self, authenticated_client, sample_categories):
        """Search should handle special characters safely."""
        url = reverse("search_forums")
        # Test with special characters that shouldn't cause errors
        response = authenticated_client.get(url, {"q": "Tech & Gaming"})
        assert response.status_code == 200

        response = authenticated_client.get(url, {"q": "100% awesome"})
        assert response.status_code == 200

    def test_search_very_long_query(self, authenticated_client, sample_categories):
        """Search should handle very long query strings."""
        url = reverse("search_forums")
        long_query = "a" * 1000
        response = authenticated_client.get(url, {"q": long_query})
        assert response.status_code == 200
        content = response.content.decode()
        assert "No forums yet" in content

    def test_search_preserves_category_card_structure(
        self, authenticated_client, sample_categories
    ):
        """Search results should include complete category card HTML."""
        url = reverse("search_forums")
        response = authenticated_client.get(url, {"q": "Gaming"})
        assert response.status_code == 200
        content = response.content.decode()
        # Check for key elements from category_card.html
        assert "window-panel" in content
        assert "hx-get=" in content
        assert "Gaming" in content


@pytest.mark.django_db
class TestThreadDetailView:
    """Tests for thread_detail_view."""

    @pytest.fixture(autouse=True)
    def _mock_redis(self, fake_redis):
        with (
            patch("forum.views._redis", fake_redis),
            patch("forum.templatetags.forum_likes._redis", fake_redis),
        ):
            yield

    @pytest.fixture
    def category(self):
        return ForumCategory.objects.create(
            name="Technology", slug="technology", description="Tech talk"
        )

    @pytest.fixture
    def thread_with_posts(self, category, test_user):
        content_type = __import__(
            "django.contrib.contenttypes.models", fromlist=["ContentType"]
        ).ContentType.objects.get_for_model(ForumCategory)
        thread = Thread.objects.create(
            title="Test Thread",
            author=test_user,
            content_type=content_type,
            object_id=category.pk,
        )
        op = Post.objects.create(
            thread=thread, author=test_user, content="<p>Original post</p>"
        )
        reply1 = Post.objects.create(
            thread=thread, author=test_user, content="<p>First reply</p>"
        )
        reply2 = Post.objects.create(
            thread=thread, author=test_user, content="<p>Second reply</p>"
        )
        return thread, op, reply1, reply2

    def test_get_returns_200(self, authenticated_client, category, thread_with_posts):
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        response = authenticated_client.get(url)
        assert response.status_code == 200

    def test_uses_correct_template(
        self, authenticated_client, category, thread_with_posts
    ):
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        response = authenticated_client.get(url)
        assert "forum/thread_detail.html" in [t.name for t in response.templates]

    def test_op_is_in_context(self, authenticated_client, category, thread_with_posts):
        thread, op, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        response = authenticated_client.get(url)
        assert response.context["op"] == op

    def test_replies_excludes_op(
        self, authenticated_client, category, thread_with_posts
    ):
        thread, op, reply1, reply2 = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        response = authenticated_client.get(url)
        replies = list(response.context["replies"])
        assert op not in replies
        assert reply1 in replies
        assert reply2 in replies

    def test_reply_count_correct(
        self, authenticated_client, category, thread_with_posts
    ):
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        response = authenticated_client.get(url)
        # 3 posts total, 1 is OP → 2 replies
        assert response.context["reply_count"] == 2

    def test_default_order_is_asc(
        self, authenticated_client, category, thread_with_posts
    ):
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        response = authenticated_client.get(url)
        assert response.context["order"] == "asc"

    def test_order_desc_reverses_replies(
        self, authenticated_client, category, thread_with_posts
    ):
        thread, op, reply1, reply2 = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        response = authenticated_client.get(url, {"order": "desc"})
        replies = list(response.context["replies"])
        # reply2 was created last so appears first in desc order
        assert replies[0] == reply2
        assert replies[1] == reply1

    def test_htmx_sort_returns_partial(
        self, authenticated_client, category, thread_with_posts
    ):
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        response = authenticated_client.get(
            url,
            {"order": "desc"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200
        assert "forum/partials/reply_list.html" in [t.name for t in response.templates]
        # Should NOT render the full base layout for an HTMX request
        assert "forum/thread_detail.html" not in [t.name for t in response.templates]

    def test_post_reply_creates_post(
        self, authenticated_client, category, thread_with_posts
    ):
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        authenticated_client.post(url, {"content": "<p>New reply</p>"})
        assert Post.objects.filter(thread=thread, content="<p>New reply</p>").exists()

    def test_post_reply_returns_hx_partial(
        self, authenticated_client, category, thread_with_posts
    ):
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        response = authenticated_client.post(
            url,
            {"content": "<p>New reply</p>"},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 200
        assert "forum/partials/reply_list.html" in [t.name for t in response.templates]
        assert "HX-Trigger" in response
        payload = json.loads(response["HX-Trigger"])
        assert "replyCreated" in payload

    def test_post_empty_reply_returns_error(
        self, authenticated_client, category, thread_with_posts
    ):
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        initial_count = Post.objects.filter(thread=thread).count()
        response = authenticated_client.post(url, {"content": "   "})
        assert response.status_code == 200
        assert Post.objects.filter(thread=thread).count() == initial_count
        assert "content" in response.context["errors"]

    @pytest.mark.parametrize(
        "content",
        ["<p> </p>", "<p>&nbsp;</p>", "<p><br></p><p></p>"],
    )
    def test_post_blank_rich_text_reply_returns_error(
        self, authenticated_client, category, thread_with_posts, content
    ):
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        initial_count = Post.objects.filter(thread=thread).count()

        response = authenticated_client.post(url, {"content": content})

        assert response.status_code == 200
        assert Post.objects.filter(thread=thread).count() == initial_count
        assert "content" in response.context["errors"]

    def test_htmx_empty_reply_returns_error_event(
        self, authenticated_client, category, thread_with_posts
    ):
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        response = authenticated_client.post(
            url,
            {"content": ""},
            HTTP_HX_REQUEST="true",
        )
        assert response.status_code == 400
        assert "forum/partials/reply_list.html" in [t.name for t in response.templates]
        assert "HX-Trigger" in response
        payload = json.loads(response["HX-Trigger"])
        assert "replyError" in payload

    def test_unauthenticated_redirects(self, client, category, thread_with_posts):
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        response = client.get(url)
        assert response.status_code == 302
        assert "/login" in response["Location"]

    def test_nonexistent_thread_returns_404(self, authenticated_client, category):
        url = reverse("thread_detail", args=[category.slug, 99999])
        response = authenticated_client.get(url)
        assert response.status_code == 404

    def test_thread_from_other_category_returns_404(
        self, authenticated_client, category, test_user
    ):
        """A thread belonging to a different category should 404."""
        from django.contrib.contenttypes.models import ContentType

        other_category = ForumCategory.objects.create(
            name="Other", slug="other", description="Other category"
        )
        ct = ContentType.objects.get_for_model(ForumCategory)
        thread = Thread.objects.create(
            title="Other Thread",
            author=test_user,
            content_type=ct,
            object_id=other_category.pk,
        )
        # Request the thread under the wrong category slug
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        response = authenticated_client.get(url)
        assert response.status_code == 404

    def test_reply_form_is_below_replies_and_script_loaded(
        self, authenticated_client, category, thread_with_posts
    ) -> None:
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        content = authenticated_client.get(url).content.decode()
        assert content.index('id="replies-section"') < content.index(
            'id="reply-form-container"'
        )
        assert "/static/js/reply-to-post.js" in content
        assert "data-reply-input" in content

    def test_replies_render_reply_button_with_mention_data(
        self, authenticated_client, category, thread_with_posts
    ) -> None:
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        content = authenticated_client.get(url).content.decode()
        assert content.count('data-reply-to="testuser"') == 2
        assert content.count(">Reply</button>") == 2

    def test_author_usernames_link_to_profile_spaces(
        self, authenticated_client, category, thread_with_posts
    ) -> None:
        thread, *_ = thread_with_posts
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        content = authenticated_client.get(url).content.decode()
        profile_url = reverse("profile", args=["testuser"])
        assert f'href="{profile_url}"' in content
        assert content.count(">testuser</a>") == 3


# ─── Like Model Tests ────────────────────────────────────────────────


@pytest.mark.django_db
class TestLikeModel:
    def test_create_like_on_post(self, test_user):
        category = ForumCategory.objects.create(name="Cat", slug="cat", description="")
        ct_cat = ContentType.objects.get_for_model(ForumCategory)
        thread = Thread.objects.create(
            title="T", author=test_user, content_type=ct_cat, object_id=category.pk
        )
        post = Post.objects.create(thread=thread, author=test_user, content="Hi")
        ct_post = ContentType.objects.get_for_model(Post)

        like = Like.objects.create(
            user=test_user, content_type=ct_post, object_id=post.pk
        )
        assert like.content_object == post
        assert like.user == test_user

    def test_create_like_on_thread(self, test_user):
        category = ForumCategory.objects.create(
            name="Cat2", slug="cat2", description=""
        )
        ct_cat = ContentType.objects.get_for_model(ForumCategory)
        thread = Thread.objects.create(
            title="T2", author=test_user, content_type=ct_cat, object_id=category.pk
        )
        ct_thread = ContentType.objects.get_for_model(Thread)

        like = Like.objects.create(
            user=test_user, content_type=ct_thread, object_id=thread.pk
        )
        assert like.content_object == thread

    def test_unique_constraint_prevents_duplicate(self, test_user):
        category = ForumCategory.objects.create(
            name="Cat3", slug="cat3", description=""
        )
        ct_cat = ContentType.objects.get_for_model(ForumCategory)
        thread = Thread.objects.create(
            title="T3", author=test_user, content_type=ct_cat, object_id=category.pk
        )
        post = Post.objects.create(thread=thread, author=test_user, content="Hi")
        ct_post = ContentType.objects.get_for_model(Post)

        Like.objects.create(user=test_user, content_type=ct_post, object_id=post.pk)
        from django.db import IntegrityError

        with pytest.raises(IntegrityError):
            Like.objects.create(user=test_user, content_type=ct_post, object_id=post.pk)

    def test_different_users_can_like_same_object(self, test_user):
        other_user = User.objects.create_user(
            username="other", email="other@example.com", password="pass"
        )
        category = ForumCategory.objects.create(
            name="Cat4", slug="cat4", description=""
        )
        ct_cat = ContentType.objects.get_for_model(ForumCategory)
        thread = Thread.objects.create(
            title="T4", author=test_user, content_type=ct_cat, object_id=category.pk
        )
        ct_thread = ContentType.objects.get_for_model(Thread)

        Like.objects.create(user=test_user, content_type=ct_thread, object_id=thread.pk)
        Like.objects.create(
            user=other_user, content_type=ct_thread, object_id=thread.pk
        )
        assert (
            Like.objects.filter(content_type=ct_thread, object_id=thread.pk).count()
            == 2
        )


# ─── Like View Tests ─────────────────────────────────────────────────


class FakeRedis:
    """Minimal in-memory Redis stand-in for sets."""

    def __init__(self):
        self._data = {}

    def sismember(self, key, value):
        return value in self._data.get(key, set())

    def sadd(self, key, *values):
        self._data.setdefault(key, set()).update(values)

    def srem(self, key, *values):
        if key in self._data:
            self._data[key] -= set(values)

    def smembers(self, key):
        return self._data.get(key, set())

    def scan(self, cursor=0, match=None, count=100):
        import fnmatch

        keys = [k for k in self._data if fnmatch.fnmatch(k, match or "*")]
        return (0, keys)

    def rename(self, src, dst):
        if src not in self._data:
            import redis

            raise redis.exceptions.ResponseError("no such key")
        self._data[dst] = self._data.pop(src)

    def delete(self, *keys):
        for k in keys:
            self._data.pop(k, None)


@pytest.fixture
def fake_redis():
    return FakeRedis()


@pytest.fixture
def post_with_ct(test_user, db):
    """Create a Post and return (post, content_type)."""
    category = ForumCategory.objects.create(name="LCat", slug="lcat", description="")
    ct_cat = ContentType.objects.get_for_model(ForumCategory)
    thread = Thread.objects.create(
        title="LThread", author=test_user, content_type=ct_cat, object_id=category.pk
    )
    post = Post.objects.create(thread=thread, author=test_user, content="body")
    ct_post = ContentType.objects.get_for_model(Post)
    return post, ct_post


@pytest.mark.django_db
class TestToggleLikeView:
    def _url(self, ct_id, obj_id):
        return reverse("toggle_like", args=[ct_id, obj_id])

    def test_requires_login(self, client, post_with_ct):
        post, ct = post_with_ct
        url = self._url(ct.pk, post.pk)
        response = client.post(url)
        assert response.status_code == 302  # redirect to login

    def test_get_not_allowed(self, authenticated_client, post_with_ct, fake_redis):
        post, ct = post_with_ct
        url = self._url(ct.pk, post.pk)
        with patch("forum.views._redis", fake_redis):
            response = authenticated_client.get(url)
        assert response.status_code == 405

    def test_like_adds_user_to_redis(
        self, authenticated_client, post_with_ct, fake_redis, test_user
    ):
        post, ct = post_with_ct
        url = self._url(ct.pk, post.pk)
        with patch("forum.views._redis", fake_redis):
            response = authenticated_client.post(url)
        assert response.status_code == 200
        redis_key = f"likes:{ct.pk}:{post.pk}"
        assert fake_redis.sismember(redis_key, str(test_user.pk))

    def test_unlike_removes_user_from_redis(
        self, authenticated_client, post_with_ct, fake_redis, test_user
    ):
        post, ct = post_with_ct
        like_key = f"likes:{ct.pk}:{post.pk}"
        unlike_key = f"unlikes:{ct.pk}:{post.pk}"
        fake_redis.sadd(like_key, str(test_user.pk))

        url = self._url(ct.pk, post.pk)
        with patch("forum.views._redis", fake_redis):
            response = authenticated_client.post(url)
        assert response.status_code == 200
        assert not fake_redis.sismember(like_key, str(test_user.pk))
        assert fake_redis.sismember(unlike_key, str(test_user.pk))

    def test_liked_state_in_response(
        self, authenticated_client, post_with_ct, fake_redis
    ):
        post, ct = post_with_ct
        url = self._url(ct.pk, post.pk)
        with patch("forum.views._redis", fake_redis):
            response = authenticated_client.post(url)
        content = response.content.decode()
        # After liking: filled heart (fill="currentColor") and liked class
        assert 'fill="currentColor"' in content
        assert "text-[#b03060]" in content

    def test_unlike_state_in_response(
        self, authenticated_client, post_with_ct, fake_redis, test_user
    ):
        post, ct = post_with_ct
        like_key = f"likes:{ct.pk}:{post.pk}"
        fake_redis.sadd(like_key, str(test_user.pk))

        url = self._url(ct.pk, post.pk)
        with patch("forum.views._redis", fake_redis):
            response = authenticated_client.post(url)
        content = response.content.decode()
        assert 'fill="none"' in content
        assert "text-nex-primary" in content

    def test_invalid_content_type_returns_404(self, authenticated_client, fake_redis):
        url = self._url(99999, 1)
        with patch("forum.views._redis", fake_redis):
            response = authenticated_client.post(url)
        assert response.status_code == 404

    def test_invalid_object_id_returns_404(
        self, authenticated_client, post_with_ct, fake_redis
    ):
        _, ct = post_with_ct
        url = self._url(ct.pk, 99999)
        with patch("forum.views._redis", fake_redis):
            response = authenticated_client.post(url)
        assert response.status_code == 404

    def test_like_count_in_response(
        self, authenticated_client, post_with_ct, fake_redis, test_user
    ):
        post, ct = post_with_ct
        # Pre-existing like from another user in Redis
        redis_key = f"likes:{ct.pk}:{post.pk}"
        fake_redis.sadd(redis_key, "999999")

        url = self._url(ct.pk, post.pk)
        with patch("forum.views._redis", fake_redis):
            response = authenticated_client.post(url)
        content = response.content.decode()
        # Current user + user 999999 = 2
        assert ">2<" in content


# ─── Celery Task Tests ────────────────────────────────────────────────


@pytest.mark.django_db
class TestSyncLikesToDb:
    def test_creates_likes_from_redis(self, test_user, post_with_ct, fake_redis):
        post, ct = post_with_ct
        redis_key = f"likes:{ct.pk}:{post.pk}"
        fake_redis.sadd(redis_key, str(test_user.pk))

        with patch("forum.tasks._redis", fake_redis):
            from forum.tasks import sync_likes_to_db

            sync_likes_to_db()

        assert Like.objects.filter(
            user=test_user, content_type=ct, object_id=post.pk
        ).exists()

    def test_deletes_likes_from_unlike_set(self, test_user, post_with_ct, fake_redis):
        post, ct = post_with_ct
        # Like exists in DB, user unliked → in unlikes set
        Like.objects.create(user=test_user, content_type=ct, object_id=post.pk)
        unlike_key = f"unlikes:{ct.pk}:{post.pk}"
        fake_redis.sadd(unlike_key, str(test_user.pk))

        with patch("forum.tasks._redis", fake_redis):
            from forum.tasks import sync_likes_to_db

            sync_likes_to_db()

        assert not Like.objects.filter(
            user=test_user, content_type=ct, object_id=post.pk
        ).exists()

    def test_clears_redis_keys_after_sync(self, test_user, post_with_ct, fake_redis):
        post, ct = post_with_ct
        like_key = f"likes:{ct.pk}:{post.pk}"
        unlike_key = f"unlikes:{ct.pk}:{post.pk}"
        fake_redis.sadd(like_key, str(test_user.pk))
        fake_redis.sadd(unlike_key, "999999")

        with patch("forum.tasks._redis", fake_redis):
            from forum.tasks import sync_likes_to_db

            sync_likes_to_db()

        assert like_key not in fake_redis._data
        assert unlike_key not in fake_redis._data

    def test_idempotent_sync(self, test_user, post_with_ct, fake_redis):
        """Running sync twice with the same state should not cause errors."""
        post, ct = post_with_ct
        redis_key = f"likes:{ct.pk}:{post.pk}"
        fake_redis.sadd(redis_key, str(test_user.pk))

        with patch("forum.tasks._redis", fake_redis):
            from forum.tasks import sync_likes_to_db

            sync_likes_to_db()
            sync_likes_to_db()

        assert (
            Like.objects.filter(
                user=test_user, content_type=ct, object_id=post.pk
            ).count()
            == 1
        )

    def test_bulk_create_multiple_users(self, test_user, post_with_ct, fake_redis):
        other = User.objects.create_user(
            username="bulk_u", email="bulk@example.com", password="pass"
        )
        post, ct = post_with_ct
        redis_key = f"likes:{ct.pk}:{post.pk}"
        fake_redis.sadd(redis_key, str(test_user.pk), str(other.pk))

        with patch("forum.tasks._redis", fake_redis):
            from forum.tasks import sync_likes_to_db

            sync_likes_to_db()

        assert Like.objects.filter(content_type=ct, object_id=post.pk).count() == 2

    def test_skips_malformed_keys(self, fake_redis):
        """Keys that don't match the likes:ct:obj pattern are ignored."""
        fake_redis._data["likes:bad"] = {"1"}
        fake_redis._data["likes:x:y"] = {"1"}
        fake_redis._data["unlikes:bad"] = {"1"}

        with patch("forum.tasks._redis", fake_redis):
            from forum.tasks import sync_likes_to_db

            sync_likes_to_db()  # should not raise

    def test_malformed_member_does_not_abort_sync_or_strand_keys(
        self, test_user, post_with_ct, fake_redis
    ):
        """A non-numeric user id is skipped and temp keys are still cleaned up."""
        post, ct = post_with_ct
        like_key = f"likes:{ct.pk}:{post.pk}"
        fake_redis.sadd(like_key, str(test_user.pk), "not-an-int")

        with patch("forum.tasks._redis", fake_redis):
            from forum.tasks import sync_likes_to_db

            sync_likes_to_db()

        assert Like.objects.filter(
            user=test_user, content_type=ct, object_id=post.pk
        ).exists()
        assert like_key not in fake_redis._data
        assert f"_sync:{like_key}" not in fake_redis._data

    def test_temp_keys_cleaned_up_on_reconcile_error(
        self, test_user, post_with_ct, fake_redis
    ):
        """Renamed _sync:* keys are deleted even if reconciliation fails."""
        post, ct = post_with_ct
        like_key = f"likes:{ct.pk}:{post.pk}"
        fake_redis.sadd(like_key, str(test_user.pk))

        with (
            patch("forum.tasks._redis", fake_redis),
            patch("forum.tasks.target_exists", side_effect=RuntimeError("boom")),
        ):
            from forum.tasks import sync_likes_to_db

            with pytest.raises(RuntimeError, match="boom"):
                sync_likes_to_db()

        assert like_key not in fake_redis._data
        assert f"_sync:{like_key}" not in fake_redis._data


# ─── Template Tag Tests ───────────────────────────────────────────────


@pytest.mark.django_db
class TestLikeButtonTag:
    def test_renders_unliked_state(self, test_user, post_with_ct, fake_redis):
        post, ct = post_with_ct

        with patch("forum.templatetags.forum_likes._redis", fake_redis):
            from forum.templatetags.forum_likes import like_button

            mock_request = MagicMock()
            mock_request.user.pk = test_user.pk
            context = like_button({"request": mock_request}, post)

        assert context["liked"] is False
        assert context["like_count"] == 0
        assert context["content_type_id"] == ct.pk
        assert context["object_id"] == post.pk

    def test_renders_liked_state_from_redis(self, test_user, post_with_ct, fake_redis):
        post, ct = post_with_ct
        redis_key = f"likes:{ct.pk}:{post.pk}"
        fake_redis.sadd(redis_key, str(test_user.pk))

        with patch("forum.templatetags.forum_likes._redis", fake_redis):
            from forum.templatetags.forum_likes import like_button

            mock_request = MagicMock()
            mock_request.user.pk = test_user.pk
            context = like_button({"request": mock_request}, post)

        assert context["liked"] is True
        assert context["like_count"] == 1

    def test_renders_liked_state_from_db(self, test_user, post_with_ct, fake_redis):
        post, ct = post_with_ct
        Like.objects.create(user=test_user, content_type=ct, object_id=post.pk)

        with patch("forum.templatetags.forum_likes._redis", fake_redis):
            from forum.templatetags.forum_likes import like_button

            mock_request = MagicMock()
            mock_request.user.pk = test_user.pk
            context = like_button({"request": mock_request}, post)

        assert context["liked"] is True
        assert context["like_count"] == 1

    def test_count_merges_redis_and_db(self, test_user, post_with_ct, fake_redis):
        """Count should be the union of DB and Redis users."""
        other = User.objects.create_user(
            username="tag_u", email="tag@example.com", password="pass"
        )
        post, ct = post_with_ct
        # test_user in DB, other in Redis
        Like.objects.create(user=test_user, content_type=ct, object_id=post.pk)
        redis_key = f"likes:{ct.pk}:{post.pk}"
        fake_redis.sadd(redis_key, str(other.pk))

        with patch("forum.templatetags.forum_likes._redis", fake_redis):
            from forum.templatetags.forum_likes import like_button

            mock_request = MagicMock()
            mock_request.user.pk = test_user.pk
            context = like_button({"request": mock_request}, post)

        assert context["like_count"] == 2

    def test_unlike_after_sync_shows_not_liked(
        self, test_user, post_with_ct, fake_redis
    ):
        """User liked and was synced to DB, then unliked — should show not liked with count 0."""
        post, ct = post_with_ct
        Like.objects.create(user=test_user, content_type=ct, object_id=post.pk)
        unlike_key = f"unlikes:{ct.pk}:{post.pk}"
        fake_redis.sadd(unlike_key, str(test_user.pk))

        with patch("forum.templatetags.forum_likes._redis", fake_redis):
            from forum.templatetags.forum_likes import like_button

            mock_request = MagicMock()
            mock_request.user.pk = test_user.pk
            context = like_button({"request": mock_request}, post)

        assert context["liked"] is False
        assert context["like_count"] == 0


# ─── Orphan Detection / Reaping Tests ─────────────────────────────────


@pytest.mark.django_db
class TestOrphanedLikes:
    def test_detects_like_pointing_at_deleted_object(self, test_user, post_with_ct):
        from forum.integrity import find_orphaned_likes

        post, ct = post_with_ct
        like = Like.objects.create(user=test_user, content_type=ct, object_id=post.pk)
        post.delete()

        orphans = find_orphaned_likes()
        assert [o.like.pk for o in orphans] == [like.pk]

    def test_valid_like_is_not_reported(self, test_user, post_with_ct):
        from forum.integrity import find_orphaned_likes

        post, ct = post_with_ct
        Like.objects.create(user=test_user, content_type=ct, object_id=post.pk)

        assert find_orphaned_likes() == []

    def test_reap_dry_run_reports_without_deleting(self, test_user, post_with_ct):
        from forum.integrity import reap_orphaned_likes

        post, ct = post_with_ct
        like = Like.objects.create(user=test_user, content_type=ct, object_id=post.pk)
        post.delete()

        ids = reap_orphaned_likes(dry_run=True)
        assert ids == [like.pk]
        assert Like.objects.filter(pk=like.pk).exists()

    def test_reap_deletes_orphans_and_keeps_valid(self, test_user, post_with_ct):
        from forum.integrity import reap_orphaned_likes

        post, ct = post_with_ct
        orphan = Like.objects.create(user=test_user, content_type=ct, object_id=post.pk)
        other_post = Post.objects.create(
            thread=post.thread, author=test_user, content="ok"
        )
        valid = Like.objects.create(
            user=test_user, content_type=ct, object_id=other_post.pk
        )
        post.delete()

        ids = reap_orphaned_likes(dry_run=False)
        assert ids == [orphan.pk]
        assert not Like.objects.filter(pk=orphan.pk).exists()
        assert Like.objects.filter(pk=valid.pk).exists()

    def test_reap_skips_row_recreated_after_scan(self, test_user, post_with_ct):
        from forum import integrity

        post, ct = post_with_ct
        orphan = Like.objects.create(user=test_user, content_type=ct, object_id=post.pk)
        post.delete()

        stale = integrity.find_orphaned_likes()

        with patch("forum.integrity.find_orphaned_likes", side_effect=[stale, []]):
            ids = integrity.reap_orphaned_likes(dry_run=False)

        assert ids == []
        assert Like.objects.filter(pk=orphan.pk).exists()

    def test_target_exists_helper(self, test_user, post_with_ct):
        from forum.integrity import target_exists

        post, ct = post_with_ct
        assert target_exists(ct.pk, post.pk) is True
        assert target_exists(ct.pk, 99999) is False
        assert target_exists(99999, post.pk) is False


@pytest.mark.django_db
class TestReapOrphanedLikesCommand:
    def test_dry_run_reports_and_keeps(self, test_user, post_with_ct):
        from io import StringIO

        from django.core.management import call_command

        post, ct = post_with_ct
        post_pk = post.pk
        Like.objects.create(user=test_user, content_type=ct, object_id=post_pk)
        post.delete()

        out = StringIO()
        call_command("reap_orphaned_likes", stdout=out)
        assert "Would reap" in out.getvalue()
        assert Like.objects.filter(content_type=ct, object_id=post_pk).exists()

    def test_no_dry_run_deletes(self, test_user, post_with_ct):
        from io import StringIO

        from django.core.management import call_command

        post, ct = post_with_ct
        post_pk = post.pk
        Like.objects.create(user=test_user, content_type=ct, object_id=post_pk)
        post.delete()

        out = StringIO()
        call_command("reap_orphaned_likes", "--no-dry-run", stdout=out)
        assert "Reaped" in out.getvalue()
        assert not Like.objects.filter(content_type=ct, object_id=post_pk).exists()

    def test_clean_like_reports_clean(self, test_user, post_with_ct):
        from io import StringIO

        from django.core.management import call_command

        post, ct = post_with_ct
        Like.objects.create(user=test_user, content_type=ct, object_id=post.pk)

        out = StringIO()
        call_command("reap_orphaned_likes", stdout=out)
        assert "No orphaned likes found." in out.getvalue()


@pytest.mark.django_db
class TestModelStr:
    """__str__ must not leak email into logs/debug output."""

    def test_post_str_uses_numeric_ids_not_email(self, test_user, post_with_ct):
        post, _ct = post_with_ct
        assert str(post) == f"Post {post.pk}: thread {post.thread_id}"
        assert test_user.email not in str(post)

    def test_like_str_uses_numeric_ids_not_email(self, test_user, post_with_ct):
        post, ct = post_with_ct
        like = Like.objects.create(user=test_user, content_type=ct, object_id=post.pk)
        assert str(like) == f"Like {like.pk}: user {test_user.pk} on {ct}:{post.pk}"
        assert test_user.email not in str(like)


@pytest.mark.django_db
class TestLikeClean:
    def test_clean_raises_for_missing_target(self, test_user, post_with_ct):
        from django.core.exceptions import ValidationError

        post, ct = post_with_ct
        like = Like(user=test_user, content_type=ct, object_id=post.pk)
        post.delete()

        with pytest.raises(ValidationError):
            like.full_clean()

    def test_clean_passes_for_existing_target(self, test_user, post_with_ct):
        post, ct = post_with_ct
        like = Like(user=test_user, content_type=ct, object_id=post.pk)
        like.full_clean()


@pytest.mark.django_db
class TestSyncSkipsMissingTarget:
    def test_sync_does_not_create_likes_for_missing_target(
        self, test_user, post_with_ct, fake_redis
    ):
        post, ct = post_with_ct
        post_pk = post.pk
        redis_key = f"likes:{ct.pk}:{post_pk}"
        fake_redis.sadd(redis_key, str(test_user.pk))
        post.delete()

        with patch("forum.tasks._redis", fake_redis):
            from forum.tasks import sync_likes_to_db

            sync_likes_to_db()

        assert not Like.objects.filter(
            user=test_user, content_type=ct, object_id=post_pk
        ).exists()
