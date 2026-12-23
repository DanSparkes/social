"""Profile customization and theme validation services.

Theme values are stored as bounded allowlist keys rather than raw CSS. The
service validates stored/submitted JSON, resolves it into safe presentation
values (hex colors, font stacks, CSS custom properties), and enforces a WCAG
contrast guardrail with a deterministic fallback.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from colorsys import rgb_to_hls
from typing import Any

from django.core.cache import cache
from django.core.exceptions import ValidationError

logger = logging.getLogger(__name__)

MAX_THEME_CONFIG_BYTES = 4096
THEME_CONFIG_VERSION = 1
ALLOWED_THEME_VERSIONS: frozenset[int] = frozenset({THEME_CONFIG_VERSION})

DEFAULT_ACCENT_PRESET = "retro"
ALLOWED_ACCENT_PRESETS: tuple[str, ...] = (
    "retro",
    "calm",
    "forest",
    "ocean",
    "sunset",
    "plum",
)

DEFAULT_PROFILE_LAYOUT = "classic"
ALLOWED_PROFILE_LAYOUTS: tuple[str, ...] = ("classic", "compact", "focused")

ALLOWED_FONTS: tuple[str, ...] = (
    "retro-body",
    "retro-display",
    "inter",
    "system",
    "serif",
    "mono",
)
DEFAULT_HEADING_FONT = "retro-display"
DEFAULT_BODY_FONT = "retro-body"
FONT_STACKS: dict[str, str] = {
    "retro-body": 'Verdana, Tahoma, "Trebuchet MS", system-ui, sans-serif',
    "retro-display": '"Trebuchet MS", Verdana, Tahoma, sans-serif',
    "inter": "Inter, ui-sans-serif, system-ui, sans-serif",
    "system": "ui-sans-serif, system-ui, sans-serif",
    "serif": "Georgia, Cambria, 'Times New Roman', serif",
    "mono": "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
}

ALLOWED_TYPOGRAPHY_SCALES: tuple[str, ...] = ("sm", "md", "lg")
TYPOGRAPHY_SCALE_SIZES: dict[str, str] = {
    "sm": "0.95rem",
    "md": "1rem",
    "lg": "1.125rem",
}

ALLOWED_HERO_STYLES: tuple[str, ...] = ("classic", "minimal", "banner")
DEFAULT_HERO_STYLE = "classic"
ALLOWED_DENSITIES: tuple[str, ...] = ("comfortable", "compact")
DEFAULT_DENSITY = "comfortable"

ALLOWED_PROFILE_SECTIONS: tuple[str, ...] = ("about", "posts", "activity", "forums")
DEFAULT_SECTION_ORDER: tuple[str, ...] = ALLOWED_PROFILE_SECTIONS

ALLOWED_THEME_COLOR_KEYS: tuple[str, ...] = (
    "bg",
    "surface",
    "text",
    "muted",
    "accent",
)

# Bounded palette keys mapped to fixed hex values server-side. Users select the
# key; they never submit raw CSS color values.
COLOR_PALETTE: dict[str, str] = {
    "retro-bg": "#ece9df",
    "retro-card": "#fffcf5",
    "retro-surface": "#f3efe5",
    "retro-text": "#1c1c1c",
    "retro-muted": "#4a4a4a",
    "retro-primary": "#0055aa",
    "retro-secondary": "#17375e",
    "retro-accent": "#6a8c38",
    "slate-950": "#020617",
    "slate-900": "#0f172a",
    "slate-800": "#1e293b",
    "slate-700": "#334155",
    "slate-500": "#64748b",
    "slate-400": "#94a3b8",
    "slate-300": "#cbd5e1",
    "slate-100": "#f1f5f9",
    "white": "#ffffff",
    "black": "#000000",
    "stone-900": "#1c1917",
    "stone-100": "#f5f5f4",
    "blue-700": "#1d4ed8",
    "green-800": "#166534",
    "cyan-800": "#155e75",
    "rose-800": "#9f1239",
    "purple-800": "#6b21a8",
    "amber-400": "#fbbf24",
    "orange-400": "#fb923c",
    "rose-400": "#fb7185",
    "emerald-400": "#34d399",
    "sky-400": "#38bdf8",
    "cyan-400": "#22d3ee",
    "violet-400": "#a78bfa",
}

ACCENT_PRESET_TOKENS: dict[str, str] = {
    "retro": "retro-primary",
    "calm": "blue-700",
    "forest": "green-800",
    "ocean": "cyan-800",
    "sunset": "rose-800",
    "plum": "purple-800",
}

COLOR_FIELD_NAMES: dict[str, str] = {
    key: f"color_{key}" for key in ALLOWED_THEME_COLOR_KEYS
}
COLOR_FIELD_TO_KEY: dict[str, str] = {
    field_name: key for key, field_name in COLOR_FIELD_NAMES.items()
}
ALLOWED_CHANGED_COLOR_FIELDS: tuple[str, ...] = tuple(COLOR_FIELD_NAMES.values())
COLOR_SLOT_LABELS: dict[str, str] = {
    "bg": "Page background",
    "surface": "Card surface",
    "text": "Text color",
    "muted": "Muted text color",
    "accent": "Accent color",
}
COLOR_TOKEN_LABELS: dict[str, str] = {
    token: token.replace("-", " ").title() for token in COLOR_PALETTE
}
# Neutrals and backgrounds harmonize with any accent hue.
NEUTRAL_COLOR_TOKENS: frozenset[str] = frozenset(
    {
        "retro-bg",
        "retro-card",
        "retro-surface",
        "retro-text",
        "retro-muted",
        "slate-950",
        "slate-900",
        "slate-800",
        "slate-700",
        "slate-500",
        "slate-400",
        "slate-300",
        "slate-100",
        "white",
        "black",
        "stone-900",
        "stone-100",
    }
)
ANALOGOUS_HUE_TOLERANCE = 60.0
COMPLEMENTARY_HUE_TOLERANCE = 30.0
_AUTOFIT_UNSOLVABLE_MESSAGE = (
    "We couldn't find a readable color combination for that choice. "
    "Try choosing a different color."
)


def _hex_to_hls(hex_color: str) -> tuple[float, float, float]:
    value = hex_color[1:]
    channels = [
        int(value[start:end], 16) / 255.0 for start, end in ((0, 2), (2, 4), (4, 6))
    ]
    hue, lightness, saturation = rgb_to_hls(*channels)
    return hue * 360.0, lightness, saturation


_TOKEN_HLS: dict[str, tuple[float, float, float]] = {
    token: _hex_to_hls(hex_color) for token, hex_color in COLOR_PALETTE.items()
}

DEFAULT_COLORS: dict[str, str] = {
    "bg": "retro-bg",
    "surface": "retro-card",
    "text": "retro-text",
    "muted": "retro-muted",
}

DEFAULT_VISIBILITY: dict[str, bool] = {
    "show_forums": True,
    "show_about": True,
}

MIN_CONTRAST_RATIO = 4.5
_FALLBACK_TEXT_COLORS: tuple[str, ...] = ("#ffffff", "#000000")
_CONTRAST_FOREGROUND_KEYS: tuple[str, ...] = ("text", "muted", "accent")
_CONTRAST_BACKGROUND_KEYS: tuple[str, ...] = ("bg", "surface")

PROFILE_THEME_UPDATED_COUNTER = "identity.profile_theme.updated"
PROFILE_THEME_PRESET_COUNTER_PREFIX = "identity.profile_theme.preset"


def _validation_error(path: str, message: str) -> ValidationError:
    return ValidationError({"theme_config": f"{path}: {message}"})


def _check_keys(
    mapping: dict[Any, Any], allowed: tuple[str, ...] | frozenset[str], path: str
) -> None:
    if any(key not in allowed for key in mapping):
        raise _validation_error(path, "contains an unsupported key.")


def _validate_colors(raw: Any, preset: str) -> dict[str, str]:
    path = "theme_config.colors"
    if not isinstance(raw, dict):
        raise _validation_error(path, "must be an object.")
    _check_keys(raw, ALLOWED_THEME_COLOR_KEYS, path)

    defaults = {**DEFAULT_COLORS, "accent": ACCENT_PRESET_TOKENS[preset]}
    normalized: dict[str, str] = {}
    for key in ALLOWED_THEME_COLOR_KEYS:
        value = raw.get(key, defaults[key])
        if not isinstance(value, str) or value not in COLOR_PALETTE:
            raise _validation_error(f"{path}.{key}", "must be an allowed color token.")
        normalized[key] = value
    return normalized


def _validate_typography(raw: Any) -> dict[str, str]:
    path = "theme_config.typography"
    if not isinstance(raw, dict):
        raise _validation_error(path, "must be an object.")
    _check_keys(raw, ("heading", "body", "scale"), path)

    normalized: dict[str, str] = {}
    defaults = {"heading": DEFAULT_HEADING_FONT, "body": DEFAULT_BODY_FONT}
    for key in ("heading", "body"):
        value = raw.get(key, defaults[key])
        if not isinstance(value, str) or value not in ALLOWED_FONTS:
            raise _validation_error(f"{path}.{key}", "must be an allowed font.")

        normalized[key] = value

    scale = raw.get("scale", "md")
    if not isinstance(scale, str) or scale not in ALLOWED_TYPOGRAPHY_SCALES:
        raise _validation_error(f"{path}.scale", "must be an allowed typography scale.")
    normalized["scale"] = scale
    return normalized


def _validate_section_order(value: Any, path: str) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise _validation_error(path, "must be a list of section names.")

    order: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in ALLOWED_PROFILE_SECTIONS:
            raise _validation_error(path, "contains an unsupported section.")
        if item in order:
            raise _validation_error(path, "must not contain duplicate sections.")
        order.append(item)
    return order


def _validate_layout(raw: Any) -> dict[str, Any]:
    path = "theme_config.layout"
    if not isinstance(raw, dict):
        raise _validation_error(path, "must be an object.")
    _check_keys(raw, ("hero_style", "section_order", "density"), path)

    hero_style = raw.get("hero_style", DEFAULT_HERO_STYLE)
    if not isinstance(hero_style, str) or hero_style not in ALLOWED_HERO_STYLES:
        raise _validation_error(f"{path}.hero_style", "must be an allowed hero style.")

    density = raw.get("density", DEFAULT_DENSITY)
    if not isinstance(density, str) or density not in ALLOWED_DENSITIES:
        raise _validation_error(f"{path}.density", "must be an allowed density.")

    section_order = _validate_section_order(
        raw.get("section_order", list(DEFAULT_SECTION_ORDER)),
        f"{path}.section_order",
    )
    return {
        "hero_style": hero_style,
        "section_order": section_order,
        "density": density,
    }


def _validate_visibility(raw: Any) -> dict[str, bool]:
    path = "theme_config.visibility"
    if not isinstance(raw, dict):
        raise _validation_error(path, "must be an object.")
    if "show_activity" in raw:
        raise _validation_error(
            f"{path}.show_activity", "is managed by privacy settings."
        )
    _check_keys(raw, ("show_forums", "show_about"), path)

    normalized: dict[str, bool] = {}
    for key in ("show_forums", "show_about"):
        value = raw.get(key, DEFAULT_VISIBILITY[key])
        if not isinstance(value, bool):
            raise _validation_error(f"{path}.{key}", "must be a boolean.")
        normalized[key] = value
    return normalized


def default_theme_config() -> dict[str, Any]:
    """Return a fresh, fully-populated default theme config."""
    return {
        "version": THEME_CONFIG_VERSION,
        "preset": DEFAULT_ACCENT_PRESET,
        "colors": {
            **DEFAULT_COLORS,
            "accent": ACCENT_PRESET_TOKENS[DEFAULT_ACCENT_PRESET],
        },
        "typography": {
            "heading": DEFAULT_HEADING_FONT,
            "body": DEFAULT_BODY_FONT,
            "scale": "md",
        },
        "layout": {
            "hero_style": DEFAULT_HERO_STYLE,
            "section_order": list(DEFAULT_SECTION_ORDER),
            "density": DEFAULT_DENSITY,
        },
        "visibility": dict(DEFAULT_VISIBILITY),
    }


def _normalize_theme_config(raw: object) -> dict[str, Any]:
    """Validate theme config structure and fill safe defaults.

    Missing keys are filled from safe defaults. Unknown keys, disallowed values,
    non-JSON data, and oversized payloads are rejected. Error messages mention
    only the field/key path, never user-supplied values. Contrast is checked
    separately so the resolver can apply per-color fallbacks to stored configs.
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise _validation_error("theme_config", "must be a JSON object.")

    try:
        encoded = json.dumps(raw, separators=(",", ":"), sort_keys=True).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise _validation_error("theme_config", "must be JSON-serializable.") from exc
    if len(encoded) > MAX_THEME_CONFIG_BYTES:
        raise _validation_error(
            "theme_config", f"must be at most {MAX_THEME_CONFIG_BYTES} bytes."
        )

    _check_keys(
        raw,
        (
            "version",
            "preset",
            "colors",
            "typography",
            "layout",
            "visibility",
        ),
        "theme_config",
    )

    version = raw.get("version", THEME_CONFIG_VERSION)
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or version not in ALLOWED_THEME_VERSIONS
    ):
        raise _validation_error(
            "theme_config.version", "unsupported theme config version."
        )

    preset = raw.get("preset", DEFAULT_ACCENT_PRESET)
    if not isinstance(preset, str) or preset not in ALLOWED_ACCENT_PRESETS:
        raise _validation_error("theme_config.preset", "must be an allowed preset.")

    return {
        "version": version,
        "preset": preset,
        "colors": _validate_colors(raw.get("colors", {}), preset),
        "typography": _validate_typography(raw.get("typography", {})),
        "layout": _validate_layout(raw.get("layout", {})),
        "visibility": _validate_visibility(raw.get("visibility", {})),
    }


