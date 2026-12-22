from __future__ import annotations

import logging
from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from identity.models import ProfileCustomization
from identity.services import (
    PROFILE_THEME_PRESET_COUNTER_PREFIX,
    PROFILE_THEME_UPDATED_COUNTER,
    default_theme_config,
)

User = get_user_model()

VALID_CUSTOMIZATION_POST: dict[str, Any] = {
    "display_name": "Ada",
    "tagline": "Building calm corners of the web",
    "location_text": "Edmonton, AB",
    "website_url": "https://example.com/ada",
    "accent_preset": "ocean",
    "profile_layout": "focused",
    "color_bg": "slate-900",
    "color_surface": "slate-800",
    "color_text": "slate-100",
    "color_muted": "slate-300",
    "color_accent": "cyan-400",
    "heading_font": "serif",
    "body_font": "inter",
    "typography_scale": "lg",
    "hero_style": "minimal",
    "density": "compact",
    "section_order": ["about", "posts"],
    "show_forums": "on",
    "show_about": "on",
}

EXPECTED_THEME_CONFIG: dict[str, Any] = {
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
        "section_order": ["about", "posts"],
        "density": "compact",
    },
    "visibility": {"show_forums": True, "show_about": True},
}

INVALID_FIELD_CASES: list[tuple[str, str]] = [
    ("accent_preset", "neon"),
    ("profile_layout", "grid"),
    ("heading_font", "comic-sans"),
    ("body_font", "wingdings"),
    ("typography_scale", "xl"),
    ("hero_style", "explosion"),
    ("density", "wide"),
    ("color_bg", "#ff0000"),
    ("color_surface", "not-a-token"),
    ("color_text", "rgb(0,0,0)"),
    ("color_muted", "hotpink"),
    ("color_accent", "javascript:alert(1)"),
    ("display_name", "x" * 61),
    ("tagline", "x" * 121),
    ("location_text", "x" * 81),
]


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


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


def _customization_values(user: Any) -> dict[str, Any]:
    return (
        ProfileCustomization.objects.filter(user=user)
        .values(
            "display_name",
            "tagline",
            "location_text",
            "website_url",
            "accent_preset",
            "profile_layout",
            "theme_config",
        )
        .get()
    )


def _updated_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == "identity.views"
        and record.getMessage() == "identity.profile_customization.updated"
    ]


def _reset_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == "identity.views"
        and record.getMessage() == "identity.profile_customization.reset"
    ]


def _save_customization(user: Any) -> None:
    response = _client_for(user).post(
        reverse("profile_customization"), VALID_CUSTOMIZATION_POST
    )
    assert response.status_code == 302


