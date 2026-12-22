from __future__ import annotations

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
from forum.models import Post, Thread
from forum.tests.test_forum import FakeRedis
from graph.models import Relationship, Status, Tier
from identity.models import ProfileCustomization, UserPrivacySettings
from identity.services import contrast_ratio

User = get_user_model()

Vis = UserPrivacySettings.Visibility
PostChoice = UserPrivacySettings.PostOnProfile

CUSTOM_THEME_CONFIG: dict[str, Any] = {
    "version": 1,
    "preset": "ocean",
    "colors": {
        "bg": "slate-900",
        "surface": "slate-800",
        "text": "slate-100",
        "muted": "slate-300",
        "accent": "cyan-400",
    },
    "typography": {"heading": "serif", "body": "inter", "scale": "lg"},
    "layout": {
        "hero_style": "minimal",
        "section_order": ["posts", "about"],
        "density": "compact",
    },
    "visibility": {"show_forums": True, "show_about": True},
}


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _fake_redis():
    fake = FakeRedis()
    with patch("forum.templatetags.forum_likes._redis", fake):
        yield fake


@pytest.fixture
def client():
    return Client()


@pytest.fixture
def owner(db):
    return _make_user("owner")


@pytest.fixture
def viewer(db):
    return _make_user("viewer")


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


def _set_privacy(user: Any, **fields: Any) -> None:
    UserPrivacySettings.objects.filter(user=user).update(**fields)
    user.refresh_from_db()


def _set_customization(user: Any, **fields: Any) -> None:
    ProfileCustomization.objects.filter(user=user).update(**fields)


def _relate(viewer: Any, owner: Any, tier: Tier) -> Relationship:
    return Relationship.objects.create(
        from_user=owner,
        to_user=viewer,
        requested_by=owner,
        tier=tier,
        status=Status.ACTIVE,
        accepted_at=timezone.now(),
    )


def _make_profile_thread(
    owner: Any,
    *,
    content: str = "<p>Profile post body</p>",
) -> tuple[Thread, Post]:
    content_type = ContentType.objects.get_for_model(User)
    thread = Thread.objects.create(
        title="Profile thread",
        author=owner,
        content_type=content_type,
        object_id=owner.pk,
    )
    post = Post.objects.create(thread=thread, author=owner, content=content)
    return thread, post


def _theme_records(
    caplog: pytest.LogCaptureFixture, message: str
) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == "identity.services" and record.getMessage() == message
    ]


@pytest.mark.django_db
class TestDefaultProfileRender:
    def test_default_profile_renders_retro_theme_and_username_fallback(self, owner):
        owner.bio = "Default bio"
        owner.save(update_fields=["bio"])

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "profile-theme profile-theme-preview profile-layout-classic" in content
        assert "profile-hero-classic" in content
        assert "profile-density-comfortable" in content
        assert 'data-profile-preset="retro"' in content
        assert 'data-profile-layout="classic"' in content
        assert 'data-section-order="about,posts,activity,forums"' in content
        assert "--profile-bg: #ece9df" in content
        assert "--profile-surface: #fffcf5" in content
        assert "--profile-text: #1c1c1c" in content
        assert "--profile-muted: #4a4a4a" in content
        assert "--profile-accent: #0055aa" in content
        assert "--profile-heading-font:" in content
        assert "--profile-body-font:" in content
        assert "--profile-base-font-size: 1rem" in content
        assert "--profile-hero-style: classic" in content
        assert "--profile-density: comfortable" in content
        assert '<h1 class="text-2xl font-bold">owner</h1>' in content
        assert "@owner" in content
        assert 'id="profile-bio"' in content
        assert "Default bio" in content
        assert "Active Forums" in content
        assert "<style" not in content
        assert response.context["profile_display_name"] == "owner"
        assert response.context["profile_website_url"] == ""
        assert response.context["profile_theme"]["preset"] == "retro"
        assert response.context["profile_theme"]["profile_layout"] == "classic"
        assert response.context["profile_customization"] is not None

    def test_missing_customization_row_falls_back_without_creating_row(
        self, owner, viewer
    ):
        ProfileCustomization.objects.filter(user=owner).delete()

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert 'data-profile-preset="retro"' in content
        assert "profile-layout-classic" in content
        assert "--profile-bg: #ece9df" in content
        assert response.context["profile_customization"] is None
        assert response.context["profile_display_name"] == "owner"
        assert not ProfileCustomization.objects.filter(user=owner).exists()