def validate_theme_config(raw: object) -> dict[str, Any]:
    """Validate, normalize, and contrast-check a theme config.

    Rejects unreadable foreground/background color pairs with path-only
    messages so callers can report which fields clash.
    """
    normalized = _normalize_theme_config(raw)
    _validate_theme_contrast(normalized["colors"])
    return normalized


def relative_luminance(hex_color: str) -> float:
    """Return the WCAG relative luminance for a ``#RRGGBB`` color."""
    if not isinstance(hex_color, str) or not hex_color.startswith("#"):
        raise ValueError("Color must be a #RRGGBB hex value.")
    value = hex_color[1:]
    if len(value) != 6 or any(
        character not in "0123456789abcdefABCDEF" for character in value
    ):
        raise ValueError("Color must be a #RRGGBB hex value.")

    channels = [
        int(value[start:end], 16) / 255.0 for start, end in ((0, 2), (2, 4), (4, 6))
    ]

    def linearize(channel: float) -> float:
        if channel <= 0.03928:
            return channel / 12.92
        return float(((channel + 0.055) / 1.055) ** 2.4)

    red, green, blue = (linearize(channel) for channel in channels)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast_ratio(foreground_hex: str, background_hex: str) -> float:
    """Return the WCAG contrast ratio between two ``#RRGGBB`` colors."""
    first = relative_luminance(foreground_hex)
    second = relative_luminance(background_hex)
    lighter, darker = max(first, second), min(first, second)
    return (lighter + 0.05) / (darker + 0.05)


