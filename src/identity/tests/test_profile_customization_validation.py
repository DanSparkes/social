from __future__ import annotations

import logging
from colorsys import rgb_to_hls
from importlib import import_module
from typing import Any
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from identity.forms import ProfileCustomizationForm
from identity.models import ProfileCustomization
from identity.services import (
    ACCENT_PRESET_TOKENS,
    ALLOWED_ACCENT_PRESETS,
    ALLOWED_PROFILE_LAYOUTS,
    ALLOWED_PROFILE_SECTIONS,
    ALLOWED_THEME_COLOR_KEYS,
    COLOR_FIELD_NAMES,
    COLOR_PALETTE,
    COLOR_SLOT_LABELS,
    COLOR_TOKEN_LABELS,
    FONT_STACKS,
    MAX_THEME_CONFIG_BYTES,
    NEUTRAL_COLOR_TOKENS,
    PROFILE_THEME_PRESET_COUNTER_PREFIX,
    PROFILE_THEME_UPDATED_COUNTER,
    auto_fit_theme_colors,
    color_token_harmonizes,
    contrast_ratio,
    default_theme_config,
    increment_profile_theme_counter,
    recommended_color_tokens,
    relative_luminance,
    resolve_profile_theme,
    validate_theme_config,
)
from identity.signals import create_profile_customization

User = get_user_model()

_STANDARD_LOG_RECORD_KEYS = frozenset(
    vars(logging.LogRecord("", logging.INFO, "", 0, "", (), None)).keys()
) | {"message", "asctime"}

VALID_THEME_CONFIG: dict[str, Any] = {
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
    "visibility": {"show_forums": False, "show_about": True},
}

