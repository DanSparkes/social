from __future__ import annotations

import json
import logging
import re
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.test import Client
from django.urls import reverse
from identity.models import ProfileCustomization
from identity.services import (
    ALLOWED_THEME_COLOR_KEYS,
    COLOR_FIELD_NAMES,
    COLOR_PALETTE,
    COLOR_SLOT_LABELS,
    COLOR_TOKEN_LABELS,
    PROFILE_THEME_PRESET_COUNTER_PREFIX,
    PROFILE_THEME_UPDATED_COUNTER,
    auto_fit_theme_colors,
    contrast_ratio,
    default_theme_config,
    relative_luminance,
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

CONTRAST_COLOR_LABELS: dict[str, str] = {
    "text": "Text color",
    "muted": "Muted text color",
    "accent": "Accent color",
    "bg": "Background color",
    "surface": "Surface color",
}


def _expected_contrast_message(foreground_key: str, background_key: str) -> str:
    return (
        f"{CONTRAST_COLOR_LABELS[foreground_key]} is too similar to "
        f"{CONTRAST_COLOR_LABELS[background_key]}. Choose colors with more "
        "contrast so profile text stays readable (at least 4.5:1 contrast)."
    )


def _assert_readable_colors(colors: dict[str, str]) -> None:
    assert set(colors) == set(ALLOWED_THEME_COLOR_KEYS)
    for token in colors.values():
        assert token in COLOR_PALETTE
    for foreground_key in ("text", "muted", "accent"):
        for background_key in ("bg", "surface"):
            assert (
                contrast_ratio(
                    COLOR_PALETTE[colors[foreground_key]],
                    COLOR_PALETTE[colors[background_key]],
                )
                >= 4.5
            )


def _assert_adjustments_are_safe(adjustments: list[dict[str, str]]) -> None:
    for adjustment in adjustments:
        assert adjustment["field"] in COLOR_FIELD_NAMES.values()
        slot = adjustment["field"].removeprefix("color_")
        assert adjustment["label"] == COLOR_SLOT_LABELS[slot]
        assert adjustment["from_label"] == COLOR_TOKEN_LABELS[adjustment["from_token"]]
        assert adjustment["to_label"] == COLOR_TOKEN_LABELS[adjustment["to_token"]]
        message = adjustment["message"]
        assert "theme_config" not in message
        assert "colors." not in message
        assert "#" not in message
        for hex_color in COLOR_PALETTE.values():
            assert hex_color not in message


def _submitted_tokens(color_overrides: dict[str, str]) -> dict[str, str]:
    return {
        field_name.removeprefix("color_"): color_overrides[field_name]
        for field_name in COLOR_FIELD_NAMES.values()
        if field_name in color_overrides
    }


UNREADABLE_COLOR_POST_CASES: list[tuple[dict[str, str], str, str]] = [
    (
        {
            "color_bg": "retro-bg",
            "color_surface": "retro-card",
            "color_text": "slate-500",
            "color_muted": "retro-text",
            "color_accent": "retro-text",
        },
        "color_text",
        _expected_contrast_message("text", "bg"),
    ),
    (
        {
            "color_bg": "retro-bg",
            "color_surface": "retro-accent",
            "color_text": "retro-text",
            "color_muted": "slate-950",
            "color_accent": "slate-950",
        },
        "color_text",
        _expected_contrast_message("text", "surface"),
    ),
    (
        {
            "color_bg": "retro-bg",
            "color_surface": "retro-card",
            "color_text": "retro-text",
            "color_muted": "slate-500",
            "color_accent": "retro-text",
        },
        "color_muted",
        _expected_contrast_message("muted", "bg"),
    ),
    (
        {
            "color_bg": "retro-bg",
            "color_surface": "retro-accent",
            "color_text": "slate-950",
            "color_muted": "retro-text",
            "color_accent": "slate-950",
        },
        "color_muted",
        _expected_contrast_message("muted", "surface"),
    ),
    (
        {
            "color_bg": "retro-bg",
            "color_surface": "retro-card",
            "color_text": "retro-text",
            "color_muted": "retro-text",
            "color_accent": "slate-500",
        },
        "color_accent",
        _expected_contrast_message("accent", "bg"),
    ),
    (
        {
            "color_bg": "retro-bg",
            "color_surface": "retro-accent",
            "color_text": "slate-950",
            "color_muted": "slate-950",
            "color_accent": "retro-text",
        },
        "color_accent",
        _expected_contrast_message("accent", "surface"),
    ),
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

    def test_get_renders_color_autofit_controls_and_js_hooks(self, owner):
        response = _client_for(owner).get(reverse("profile_customization"))

        assert response.status_code == 200
        content = response.content.decode()
        changed_color_input = re.search(
            r'<input[^>]*name="changed_color"[^>]*>', content
        )
        assert changed_color_input is not None
        assert 'type="hidden"' in changed_color_input.group(0)
        assert 'id="id_changed_color"' in changed_color_input.group(0)
        assert (
            'data-profile-color-fields="color_bg color_surface color_text '
            'color_muted color_accent"' in content
        )
        for field_name in (
            "color_bg",
            "color_surface",
            "color_text",
            "color_muted",
            "color_accent",
        ):
            select = re.search(
                rf'<select[^>]*name="{field_name}"[^>]*>.*?</select>',
                content,
                re.DOTALL,
            )
            assert select is not None
            select_html = select.group(0)
            assert '<optgroup label="Recommended">' in select_html
            assert '<optgroup label="All colors">' in select_html
            if field_name == "color_accent":
                assert "Use accent preset" in select_html
        assert "data-profile-color-adjustments" in content
        assert "data-profile-color-adjustments-list" in content
        assert re.search(
            r"addEventListener\(\s*'profileCustomizationPreviewed'", content
        )
        assert re.search(r"addEventListener\(\s*'change'", content)
        for key, field_name in (
            ("bg", "color_bg"),
            ("surface", "color_surface"),
            ("text", "color_text"),
            ("muted", "color_muted"),
            ("accent", "color_accent"),
        ):
            assert re.search(rf"{key}:\s*'{field_name}'", content)
        assert "textContent" in content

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

    def test_desktop_layout_places_preview_in_sticky_side_column(self, owner):
        response = _client_for(owner).get(reverse("profile_customization"))

        assert response.status_code == 200
        content = response.content.decode()
        assert (
            'class="grid grid-cols-1 gap-6 lg:grid-cols-12 lg:items-start"' in content
        )
        assert 'class="window-panel min-w-0 lg:col-span-8"' in content
        assert (
            'class="min-w-0 lg:col-span-4 lg:sticky lg:top-20 lg:self-start '
            'lg:max-h-[calc(100vh-7rem)] lg:overflow-y-auto"' in content
        )
        assert content.index("lg:col-span-8") < content.index("lg:col-span-4")

    def test_preview_column_only_sticks_and_clamps_on_large_screens(self, owner):
        response = _client_for(owner).get(reverse("profile_customization"))
        content = response.content.decode()

        match = re.search(r'<div class="([^"]*lg:col-span-4[^"]*)"', content)
        assert match is not None
        classes = match.group(1).split()
        assert "min-w-0" in classes
        for utility in (
            "sticky",
            "top-20",
            "self-start",
            "max-h-[calc(100vh-7rem)]",
            "overflow-y-auto",
        ):
            assert f"lg:{utility}" in classes
            assert utility not in classes

    def test_preview_side_panel_preserves_htmx_hooks_and_reset_controls(self, owner):
        response = _client_for(owner).get(reverse("profile_customization"))

        assert response.status_code == 200
        content = response.content.decode()
        assert content.count('id="profile-customization-panel"') == 1
        assert content.count('id="profile-customization-form"') == 1
        assert content.count('id="profile-customization-preview"') == 1
        assert content.count('hx-post="/settings/profile/"') == 3
        assert content.count('hx-target="#profile-customization-panel"') == 2
        assert content.count('hx-target="#profile-customization-preview"') == 1
        assert content.count('hx-swap="innerHTML"') == 3
        assert 'hx-include="#profile-customization-form"' in content
        assert (
            'hx-trigger="input changed delay:300ms '
            "from:#profile-customization-form, "
            "change from:#profile-customization-form, "
            'profileCustomizationSaved from:body"'
        ) in content
        assert 'hx-vals=\'{"preview": "1"}\'' in content
        assert 'id="profile-customization-reset-form"' in content
        assert (
            'hx-confirm="Reset your profile customization to the default?"' in content
        )
        assert "Reset to default" in content
        assert "profile-theme-preview" in content
        assert 'data-profile-layout="' in content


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
            {
                **VALID_CUSTOMIZATION_POST,
                "accent_preset": "forest",
                "color_bg": "retro-bg",
                "color_surface": "retro-card",
                "color_text": "retro-text",
                "color_muted": "retro-muted",
                "color_accent": "",
            },
        )

        assert response.status_code == 302
        saved = _customization_values(owner)
        assert saved["theme_config"]["preset"] == "forest"
        assert saved["theme_config"]["colors"]["accent"] == "green-800"

    @pytest.mark.parametrize(
        ("color_overrides", "expected_field", "expected_message"),
        UNREADABLE_COLOR_POST_CASES,
    )
    def test_post_unreadable_colors_auto_fits_and_saves(
        self,
        owner,
        caplog,
        color_overrides,
        expected_field,
        expected_message,
    ):
        submitted_tokens = _submitted_tokens(color_overrides)
        expected_fit = auto_fit_theme_colors(
            submitted_tokens,
            changed_field=expected_field,
            preset=VALID_CUSTOMIZATION_POST["accent_preset"],
        )
        assert expected_fit["error"] is None
        fixed_key = expected_field.removeprefix("color_")
        assert expected_fit["colors"][fixed_key] == color_overrides[expected_field]

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = _client_for(owner).post(
                reverse("profile_customization"),
                {
                    **VALID_CUSTOMIZATION_POST,
                    **color_overrides,
                    "changed_color": expected_field,
                },
            )

        assert response.status_code == 302
        saved = _customization_values(owner)
        saved_colors = saved["theme_config"]["colors"]
        assert saved_colors == expected_fit["colors"]
        _assert_readable_colors(saved_colors)
        assert saved_colors[fixed_key] == color_overrides[expected_field]
        assert saved["theme_config"]["preset"] == "ocean"
        assert expected_fit["adjustments"]
        _assert_adjustments_are_safe(expected_fit["adjustments"])

        records = _updated_records(caplog)
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == owner.pk
        assert vars(records[0]).get("preset") == "ocean"
        adjusted_fields = str(vars(records[0]).get("adjusted_fields"))
        for adjustment in expected_fit["adjustments"]:
            assert adjustment["field"] in adjusted_fields
        rendered = records[0].getMessage() + " " + repr(vars(records[0]))
        for token in color_overrides.values():
            assert token not in rendered
            assert COLOR_PALETTE[token] not in rendered
        assert cache.get(PROFILE_THEME_UPDATED_COUNTER) == 1
        assert cache.get(f"{PROFILE_THEME_PRESET_COUNTER_PREFIX}:ocean") == 1
        assert expected_message not in rendered

    def test_post_htmx_auto_fit_returns_adjusted_values_and_adjustments(self, owner):
        color_overrides = UNREADABLE_COLOR_POST_CASES[0][0]
        payload = {
            **VALID_CUSTOMIZATION_POST,
            **color_overrides,
            "changed_color": "color_text",
        }

        response = _client_for(owner).post(
            reverse("profile_customization"), payload, HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        assert response["HX-Trigger"] == "profileCustomizationSaved"
        form = response.context["form"]
        saved_colors = _customization_values(owner)["theme_config"]["colors"]
        assert form.color_adjustments
        assert response.context["color_adjustments"] == form.color_adjustments
        assert response.context["color_values"] == saved_colors
        assert form["color_bg"].value() == saved_colors["bg"]
        assert form.cleaned_data["color_text"] == "slate-500"
        _assert_readable_colors(saved_colors)
        _assert_adjustments_are_safe(form.color_adjustments)
        content = response.content.decode()
        assert "theme_config" not in content
        assert "colors.bg" not in content
        assert "colors.surface" not in content
        assert "Colors adjusted so everything stays readable" in content
        for adjustment in form.color_adjustments:
            assert adjustment["message"] in content
        assert 'id="id_changed_color"' in content
        assert 'value="color_text"' in content

    def test_post_without_changed_color_derives_changed_slot_and_auto_fits(self, owner):
        payload = {
            **VALID_CUSTOMIZATION_POST,
            "accent_preset": "retro",
            "color_bg": "retro-bg",
            "color_surface": "retro-card",
            "color_text": "slate-500",
            "color_muted": "retro-muted",
            "color_accent": "",
        }

        response = _client_for(owner).post(reverse("profile_customization"), payload)

        assert response.status_code == 302
        saved_colors = _customization_values(owner)["theme_config"]["colors"]
        assert saved_colors["text"] == "slate-500"
        assert saved_colors["bg"] != "retro-bg"
        _assert_readable_colors(saved_colors)

    def test_post_unknown_changed_color_is_sanitized_and_logged(self, owner, caplog):
        color_overrides = UNREADABLE_COLOR_POST_CASES[0][0]
        with caplog.at_level(logging.WARNING, logger="identity.forms"):
            response = _client_for(owner).post(
                reverse("profile_customization"),
                {
                    **VALID_CUSTOMIZATION_POST,
                    **color_overrides,
                    "changed_color": "color_evil",
                },
            )

        assert response.status_code == 302
        saved_colors = _customization_values(owner)["theme_config"]["colors"]
        assert saved_colors["text"] == "slate-500"
        _assert_readable_colors(saved_colors)
        records = [
            record
            for record in caplog.records
            if record.name == "identity.forms"
            and record.getMessage()
            == "identity.profile_customization.unknown_changed_color"
        ]
        assert len(records) == 1
        rendered = records[0].getMessage() + " " + repr(vars(records[0]))
        assert "color_evil" not in rendered

    def test_post_opposite_polarity_flips_other_surface_and_keeps_changed_bg(
        self, owner
    ):
        payload = {
            **VALID_CUSTOMIZATION_POST,
            "color_bg": "stone-100",
            "color_surface": "slate-950",
            "color_text": "retro-text",
            "color_muted": "retro-muted",
            "color_accent": "retro-accent",
            "changed_color": "color_bg",
        }

        response = _client_for(owner).post(reverse("profile_customization"), payload)

        assert response.status_code == 302
        saved_colors = _customization_values(owner)["theme_config"]["colors"]
        assert saved_colors["bg"] == "stone-100"
        assert saved_colors["surface"] != "slate-950"
        assert (relative_luminance(COLOR_PALETTE[saved_colors["surface"]]) >= 0.5) is (
            relative_luminance(COLOR_PALETTE["stone-100"]) >= 0.5
        )
        _assert_readable_colors(saved_colors)

    @pytest.mark.parametrize(
        "raw_message",
        [
            (
                "theme_config.colors.weird: must have at least "
                "4.5:1 contrast with colors.bg."
            ),
            "theme_config.colors.text: contrast check failed.",
        ],
    )
    def test_post_unmappable_contrast_error_renders_non_field_message(
        self, owner, caplog, raw_message
    ):
        before = _customization_values(owner)
        with (
            patch(
                "identity.forms.validate_theme_config",
                side_effect=ValidationError({"theme_config": raw_message}),
            ),
            caplog.at_level(logging.INFO, logger="identity.views"),
        ):
            response = _client_for(owner).post(
                reverse("profile_customization"), VALID_CUSTOMIZATION_POST
            )

        assert response.status_code == 200
        form = response.context["form"]
        assert list(form.errors) == [NON_FIELD_ERRORS]
        message = " ".join(form.non_field_errors())
        assert "Some colors are too similar to each other." in message
        assert "4.5:1 contrast" in message
        assert "theme_config" not in message
        assert "colors." not in message
        content = response.content.decode()
        assert "Some colors are too similar to each other." in content
        assert "theme_config.colors" not in content
        assert "colors.bg" not in content
        assert "colors.surface" not in content
        assert _customization_values(owner) == before
        assert _updated_records(caplog) == []
        assert cache.get(PROFILE_THEME_UPDATED_COUNTER) is None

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

    def test_reset_htmx_clears_changed_color_and_adjustment_notice(self, owner):
        color_overrides = UNREADABLE_COLOR_POST_CASES[0][0]
        save_response = _client_for(owner).post(
            reverse("profile_customization"),
            {
                **VALID_CUSTOMIZATION_POST,
                **color_overrides,
                "changed_color": "color_text",
            },
        )
        assert save_response.status_code == 302

        response = _client_for(owner).post(
            reverse("profile_customization"),
            {"action": "reset"},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert response["HX-Trigger"] == "profileCustomizationSaved"
        assert "Your profile customization has been reset to the default." in content
        changed_input = re.search(r'<input[^>]*name="changed_color"[^>]*>', content)
        assert changed_input is not None
        assert 'value="color_text"' not in changed_input.group(0)
        assert "Colors adjusted so everything stays readable" not in content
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

    @pytest.mark.parametrize(
        "payload",
        [
            {"preview": "1"},
            {"preview": "1", "csrfmiddlewaretoken": "test"},
        ],
    )
    def test_preview_refresh_without_form_fields_renders_saved_state(
        self, owner: Any, payload: dict[str, str]
    ) -> None:
        _save_customization(owner)
        before = _customization_values(owner)

        response = _client_for(owner).post(reverse("profile_customization"), payload)

        assert response.status_code == 200
        assert "identity/partials/profile_customization_preview.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert (
            "Showing your saved profile until the form errors are fixed." not in content
        )
        assert 'role="alert"' not in content
        assert "This field is required." not in content
        assert "Ada" in content
        assert 'data-profile-preset="ocean"' in content
        assert "HX-Trigger" not in response
        assert response.context["preview_invalid"] is False
        assert not response.context["form"].errors
        assert _customization_values(owner) == before

    def test_preview_with_empty_submitted_field_still_validates(
        self, owner: Any
    ) -> None:
        _save_customization(owner)

        response = _client_for(owner).post(
            reverse("profile_customization"),
            {"preview": "1", "accent_preset": ""},
        )

        assert response.status_code == 200
        content = response.content.decode()
        assert "Showing your saved profile until the form errors are fixed." in content
        assert "This field is required." in content
        assert response.context["preview_invalid"] is True
        assert "accent_preset" in response.context["form"].errors

    @pytest.mark.parametrize(
        ("color_overrides", "expected_field", "expected_message"),
        UNREADABLE_COLOR_POST_CASES,
    )
    def test_preview_unreadable_colors_auto_fits_without_saving(
        self,
        owner,
        caplog,
        color_overrides,
        expected_field,
        expected_message,
    ):
        before = _customization_values(owner)
        submitted_tokens = _submitted_tokens(color_overrides)
        expected_fit = auto_fit_theme_colors(
            submitted_tokens,
            changed_field=expected_field,
            preset=VALID_CUSTOMIZATION_POST["accent_preset"],
        )
        assert expected_fit["error"] is None

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = _client_for(owner).post(
                reverse("profile_customization"),
                {
                    **VALID_CUSTOMIZATION_POST,
                    **color_overrides,
                    "changed_color": expected_field,
                    "preview": "1",
                },
            )

        assert response.status_code == 200
        assert "identity/partials/profile_customization_preview.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert (
            "Showing your saved profile until the form errors are fixed." not in content
        )
        assert "Colors adjusted so everything stays readable" in content
        for adjustment in expected_fit["adjustments"]:
            assert adjustment["message"] in content
        notice_match = re.search(
            r"<div[^>]*data-profile-color-adjustments[^>]*>.*?</div>",
            content,
            re.DOTALL,
        )
        assert notice_match is not None
        notice_html = notice_match.group(0)
        assert " hidden" not in notice_html.split(">", 1)[0]
        assert "theme_config" not in notice_html
        assert "colors." not in notice_html
        assert "#" not in notice_html
        for raw_value in (*color_overrides.values(), *COLOR_PALETTE.values()):
            assert raw_value not in notice_html
        hex_colors = {
            key: COLOR_PALETTE[token] for key, token in expected_fit["colors"].items()
        }
        assert response.context["preview_theme"]["colors"] == hex_colors
        _assert_readable_colors(expected_fit["colors"])
        assert response.context["color_adjustments"] == expected_fit["adjustments"]
        assert response.context["color_values"] == expected_fit["colors"]
        _assert_adjustments_are_safe(response.context["color_adjustments"])
        assert expected_fit["adjustments"]
        fixed_key = expected_field.removeprefix("color_")
        assert expected_fit["colors"][fixed_key] == color_overrides[expected_field]
        trigger = json.loads(response["HX-Trigger"])
        payload = trigger["profileCustomizationPreviewed"]
        assert payload["colors"] == expected_fit["colors"]
        assert payload["adjustments"] == expected_fit["adjustments"]
        for key, hex_color in hex_colors.items():
            assert f"--profile-{key}: {hex_color}" in content
        assert "theme_config" not in content
        assert expected_message not in content
        for token in color_overrides.values():
            assert token not in content
        assert _customization_values(owner) == before
        assert _updated_records(caplog) == []
        assert cache.get(PROFILE_THEME_UPDATED_COUNTER) is None

    def test_preview_valid_includes_color_context_and_preview_trigger(self, owner):
        response = _client_for(owner).post(
            reverse("profile_customization"),
            {**VALID_CUSTOMIZATION_POST, "preview": "1"},
        )

        assert response.status_code == 200
        colors = {
            "bg": VALID_CUSTOMIZATION_POST["color_bg"],
            "surface": VALID_CUSTOMIZATION_POST["color_surface"],
            "text": VALID_CUSTOMIZATION_POST["color_text"],
            "muted": VALID_CUSTOMIZATION_POST["color_muted"],
            "accent": VALID_CUSTOMIZATION_POST["color_accent"],
        }
        assert response.context["color_values"] == colors
        assert response.context["color_adjustments"] == []
        assert json.loads(response["HX-Trigger"]) == {
            "profileCustomizationPreviewed": {
                "colors": colors,
                "adjustments": [],
            }
        }

    def test_preview_invalid_token_reports_field_errors_without_saving(
        self, owner, caplog
    ):
        before = _customization_values(owner)

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = _client_for(owner).post(
                reverse("profile_customization"),
                {
                    **VALID_CUSTOMIZATION_POST,
                    "color_bg": "#ff0000",
                    "preview": "1",
                },
            )

        assert response.status_code == 200
        assert "identity/partials/profile_customization_preview.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert "Showing your saved profile until the form errors are fixed." in content
        assert "Select a valid choice from the available colors." in content
        assert "Page background" in content
        assert 'role="alert"' in content
        form = response.context["form"]
        assert "color_bg" in form.errors
        message = " ".join(form.errors["color_bg"])
        assert "Select a valid choice" in message
        assert "#ff0000" not in message
        assert "#ff0000" not in content
        assert "theme_config" not in message
        assert "HX-Trigger" not in response
        assert response.context["color_adjustments"] == []
        assert set(response.context["color_values"]) == set(ALLOWED_THEME_COLOR_KEYS)
        assert _customization_values(owner) == before
        assert _updated_records(caplog) == []
        assert cache.get(PROFILE_THEME_UPDATED_COUNTER) is None

    def test_preview_invalid_non_field_error_renders_friendly_message(self, owner):
        with patch(
            "identity.forms.validate_theme_config",
            side_effect=ValidationError(
                {"theme_config": "theme_config.colors.text: contrast check failed."}
            ),
        ):
            response = _client_for(owner).post(
                reverse("profile_customization"),
                {**VALID_CUSTOMIZATION_POST, "preview": "1"},
            )

        assert response.status_code == 200
        content = response.content.decode()
        assert "Showing your saved profile until the form errors are fixed." in content
        assert "Some colors are too similar to each other." in content
        assert 'role="alert"' in content
        assert "theme_config.colors" not in content
        assert "colors.bg" not in content
        assert response.context["preview_invalid"] is True

    def test_preview_opposite_polarity_flip_returns_adjusted_colors(self, owner):
        payload = {
            **VALID_CUSTOMIZATION_POST,
            "color_bg": "stone-100",
            "color_surface": "slate-950",
            "color_text": "retro-text",
            "color_muted": "retro-muted",
            "color_accent": "retro-accent",
            "changed_color": "color_bg",
            "preview": "1",
        }

        response = _client_for(owner).post(reverse("profile_customization"), payload)

        assert response.status_code == 200
        color_values = response.context["color_values"]
        assert color_values["bg"] == "stone-100"
        assert color_values["surface"] != "slate-950"
        assert (relative_luminance(COLOR_PALETTE[color_values["surface"]]) >= 0.5) is (
            relative_luminance(COLOR_PALETTE["stone-100"]) >= 0.5
        )
        _assert_readable_colors(color_values)
        assert "color_surface" in {
            adjustment["field"] for adjustment in response.context["color_adjustments"]
        }
        assert "color_bg" not in {
            adjustment["field"] for adjustment in response.context["color_adjustments"]
        }
        trigger = json.loads(response["HX-Trigger"])
        assert trigger["profileCustomizationPreviewed"]["colors"] == color_values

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

    def test_authenticated_navbar_omits_customize_link_desktop_and_mobile(self, owner):
        response = _client_for(owner).get(reverse("profile_customization"))

        assert response.status_code == 200
        content = response.content.decode()
        assert 'href="/settings/profile/"' not in content
        assert ">Customize</a>" not in content
        assert content.count(">Relationships</a>") == 2

    def test_anonymous_navbar_hides_customize_link(self, client):
        response = client.get(reverse("login"))

        assert response.status_code == 200
        content = response.content.decode()
        assert 'href="/settings/profile/"' not in content
        assert "Customize" not in content