def _hex_to_rgb_channels(hex_color: str) -> str:
    relative_luminance(hex_color)
    value = hex_color[1:]
    return " ".join(
        str(int(value[start:end], 16)) for start, end in ((0, 2), (2, 4), (4, 6))
    )


def _validate_theme_contrast(colors: dict[str, str]) -> None:
    """Require WCAG AA contrast for every foreground/background color pair."""
    for foreground_key in _CONTRAST_FOREGROUND_KEYS:
        foreground_hex = COLOR_PALETTE[colors[foreground_key]]
        for background_key in _CONTRAST_BACKGROUND_KEYS:
            background_hex = COLOR_PALETTE[colors[background_key]]
            if contrast_ratio(foreground_hex, background_hex) < MIN_CONTRAST_RATIO:
                raise _validation_error(
                    f"theme_config.colors.{foreground_key}",
                    (
                        f"must have at least {MIN_CONTRAST_RATIO:g}:1 contrast "
                        f"with colors.{background_key}."
                    ),
                )


_TOKEN_LUMINANCE: dict[str, float] = {
    token: relative_luminance(hex_color) for token, hex_color in COLOR_PALETTE.items()
}


def normalize_color_field_name(field: str | None) -> str | None:
    """Return the allowlisted form field name for a color slot, or ``None``."""
    if not field:
        return None
    candidate = str(field).strip()
    if candidate in COLOR_FIELD_TO_KEY:
        return candidate
    if candidate in ALLOWED_THEME_COLOR_KEYS:
        return COLOR_FIELD_NAMES[candidate]
    return None