@pytest.mark.django_db
class TestCustomizedProfileRender:
    def test_customized_profile_renders_fields_theme_and_layout(self, owner):
        _set_customization(
            owner,
            display_name="Ada",
            tagline="Building calm corners of the web",
            location_text="Edmonton, AB",
            website_url="https://example.com/ada",
            accent_preset="ocean",
            profile_layout="focused",
            theme_config=CUSTOM_THEME_CONFIG,
        )

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "profile-layout-focused" in content
        assert "profile-hero-minimal" in content
        assert "profile-density-compact" in content
        assert 'data-profile-preset="ocean"' in content
        assert 'data-profile-layout="focused"' in content
        assert 'data-section-order="posts,about,activity,forums"' in content
        assert "profile-section-posts profile-order-1" in content
        assert "profile-section-forums profile-order-4" in content
        assert "--profile-bg: #0f172a" in content
        assert "--profile-surface: #1e293b" in content
        assert "--profile-text: #f1f5f9" in content
        assert "--profile-muted: #cbd5e1" in content
        assert "--profile-accent: #22d3ee" in content
        assert "--profile-base-font-size: 1.125rem" in content
        assert "--profile-hero-style: minimal" in content
        assert "--profile-density: compact" in content
        assert "Ada" in content
        assert "@owner" in content
        assert "Building calm corners of the web" in content
        assert "Edmonton, AB" in content
        assert 'href="https://example.com/ada"' in content
        assert 'rel="nofollow noopener"' in content
        assert 'target="_blank"' in content
        assert "<style" not in content
        assert response.context["profile_display_name"] == "Ada"
        assert response.context["profile_website_url"] == "https://example.com/ada"
        assert response.context["profile_theme"]["preset"] == "ocean"
        assert response.context["profile_theme"]["profile_layout"] == "focused"
        assert response.context["profile_section_order"] == {
            "posts": 1,
            "about": 2,
            "activity": 3,
            "forums": 4,
        }

    def test_profile_fields_are_escaped_and_unsafe_website_not_linked(self, owner):
        _set_customization(
            owner,
            display_name="<script>alert(1)</script>",
            tagline="<img src=x onerror=alert(1)>",
            location_text="<b>Somewhere</b>",
            website_url="javascript:alert(1)",
        )

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "<script>alert(1)</script>" not in content
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in content
        assert "<img src=x onerror=alert(1)>" not in content
        assert "&lt;img src=x onerror=alert(1)&gt;" in content
        assert "<b>Somewhere</b>" not in content
        assert "&lt;b&gt;Somewhere&lt;/b&gt;" in content
        assert "javascript:" not in content
        assert 'rel="nofollow noopener"' not in content
        assert response.context["profile_website_url"] == ""
        assert "<style" not in content

    @pytest.mark.parametrize(
        "bad_url",
        [
            "javascript:alert(1)",
            "data:text/html,<p>x</p>",
            "ftp://example.com/file",
            "example.com",
        ],
    )
    def test_stored_invalid_website_urls_are_never_rendered(self, owner, bad_url):
        _set_customization(owner, website_url=bad_url)

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert bad_url not in content
        assert 'rel="nofollow noopener"' not in content
        assert response.context["profile_website_url"] == ""

    def test_valid_website_query_is_escaped(self, owner):
        _set_customization(owner, website_url="https://example.com/path?a=1&b=2")

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert 'href="https://example.com/path?a=1&amp;b=2"' in content
        assert 'href="https://example.com/path?a=1&b=2"' not in content


