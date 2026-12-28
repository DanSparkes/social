from __future__ import annotations

import html
import logging
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from django.conf import settings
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
from identity.services import COLOR_PALETTE, contrast_ratio
from nexopia.test_css import normalize_css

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
        assert "profile-theme profile-layout-classic" in content
        assert "profile-theme profile-theme-preview" not in content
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
        assert '<h1 class="text-2xl font-bold break-words">owner</h1>' in content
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

    def test_unattainable_contrast_stored_config_renders_safely(self, owner, caplog):
        _set_customization(
            owner,
            theme_config={"colors": {"bg": "slate-300", "surface": "slate-700"}},
        )

        with caplog.at_level(logging.INFO, logger="identity.services"):
            response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        bg = COLOR_PALETTE["slate-300"]
        surface = COLOR_PALETTE["slate-700"]
        assert f"--profile-bg: {bg}" in content
        assert f"--profile-surface: {surface}" in content
        expected = max(
            ("#ffffff", "#000000"),
            key=lambda color: min(
                contrast_ratio(color, bg), contrast_ratio(color, surface)
            ),
        )
        resolved_colors = response.context["profile_theme"]["colors"]
        for key in ("text", "muted", "accent"):
            assert resolved_colors[key] == expected
            assert f"--profile-{key}: {expected}" in content
        assert "theme_config" not in content

        fallback_records = _theme_records(
            caplog, "identity.profile_theme.contrast_fallback"
        )
        assert {record.field for record in fallback_records} == {
            "colors.text",
            "colors.muted",
            "colors.accent",
        }
        for record in fallback_records:
            assert record.user_id == owner.pk
            rendered = record.getMessage() + " " + repr(vars(record))
            for leaked in (bg, surface, "slate-300", "slate-700"):
                assert leaked not in rendered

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
        assert content.count(f'href="{reverse("profile_customization")}"') == 1
        assert "Customize profile" in content
        assert ">Customize</a>" not in content
        assert content.count(f'href="{reverse("privacy_settings")}"') == 2
        assert "Privacy settings" not in content
        assert "Edit Profile" in content

    def test_non_owner_does_not_see_customize_profile_action(self, owner, viewer):
        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Customize profile" not in content
        assert ">Customize</a>" not in content
        assert content.count(f'href="{reverse("privacy_settings")}"') == 2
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


@pytest.mark.django_db
class TestProfileTailwindTokenAlignment:
    @pytest.mark.parametrize("theme_config", [None, CUSTOM_THEME_CONFIG])
    def test_tailwind_color_tokens_follow_profile_palette(self, owner, theme_config):
        if theme_config is not None:
            _set_customization(owner, theme_config=theme_config)
        _make_profile_thread(owner)

        content = _client_for(owner).get(_profile_url(owner)).content.decode()
        style = content.split('class="profile-theme ', 1)[1].split('style="', 1)[1]
        css_vars = {
            key.strip(): value.strip()
            for key, value in (
                item.split(":", 1)
                for item in style.split('"', 1)[0].split(";")
                if ":" in item
            )
        }
        mapping = {
            "--nex-dark": "--profile-bg",
            "--nex-card": "--profile-surface",
            "--nex-surface": "--profile-bg",
            "--nex-text": "--profile-text",
            "--nex-muted": "--profile-muted",
            "--nex-primary": "--profile-accent",
        }
        for token, profile_var in mapping.items():
            hex_color = css_vars[profile_var]
            channels = " ".join(
                str(int(hex_color[start:end], 16))
                for start, end in ((1, 3), (3, 5), (5, 7))
            )
            assert css_vars[token] == channels


GREEN_ORANGE_THEME_CONFIG: dict[str, Any] = {
    "version": 1,
    "preset": "forest",
    "colors": {
        "bg": "emerald-400",
        "surface": "orange-400",
        "text": "black",
        "muted": "black",
        "accent": "slate-950",
    },
    "typography": {"heading": "serif", "body": "mono", "scale": "lg"},
    "layout": {
        "hero_style": "banner",
        "section_order": ["forums", "about", "posts"],
        "density": "compact",
    },
    "visibility": {"show_forums": True, "show_about": True},
}


def _theme_root_tag(content: str, class_marker: str) -> str:
    class_start = content.index(class_marker)
    tag_start = content.rfind("<", 0, class_start)
    tag_end = content.find(">", class_start)
    end = tag_end + 1
    return content[tag_start:end]


def _style_declarations(tag: str) -> dict[str, str]:
    match = re.search(r'style="([^"]*)"', tag)
    assert match is not None
    declarations: dict[str, str] = {}
    for item in html.unescape(match.group(1)).split(";"):
        item = item.strip()
        if not item:
            continue
        key, value = item.split(":", 1)
        declarations[key.strip()] = value.strip()
    return declarations