def _token_polarity(token: str) -> str:
    return "light" if _TOKEN_LUMINANCE[token] >= 0.5 else "dark"


def _passes_contrast(first_token: str, second_token: str) -> bool:
    return (
        contrast_ratio(COLOR_PALETTE[first_token], COLOR_PALETTE[second_token])
        >= MIN_CONTRAST_RATIO
    )


def _hue_distance(first_hue: float, second_hue: float) -> float:
    difference = abs(first_hue - second_hue) % 360.0
    return min(difference, 360.0 - difference)


def color_token_harmonizes(token: str, accent_token: str) -> bool:
    """Whether a palette token is neutral or analogous/complementary to accent."""
    if token not in COLOR_PALETTE or accent_token not in COLOR_PALETTE:
        return False
    if token in NEUTRAL_COLOR_TOKENS:
        return True
    hue = _TOKEN_HLS[token][0]
    accent_hue = _TOKEN_HLS[accent_token][0]
    if _hue_distance(hue, accent_hue) <= ANALOGOUS_HUE_TOLERANCE:
        return True
    complementary_hue = (accent_hue + 180.0) % 360.0
    return _hue_distance(hue, complementary_hue) <= COMPLEMENTARY_HUE_TOLERANCE


def _slot_contrast_passes(slot: str, token: str, colors: Mapping[str, str]) -> bool:
    if slot in _CONTRAST_BACKGROUND_KEYS:
        return all(
            _passes_contrast(colors[foreground_key], token)
            for foreground_key in _CONTRAST_FOREGROUND_KEYS
        )
    return all(
        _passes_contrast(token, colors[background_key])
        for background_key in _CONTRAST_BACKGROUND_KEYS
    )