@pytest.mark.django_db
class TestProfileCustomizationSettingsPage:
    def test_url_and_name(self):
        assert reverse("profile_customization") == "/settings/profile/"

    def test_get_requires_login(self, client):
        response = client.get(reverse("profile_customization"))

        assert response.status_code == 302
        assert response.url.startswith("/login/")

    def test_post_requires_login(self, client, owner):
        before = _customization_values(owner)

        response = client.post(
            reverse("profile_customization"), VALID_CUSTOMIZATION_POST
        )

        assert response.status_code == 302
        assert response.url.startswith("/login/")
        assert _customization_values(owner) == before

    def test_get_renders_page_with_grouped_fields(self, owner):
        response = _client_for(owner).get(reverse("profile_customization"))

        assert response.status_code == 200
        assert "identity/profile_customization.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        for text in (
            "Customize your profile",
            "Profile customization",
            "Appearance",
            "Typography",
            "Layout",
            "Sections",
            "Profile info",
            "Live preview",
            "activity visibility is controlled on the",
            "Reset to default",
            "Save customization",
        ):
            assert text.lower() in content.lower()
        assert reverse("privacy_settings") in content
        assert 'id="profile-customization-panel"' in content
        assert 'id="profile-customization-preview"' in content
        assert 'hx-post="/settings/profile/"' in content
        for field_name in (
            "display_name",
            "tagline",
            "location_text",
            "website_url",
            "accent_preset",
            "profile_layout",
            "color_bg",
            "color_surface",
            "color_text",
            "color_muted",
            "color_accent",
            "heading_font",
            "body_font",
            "typography_scale",
            "hero_style",
            "density",
            "section_order",
            "show_forums",
            "show_about",
        ):
            assert f'name="{field_name}"' in content

    def test_get_creates_missing_settings_row(self, owner):
        ProfileCustomization.objects.filter(user=owner).delete()

        response = _client_for(owner).get(reverse("profile_customization"))

        assert response.status_code == 200
        assert ProfileCustomization.objects.filter(user=owner).exists()

    def test_get_htmx_returns_form_partial(self, owner):
        response = _client_for(owner).get(
            reverse("profile_customization"), HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        assert "identity/partials/profile_customization_form.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert "<html" not in content
        assert 'hx-post="/settings/profile/"' in content
        assert 'hx-target="#profile-customization-panel"' in content
        assert 'hx-swap="innerHTML"' in content
        assert "status" not in content or "profile-customization-saved" not in content


@pytest.mark.django_db
class TestProfileCustomizationSave:
    def test_post_updates_all_fields_and_only_request_user(self, owner, viewer, caplog):
        viewer_before = _customization_values(viewer)

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = _client_for(owner).post(
                reverse("profile_customization"),
                {**VALID_CUSTOMIZATION_POST, "user": str(viewer.pk)},
            )

        assert response.status_code == 302
        assert response.url == reverse("profile_customization")
        saved = _customization_values(owner)
        assert saved == {
            "display_name": "Ada",
            "tagline": "Building calm corners of the web",
            "location_text": "Edmonton, AB",
            "website_url": "https://example.com/ada",
            "accent_preset": "ocean",
            "profile_layout": "focused",
            "theme_config": EXPECTED_THEME_CONFIG,
        }
        assert _customization_values(viewer) == viewer_before

        records = _updated_records(caplog)
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == owner.pk
        assert vars(records[0]).get("preset") == "ocean"
        assert cache.get(PROFILE_THEME_UPDATED_COUNTER) == 1
        assert cache.get(f"{PROFILE_THEME_PRESET_COUNTER_PREFIX}:ocean") == 1

    def test_post_non_htmx_redirects_and_shows_success_message(self, owner):
        client = _client_for(owner)

        response = client.post(
            reverse("profile_customization"), VALID_CUSTOMIZATION_POST, follow=True
        )

        assert response.status_code == 200
        assert response.redirect_chain[-1][0] == reverse("profile_customization")
        assert "Your profile customization has been saved." in response.content.decode()

    def test_post_htmx_returns_partial_with_trigger(self, owner):
        response = _client_for(owner).post(
            reverse("profile_customization"),
            {**VALID_CUSTOMIZATION_POST, "accent_preset": "calm"},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert "identity/partials/profile_customization_form.html" in [
            template.name for template in response.templates
        ]
        assert response["HX-Trigger"] == "profileCustomizationSaved"
        content = response.content.decode()
        assert "Your profile customization has been saved." in content
        assert "<html" not in content
        assert _customization_values(owner)["accent_preset"] == "calm"

    def test_post_ignores_show_activity_and_raw_theme_config(self, owner):
        payload = {
            **VALID_CUSTOMIZATION_POST,
            "show_activity": "on",
            "theme_config": (
                '{"visibility": {"show_activity": true}, "unknown": "value"}'
            ),
            "evil_extra_key": "ignored",
        }

        response = _client_for(owner).post(reverse("profile_customization"), payload)

        assert response.status_code == 302
        saved = _customization_values(owner)
        assert set(saved["theme_config"]["visibility"]) == {
            "show_forums",
            "show_about",
        }
        assert "show_activity" not in saved["theme_config"]["visibility"]
        assert set(saved["theme_config"]) == {
            "version",
            "preset",
            "colors",
            "typography",
            "layout",
            "visibility",
        }

    def test_post_blank_color_accent_uses_preset_token(self, owner):
        response = _client_for(owner).post(
            reverse("profile_customization"),
            {**VALID_CUSTOMIZATION_POST, "accent_preset": "forest", "color_accent": ""},
        )

        assert response.status_code == 302
        saved = _customization_values(owner)
        assert saved["theme_config"]["preset"] == "forest"
        assert saved["theme_config"]["colors"]["accent"] == "green-800"

    def test_post_unchecked_visibility_booleans_save_false(self, owner):
        payload = {
            key: value
            for key, value in VALID_CUSTOMIZATION_POST.items()
            if key not in {"show_forums", "show_about"}
        }

        response = _client_for(owner).post(reverse("profile_customization"), payload)

        assert response.status_code == 302
        saved = _customization_values(owner)
        assert saved["theme_config"]["visibility"] == {
            "show_forums": False,
            "show_about": False,
        }

    @pytest.mark.parametrize(("field_name", "bad_value"), INVALID_FIELD_CASES)
    def test_post_invalid_field_rejected_without_db_change(
        self, owner, caplog, field_name, bad_value
    ):
        before = _customization_values(owner)
        client = _client_for(owner)

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = client.post(
                reverse("profile_customization"),
                {**VALID_CUSTOMIZATION_POST, field_name: bad_value},
            )

        assert response.status_code == 200
        assert field_name in response.context["form"].errors
        assert _customization_values(owner) == before
        assert _updated_records(caplog) == []
        assert cache.get(PROFILE_THEME_UPDATED_COUNTER) is None

    def test_post_invalid_section_order_rejected(self, owner):
        before = _customization_values(owner)

        response = _client_for(owner).post(
            reverse("profile_customization"),
            {**VALID_CUSTOMIZATION_POST, "section_order": ["about", "evil"]},
        )

        assert response.status_code == 200
        assert "section_order" in response.context["form"].errors
        assert _customization_values(owner) == before

    @pytest.mark.parametrize(
        "bad_url",
        [
            "javascript:alert(1)",
            "data:text/html,<p>x</p>",
            "ftp://example.com/file",
            "example.com",
        ],
    )
    def test_post_rejects_non_http_website_urls(self, owner, bad_url):
        before = _customization_values(owner)

        response = _client_for(owner).post(
            reverse("profile_customization"),
            {**VALID_CUSTOMIZATION_POST, "website_url": bad_url},
        )

        assert response.status_code == 200
        assert "website_url" in response.context["form"].errors
        assert "http:// or https://" in response.content.decode()
        assert _customization_values(owner) == before

    def test_post_htmx_invalid_returns_partial_with_errors(self, owner):
        response = _client_for(owner).post(
            reverse("profile_customization"),
            {**VALID_CUSTOMIZATION_POST, "accent_preset": "bogus"},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert "identity/partials/profile_customization_form.html" in [
            template.name for template in response.templates
        ]
        assert "HX-Trigger" not in response
        assert "Select a valid choice" in response.content.decode()

    def test_invalid_post_logs_field_names_without_values(self, owner, caplog):
        with caplog.at_level(logging.INFO, logger="identity.views"):
            _client_for(owner).post(
                reverse("profile_customization"),
                {**VALID_CUSTOMIZATION_POST, "accent_preset": "neon-bad"},
            )

        records = [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.profile_customization.invalid"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == owner.pk
        assert "accent_preset" in str(vars(records[0]).get("fields"))
        assert "neon-bad" not in str(vars(records[0]))

    def test_post_requires_csrf_token(self, owner):
        before = _customization_values(owner)
        client = Client(enforce_csrf_checks=True)
        client.force_login(owner)
        url = reverse("profile_customization")

        response = client.post(url, VALID_CUSTOMIZATION_POST)

        assert response.status_code == 403
        assert _customization_values(owner) == before

        get_response = client.get(url)
        assert get_response.status_code == 200
        token = client.cookies["csrftoken"].value
        response = client.post(url, VALID_CUSTOMIZATION_POST, HTTP_X_CSRFTOKEN=token)

        assert response.status_code == 302
        assert _customization_values(owner)["accent_preset"] == "ocean"


@pytest.mark.django_db
class TestProfileCustomizationReset:
    def test_reset_restores_defaults_and_clears_fields(self, owner, viewer, caplog):
        _save_customization(owner)
        viewer_before = _customization_values(viewer)
        cache.clear()
        caplog.clear()

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = _client_for(owner).post(
                reverse("profile_customization"),
                {"action": "reset", "user": str(viewer.pk)},
            )

        assert response.status_code == 302
        assert response.url == reverse("profile_customization")
        saved = _customization_values(owner)
        assert saved == {
            "display_name": "",
            "tagline": "",
            "location_text": "",
            "website_url": "",
            "accent_preset": "retro",
            "profile_layout": "classic",
            "theme_config": default_theme_config(),
        }
        assert _customization_values(viewer) == viewer_before

        records = _reset_records(caplog)
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == owner.pk
        assert _updated_records(caplog) == []
        assert cache.get(PROFILE_THEME_UPDATED_COUNTER) == 1
        assert cache.get(f"{PROFILE_THEME_PRESET_COUNTER_PREFIX}:ocean") is None

    def test_reset_flag_restores_defaults(self, owner):
        _save_customization(owner)

        response = _client_for(owner).post(
            reverse("profile_customization"), {"reset": "1"}
        )

        assert response.status_code == 302
        saved = _customization_values(owner)
        assert saved["display_name"] == ""
        assert saved["accent_preset"] == "retro"
        assert saved["theme_config"] == default_theme_config()

    def test_reset_htmx_returns_partial_with_trigger(self, owner):
        _save_customization(owner)

        response = _client_for(owner).post(
            reverse("profile_customization"),
            {"action": "reset"},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert "identity/partials/profile_customization_form.html" in [
            template.name for template in response.templates
        ]
        assert response["HX-Trigger"] == "profileCustomizationSaved"
        assert (
            "Your profile customization has been reset to the default."
            in response.content.decode()
        )
        assert _customization_values(owner)["theme_config"] == default_theme_config()

    def test_reset_requires_login(self, client, owner):
        before = _customization_values(owner)

        response = client.post(reverse("profile_customization"), {"action": "reset"})

        assert response.status_code == 302
        assert response.url.startswith("/login/")
        assert _customization_values(owner) == before


@pytest.mark.django_db
class TestProfileCustomizationPreview:
    def test_preview_valid_renders_theme_without_saving(self, owner, caplog):
        before = _customization_values(owner)
        client = _client_for(owner)

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = client.post(
                reverse("profile_customization"),
                {**VALID_CUSTOMIZATION_POST, "preview": "1"},
            )

        assert response.status_code == 200
        assert "identity/partials/profile_customization_preview.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert 'data-profile-layout="focused"' in content
        assert 'data-profile-preset="ocean"' in content
        assert "profile-theme-preview" in content
        assert "--profile-bg: #0f172a" in content
        assert "--profile-surface: #1e293b" in content
        assert "--profile-text: #f1f5f9" in content
        assert "--profile-accent: #22d3ee" in content
        assert "--profile-base-font-size: 1.125rem" in content
        assert "Ada" in content
        assert "Building calm corners of the web" in content
        assert "Edmonton, AB" in content
        assert 'href="https://example.com/ada"' in content
        assert 'rel="nofollow noopener"' in content
        assert "&lt;script" not in content
        assert "javascript:" not in content
        assert "<html" not in content
        assert _customization_values(owner) == before
        assert _updated_records(caplog) == []
        assert cache.get(PROFILE_THEME_UPDATED_COUNTER) is None

    def test_preview_escapes_profile_text_and_website(self, owner):
        payload = {
            **VALID_CUSTOMIZATION_POST,
            "display_name": "<script>alert(1)</script>",
            "tagline": "<img src=x onerror=alert(1)>",
            "location_text": "<b>Somewhere</b>",
            "website_url": "https://example.com/path?a=1&b=2",
            "preview": "1",
        }

        response = _client_for(owner).post(reverse("profile_customization"), payload)

        assert response.status_code == 200
        content = response.content.decode()
        assert "<script>alert(1)</script>" not in content
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in content
        assert "<img src=x onerror=alert(1)>" not in content
        assert "&lt;img src=x onerror=alert(1)&gt;" in content
        assert "<b>Somewhere</b>" not in content
        assert "&lt;b&gt;Somewhere&lt;/b&gt;" in content
        assert 'href="https://example.com/path?a=1&amp;b=2"' in content
        assert "<style" not in content

    def test_preview_invalid_returns_saved_fallback_without_saving(self, owner, caplog):
        _save_customization(owner)
        before = _customization_values(owner)
        cache.clear()
        caplog.clear()

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = _client_for(owner).post(
                reverse("profile_customization"),
                {
                    **VALID_CUSTOMIZATION_POST,
                    "display_name": "Not Saved",
                    "website_url": "javascript:alert(1)",
                    "preview": "1",
                },
            )

        assert response.status_code == 200
        assert "identity/partials/profile_customization_preview.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert "Showing your saved profile until the form errors are fixed." in content
        assert "Ada" in content
        assert "Not Saved" not in content
        assert "javascript:" not in content
        assert _customization_values(owner) == before
        assert _updated_records(caplog) == []
        assert cache.get(PROFILE_THEME_UPDATED_COUNTER) is None

    def test_preview_get_renders_saved_theme_and_sanitizes_stored_url(self, owner):
        ProfileCustomization.objects.filter(user=owner).update(
            display_name="Stored Ada",
            website_url="javascript:alert(1)",
            accent_preset="forest",
            theme_config={},
        )

        response = _client_for(owner).get(
            reverse("profile_customization"), {"preview": "1"}
        )

        assert response.status_code == 200
        assert "identity/partials/profile_customization_preview.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert "Stored Ada" in content
        assert 'data-profile-preset="forest"' in content
        assert "javascript:" not in content
        assert 'rel="nofollow noopener"' not in content

    def test_preview_does_not_accept_user_id_override(self, owner, viewer):
        viewer_before = _customization_values(viewer)

        response = _client_for(owner).post(
            reverse("profile_customization"),
            {
                **VALID_CUSTOMIZATION_POST,
                "preview": "1",
                "user": str(viewer.pk),
            },
        )

        assert response.status_code == 200
        assert "Ada" in response.content.decode()
        assert _customization_values(viewer) == viewer_before
        assert _customization_values(owner)["display_name"] == ""


@pytest.mark.django_db
class TestProfileCustomizationTemplates:
    def test_saved_page_renders_css_vars_and_layout_hooks(self, owner):
        _save_customization(owner)

        response = _client_for(owner).get(reverse("profile_customization"))

        assert response.status_code == 200
        content = response.content.decode()
        assert "--profile-bg: #0f172a" in content
        assert "--profile-surface: #1e293b" in content
        assert "--profile-text: #f1f5f9" in content
        assert "--profile-muted: #cbd5e1" in content
        assert "--profile-accent: #22d3ee" in content
        assert "--profile-hero-style: minimal" in content
        assert "--profile-density: compact" in content
        assert "profile-theme-preview profile-layout-focused" in content
        assert 'data-profile-layout="focused"' in content
        assert 'data-profile-preset="ocean"' in content
        assert "<style" not in content

    def test_invalid_raw_values_never_reach_style_attribute(self, owner):
        response = _client_for(owner).post(
            reverse("profile_customization"),
            {
                **VALID_CUSTOMIZATION_POST,
                "color_bg": "red; background-image: url(javascript:alert(1))",
            },
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert "Select a valid choice" in content
        assert "color_bg" in response.context["form"].errors
        style_start = content.find("profile-theme-preview")
        assert style_start != -1
        style_end = content.find(">", style_start)
        style_fragment = content[style_start:style_end]
        assert "javascript" not in style_fragment
        assert "url(" not in style_fragment
        assert "background-image" not in style_fragment

    def test_authenticated_navbar_includes_customize_link_desktop_and_mobile(
        self, owner
    ):
        response = _client_for(owner).get(reverse("profile_customization"))

        assert response.status_code == 200
        content = response.content.decode()
        assert content.count('href="/settings/profile/"') == 2
        assert content.count(">Customize</a>") == 2
        assert content.count(">Relationships</a>") == 2

    def test_anonymous_navbar_hides_customize_link(self, client):
        response = client.get(reverse("login"))

        assert response.status_code == 200
        content = response.content.decode()
        assert 'href="/settings/profile/"' not in content
        assert "Customize" not in content
