import json

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils.text import slugify
from forum.models import ForumCategory, Post, Thread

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
        assert 'class="glass' in content
        assert "hx-get=" in content
        assert "Gaming" in content


@pytest.mark.django_db
class TestThreadDetailView:
    """Tests for thread_detail_view."""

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
