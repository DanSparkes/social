from __future__ import annotations

import logging
from importlib import import_module
from typing import Any
from unittest.mock import patch

import pytest
from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.exceptions import ValidationError
from identity.models import ProfileCustomization
from identity.services import (
    ACCENT_PRESET_TOKENS,
    ALLOWED_ACCENT_PRESETS,
    ALLOWED_PROFILE_LAYOUTS,
    ALLOWED_PROFILE_SECTIONS,
    COLOR_PALETTE,
    FONT_STACKS,
    MAX_THEME_CONFIG_BYTES,
    PROFILE_THEME_PRESET_COUNTER_PREFIX,
    PROFILE_THEME_UPDATED_COUNTER,
    contrast_ratio,
    default_theme_config,
    increment_profile_theme_counter,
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
            {"preset": "forest", "colors": {"accent": "sky-400"}}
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
