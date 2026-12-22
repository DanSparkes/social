"""Profile customization and theme validation services.

Theme values are stored as bounded allowlist keys rather than raw CSS. The
service validates stored/submitted JSON, resolves it into safe presentation
values (hex colors, font stacks, CSS custom properties), and enforces a WCAG
contrast guardrail with a deterministic fallback.
"""

from __future__ import annotations

import json
import logging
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


def validate_theme_config(raw: object) -> dict[str, Any]:
    """Validate and normalize a theme config, raising ``ValidationError``.

    Missing keys are filled from safe defaults. Unknown keys, disallowed values,
    non-JSON data, and oversized payloads are rejected. Error messages mention
    only the field/key path, never user-supplied values.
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


def _ensure_readable(
    preferred_hex: str,
    backgrounds: tuple[str, ...],
    minimum: float = MIN_CONTRAST_RATIO,
) -> str:
    if all(
        contrast_ratio(preferred_hex, background) >= minimum
        for background in backgrounds
    ):
        return preferred_hex

    fallback = max(
        _FALLBACK_TEXT_COLORS,
        key=lambda color: min(
            contrast_ratio(color, background) for background in backgrounds
        ),
    )
    if (
        min(contrast_ratio(fallback, background) for background in backgrounds)
        < minimum
    ):
        raise ValueError("No safe fallback color meets the contrast threshold.")
    return fallback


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
        validated = validate_theme_config(raw_config)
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
        if resolved_color != raw_colors[key]:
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