def _normalize_color_inputs(
    colors: Mapping[str, str] | None, preset: str
) -> dict[str, str]:
    resolved_preset = (
        preset if preset in ALLOWED_ACCENT_PRESETS else DEFAULT_ACCENT_PRESET
    )
    defaults = {**DEFAULT_COLORS, "accent": ACCENT_PRESET_TOKENS[resolved_preset]}
    if colors is None:
        return dict(defaults)
    if not isinstance(colors, Mapping):
        raise ValueError("Colors must be a mapping.")
    normalized: dict[str, str] = {}
    for key in ALLOWED_THEME_COLOR_KEYS:
        raw_value = colors.get(key, defaults[key])
        if key == "accent" and raw_value in (None, ""):
            raw_value = defaults["accent"]
        if not isinstance(raw_value, str) or raw_value not in COLOR_PALETTE:
            raise ValueError("Unknown color token.")
        normalized[key] = raw_value
    return normalized


def recommended_color_tokens(
    field_name: str,
    colors: Mapping[str, str],
    *,
    preset: str = DEFAULT_ACCENT_PRESET,
) -> tuple[str, ...]:
    """Return palette tokens recommended for a slot in the current scheme.

    Recommended tokens pass WCAG contrast for the slot and are either neutral
    or analogous/complementary to the current accent hue.
    """
    normalized_field = normalize_color_field_name(field_name)
    if normalized_field is None:
        raise ValueError("Unknown color field.")
    slot = COLOR_FIELD_TO_KEY[normalized_field]
    scheme = _normalize_color_inputs(colors, preset)
    accent_token = scheme["accent"]
    return tuple(
        token
        for token in COLOR_PALETTE
        if _slot_contrast_passes(slot, token, scheme)
        and color_token_harmonizes(token, accent_token)
    )


def _token_distance(
    token: str, reference_token: str
) -> tuple[float, float, float, str]:
    hue, lightness, saturation = _TOKEN_HLS[token]
    reference_hue, reference_lightness, reference_saturation = _TOKEN_HLS[
        reference_token
    ]
    hue_delta = min(abs(hue - reference_hue), 360.0 - abs(hue - reference_hue)) / 180.0
    lightness_delta = abs(lightness - reference_lightness)
    saturation_delta = abs(saturation - reference_saturation)
    score = round(lightness_delta + hue_delta + 0.5 * saturation_delta, 6)
    return (score, round(lightness_delta, 6), round(hue_delta, 6), token)


def _best_token(candidates: Sequence[str], reference_token: str) -> str:
    return min(candidates, key=lambda token: _token_distance(token, reference_token))


def _feasible_foreground_tokens(bg_token: str, surface_token: str) -> tuple[str, ...]:
    return tuple(
        token
        for token in COLOR_PALETTE
        if _passes_contrast(token, bg_token) and _passes_contrast(token, surface_token)
    )


def _pair_feasible_with_change(
    fixed_background_key: str,
    fixed_token: str,
    other_key: str,
    other_token: str,
) -> bool:
    if fixed_background_key == "bg":
        return bool(_feasible_foreground_tokens(fixed_token, other_token))
    return bool(_feasible_foreground_tokens(other_token, fixed_token))


def _background_rank(
    token: str,
    current_background: str,
    colors: Mapping[str, str],
    other_foreground_keys: tuple[str, ...],
) -> tuple[Any, ...]:
    broken = sum(
        1
        for foreground_key in other_foreground_keys
        if _passes_contrast(colors[foreground_key], current_background)
        and not _passes_contrast(colors[foreground_key], token)
    )
    return (broken, *_token_distance(token, current_background))