@pytest.mark.django_db
class TestInvalidStoredThemeFallback:
    def test_invalid_stored_config_falls_back_and_logs_field_only(self, owner, caplog):
        secret_payload = f"{owner.username}-{owner.email}"
        _set_customization(owner, theme_config={"preset": secret_payload})

        with caplog.at_level(logging.WARNING, logger="identity.services"):
            response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert 'data-profile-preset="retro"' in content
        assert "profile-layout-classic" in content
        assert "--profile-bg: #ece9df" in content
        assert secret_payload not in content

        records = _theme_records(caplog, "identity.profile_theme.invalid_config")
        assert len(records) == 1
        record = records[0]
        assert record.user_id == owner.pk
        assert record.field == "theme_config.preset"
        rendered = record.getMessage() + " " + repr(vars(record))
        assert owner.username not in rendered
        assert owner.email not in rendered
        assert secret_payload not in rendered

    def test_contrast_guardrail_fallback_applied_on_profile_render(self, owner, caplog):
        _set_customization(
            owner,
            theme_config={
                "colors": {
                    "bg": "slate-950",
                    "surface": "slate-900",
                    "text": "slate-700",
                    "muted": "slate-700",
                    "accent": "slate-800",
                }
            },
        )

        with caplog.at_level(logging.INFO, logger="identity.services"):
            response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        bg = "#020617"
        surface = "#0f172a"
        for key, raw_symbol in (
            ("text", "#334155"),
            ("muted", "#334155"),
            ("accent", "#1e293b"),
        ):
            resolved = response.context["profile_theme"]["colors"][key]
            assert raw_symbol not in content
            assert resolved in {"#ffffff", "#000000"}
            assert contrast_ratio(resolved, bg) >= 4.5
            assert contrast_ratio(resolved, surface) >= 4.5

        fallback_records = _theme_records(
            caplog, "identity.profile_theme.contrast_fallback"
        )
        assert {record.field for record in fallback_records} == {
            "colors.text",
            "colors.muted",
            "colors.accent",
        }

    def test_invalid_model_choices_fall_back_and_log_field_names(self, owner, caplog):
        _set_customization(
            owner,
            accent_preset="bogus",
            profile_layout="bogus",
        )

        with caplog.at_level(logging.WARNING, logger="identity.services"):
            response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert 'data-profile-preset="retro"' in content
        assert "profile-layout-classic" in content
        records = _theme_records(caplog, "identity.profile_theme.invalid_field")
        assert {record.field for record in records} == {
            "accent_preset",
            "profile_layout",
        }
        for record in records:
            rendered = record.getMessage() + " " + repr(vars(record))
            assert "bogus" not in rendered

    def test_malicious_stored_theme_config_never_reaches_html(self, owner):
        malicious = "</style><script>alert(1)</script>"
        _set_customization(
            owner,
            theme_config={
                "preset": malicious,
                "colors": {"bg": malicious},
                "layout": {"hero_style": malicious},
            },
        )

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert malicious not in content
        assert "<style" not in content
        assert "<script>alert(1)</script>" not in content
        assert "--profile-bg: #ece9df" in content


@pytest.mark.django_db
class TestProfileSectionVisibility:
    def test_show_about_false_hides_bio_block(self, owner):
        owner.bio = "Hidden about detail"
        owner.save(update_fields=["bio"])
        _set_customization(owner, theme_config={"visibility": {"show_about": False}})

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert response.context["profile_theme"]["visibility"]["show_about"] is False
        assert "Hidden about detail" not in content
        assert 'id="profile-bio"' not in content
        assert 'id="profile-about"' not in content
        assert "Ada" not in content  # display name unset in this case
        assert "@owner" in content

    def test_show_forums_false_hides_active_forums_even_for_owner(self, owner):
        _set_customization(owner, theme_config={"visibility": {"show_forums": False}})

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert response.context["can_view_activity"] is True
        assert response.context["profile_theme"]["visibility"]["show_forums"] is False
        assert response.context["active_forums"] == []
        assert "Active Forums" not in content
        assert "profile-section-forums" not in content

    def test_show_forums_false_hides_activity_that_privacy_allows(self, owner, viewer):
        _set_privacy(owner, show_activity=True)
        _set_customization(owner, theme_config={"visibility": {"show_forums": False}})

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert response.context["can_view_activity"] is True
        assert "Active Forums" not in content

    def test_show_activity_is_governed_by_privacy_settings(self, owner, viewer):
        _set_privacy(owner, show_activity=False)
        _set_customization(owner, theme_config=CUSTOM_THEME_CONFIG)

        hidden_response = _client_for(viewer).get(_profile_url(owner))
        assert hidden_response.status_code == 200
        assert hidden_response.context["can_view_activity"] is False
        assert "Active Forums" not in hidden_response.content.decode()

        _set_privacy(owner, show_activity=True)
        shown_response = _client_for(viewer).get(_profile_url(owner))
        assert shown_response.status_code == 200
        assert shown_response.context["can_view_activity"] is True
        assert "Active Forums" in shown_response.content.decode()

    def test_theme_config_cannot_control_show_activity(self, owner, viewer, caplog):
        _set_privacy(owner, show_activity=True)
        _set_customization(
            owner,
            theme_config={"visibility": {"show_activity": False}},
        )

        with caplog.at_level(logging.WARNING, logger="identity.services"):
            response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert response.context["can_view_activity"] is True
        assert "Active Forums" in content
        assert "theme_config.visibility.show_activity" in {
            record.field
            for record in _theme_records(
                caplog, "identity.profile_theme.invalid_config"
            )
        }

    def test_default_visibility_renders_about_and_forums(self, owner):
        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert 'id="profile-bio"' in content
        assert "Active Forums" in content