def _root_classes(tag: str) -> list[str]:
    match = re.search(r'class="([^"]*)"', tag)
    assert match is not None
    return match.group(1).split()


@pytest.mark.django_db
class TestProfilePreviewMatchesProfile:
    def _customize_green_orange(self, owner: Any) -> None:
        owner.bio = "Green and orange bio"
        owner.save(update_fields=["bio"])
        _set_customization(
            owner,
            display_name="Ada",
            tagline="Building calm corners",
            location_text="Edmonton, AB",
            website_url="https://example.com/ada",
            accent_preset="forest",
            profile_layout="compact",
            theme_config=GREEN_ORANGE_THEME_CONFIG,
        )

    def test_preview_and_profile_share_theme_tokens_and_surfaces(self, owner):
        self._customize_green_orange(owner)
        client = _client_for(owner)
        profile_content = client.get(_profile_url(owner)).content.decode()
        preview_content = client.get(reverse("profile_customization")).content.decode()

        profile_tag = _theme_root_tag(profile_content, 'class="profile-theme ')
        preview_tag = _theme_root_tag(
            preview_content, 'class="profile-theme profile-theme-preview '
        )
        profile_declarations = _style_declarations(profile_tag)
        preview_declarations = _style_declarations(preview_tag)

        assert preview_declarations == profile_declarations
        assert all(key.startswith("--") for key in preview_declarations)
        assert preview_declarations["--profile-bg"] == "#34d399"
        assert preview_declarations["--profile-surface"] == "#fb923c"
        assert preview_declarations["--nex-surface"] == "52 211 153"
        assert preview_declarations["--nex-card"] == "251 146 60"

        profile_classes = _root_classes(profile_tag)
        preview_classes = _root_classes(preview_tag)
        for shared_class in (
            "profile-theme",
            "profile-layout-compact",
            "profile-hero-banner",
            "profile-density-compact",
        ):
            assert shared_class in profile_classes
            assert shared_class in preview_classes
        assert "profile-theme-preview" in preview_classes
        assert "profile-theme-preview" not in profile_classes
        assert "window-panel" not in preview_classes
        assert "background-color: var(--profile-bg)" not in preview_content
        assert "color: var(--profile-accent)" not in preview_content

        for marker in (
            "window-panel profile-hero profile-hero-banner",
            "window-titlebar",
            "window-panel-body",
            "btn-secondary",
            "btn-primary",
            "profile-link",
            "profile-tagline",
            "profile-location",
            "bevel-inset bg-nex-surface",
            "profile-section-about",
            "profile-section-posts",
            "profile-section-forums",
        ):
            assert marker in profile_content
            assert marker in preview_content

        for expected_text in (
            "Ada",
            "@owner",
            "Building calm corners",
            "Edmonton, AB",
            "https://example.com/ada",
            "Green and orange bio",
            "Joined",
        ):
            assert expected_text in preview_content

        assert 'data-section-order="forums,about,posts,activity"' in profile_content
        assert 'data-section-order="forums,about,posts,activity"' in preview_content
        assert "profile-section-posts profile-order-3" in preview_content
        assert "profile-section-forums profile-order-1" in preview_content

    def test_preview_respects_hidden_sections_and_layout_classes(self, owner):
        _set_customization(
            owner,
            accent_preset="ocean",
            profile_layout="focused",
            theme_config={
                "typography": {"heading": "mono", "body": "serif", "scale": "sm"},
                "layout": {
                    "hero_style": "minimal",
                    "section_order": ["posts"],
                    "density": "comfortable",
                },
                "visibility": {"show_about": False, "show_forums": False},
            },
        )
        client = _client_for(owner)
        profile_content = client.get(_profile_url(owner)).content.decode()
        preview_content = client.get(reverse("profile_customization")).content.decode()

        for content in (profile_content, preview_content):
            assert "profile-layout-focused" in content
            assert "profile-hero-minimal" in content
            assert "profile-density-comfortable" in content
            assert 'data-section-order="posts,about,activity,forums"' in content
            assert "profile-section-posts profile-order-1" in content
            assert "profile-section-about" not in content
            assert "profile-section-forums" not in content

        preview_tag = _theme_root_tag(
            preview_content, 'class="profile-theme profile-theme-preview '
        )
        declarations = _style_declarations(preview_tag)
        assert declarations["--profile-heading-font"] == (
            "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
        )
        assert declarations["--profile-body-font"] == (
            "Georgia, Cambria, 'Times New Roman', serif"
        )

    def test_preview_css_reuses_profile_rules_without_divergent_overrides(self):
        css = normalize_css(
            (Path(settings.BASE_DIR) / "static" / "css" / "output.css").read_text(
                encoding="utf-8"
            )
        )
        assert ".profile-theme-preview.window-panel" not in css
        assert ".profile-theme-preview .window-panel" not in css
        assert ".profile-theme-preview .bevel-inset" not in css

        window_panel_rule = css.split(".profile-theme .window-panel {", 1)[1].split(
            "}", 1
        )[0]
        assert "background: var(--profile-surface);" in window_panel_rule
        theme_rule = css.split(".profile-theme {", 1)[1].split("}", 1)[0]
        assert "background-color: var(--profile-bg);" in theme_rule
        assert "color: var(--profile-text);" in theme_rule
        assert "font-family: var(--profile-body-font);" in theme_rule
        assert "font-size: var(--profile-base-font-size);" in theme_rule
        heading_rule = css.split(".profile-theme .window-panel h1,", 1)[1].split(
            "}", 1
        )[0]
        assert "font-family: var(--profile-heading-font);" in heading_rule
        bevel_rule = css.split(".profile-theme .bevel-inset {", 1)[1].split("}", 1)[0]
        assert "background-color: var(--profile-surface);" in bevel_rule
        secondary_rule = css.split(".btn-secondary {", 1)[1].split("}", 1)[0]
        assert "background: rgb(var(--nex-surface));" in secondary_rule

        preview_rule = css.split(".profile-theme-preview {", 1)[1].split("}", 1)[0]
        assert "#" not in preview_rule
        assert "background" not in preview_rule
        assert "color" not in preview_rule
        assert "font" not in preview_rule

    def test_profile_and_preview_reserve_vertical_background_space(self, owner):
        css = normalize_css(
            (Path(settings.BASE_DIR) / "static" / "css" / "output.css").read_text(
                encoding="utf-8"
            )
        )
        theme_rule = css.split(".profile-theme {", 1)[1].split("}", 1)[0]
        assert "padding-block: 2rem;" in theme_rule
        preview_rule = css.split(".profile-theme-preview {", 1)[1].split("}", 1)[0]
        assert "padding: 1.5rem 0.75rem;" in preview_rule

        client = _client_for(owner)
        profile_content = client.get(_profile_url(owner)).content.decode()
        preview_content = client.get(reverse("profile_customization")).content.decode()

        profile_tag = _theme_root_tag(profile_content, 'class="profile-theme ')
        preview_tag = _theme_root_tag(
            preview_content, 'class="profile-theme profile-theme-preview '
        )
        assert "profile-theme" in _root_classes(profile_tag)
        assert "profile-theme-preview" not in _root_classes(profile_tag)
        preview_classes = _root_classes(preview_tag)
        assert "profile-theme" in preview_classes
        assert "profile-theme-preview" in preview_classes