def _choose_background_for_fixed_foreground(
    fixed_foreground_token: str,
    current_background: str,
    colors: Mapping[str, str],
    other_foreground_keys: tuple[str, ...],
) -> str | None:
    candidates = tuple(
        token
        for token in COLOR_PALETTE
        if _passes_contrast(fixed_foreground_token, token)
    )
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda token: _background_rank(
            token, current_background, colors, other_foreground_keys
        ),
    )


def _adjustment_entry(field_key: str, from_token: str, to_token: str) -> dict[str, str]:
    label = COLOR_SLOT_LABELS[field_key]
    from_label = COLOR_TOKEN_LABELS[from_token]
    to_label = COLOR_TOKEN_LABELS[to_token]
    return {
        "field": COLOR_FIELD_NAMES[field_key],
        "label": label,
        "from_token": from_token,
        "to_token": to_token,
        "from_label": from_label,
        "to_label": to_label,
        "message": (
            f"{label} changed from {from_label} to {to_label} so your profile "
            f"stays readable (at least {MIN_CONTRAST_RATIO:g}:1 contrast)."
        ),
    }


def auto_fit_theme_colors(
    colors: Mapping[str, str],
    *,
    changed_field: str | None = None,
    previous_colors: Mapping[str, str] | None = None,
    preset: str = DEFAULT_ACCENT_PRESET,
) -> dict[str, Any]:
    """Keep a picked color fixed and adjust only unreadable palette slots.

    ``changed_field`` (allowlisted form field name such as ``color_bg``, or a
    color key such as ``bg``) is never replaced. When omitted, the first color
    differing from ``previous_colors`` is treated as changed. Returns adjusted
    tokens, human-labeled adjustments, the resolved changed field, and an
    optional friendly ``error``. The repair loop is bounded and deterministic.
    """
    resolved_preset = (
        preset if preset in ALLOWED_ACCENT_PRESETS else DEFAULT_ACCENT_PRESET
    )
    working = _normalize_color_inputs(colors, resolved_preset)
    normalized_field = normalize_color_field_name(changed_field)
    previous = (
        _normalize_color_inputs(previous_colors, resolved_preset)
        if previous_colors is not None
        else None
    )
    if normalized_field is None and previous is not None:
        for key in ALLOWED_THEME_COLOR_KEYS:
            if working[key] != previous.get(key):
                normalized_field = COLOR_FIELD_NAMES[key]
                break
    fixed_key = (
        COLOR_FIELD_TO_KEY[normalized_field] if normalized_field is not None else None
    )
    original = dict(working)
    adjustments: list[dict[str, str]] = []

    def apply_change(field_key: str, new_token: str) -> None:
        old_token = working[field_key]
        if old_token == new_token:
            return
        working[field_key] = new_token
        adjustments.append(_adjustment_entry(field_key, old_token, new_token))

    def fail() -> dict[str, Any]:
        return {
            "colors": original,
            "adjustments": [],
            "changed_field": normalized_field,
            "error": _AUTOFIT_UNSOLVABLE_MESSAGE,
        }

    if fixed_key in _CONTRAST_FOREGROUND_KEYS:
        fixed_foreground_token = working[fixed_key]
        other_foreground_keys = tuple(
            key for key in _CONTRAST_FOREGROUND_KEYS if key != fixed_key
        )
        for background_key in _CONTRAST_BACKGROUND_KEYS:
            if _passes_contrast(fixed_foreground_token, working[background_key]):
                continue
            best_background = _choose_background_for_fixed_foreground(
                fixed_foreground_token,
                working[background_key],
                working,
                other_foreground_keys,
            )
            if best_background is None:
                return fail()
            apply_change(background_key, best_background)
    elif not _feasible_foreground_tokens(working["bg"], working["surface"]):
        if fixed_key in _CONTRAST_BACKGROUND_KEYS:
            fixed_background_token = working[fixed_key]
            other_background_key = "surface" if fixed_key == "bg" else "bg"
            fixed_polarity = _token_polarity(fixed_background_token)
            matching_polarity = tuple(
                token
                for token in COLOR_PALETTE
                if _token_polarity(token) == fixed_polarity
                and _pair_feasible_with_change(
                    fixed_key, fixed_background_token, other_background_key, token
                )
            )
            candidates = matching_polarity or tuple(
                token
                for token in COLOR_PALETTE
                if _pair_feasible_with_change(
                    fixed_key, fixed_background_token, other_background_key, token
                )
            )
            if not candidates:
                return fail()
            apply_change(
                other_background_key,
                _best_token(candidates, working[other_background_key]),
            )
        else:
            preserved_background = working["bg"]
            matching_polarity = tuple(
                token
                for token in COLOR_PALETTE
                if _token_polarity(token) == _token_polarity(preserved_background)
                and _feasible_foreground_tokens(preserved_background, token)
            )
            candidates = matching_polarity or tuple(
                token
                for token in COLOR_PALETTE
                if _feasible_foreground_tokens(preserved_background, token)
            )
            if not candidates:
                return fail()
            apply_change("surface", _best_token(candidates, working["surface"]))

    for foreground_key in _CONTRAST_FOREGROUND_KEYS:
        if foreground_key == fixed_key:
            continue
        current_token = working[foreground_key]
        if _passes_contrast(current_token, working["bg"]) and _passes_contrast(
            current_token, working["surface"]
        ):
            continue
        candidates = _feasible_foreground_tokens(working["bg"], working["surface"])
        if not candidates:
            return fail()
        apply_change(foreground_key, _best_token(candidates, current_token))

    if fixed_key is not None and working[fixed_key] != original[fixed_key]:
        return fail()
    if not all(
        _passes_contrast(working[foreground_key], working[background_key])
        for foreground_key in _CONTRAST_FOREGROUND_KEYS
        for background_key in _CONTRAST_BACKGROUND_KEYS
    ):
        return fail()
    return {
        "colors": working,
        "adjustments": adjustments,
        "changed_field": normalized_field,
        "error": None,
    }


