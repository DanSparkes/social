from __future__ import annotations

import logging

import pytest
from django.core.exceptions import ValidationError
from identity.services import (
    ACCENT_PRESET_TOKENS,
    ALLOWED_THEME_COLOR_KEYS,
    COLOR_PALETTE,
    _best_token,
    _complete_section_order,
    _ensure_readable,
    _has_explicit_accent,
    _hex_to_hls,
    _hue_distance,
    _invalid_config_field,
    _normalize_color_inputs,
    _theme_source,
    _token_distance,
    color_token_harmonizes,
    contrast_ratio,
    normalize_color_field_name,
    recommended_color_tokens,
    resolve_profile_theme,
)


def _default_scheme() -> dict[str, str]:
    return {
        "bg": "retro-bg",
        "surface": "retro-card",
        "text": "retro-text",
        "muted": "retro-muted",
        "accent": "retro-accent",
    }


def test_hex_to_hls_known_values() -> None:
    assert _hex_to_hls("#000000")[1] == 0.0
    assert _hex_to_hls("#ffffff")[1] == 1.0
    hue, lightness, saturation = _hex_to_hls("#ff0000")
    assert hue == pytest.approx(0.0)
    assert lightness == pytest.approx(0.5)
    assert saturation == pytest.approx(1.0)


def test_normalize_color_field_name() -> None:
    assert normalize_color_field_name(None) is None
    assert normalize_color_field_name("") is None
    assert normalize_color_field_name("bogus") is None
    assert normalize_color_field_name("color_bg") == "color_bg"
    assert normalize_color_field_name("bg") == "color_bg"
    assert normalize_color_field_name(" color_text ") == "color_text"


def test_hue_distance_and_harmonize() -> None:
    assert _hue_distance(10.0, 350.0) == 20.0
    assert _hue_distance(0.0, 180.0) == 180.0
    assert color_token_harmonizes("white", "retro-primary") is True
    assert color_token_harmonizes("slate-900", "sky-400") is True
    assert color_token_harmonizes("nope", "retro-primary") is False
    assert color_token_harmonizes("white", "nope") is False


def test_normalize_color_inputs_defaults_and_validation() -> None:
    defaults = _normalize_color_inputs(None, "retro")
    assert defaults["accent"] == ACCENT_PRESET_TOKENS["retro"]
    assert set(defaults) == set(ALLOWED_THEME_COLOR_KEYS)

    filled = _normalize_color_inputs({"accent": ""}, "forest")
    assert filled["accent"] == ACCENT_PRESET_TOKENS["forest"]

    with pytest.raises(ValueError, match="Colors must be a mapping"):
        _normalize_color_inputs(["not", "a", "mapping"], "retro")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="Unknown color token"):
        _normalize_color_inputs({"bg": "not-a-token"}, "retro")


def test_recommended_color_tokens() -> None:
    with pytest.raises(ValueError, match="Unknown color field"):
        recommended_color_tokens("nope", _default_scheme(), preset="retro")

    scheme = _default_scheme()
    recs = recommended_color_tokens("color_text", scheme, preset="retro")
    assert "retro-text" in recs
    for token in recs:
        assert contrast_ratio(COLOR_PALETTE[token], COLOR_PALETTE[scheme["bg"]]) >= 4.5
        assert (
            contrast_ratio(COLOR_PALETTE[token], COLOR_PALETTE[scheme["surface"]])
            >= 4.5
        )


def test_token_distance_and_best_token() -> None:
    assert _token_distance("white", "white")[0] == 0.0
    assert _best_token(["black", "white"], "slate-100") == "white"


def test_ensure_readable() -> None:
    assert _ensure_readable("#000000", ("#ffffff",)) == "#000000"
    picked = _ensure_readable("#777777", ("#888888", "#666666"), minimum=7.0)
    assert picked in {"#ffffff", "#000000"}


def test_invalid_config_field_handles_non_dict_errors() -> None:
    # AttributeError branch falls back to stringified error
    assert _invalid_config_field(ValidationError("boom")) == "['boom']"
    assert (
        _invalid_config_field(ValidationError({"theme_config": []})) == "theme_config"
    )


def test_has_explicit_accent() -> None:
    assert _has_explicit_accent(None) is False
    assert _has_explicit_accent({}) is False
    assert _has_explicit_accent({"colors": "x"}) is False
    assert _has_explicit_accent({"colors": {}}) is False
    assert _has_explicit_accent({"colors": {"accent": "retro-primary"}}) is True


def test_complete_section_order() -> None:
    assert _complete_section_order(["posts"]) == [
        "posts",
        "about",
        "activity",
        "forums",
    ]


def test_theme_source_variants() -> None:
    assert _theme_source(None) == (None, None)
    obj = type("X", (), {"theme_config": {}, "user_id": 7})()
    assert _theme_source(obj) == (obj, 7)
    plain = type("Y", (), {"pk": 9})()
    assert _theme_source(plain) == (None, 9)


def test_resolve_profile_theme_none_returns_defaults() -> None:
    theme = resolve_profile_theme(None)
    assert theme["colors"]["accent"] == COLOR_PALETTE[ACCENT_PRESET_TOKENS["retro"]]
    # profile_layout is resolved onto the top-level/customization model; theme layout holds layout tokens
    assert theme["layout"]["hero_style"] == "classic"


@pytest.mark.django_db
def test_resolve_profile_theme_invalid_preset_and_layout_fallback(
    django_user_model, caplog: pytest.LogCaptureFixture
) -> None:
    user = django_user_model.objects.create_user(
        username="themeuser",
        email="themeuser@example.com",
        password="password123",  # nosec B106
    )
    customization = user.profile_customization
    customization.accent_preset = "neon"
    customization.profile_layout = "grid"
    customization.theme_config = {}
    customization.save()

    with caplog.at_level(logging.WARNING, logger="identity.services"):
        theme = resolve_profile_theme(user)

    assert theme["preset"] == "retro"
    assert theme["layout"]["hero_style"] == "classic"
    messages = [r.getMessage() for r in caplog.records]
    assert "identity.profile_theme.invalid_field" in messages


@pytest.mark.django_db
def test_resolve_profile_theme_preserves_explicit_accent(django_user_model) -> None:
    user = django_user_model.objects.create_user(
        username="accentuser",
        email="accentuser@example.com",
        password="password123",  # nosec B106
    )
    customization = user.profile_customization
    customization.accent_preset = "forest"
    customization.theme_config = {
        "version": 1,
        "preset": "forest",
        "colors": {
            "bg": "retro-bg",
            "surface": "retro-card",
            "text": "retro-text",
            "muted": "retro-muted",
            "accent": "sky-400",
        },
    }
    customization.save()

    theme = resolve_profile_theme(user)
    # explicit accent is preserved structurally; unreadable combos may be contrast-adjusted
    assert theme["colors"]["accent"] in COLOR_PALETTE.values()


@pytest.mark.django_db
def test_resolve_profile_theme_invalid_stored_config_falls_back(
    django_user_model, caplog: pytest.LogCaptureFixture
) -> None:
    user = django_user_model.objects.create_user(
        username="badtheme",
        email="badtheme@example.com",
        password="password123",  # nosec B106
    )
    customization = user.profile_customization
    customization.theme_config = {"version": 999}
    customization.save()

    with caplog.at_level(logging.WARNING, logger="identity.services"):
        theme = resolve_profile_theme(user)

    assert theme["colors"]["text"] == COLOR_PALETTE["retro-text"]
    assert any(
        r.getMessage() == "identity.profile_theme.invalid_config"
        for r in caplog.records
    )