@pytest.mark.django_db
class TestProfileHeaderLayout:
    def test_profile_header_wraps_actions_and_gives_identity_room(self, owner):
        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "flex flex-wrap items-start justify-between gap-5" in content
        assert "flex min-w-0 flex-1 basis-64 items-start gap-4" in content
        assert "min-w-[7rem] flex-1" in content
        assert "flex max-w-full flex-wrap items-center gap-2 sm:gap-3" in content
        assert '<h1 class="text-2xl font-bold break-words">' in content

    def test_customization_preview_header_wraps_actions_and_gives_identity_room(
        self, owner
    ):
        response = _client_for(owner).get(reverse("profile_customization"))

        assert response.status_code == 200
        content = response.content.decode()
        assert "flex flex-wrap items-start justify-between gap-3" in content
        assert "flex min-w-0 flex-1 basis-60 items-start gap-3" in content
        assert "min-w-[7rem] flex-1" in content
        assert "flex max-w-full flex-wrap items-center gap-2" in content
        assert '<h3 class="text-2xl font-bold break-words">' in content


@pytest.mark.django_db
class TestProfileSpaceWording:
    def test_owner_sees_your_space_heading(self, owner):
        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert '<span class="window-titlebar-label">Your Space</span>' in content
        assert f"{owner.username}'s Space" not in content

    def test_non_owner_sees_profile_user_space_heading(self, owner, viewer):
        _relate(viewer, owner, Tier.MUTUAL)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert response.context["can_post_on_profile"] is True
        assert (
            f'<span class="window-titlebar-label">{owner.username}\'s Space</span>'
            in content
        )
        assert '<span class="window-titlebar-label">Your Space</span>' not in content
        # Navbar link text still points at the viewer's own profile.
        assert ">Your Space</a>" in content

    def test_owner_sees_owner_empty_activity_copy(self, owner):
        _set_privacy(owner, show_activity=True)

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "You haven’t posted in any public forums yet." in content

    def test_non_owner_sees_profile_user_empty_activity_copy(self, owner, viewer):
        _set_privacy(owner, show_activity=True)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Active Forums" in content
        assert f"{owner.username} hasn’t posted in any public forums yet." in content
        assert "You haven’t posted in any public forums yet." not in content