def _lowest_contrast(color: str, backgrounds: tuple[str, ...]) -> float:
    return min(contrast_ratio(color, background) for background in backgrounds)


def _ensure_readable(
    preferred_hex: str,
    backgrounds: tuple[str, ...],
    minimum: float = MIN_CONTRAST_RATIO,
) -> str:
    if _lowest_contrast(preferred_hex, backgrounds) >= minimum:
        return preferred_hex

    # Always return the more-readable white/black fallback, even when neither
    # clears the threshold against every background (for example a light page
    # background with a dark card surface). Profile rendering must not fail on
    # legacy or admin-stored configs; the resolver logs the unattainable case.
    return max(
        _FALLBACK_TEXT_COLORS,
        key=lambda color: _lowest_contrast(color, backgrounds),
    )


def _complete_section_order(section_order: list[str]) -> list[str]:
    complete = list(section_order)
    for section in ALLOWED_PROFILE_SECTIONS:
        if section not in complete:
            complete.append(section)
    return complete


def _theme_source(subject: Any) -> tuple[Any | None, int | None]:
    if subject is None:
        return None, None

    customization = getattr(subject, "profile_customization", None)
    if customization is not None:
        return customization, getattr(customization, "user_id", None)

    if hasattr(subject, "theme_config"):
        return subject, getattr(subject, "user_id", None)

    return None, getattr(subject, "pk", None)


def _invalid_config_field(error: ValidationError) -> str:
    try:
        messages = error.message_dict.get("theme_config", [])
    except AttributeError:
        messages = [str(error)]
    if not messages:
        return "theme_config"
    return str(messages[0]).split(":", 1)[0] or "theme_config"


def _has_explicit_accent(raw_config: object) -> bool:
    if not isinstance(raw_config, dict):
        return False
    colors = raw_config.get("colors")
    return isinstance(colors, dict) and "accent" in colors