UNREADABLE_COLOR_CASES: list[tuple[str, str, dict[str, str]]] = [
    (
        "text",
        "bg",
        {
            "bg": "retro-bg",
            "surface": "retro-card",
            "text": "slate-500",
            "muted": "retro-text",
            "accent": "retro-text",
        },
    ),
    (
        "text",
        "surface",
        {
            "bg": "retro-bg",
            "surface": "retro-accent",
            "text": "retro-text",
            "muted": "slate-950",
            "accent": "slate-950",
        },
    ),
    (
        "muted",
        "bg",
        {
            "bg": "retro-bg",
            "surface": "retro-card",
            "text": "retro-text",
            "muted": "slate-500",
            "accent": "retro-text",
        },
    ),
    (
        "muted",
        "surface",
        {
            "bg": "retro-bg",
            "surface": "retro-accent",
            "text": "slate-950",
            "muted": "retro-text",
            "accent": "slate-950",
        },
    ),
    (
        "accent",
        "bg",
        {
            "bg": "retro-bg",
            "surface": "retro-card",
            "text": "retro-text",
            "muted": "retro-text",
            "accent": "slate-500",
        },
    ),
    (
        "accent",
        "surface",
        {
            "bg": "retro-bg",
            "surface": "retro-accent",
            "text": "slate-950",
            "muted": "slate-950",
            "accent": "retro-text",
        },
    ),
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


def _theme_form_data(
    colors: dict[str, str], *, changed_color: str | None = None
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "display_name": "",
        "tagline": "",
        "location_text": "",
        "website_url": "",
        "accent_preset": "retro",
        "profile_layout": "classic",
        "color_bg": colors["bg"],
        "color_surface": colors["surface"],
        "color_text": colors["text"],
        "color_muted": colors["muted"],
        "color_accent": colors["accent"],
        "heading_font": "retro-display",
        "body_font": "retro-body",
        "typography_scale": "md",
        "hero_style": "classic",
        "density": "comfortable",
        "section_order": list(ALLOWED_PROFILE_SECTIONS),
        "show_forums": "on",
        "show_about": "on",
    }
    if changed_color is not None:
        data["changed_color"] = changed_color
    return data


def _default_scheme() -> dict[str, str]:
    return dict(default_theme_config()["colors"])


def _assert_readable_scheme(colors: dict[str, str]) -> None:
    for foreground_key in ("text", "muted", "accent"):
        for background_key in ("bg", "surface"):
            assert (
                contrast_ratio(
                    COLOR_PALETTE[colors[foreground_key]],
                    COLOR_PALETTE[colors[background_key]],
                )
                >= 4.5
            )


def _token_hue(token: str) -> float:
    value = COLOR_PALETTE[token][1:]
    channels = [
        int(value[start:end], 16) / 255.0 for start, end in ((0, 2), (2, 4), (4, 6))
    ]
    hue, _lightness, _saturation = rgb_to_hls(*channels)
    return hue * 360.0


def _hue_delta(first: float, second: float) -> float:
    difference = abs(first - second) % 360.0
    return min(difference, 360.0 - difference)


def _scheme_harmonizes(token: str, accent_token: str) -> bool:
    if token in NEUTRAL_COLOR_TOKENS:
        return True
    token_hue = _token_hue(token)
    accent_hue = _token_hue(accent_token)
    return (
        _hue_delta(token_hue, accent_hue) <= 60.0
        or _hue_delta(token_hue, (accent_hue + 180.0) % 360.0) <= 30.0
    )


def _assert_recommended_has_harmony(
    recommended: tuple[str, ...], colors: dict[str, str]
) -> None:
    for token in recommended:
        assert token in COLOR_PALETTE
        assert color_token_harmonizes(token, colors["accent"])
        assert _scheme_harmonizes(token, colors["accent"])


def _assert_adjustments_are_human_friendly(adjustments: list[dict[str, str]]) -> None:
    for adjustment in adjustments:
        assert set(adjustment) == {
            "field",
            "label",
            "from_token",
            "to_token",
            "from_label",
            "to_label",
            "message",
        }
        assert adjustment["field"] in COLOR_FIELD_NAMES.values()
        slot = adjustment["field"].removeprefix("color_")
        assert adjustment["label"] == COLOR_SLOT_LABELS[slot]
        assert adjustment["from_token"] in COLOR_PALETTE
        assert adjustment["to_token"] in COLOR_PALETTE
        assert adjustment["from_label"] == COLOR_TOKEN_LABELS[adjustment["from_token"]]
        assert adjustment["to_label"] == COLOR_TOKEN_LABELS[adjustment["to_token"]]
        message = adjustment["message"]
        assert adjustment["from_label"] in message
        assert adjustment["to_label"] in message
        assert "theme_config" not in message
        assert "colors." not in message
        assert "#" not in message
        for hex_color in COLOR_PALETTE.values():
            assert hex_color not in message


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def user(db):
    return _make_user("customuser")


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


def _error_messages(error: ValidationError) -> str:
    return " ".join(str(message) for message in error.messages)


@pytest.mark.django_db
class TestProfileCustomizationModel:
    def test_defaults_match_schema(self, user):
        customization = ProfileCustomization.objects.get(user=user)

        assert customization.display_name == ""
        assert customization.tagline == ""
        assert customization.location_text == ""
        assert customization.website_url == ""
        assert customization.accent_preset == "retro"
        assert customization.profile_layout == "classic"
        assert customization.theme_config == {}
        assert customization.created_at is not None
        assert customization.updated_at is not None

    def test_related_name_is_profile_customization(self, user):
        customization = ProfileCustomization.objects.get(user=user)

        assert user.profile_customization == customization

    def test_model_choices_match_service_allowlists(self):
        assert list(ProfileCustomization.AccentPreset.values) == list(
            ALLOWED_ACCENT_PRESETS
        )
        assert list(ProfileCustomization.ProfileLayout.values) == list(
            ALLOWED_PROFILE_LAYOUTS
        )

    def test_str_uses_user_id_only(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        rendered = str(customization)

        assert str(user.pk) in rendered
        assert user.username not in rendered
        assert user.email not in rendered

    def test_full_clean_accepts_valid_values(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        customization.display_name = "Ada"
        customization.tagline = "Building calm corners of the web"
        customization.location_text = "Edmonton, AB"
        customization.website_url = "https://example.com/profile?tab=about"
        customization.accent_preset = ProfileCustomization.AccentPreset.OCEAN
        customization.profile_layout = ProfileCustomization.ProfileLayout.FOCUSED
        customization.theme_config = dict(VALID_THEME_CONFIG)

        customization.full_clean()

        assert customization.theme_config["preset"] == "ocean"
        assert customization.theme_config["layout"]["section_order"] == [
            "about",
            "posts",
        ]

    def test_full_clean_normalizes_partial_theme_config(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        customization.theme_config = {"preset": "ocean"}

        customization.full_clean()

        assert customization.theme_config == validate_theme_config({"preset": "ocean"})
        assert customization.theme_config["colors"]["accent"] == "cyan-800"

    @pytest.mark.parametrize("preset", ALLOWED_ACCENT_PRESETS)
    def test_full_clean_accepts_each_accent_preset(self, user, preset):
        customization = ProfileCustomization.objects.get(user=user)
        customization.accent_preset = preset

        customization.full_clean()

    @pytest.mark.parametrize("layout", ALLOWED_PROFILE_LAYOUTS)
    def test_full_clean_accepts_each_profile_layout(self, user, layout):
        customization = ProfileCustomization.objects.get(user=user)
        customization.profile_layout = layout

        customization.full_clean()

    @pytest.mark.parametrize(
        ("field_name", "value"),
        [
            ("accent_preset", "neon"),
            ("profile_layout", "grid"),
            ("display_name", "x" * 61),
            ("tagline", "x" * 121),
            ("location_text", "x" * 81),
        ],
    )
    def test_full_clean_rejects_invalid_field_values(self, user, field_name, value):
        customization = ProfileCustomization.objects.get(user=user)
        setattr(customization, field_name, value)

        with pytest.raises(ValidationError) as exc_info:
            customization.full_clean()

        assert field_name in exc_info.value.message_dict

    @pytest.mark.parametrize(
        "url",
        [
            "javascript:alert(1)",
            "data:text/html,<p>x</p>",
            "ftp://example.com/file",
            "example.com",
        ],
    )
    def test_full_clean_rejects_non_http_website_urls(self, user, url):
        customization = ProfileCustomization.objects.get(user=user)
        customization.website_url = url

        with pytest.raises(ValidationError) as exc_info:
            customization.full_clean()

        assert "website_url" in exc_info.value.message_dict

    @pytest.mark.parametrize(
        ("theme_config", "expected_fragment"),
        [
            ({"preset": "secret-preset-value"}, "theme_config.preset"),
            ({"colors": {"raw": "#ff0000"}}, "unsupported key"),
            ({"visibility": {"show_activity": True}}, "privacy settings"),
        ],
    )
    def test_full_clean_rejects_invalid_theme_config(
        self, user, theme_config, expected_fragment
    ):
        customization = ProfileCustomization.objects.get(user=user)
        customization.theme_config = theme_config

        with pytest.raises(ValidationError) as exc_info:
            customization.full_clean()

        assert "theme_config" in exc_info.value.message_dict
        messages = _error_messages(exc_info.value)
        assert expected_fragment in messages
        assert "secret-preset-value" not in messages


class TestThemeConfigValidation:
    @pytest.mark.parametrize("raw", [{}, None])
    def test_empty_config_uses_defaults(self, raw):
        assert validate_theme_config(raw) == default_theme_config()

    def test_default_config_is_retro(self):
        defaults = default_theme_config()

        assert defaults["version"] == 1
        assert defaults["preset"] == "retro"
        assert defaults["colors"] == {
            "bg": "retro-bg",
            "surface": "retro-card",
            "text": "retro-text",
            "muted": "retro-muted",
            "accent": "retro-primary",
        }
        assert defaults["colors"]["accent"] == ACCENT_PRESET_TOKENS["retro"]
        assert defaults["typography"] == {
            "heading": "retro-display",
            "body": "retro-body",
            "scale": "md",
        }
        assert defaults["layout"]["section_order"] == list(ALLOWED_PROFILE_SECTIONS)
        assert defaults["visibility"] == {"show_forums": True, "show_about": True}

    def test_accepts_full_valid_config(self):
        normalized = validate_theme_config(VALID_THEME_CONFIG)

        assert normalized == VALID_THEME_CONFIG

    @pytest.mark.parametrize("preset", ALLOWED_ACCENT_PRESETS)
    def test_preset_sets_default_accent_token(self, preset):
        normalized = validate_theme_config({"preset": preset})

        assert normalized["preset"] == preset
        assert normalized["colors"]["accent"] == ACCENT_PRESET_TOKENS[preset]

    def test_explicit_accent_token_overrides_preset_default(self):
        normalized = validate_theme_config(
            {
                "preset": "forest",
                "colors": {
                    "bg": "slate-900",
                    "surface": "slate-800",
                    "text": "slate-100",
                    "muted": "slate-300",
                    "accent": "sky-400",
                },
            }
        )

        assert normalized["colors"]["accent"] == "sky-400"

    @pytest.mark.parametrize(
        "raw",
        [
            {"extra": "secret-payload"},
            {"colors": {"extra": "secret-payload"}},
            {"typography": {"extra": "secret-payload"}},
            {"layout": {"extra": "secret-payload"}},
            {"visibility": {"extra": "secret-payload"}},
        ],
    )
    def test_rejects_unknown_keys_without_echoing_values(self, raw):
        with pytest.raises(ValidationError) as exc_info:
            validate_theme_config(raw)

        messages = _error_messages(exc_info.value)
        assert "unsupported key" in messages
        assert "secret-payload" not in messages

    def test_rejects_show_activity_visibility_toggle(self):
        with pytest.raises(ValidationError) as exc_info:
            validate_theme_config({"visibility": {"show_activity": True}})

        messages = _error_messages(exc_info.value)
        assert "theme_config.visibility.show_activity" in messages
        assert "privacy settings" in messages

    @pytest.mark.parametrize(
        ("raw", "expected_path"),
        [
            ({"version": 2}, "theme_config.version"),
            ({"version": True}, "theme_config.version"),
            ({"version": "1"}, "theme_config.version"),
            ({"preset": "neon"}, "theme_config.preset"),
            ({"preset": 7}, "theme_config.preset"),
            ({"colors": "blue"}, "theme_config.colors"),
            ({"colors": None}, "theme_config.colors"),
            ({"colors": {"bg": "#ff0000"}}, "theme_config.colors.bg"),
            ({"colors": {"text": "not-a-token"}}, "theme_config.colors.text"),
            ({"colors": {"accent": 12}}, "theme_config.colors.accent"),
            (
                {"typography": {"heading": "comic-sans"}},
                "theme_config.typography.heading",
            ),
            ({"typography": {"body": 3}}, "theme_config.typography.body"),
            ({"typography": {"scale": "xxl"}}, "theme_config.typography.scale"),
            ({"layout": {"hero_style": "3d"}}, "theme_config.layout.hero_style"),
            ({"layout": {"density": "ultra"}}, "theme_config.layout.density"),
            (
                {"layout": {"section_order": ["about", "about"]}},
                "theme_config.layout.section_order",
            ),
            (
                {"layout": {"section_order": ["about", "evil"]}},
                "theme_config.layout.section_order",
            ),
            (
                {"layout": {"section_order": "about"}},
                "theme_config.layout.section_order",
            ),
            ({"layout": {"section_order": [1]}}, "theme_config.layout.section_order"),
            (
                {"visibility": {"show_forums": "yes"}},
                "theme_config.visibility.show_forums",
            ),
            ({"visibility": {"show_forums": 1}}, "theme_config.visibility.show_forums"),
            (
                {"visibility": {"show_about": None}},
                "theme_config.visibility.show_about",
            ),
        ],
    )
    def test_rejects_invalid_values(self, raw, expected_path):
        with pytest.raises(ValidationError) as exc_info:
            validate_theme_config(raw)

        assert expected_path in _error_messages(exc_info.value)

    @pytest.mark.parametrize("raw", ["theme", [], 5])
    def test_rejects_non_object_config(self, raw):
        with pytest.raises(ValidationError) as exc_info:
            validate_theme_config(raw)

        assert "must be a JSON object" in _error_messages(exc_info.value)

    def test_rejects_non_json_serializable_config(self):
        with pytest.raises(ValidationError) as exc_info:
            validate_theme_config({"colors": {"bg": object()}})

        assert "JSON-serializable" in _error_messages(exc_info.value)

    def test_rejects_oversized_config(self):
        oversized = {"preset": "retro", "colors": {"bg": "slate-950" * 1000}}

        with pytest.raises(ValidationError) as exc_info:
            validate_theme_config(oversized)

        messages = _error_messages(exc_info.value)
        assert f"at most {MAX_THEME_CONFIG_BYTES} bytes" in messages


class TestThemeContrastValidation:
    def test_accepts_readable_color_combination(self):
        normalized = validate_theme_config(VALID_THEME_CONFIG)

        resolved = {
            key: COLOR_PALETTE[token] for key, token in normalized["colors"].items()
        }
        for foreground_key in ("text", "muted", "accent"):
            for background_key in ("bg", "surface"):
                assert (
                    contrast_ratio(resolved[foreground_key], resolved[background_key])
                    >= 4.5
                )

    @pytest.mark.parametrize(
        ("foreground_key", "background_key", "colors"), UNREADABLE_COLOR_CASES
    )
    def test_rejects_unreadable_color_pair_with_path_only_message(
        self, foreground_key, background_key, colors
    ):
        with pytest.raises(ValidationError) as exc_info:
            validate_theme_config({"colors": colors})

        messages = _error_messages(exc_info.value)
        assert f"theme_config.colors.{foreground_key}" in messages
        assert f"colors.{background_key}" in messages
        assert "contrast" in messages
        for token in colors.values():
            assert token not in messages
            assert COLOR_PALETTE[token] not in messages


@pytest.mark.django_db
class TestProfileCustomizationFormContrast:
    @pytest.mark.parametrize(
        ("foreground_key", "background_key", "colors"), UNREADABLE_COLOR_CASES
    )
    def test_form_auto_fits_unreadable_pair_keeping_changed_color(
        self, user, foreground_key, background_key, colors
    ):
        customization = ProfileCustomization.objects.get(user=user)
        changed_field = f"color_{foreground_key}"
        form = ProfileCustomizationForm(
            data=_theme_form_data(colors, changed_color=changed_field),
            instance=customization,
        )

        assert form.is_valid(), form.errors
        fixed_token = colors[foreground_key]
        saved_colors = form.instance.theme_config["colors"]
        assert saved_colors[foreground_key] == fixed_token
        assert form.cleaned_data[changed_field] == fixed_token
        assert form[changed_field].value() == fixed_token
        _assert_readable_scheme(saved_colors)
        assert form.color_adjustments
        assert changed_field not in {
            adjustment["field"] for adjustment in form.color_adjustments
        }
        _assert_adjustments_are_human_friendly(form.color_adjustments)
        customization.refresh_from_db()
        assert customization.theme_config == {}

    def test_form_only_adjusts_failing_slots(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        colors = {
            "bg": "retro-bg",
            "surface": "retro-card",
            "text": "retro-text",
            "muted": "retro-muted",
            "accent": "slate-500",
        }
        form = ProfileCustomizationForm(
            data=_theme_form_data(colors, changed_color="color_accent"),
            instance=customization,
        )

        assert form.is_valid(), form.errors
        saved_colors = form.instance.theme_config["colors"]
        assert saved_colors["accent"] == "slate-500"
        assert saved_colors["surface"] == "retro-card"
        assert saved_colors["text"] == "retro-text"
        assert saved_colors["muted"] == "retro-muted"
        assert saved_colors["bg"] != "retro-bg"
        assert [a["field"] for a in form.color_adjustments] == ["color_bg"]
        assert form.cleaned_data["color_bg"] == saved_colors["bg"]
        assert form["color_bg"].value() == saved_colors["bg"]
        assert form.adjusted_colors == saved_colors
        _assert_readable_scheme(saved_colors)

    def test_form_without_changed_color_derives_stored_diff(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        colors = {
            "bg": "retro-bg",
            "surface": "retro-card",
            "text": "slate-500",
            "muted": "retro-muted",
            "accent": "retro-primary",
        }
        form = ProfileCustomizationForm(
            data=_theme_form_data(colors), instance=customization
        )

        assert form.is_valid(), form.errors
        assert form.resolved_changed_color == "color_text"
        saved_colors = form.instance.theme_config["colors"]
        assert saved_colors["text"] == "slate-500"
        assert saved_colors["bg"] != "retro-bg"
        assert "color_text" not in {
            adjustment["field"] for adjustment in form.color_adjustments
        }
        _assert_readable_scheme(saved_colors)

    def test_form_unknown_changed_color_is_ignored_without_logging_value(
        self, user, caplog
    ):
        customization = ProfileCustomization.objects.get(user=user)
        colors = {
            "bg": "retro-bg",
            "surface": "retro-card",
            "text": "slate-500",
            "muted": "retro-muted",
            "accent": "retro-primary",
        }
        with caplog.at_level(logging.WARNING, logger="identity.forms"):
            form = ProfileCustomizationForm(
                data=_theme_form_data(colors, changed_color="color_evil"),
                instance=customization,
            )
            assert form.is_valid(), form.errors

        assert form.resolved_changed_color == "color_text"
        records = [
            record
            for record in caplog.records
            if record.name == "identity.forms"
            and record.getMessage()
            == "identity.profile_customization.unknown_changed_color"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("field") == "changed_color"
        rendered = records[0].getMessage() + " " + repr(vars(records[0]))
        assert "color_evil" not in rendered

    def test_form_blank_accent_keeps_preset_display(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        colors = {
            "bg": "retro-bg",
            "surface": "retro-card",
            "text": "retro-text",
            "muted": "retro-muted",
            "accent": "",
        }
        data = {
            **_theme_form_data(colors, changed_color="color_accent"),
            "accent_preset": "forest",
        }
        form = ProfileCustomizationForm(data=data, instance=customization)

        assert form.is_valid(), form.errors
        assert form.instance.theme_config["colors"]["accent"] == "green-800"
        assert form.adjusted_colors["accent"] == "green-800"
        assert form.cleaned_data["color_accent"] == ""
        assert form.color_adjustments == []

    @pytest.mark.parametrize(
        ("changed_field", "fixed_token", "other_field", "expected_other_polarity"),
        [
            ("color_bg", "stone-100", "color_surface", "light"),
            ("color_surface", "slate-950", "color_bg", "dark"),
        ],
    )
    def test_form_opposite_polarity_flips_other_surface(
        self,
        user,
        changed_field,
        fixed_token,
        other_field,
        expected_other_polarity,
    ):
        customization = ProfileCustomization.objects.get(user=user)
        colors = {
            "bg": "stone-100",
            "surface": "slate-950",
            "text": "retro-text",
            "muted": "retro-muted",
            "accent": "retro-accent",
        }
        form = ProfileCustomizationForm(
            data=_theme_form_data(colors, changed_color=changed_field),
            instance=customization,
        )

        assert form.is_valid(), form.errors
        saved_colors = form.instance.theme_config["colors"]
        assert saved_colors[changed_field.removeprefix("color_")] == fixed_token
        other_key = other_field.removeprefix("color_")
        assert saved_colors[other_key] != colors[other_key]
        other_is_light = (
            relative_luminance(COLOR_PALETTE[saved_colors[other_key]]) >= 0.5
        )
        assert other_is_light is (expected_other_polarity == "light")
        _assert_readable_scheme(saved_colors)
        adjustment_fields = [
            adjustment["field"] for adjustment in form.color_adjustments
        ]
        assert other_field in adjustment_fields
        assert changed_field not in adjustment_fields
        _assert_adjustments_are_human_friendly(form.color_adjustments)

    def test_form_reports_friendly_non_field_error_when_unsolvable(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        colors = {
            "bg": "stone-100",
            "surface": "slate-950",
            "text": "retro-text",
            "muted": "retro-muted",
            "accent": "retro-accent",
        }
        with patch("identity.services._feasible_foreground_tokens", return_value=()):
            form = ProfileCustomizationForm(
                data=_theme_form_data(colors, changed_color="color_bg"),
                instance=customization,
            )
            assert not form.is_valid()

        assert list(form.errors) == [NON_FIELD_ERRORS]
        message = " ".join(form.non_field_errors())
        assert "readable color combination" in message
        assert "theme_config" not in message
        assert "colors." not in message
        assert "#" not in message
        for token in colors.values():
            assert token not in message
        customization.refresh_from_db()
        assert customization.theme_config == {}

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
    def test_unmappable_contrast_error_uses_safe_non_field_message(
        self, user, raw_message
    ):
        customization = ProfileCustomization.objects.get(user=user)
        colors = UNREADABLE_COLOR_CASES[0][2]
        with patch(
            "identity.forms.validate_theme_config",
            side_effect=ValidationError({"theme_config": raw_message}),
        ):
            form = ProfileCustomizationForm(
                data=_theme_form_data(colors), instance=customization
            )
            assert not form.is_valid()

        assert list(form.errors) == [NON_FIELD_ERRORS]
        message = " ".join(form.non_field_errors())
        assert "Some colors are too similar to each other." in message
        assert "4.5:1 contrast" in message
        assert "theme_config" not in message
        assert "colors." not in message
        for token in colors.values():
            assert token not in message
            assert COLOR_PALETTE[token] not in message


class TestAutoFitThemeColors:
    def test_readable_scheme_is_unchanged(self):
        colors = _default_scheme()

        result = auto_fit_theme_colors(colors)

        assert result == {
            "colors": colors,
            "adjustments": [],
            "changed_field": None,
            "error": None,
        }

    @pytest.mark.parametrize(
        ("changed_field", "token"),
        [
            ("color_bg", "slate-950"),
            ("color_surface", "emerald-400"),
            ("color_text", "slate-500"),
            ("color_muted", "slate-500"),
            ("color_accent", "slate-500"),
        ],
    )
    def test_each_changed_slot_is_kept_exact(self, changed_field, token):
        colors = {**_default_scheme(), changed_field.removeprefix("color_"): token}

        result = auto_fit_theme_colors(colors, changed_field=changed_field)

        assert result["error"] is None
        key = changed_field.removeprefix("color_")
        assert result["colors"][key] == token
        _assert_readable_scheme(result["colors"])
        assert changed_field not in {
            adjustment["field"] for adjustment in result["adjustments"]
        }
        _assert_adjustments_are_human_friendly(result["adjustments"])

    def test_only_failing_slots_are_adjusted(self):
        colors = {**_default_scheme(), "accent": "slate-500"}

        result = auto_fit_theme_colors(colors, changed_field="color_accent")

        assert result["error"] is None
        assert result["colors"]["accent"] == "slate-500"
        assert result["colors"]["surface"] == colors["surface"]
        assert result["colors"]["text"] == colors["text"]
        assert result["colors"]["muted"] == colors["muted"]
        assert [a["field"] for a in result["adjustments"]] == ["color_bg"]

    @pytest.mark.parametrize(
        ("changed_field", "fixed_key", "fixed_token", "other_key", "polarity"),
        [
            ("color_bg", "bg", "stone-100", "surface", "light"),
            ("color_surface", "surface", "slate-950", "bg", "dark"),
        ],
    )
    def test_opposite_polarity_bg_surface_flip(
        self, changed_field, fixed_key, fixed_token, other_key, polarity
    ):
        colors = {
            "bg": "stone-100",
            "surface": "slate-950",
            "text": "retro-text",
            "muted": "retro-muted",
            "accent": "retro-accent",
        }

        result = auto_fit_theme_colors(colors, changed_field=changed_field)

        assert result["error"] is None
        assert result["colors"][fixed_key] == fixed_token
        assert result["colors"][other_key] != colors[other_key]
        other_is_light = (
            relative_luminance(COLOR_PALETTE[result["colors"][other_key]]) >= 0.5
        )
        assert other_is_light is (polarity == "light")
        _assert_readable_scheme(result["colors"])
        fields = [a["field"] for a in result["adjustments"]]
        assert f"color_{other_key}" in fields
        assert changed_field not in fields

    def test_changed_foreground_is_kept_while_backgrounds_adjust(self):
        colors = {
            "bg": "stone-100",
            "surface": "slate-950",
            "text": "slate-900",
            "muted": "slate-700",
            "accent": "slate-100",
        }

        result = auto_fit_theme_colors(colors, changed_field="color_text")

        assert result["error"] is None
        assert result["colors"]["text"] == "slate-900"
        _assert_readable_scheme(result["colors"])
        fields = [a["field"] for a in result["adjustments"]]
        assert "color_text" not in fields
        assert "color_surface" in fields

    @pytest.mark.parametrize(
        "changed_field", [f"color_{key}" for key in ALLOWED_THEME_COLOR_KEYS]
    )
    def test_auto_fit_is_deterministic_and_bounded(self, changed_field):
        colors = {
            "bg": "slate-400",
            "surface": "slate-500",
            "text": "slate-500",
            "muted": "slate-700",
            "accent": "white",
        }

        first = auto_fit_theme_colors(colors, changed_field=changed_field)
        second = auto_fit_theme_colors(colors, changed_field=changed_field)

        assert first == second
        assert first["error"] is None
        _assert_readable_scheme(first["colors"])
        fixed_key = changed_field.removeprefix("color_")
        assert first["colors"][fixed_key] == colors[fixed_key]
        fields = [a["field"] for a in first["adjustments"]]
        assert len(fields) <= len(ALLOWED_THEME_COLOR_KEYS)
        assert len(fields) == len(set(fields))

    def test_previous_colors_derive_changed_slot_deterministically(self):
        previous = _default_scheme()
        colors = {**previous, "text": "slate-500"}

        result = auto_fit_theme_colors(colors, previous_colors=previous)
        multiple = auto_fit_theme_colors(
            {**previous, "bg": "stone-100", "muted": "white"},
            previous_colors=previous,
        )

        assert result["changed_field"] == "color_text"
        assert result["colors"]["text"] == "slate-500"
        assert result["error"] is None
        assert multiple["changed_field"] == "color_bg"
        assert multiple["colors"]["bg"] == "stone-100"
        assert multiple["error"] is None

    def test_unknown_changed_field_falls_back_to_derivation(self):
        previous = _default_scheme()
        colors = {**previous, "text": "slate-500"}

        result = auto_fit_theme_colors(
            colors,
            changed_field="color_evil",
            previous_colors=previous,
        )

        assert result["changed_field"] == "color_text"
        assert result["colors"]["text"] == "slate-500"

    def test_unsolvable_reports_friendly_error_without_looping(self):
        colors = {
            "bg": "stone-100",
            "surface": "slate-950",
            "text": "retro-text",
            "muted": "retro-muted",
            "accent": "retro-primary",
        }
        with patch("identity.services._feasible_foreground_tokens", return_value=()):
            result = auto_fit_theme_colors(colors, changed_field="color_bg")

        assert result["error"]
        assert result["colors"] == colors
        assert result["adjustments"] == []
        message = result["error"]
        assert "readable color combination" in message
        assert "theme_config" not in message
        assert "colors." not in message
        assert "#" not in message
        for token in colors.values():
            assert token not in message

    def test_invalid_token_raises_value_error(self):
        with pytest.raises(ValueError):
            auto_fit_theme_colors({"bg": "#ff0000"})


class TestRecommendedColorTokens:
    @pytest.mark.parametrize(
        "field_name", [f"color_{key}" for key in ALLOWED_THEME_COLOR_KEYS]
    )
    def test_recommended_tokens_pass_contrast_and_harmony(self, field_name):
        colors = _default_scheme()

        recommended = recommended_color_tokens(field_name, colors)

        assert recommended
        assert recommended == recommended_color_tokens(field_name, colors)
        assert len(recommended) < len(COLOR_PALETTE)
        _assert_recommended_has_harmony(recommended, colors)
        slot = field_name.removeprefix("color_")
        for token in recommended:
            if slot in ("bg", "surface"):
                for foreground_key in ("text", "muted", "accent"):
                    assert (
                        contrast_ratio(
                            COLOR_PALETTE[colors[foreground_key]],
                            COLOR_PALETTE[token],
                        )
                        >= 4.5
                    )
            else:
                for background_key in ("bg", "surface"):
                    assert (
                        contrast_ratio(
                            COLOR_PALETTE[token],
                            COLOR_PALETTE[colors[background_key]],
                        )
                        >= 4.5
                    )

    def test_recommended_excludes_contrast_failures_and_unharmonious_hues(self):
        colors = {
            "bg": "slate-950",
            "surface": "slate-900",
            "text": "white",
            "muted": "slate-300",
            "accent": "blue-700",
        }

        recommended_text = recommended_color_tokens("color_text", colors)

        assert "slate-950" not in recommended_text
        assert "emerald-400" not in recommended_text
        assert "emerald-400" not in NEUTRAL_COLOR_TOKENS
        assert (
            contrast_ratio(COLOR_PALETTE["emerald-400"], COLOR_PALETTE[colors["bg"]])
            >= 4.5
        )
        assert (
            contrast_ratio(
                COLOR_PALETTE["emerald-400"], COLOR_PALETTE[colors["surface"]]
            )
            >= 4.5
        )
        assert "amber-400" in recommended_text


@pytest.mark.django_db
class TestProfileCustomizationColorChoices:
    @pytest.mark.parametrize(
        "field_name", [f"color_{key}" for key in ALLOWED_THEME_COLOR_KEYS]
    )
    def test_color_fields_have_recommended_and_all_groups(self, user, field_name):
        customization = ProfileCustomization.objects.get(user=user)
        form = ProfileCustomizationForm(instance=customization)

        groups = form.fields[field_name].widget.optgroups(field_name, "")
        group_names = [group[0] for group in groups]
        assert "Recommended" in group_names
        assert "All colors" in group_names
        options_by_group = {
            group[0]: [option["value"] for option in group[1]]
            for group in groups
            if group[0] in {"Recommended", "All colors"}
        }
        recommended = options_by_group["Recommended"]
        all_colors = options_by_group["All colors"]
        assert set(recommended) & set(all_colors) == set()
        assert set(recommended) | set(all_colors) == set(COLOR_PALETTE)
        scheme = _default_scheme()
        assert recommended == list(recommended_color_tokens(field_name, scheme))
        _assert_recommended_has_harmony(tuple(recommended), scheme)
        slot = field_name.removeprefix("color_")
        for token in recommended:
            if slot in ("bg", "surface"):
                assert all(
                    contrast_ratio(
                        COLOR_PALETTE[scheme[foreground_key]],
                        COLOR_PALETTE[token],
                    )
                    >= 4.5
                    for foreground_key in ("text", "muted", "accent")
                )
            else:
                assert all(
                    contrast_ratio(
                        COLOR_PALETTE[token],
                        COLOR_PALETTE[scheme[background_key]],
                    )
                    >= 4.5
                    for background_key in ("bg", "surface")
                )
        if field_name == "color_accent":
            all_option_values = [
                option["value"] for group in groups for option in group[1]
            ]
            assert "" in all_option_values
            assert "Use accent preset" in [
                option["label"] for group in groups for option in group[1]
            ]

    def test_recommended_groups_follow_submitted_scheme(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        colors = {
            "bg": "slate-950",
            "surface": "slate-900",
            "text": "white",
            "muted": "slate-300",
            "accent": "sky-400",
        }
        data = {
            **_theme_form_data(colors, changed_color="color_bg"),
            "accent_preset": "ocean",
        }
        form = ProfileCustomizationForm(data=data, instance=customization)

        assert form.is_valid(), form.errors
        groups = form.fields["color_bg"].widget.optgroups("color_bg", "")
        recommended = [
            option["value"]
            for group in groups
            if group[0] == "Recommended"
            for option in group[1]
        ]
        assert recommended == list(recommended_color_tokens("color_bg", colors))
        assert "retro-bg" not in recommended
        assert set(recommended) | {
            option["value"]
            for group in groups
            if group[0] == "All colors"
            for option in group[1]
        } == set(COLOR_PALETTE)

    def test_recommended_groups_fall_back_to_stored_for_invalid_token(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        colors = {**_default_scheme(), "bg": "#ff0000"}
        form = ProfileCustomizationForm(
            data=_theme_form_data(colors), instance=customization
        )

        assert not form.is_valid()
        assert "color_bg" in form.errors
        groups = form.fields["color_bg"].widget.optgroups("color_bg", "")
        recommended = [
            option["value"]
            for group in groups
            if group[0] == "Recommended"
            for option in group[1]
        ]
        all_colors = [
            option["value"]
            for group in groups
            if group[0] == "All colors"
            for option in group[1]
        ]
        assert recommended == list(
            recommended_color_tokens("color_bg", _default_scheme())
        )
        assert set(recommended) | set(all_colors) == set(COLOR_PALETTE)
        assert "#ff0000" not in all_colors


@pytest.mark.django_db
class TestContrastGuardrail:
    def test_relative_luminance_known_values(self):
        assert relative_luminance("#000000") == pytest.approx(0.0)
        assert relative_luminance("#ffffff") == pytest.approx(1.0)

    def test_contrast_ratio_black_and_white(self):
        assert contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0)

    @pytest.mark.parametrize("bad_hex", ["000000", "#fff", "#gggggg", "red"])
    def test_invalid_hex_rejected(self, bad_hex):
        with pytest.raises(ValueError):
            relative_luminance(bad_hex)

    def test_low_contrast_colors_fall_back_to_safe_values(self, user, caplog):
        customization = ProfileCustomization.objects.get(user=user)
        customization.theme_config = {
            "colors": {
                "bg": "slate-950",
                "surface": "slate-900",
                "text": "slate-700",
                "muted": "slate-700",
                "accent": "slate-800",
            }
        }
        customization.save(update_fields=["theme_config"])

        with caplog.at_level(logging.INFO, logger="identity.services"):
            resolved = resolve_profile_theme(customization)

        bg = resolved["colors"]["bg"]
        surface = resolved["colors"]["surface"]
        for key in ("text", "muted", "accent"):
            resolved_color = resolved["colors"][key]
            assert resolved_color in {"#ffffff", "#000000"}
            assert contrast_ratio(resolved_color, bg) >= 4.5
            assert contrast_ratio(resolved_color, surface) >= 4.5

        fallback_records = [
            record
            for record in caplog.records
            if record.name == "identity.services"
            and record.getMessage() == "identity.profile_theme.contrast_fallback"
        ]
        assert {record.field for record in fallback_records} == {
            "colors.text",
            "colors.muted",
            "colors.accent",
        }

    def test_resolver_falls_back_for_contrast_rejected_stored_config(
        self, user, caplog
    ):
        colors = {
            "bg": "retro-bg",
            "surface": "retro-card",
            "text": "slate-500",
            "muted": "retro-text",
            "accent": "retro-text",
        }
        with pytest.raises(ValidationError):
            validate_theme_config({"colors": colors})

        customization = ProfileCustomization.objects.get(user=user)
        customization.theme_config = {"colors": colors}
        customization.save(update_fields=["theme_config"])

        with caplog.at_level(logging.INFO, logger="identity.services"):
            resolved = resolve_profile_theme(customization)

        bg = resolved["colors"]["bg"]
        surface = resolved["colors"]["surface"]
        assert bg == COLOR_PALETTE["retro-bg"]
        assert surface == COLOR_PALETTE["retro-card"]
        for key in ("text", "muted", "accent"):
            assert contrast_ratio(resolved["colors"][key], bg) >= 4.5
            assert contrast_ratio(resolved["colors"][key], surface) >= 4.5
        fallback_records = [
            record
            for record in caplog.records
            if record.name == "identity.services"
            and record.getMessage() == "identity.profile_theme.contrast_fallback"
        ]
        assert {record.field for record in fallback_records} == {"colors.text"}

    def test_unattainable_contrast_returns_deterministic_fallback_and_logs(
        self, user, caplog
    ):
        colors = {"bg": "slate-300", "surface": "slate-700"}
        with pytest.raises(ValidationError):
            validate_theme_config({"colors": colors})

        customization = ProfileCustomization.objects.get(user=user)
        customization.theme_config = {"colors": colors}
        customization.save(update_fields=["theme_config"])

        with caplog.at_level(logging.INFO, logger="identity.services"):
            resolved = resolve_profile_theme(customization)

        bg = COLOR_PALETTE[colors["bg"]]
        surface = COLOR_PALETTE[colors["surface"]]
        assert resolved["colors"]["bg"] == bg
        assert resolved["colors"]["surface"] == surface
        expected = max(
            ("#ffffff", "#000000"),
            key=lambda color: min(
                contrast_ratio(color, bg), contrast_ratio(color, surface)
            ),
        )
        for key in ("text", "muted", "accent"):
            assert resolved["colors"][key] == expected

        fallback_records = [
            record
            for record in caplog.records
            if record.name == "identity.services"
            and record.getMessage() == "identity.profile_theme.contrast_fallback"
        ]
        assert {record.field for record in fallback_records} == {
            "colors.text",
            "colors.muted",
            "colors.accent",
        }
        for record in fallback_records:
            assert record.user_id == user.pk
            assert set(vars(record)) - _STANDARD_LOG_RECORD_KEYS == {
                "user_id",
                "field",
            }
            rendered = record.getMessage() + " " + repr(vars(record))
            for leaked in (bg, surface, "slate-300", "slate-700"):
                assert leaked not in rendered


@pytest.mark.django_db
class TestResolveProfileTheme:
    def test_default_resolution_uses_retro_preset(self, user):
        resolved = resolve_profile_theme(user)

        assert resolved["version"] == 1
        assert resolved["preset"] == "retro"
        assert resolved["accent_preset"] == "retro"
        assert resolved["profile_layout"] == "classic"
        assert resolved["colors"] == {
            "bg": "#ece9df",
            "surface": "#fffcf5",
            "text": "#1c1c1c",
            "muted": "#4a4a4a",
            "accent": "#0055aa",
        }
        assert resolved["typography"]["heading"] == "retro-display"
        assert resolved["typography"]["body"] == "retro-body"
        assert resolved["typography"]["scale"] == "md"
        assert resolved["typography"]["heading_font"] == FONT_STACKS["retro-display"]
        assert resolved["typography"]["body_font"] == FONT_STACKS["retro-body"]
        assert resolved["typography"]["base_font_size"] == "1rem"
        assert resolved["layout"] == {
            "hero_style": "classic",
            "section_order": list(ALLOWED_PROFILE_SECTIONS),
            "density": "comfortable",
        }
        assert resolved["visibility"] == {"show_forums": True, "show_about": True}
        for key in ("text", "muted", "accent"):
            assert (
                contrast_ratio(resolved["colors"][key], resolved["colors"]["bg"]) >= 4.5
            )
            assert (
                contrast_ratio(resolved["colors"][key], resolved["colors"]["surface"])
                >= 4.5
            )
        assert resolved["css_vars"]["--profile-bg"] == "#ece9df"
        assert resolved["css_vars"]["--profile-accent"] == "#0055aa"
        assert (
            resolved["css_vars"]["--profile-heading-font"]
            == FONT_STACKS["retro-display"]
        )
        assert resolved["css_vars"]["--profile-body-font"] == FONT_STACKS["retro-body"]
        assert resolved["css_vars"]["--profile-base-font-size"] == "1rem"

    def test_accepts_user_or_customization(self, user):
        customization = ProfileCustomization.objects.get(user=user)

        assert resolve_profile_theme(user) == resolve_profile_theme(customization)

    def test_missing_customization_falls_back_to_defaults(self, user):
        ProfileCustomization.objects.filter(user=user).delete()
        fresh_user = User.objects.get(pk=user.pk)

        resolved = resolve_profile_theme(fresh_user)

        assert resolved["preset"] == "retro"
        assert resolved["profile_layout"] == "classic"
        assert resolve_profile_theme(None)["preset"] == "retro"

    def test_accent_preset_field_drives_accent_color(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        customization.accent_preset = ProfileCustomization.AccentPreset.FOREST
        customization.save(update_fields=["accent_preset"])

        resolved = resolve_profile_theme(customization)

        assert resolved["preset"] == "forest"
        assert resolved["accent_preset"] == "forest"
        assert resolved["colors"]["accent"] == "#166534"

    @pytest.mark.parametrize("preset", ALLOWED_ACCENT_PRESETS)
    def test_every_preset_accent_passes_contrast_on_default_backgrounds(
        self, user, preset, caplog
    ):
        customization = ProfileCustomization.objects.get(user=user)
        customization.accent_preset = preset
        customization.save(update_fields=["accent_preset"])

        with caplog.at_level(logging.INFO, logger="identity.services"):
            resolved = resolve_profile_theme(customization)

        expected_accent = COLOR_PALETTE[ACCENT_PRESET_TOKENS[preset]]
        assert resolved["colors"]["accent"] == expected_accent
        assert expected_accent not in {"#ffffff", "#000000"}
        defaults = resolve_profile_theme(None)["colors"]
        assert contrast_ratio(expected_accent, defaults["bg"]) >= 4.5
        assert contrast_ratio(expected_accent, defaults["surface"]) >= 4.5
        assert not [
            record
            for record in caplog.records
            if record.name == "identity.services"
            and record.getMessage() == "identity.profile_theme.contrast_fallback"
        ]

    def test_explicit_theme_accent_overrides_preset_default(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        customization.accent_preset = ProfileCustomization.AccentPreset.FOREST
        customization.theme_config = {
            "preset": "forest",
            "colors": {"accent": "blue-700"},
        }
        customization.save(update_fields=["accent_preset", "theme_config"])

        resolved = resolve_profile_theme(customization)

        assert resolved["preset"] == "forest"
        assert resolved["colors"]["accent"] == "#1d4ed8"

    def test_profile_layout_is_reflected(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        customization.profile_layout = ProfileCustomization.ProfileLayout.FOCUSED
        customization.save(update_fields=["profile_layout"])

        resolved = resolve_profile_theme(customization)

        assert resolved["profile_layout"] == "focused"

    def test_section_order_is_completed_with_defaults(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        customization.theme_config = {"layout": {"section_order": ["posts"]}}
        customization.save(update_fields=["theme_config"])

        resolved = resolve_profile_theme(customization)

        assert resolved["layout"]["section_order"] == [
            "posts",
            "about",
            "activity",
            "forums",
        ]

    def test_valid_custom_config_maps_to_safe_values(self, user):
        customization = ProfileCustomization.objects.get(user=user)
        customization.accent_preset = ProfileCustomization.AccentPreset.OCEAN
        customization.theme_config = dict(VALID_THEME_CONFIG)
        customization.save(update_fields=["accent_preset", "theme_config"])

        resolved = resolve_profile_theme(customization)

        assert resolved["preset"] == "ocean"
        assert resolved["colors"] == {
            "bg": "#0f172a",
            "surface": "#1e293b",
            "text": "#f1f5f9",
            "muted": "#cbd5e1",
            "accent": "#22d3ee",
        }
        assert resolved["typography"]["heading_font"].startswith("Georgia")
        assert resolved["layout"]["hero_style"] == "minimal"
        assert resolved["visibility"] == {"show_forums": False, "show_about": True}

    def test_invalid_stored_config_falls_back_and_logs_field_only(self, user, caplog):
        customization = ProfileCustomization.objects.get(user=user)
        secret_value = f"{user.username}-{user.email}"
        customization.theme_config = {"preset": secret_value}
        customization.save(update_fields=["theme_config"])

        with caplog.at_level(logging.WARNING, logger="identity.services"):
            resolved = resolve_profile_theme(customization)

        assert resolved == resolve_profile_theme(None)

        records = [
            record
            for record in caplog.records
            if record.name == "identity.services"
            and record.getMessage() == "identity.profile_theme.invalid_config"
        ]
        assert len(records) == 1
        record = records[0]
        assert record.user_id == user.pk
        assert record.field == "theme_config.preset"
        assert set(vars(record)) - _STANDARD_LOG_RECORD_KEYS == {"user_id", "field"}
        rendered = record.getMessage() + " " + repr(vars(record))
        assert user.username not in rendered
        assert user.email not in rendered
        assert secret_value not in rendered

    def test_unknown_key_value_is_never_logged(self, user, caplog):
        customization = ProfileCustomization.objects.get(user=user)
        secret_value = f"{user.username}-{user.email}"
        customization.theme_config = {"colors": {"secret_key_xyz": secret_value}}
        customization.save(update_fields=["theme_config"])

        with caplog.at_level(logging.WARNING, logger="identity.services"):
            resolved = resolve_profile_theme(customization)

        assert resolved == resolve_profile_theme(None)
        records = [
            record
            for record in caplog.records
            if record.name == "identity.services"
            and record.getMessage() == "identity.profile_theme.invalid_config"
        ]
        assert len(records) == 1
        assert records[0].field == "theme_config.colors"
        rendered = records[0].getMessage() + " " + repr(vars(records[0]))
        assert secret_value not in rendered
        assert "secret_key_xyz" not in rendered

    def test_invalid_model_choices_fall_back_and_log_field_names(self, user, caplog):
        ProfileCustomization.objects.filter(user=user).update(
            accent_preset="bogus", profile_layout="bogus"
        )
        customization = ProfileCustomization.objects.get(user=user)

        with caplog.at_level(logging.WARNING, logger="identity.services"):
            resolved = resolve_profile_theme(customization)

        assert resolved["preset"] == "retro"
        assert resolved["profile_layout"] == "classic"
        records = [
            record
            for record in caplog.records
            if record.name == "identity.services"
            and record.getMessage() == "identity.profile_theme.invalid_field"
        ]
        assert {record.field for record in records} == {
            "accent_preset",
            "profile_layout",
        }
        for record in records:
            assert set(vars(record)) - _STANDARD_LOG_RECORD_KEYS == {
                "user_id",
                "field",
            }
            rendered = record.getMessage() + " " + repr(vars(record))
            assert "bogus" not in rendered


@pytest.mark.django_db
class TestProfileCustomizationSignal:
    def test_new_user_gets_profile_customization(self):
        user = _make_user("signalsuser")

        customization = ProfileCustomization.objects.get(user=user)
        assert customization.accent_preset == "retro"
        assert customization.profile_layout == "classic"
        assert customization.theme_config == {}

    def test_saving_existing_user_does_not_duplicate_row(self, user):
        user.bio = "updated"
        user.save()

        assert ProfileCustomization.objects.filter(user=user).count() == 1

    def test_create_signal_handler_is_idempotent(self, user):
        ProfileCustomization.objects.filter(user=user).delete()
        assert not ProfileCustomization.objects.filter(user=user).exists()

        create_profile_customization(sender=User, instance=user, created=True)
        create_profile_customization(sender=User, instance=user, created=True)

        assert ProfileCustomization.objects.filter(user=user).count() == 1

    def test_create_signal_handler_skips_existing_users(self, user):
        ProfileCustomization.objects.filter(user=user).delete()

        create_profile_customization(sender=User, instance=user, created=False)

        assert not ProfileCustomization.objects.filter(user=user).exists()


@pytest.mark.django_db
class TestProfileCustomizationBackfill:
    def _run_backfill(self):
        module = import_module(
            "identity.migrations.0007_backfill_profile_customization"
        )
        module.backfill_profile_customization(django_apps, None)

    def test_backfill_creates_rows_for_existing_users(self):
        legacy_users = User.objects.bulk_create(
            [
                User(username="legacy1", email="legacy1@example.com"),
                User(username="legacy2", email="legacy2@example.com"),
            ]
        )
        assert ProfileCustomization.objects.filter(user__in=legacy_users).count() == 0

        self._run_backfill()

        assert ProfileCustomization.objects.filter(user__in=legacy_users).count() == 2
        for user in legacy_users:
            customization = ProfileCustomization.objects.get(user=user)
            assert customization.accent_preset == "retro"
            assert customization.profile_layout == "classic"
            assert customization.theme_config == {}

    def test_backfill_is_idempotent_and_preserves_existing_customization(self, user):
        ProfileCustomization.objects.filter(user=user).update(
            accent_preset="forest",
            profile_layout="focused",
            theme_config={"preset": "forest"},
        )
        legacy_user = User.objects.bulk_create(
            [User(username="legacy3", email="legacy3@example.com")]
        )[0]

        self._run_backfill()
        self._run_backfill()

        assert ProfileCustomization.objects.filter(user=user).count() == 1
        preserved = ProfileCustomization.objects.get(user=user)
        assert preserved.accent_preset == "forest"
        assert preserved.profile_layout == "focused"
        assert preserved.theme_config == {"preset": "forest"}
        assert ProfileCustomization.objects.filter(user=legacy_user).count() == 1


@pytest.mark.django_db
class TestProfileThemeCounter:
    def test_increments_total_and_preset_counters(self):
        increment_profile_theme_counter("ocean")
        increment_profile_theme_counter("ocean")

        assert cache.get(PROFILE_THEME_UPDATED_COUNTER) == 2
        assert cache.get(f"{PROFILE_THEME_PRESET_COUNTER_PREFIX}:ocean") == 2

    def test_unknown_preset_only_increments_total(self):
        increment_profile_theme_counter("bogus")

        assert cache.get(PROFILE_THEME_UPDATED_COUNTER) == 1
        assert cache.get(f"{PROFILE_THEME_PRESET_COUNTER_PREFIX}:bogus") is None

    def test_none_preset_only_increments_total(self):
        increment_profile_theme_counter(None)

        assert cache.get(PROFILE_THEME_UPDATED_COUNTER) == 1

    def test_cache_failure_is_best_effort_and_logged(self, caplog):
        with (
            patch("identity.services.cache.add", side_effect=RuntimeError("boom")),
            caplog.at_level(logging.DEBUG, logger="identity.services"),
        ):
            increment_profile_theme_counter(None)

        records = [
            record
            for record in caplog.records
            if record.name == "identity.services"
            and record.getMessage() == "identity.profile_theme.counter_unavailable"
        ]
        assert len(records) == 1
        assert records[0].counter_key == PROFILE_THEME_UPDATED_COUNTER
        assert set(vars(records[0])) - _STANDARD_LOG_RECORD_KEYS == {"counter_key"}
        rendered = records[0].getMessage() + " " + repr(vars(records[0]))
        assert "boom" not in rendered