@pytest.mark.django_db
class TestOwnerCustomizeLink:
    def test_owner_sees_customize_profile_action_with_existing_owner_controls(
        self, owner
    ):
        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert reverse("profile_customization") in content
        assert "Customize profile" in content
        assert "Privacy settings" in content
        assert "Edit Profile" in content

    def test_non_owner_does_not_see_customize_profile_action(self, owner, viewer):
        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Customize profile" not in content
        assert "Privacy settings" not in content
        assert "Edit Profile" not in content

    def test_anonymous_public_profile_does_not_see_customize_profile_action(
        self, client, owner
    ):
        _set_privacy(owner, profile_visibility=Vis.PUBLIC)

        response = client.get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Customize profile" not in content
        assert reverse("profile_customization") not in content
        assert "profile-theme" in content


@pytest.mark.django_db
class TestExistingPrivacyGatingPreserved:
    def test_profile_visibility_private_blocks_viewer_but_allows_owner(
        self, owner, viewer
    ):
        _set_privacy(owner, profile_visibility=Vis.PRIVATE)

        viewer_response = _client_for(viewer).get(_profile_url(owner))
        assert viewer_response.status_code == 404

        owner_response = _client_for(owner).get(_profile_url(owner))
        assert owner_response.status_code == 200
        assert owner_response.context["is_own_profile"] is True
        assert owner_response.context["can_view_profile"] is True

    def test_profile_posts_permission_gating_preserved(self, owner, viewer):
        _set_privacy(owner, profile_posts_visibility=Vis.PRIVATE)
        _make_profile_thread(owner, content="<p>secret profile post</p>")

        viewer_response = _client_for(viewer).get(_profile_url(owner))
        assert viewer_response.status_code == 200
        viewer_content = viewer_response.content.decode()
        assert "secret profile post" not in viewer_content
        assert 'id="thread-feed"' not in viewer_content
        assert viewer_response.context["can_view_profile_posts"] is False
        assert viewer_response.context["is_own_profile"] is False

        owner_response = _client_for(owner).get(_profile_url(owner))
        assert owner_response.status_code == 200
        assert "secret profile post" in owner_response.content.decode()
        assert 'id="thread-feed"' in owner_response.content.decode()
        assert owner_response.context["can_view_profile_posts"] is True
        assert owner_response.context["is_own_profile"] is True

    def test_can_post_on_profile_gating_preserved(self, owner, viewer):
        _set_privacy(owner, who_can_post_on_profile=PostChoice.NO_ONE)

        viewer_response = _client_for(viewer).get(_profile_url(owner))
        assert viewer_response.status_code == 200
        viewer_content = viewer_response.content.decode()
        assert viewer_response.context["can_post_on_profile"] is False
        assert "New Post" not in viewer_content
        assert (
            reverse("create_profile_thread", kwargs={"user_id": owner.pk})
            not in viewer_content
        )

        owner_response = _client_for(owner).get(_profile_url(owner))
        assert owner_response.status_code == 200
        assert owner_response.context["can_post_on_profile"] is True
        assert "New Post" in owner_response.content.decode()

    def test_mutual_can_post_and_activity_helpers_still_pass(self, owner, viewer):
        _relate(viewer, owner, Tier.MUTUAL)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert response.context["can_post_on_profile"] is True
        assert response.context["can_view_profile_posts"] is True
        assert response.context["can_view_activity"] is False
        assert response.context["is_own_profile"] is False
        assert "New Post" in content
        assert 'id="thread-feed"' in content
        assert 'id="relationship-actions"' in content

    def test_anonymous_public_profile_has_no_owner_controls(self, client, owner):
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=Vis.PUBLIC,
        )
        _make_profile_thread(owner, content="<p>public profile post</p>")

        response = client.get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert response.context["is_own_profile"] is False
        assert response.context["can_view_profile_posts"] is True
        assert response.context["can_post_on_profile"] is False
        assert response.context["can_view_activity"] is False
        assert "public profile post" in content
        assert "Customize profile" not in content
        assert "New Post" not in content
        assert "Active Forums" not in content
        assert "profile-theme" in content