def resolve_profile_theme(subject: Any) -> dict[str, Any]:
    """Resolve a user or customization into a safe, fully-populated theme.

    Invalid stored config fills defaults and logs only the field/key path plus
    numeric user id. Contrast guardrails fall back to a safe text color.
    """
    source, user_id = _theme_source(subject)
    raw_config = getattr(source, "theme_config", None) if source is not None else None

    validation_failed = False
    try:
        # Structural validation only: already-stored themes that fail contrast
        # fall back per color below instead of discarding the whole theme.
        validated = _normalize_theme_config(raw_config)
    except ValidationError as error:
        validation_failed = True
        logger.warning(
            "identity.profile_theme.invalid_config",
            extra={"user_id": user_id, "field": _invalid_config_field(error)},
        )
        validated = default_theme_config()

    accent_preset = (
        getattr(source, "accent_preset", None) if source is not None else None
    )
    if (
        not isinstance(accent_preset, str)
        or accent_preset not in ALLOWED_ACCENT_PRESETS
    ):
        if accent_preset is not None:
            logger.warning(
                "identity.profile_theme.invalid_field",
                extra={"user_id": user_id, "field": "accent_preset"},
            )
        accent_preset = validated["preset"]

    profile_layout = (
        getattr(source, "profile_layout", None) if source is not None else None
    )
    if (
        not isinstance(profile_layout, str)
        or profile_layout not in ALLOWED_PROFILE_LAYOUTS
    ):
        if profile_layout is not None:
            logger.warning(
                "identity.profile_theme.invalid_field",
                extra={"user_id": user_id, "field": "profile_layout"},
            )
        profile_layout = DEFAULT_PROFILE_LAYOUT

    explicit_accent = (not validation_failed) and _has_explicit_accent(raw_config)
    accent_token = (
        validated["colors"]["accent"]
        if explicit_accent
        else ACCENT_PRESET_TOKENS[accent_preset]
    )

    raw_colors = {
        "bg": COLOR_PALETTE[validated["colors"]["bg"]],
        "surface": COLOR_PALETTE[validated["colors"]["surface"]],
        "text": COLOR_PALETTE[validated["colors"]["text"]],
        "muted": COLOR_PALETTE[validated["colors"]["muted"]],
        "accent": COLOR_PALETTE[accent_token],
    }
    backgrounds = (raw_colors["bg"], raw_colors["surface"])
    colors: dict[str, str] = {}
    for key in ("bg", "surface"):
        colors[key] = raw_colors[key]
    for key in ("text", "muted", "accent"):
        resolved_color = _ensure_readable(raw_colors[key], backgrounds)
        if (
            resolved_color != raw_colors[key]
            or _lowest_contrast(resolved_color, backgrounds) < MIN_CONTRAST_RATIO
        ):
            logger.info(
                "identity.profile_theme.contrast_fallback",
                extra={"user_id": user_id, "field": f"colors.{key}"},
            )
        colors[key] = resolved_color

    typography = validated["typography"]
    layout = validated["layout"]
    visibility = validated["visibility"]
    section_order = _complete_section_order(layout["section_order"])

    css_vars = {
        "--profile-bg": colors["bg"],
        "--profile-surface": colors["surface"],
        "--profile-text": colors["text"],
        "--profile-muted": colors["muted"],
        "--profile-accent": colors["accent"],
        "--nex-dark": _hex_to_rgb_channels(colors["bg"]),
        "--nex-card": _hex_to_rgb_channels(colors["surface"]),
        "--nex-surface": _hex_to_rgb_channels(colors["bg"]),
        "--nex-text": _hex_to_rgb_channels(colors["text"]),
        "--nex-muted": _hex_to_rgb_channels(colors["muted"]),
        "--nex-primary": _hex_to_rgb_channels(colors["accent"]),
        "--profile-heading-font": FONT_STACKS[typography["heading"]],
        "--profile-body-font": FONT_STACKS[typography["body"]],
        "--profile-base-font-size": TYPOGRAPHY_SCALE_SIZES[typography["scale"]],
        "--profile-hero-style": layout["hero_style"],
        "--profile-density": layout["density"],
    }

    return {
        "version": validated["version"],
        "preset": accent_preset,
        "accent_preset": accent_preset,
        "profile_layout": profile_layout,
        "colors": colors,
        "typography": {
            "heading": typography["heading"],
            "body": typography["body"],
            "scale": typography["scale"],
            "heading_font": FONT_STACKS[typography["heading"]],
            "body_font": FONT_STACKS[typography["body"]],
            "base_font_size": TYPOGRAPHY_SCALE_SIZES[typography["scale"]],
        },
        "layout": {
            "hero_style": layout["hero_style"],
            "section_order": section_order,
            "density": layout["density"],
        },
        "visibility": {
            "show_forums": visibility["show_forums"],
            "show_about": visibility["show_about"],
        },
        "css_vars": css_vars,
    }


def increment_profile_theme_counter(preset: str | None = None) -> None:
    """Best-effort aggregate counters for theme saves and preset usage."""
    keys = [PROFILE_THEME_UPDATED_COUNTER]
    if isinstance(preset, str) and preset in ALLOWED_ACCENT_PRESETS:
        keys.append(f"{PROFILE_THEME_PRESET_COUNTER_PREFIX}:{preset}")

    for key in keys:
        try:
            if not cache.add(key, 1, timeout=None):
                cache.incr(key)
        except Exception:
            logger.debug(
                "identity.profile_theme.counter_unavailable",
                extra={"counter_key": key},
            )
