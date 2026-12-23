from __future__ import annotations

import logging
import re
from typing import Any, cast

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import NON_FIELD_ERRORS
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from identity.models import ProfileCustomization, UserPrivacySettings
from identity.services import (
    ACCENT_PRESET_TOKENS,
    ALLOWED_CHANGED_COLOR_FIELDS,
    ALLOWED_DENSITIES,
    ALLOWED_FONTS,
    ALLOWED_HERO_STYLES,
    ALLOWED_PROFILE_SECTIONS,
    ALLOWED_THEME_COLOR_KEYS,
    ALLOWED_TYPOGRAPHY_SCALES,
    COLOR_FIELD_NAMES,
    COLOR_FIELD_TO_KEY,
    COLOR_PALETTE,
    COLOR_TOKEN_LABELS,
    DEFAULT_ACCENT_PRESET,
    DEFAULT_BODY_FONT,
    DEFAULT_COLORS,
    DEFAULT_DENSITY,
    DEFAULT_HEADING_FONT,
    DEFAULT_HERO_STYLE,
    DEFAULT_SECTION_ORDER,
    MIN_CONTRAST_RATIO,
    THEME_CONFIG_VERSION,
    auto_fit_theme_colors,
    default_theme_config,
    normalize_color_field_name,
    recommended_color_tokens,
    validate_theme_config,
)

User = get_user_model()
logger = logging.getLogger(__name__)

_FORM_FIELD_CLASS = "form-field"
_CHECKBOX_CLASS = "h-4 w-4"
_HTTP_URL_VALIDATOR = URLValidator(schemes=["http", "https"])

_FONT_LABELS: dict[str, str] = {
    "retro-body": "Retro sans (Verdana)",
    "retro-display": "Retro display (Trebuchet)",
    "inter": "Inter",
    "system": "System default",
    "serif": "Serif",
    "mono": "Monospace",
}
_SCALE_LABELS: dict[str, str] = {
    "sm": "Small",
    "md": "Medium",
    "lg": "Large",
}
_HERO_STYLE_LABELS: dict[str, str] = {
    "classic": "Classic",
    "minimal": "Minimal",
    "banner": "Banner",
}
_DENSITY_LABELS: dict[str, str] = {
    "comfortable": "Comfortable",
    "compact": "Compact",
}
_SECTION_LABELS: dict[str, str] = {
    "about": "About",
    "posts": "Posts",
    "activity": "Activity",
    "forums": "Forums",
}
_COLOR_CHOICES: list[tuple[str, str]] = list(COLOR_TOKEN_LABELS.items())
_THEME_PATH_TO_FORM_FIELD: dict[str, str] = {
    "theme_config.preset": "accent_preset",
    "theme_config.colors.bg": "color_bg",
    "theme_config.colors.surface": "color_surface",
    "theme_config.colors.text": "color_text",
    "theme_config.colors.muted": "color_muted",
    "theme_config.colors.accent": "color_accent",
    "theme_config.typography.heading": "heading_font",
    "theme_config.typography.body": "body_font",
    "theme_config.typography.scale": "typography_scale",
    "theme_config.layout.hero_style": "hero_style",
    "theme_config.layout.section_order": "section_order",
    "theme_config.layout.density": "density",
    "theme_config.visibility.show_forums": "show_forums",
    "theme_config.visibility.show_about": "show_about",
}
_CONTRAST_ERROR_PATTERN = re.compile(
    r"^(?P<path>theme_config\.colors\.(?P<foreground>[a-z]+)): "
    r".*contrast with colors\.(?P<background>[a-z]+)\b"
)
_CONTRAST_COLOR_LABELS: dict[str, str] = {
    "text": "Text color",
    "muted": "Muted text color",
    "accent": "Accent color",
    "bg": "Background color",
    "surface": "Surface color",
}
_GENERIC_CONTRAST_MESSAGE = (
    "Some colors are too similar to each other. Choose colors with more contrast "
    "so profile text stays readable "
    f"(at least {MIN_CONTRAST_RATIO:g}:1 contrast)."
)
_GENERIC_THEME_MESSAGE = (
    "Some profile appearance settings are not available. "
    "Choose an option from the list and try again."
)
_COLOR_INVALID_CHOICE_MESSAGE = "Select a valid choice from the available colors."


def _choice_pairs(
    allowed: tuple[str, ...], labels: dict[str, str] | None = None
) -> list[tuple[str, str]]:
    return [
        (value, labels.get(value, value) if labels is not None else value)
        for value in allowed
    ]


def _theme_form_errors(
    error: DjangoValidationError,
) -> tuple[dict[str, list[str]], list[str]]:
    """Map path-only theme validation errors onto owning form fields.

    Validators emit field paths for log safety. User-facing form errors use
    plain-language color labels instead of raw paths, tokens, or hex values.
    """
    field_errors: dict[str, list[str]] = {}
    paths: set[str] = set()
    for message in error.messages:
        rendered = str(message)
        path = rendered.split(":", 1)[0].strip() or "theme_config"
        paths.add(path)
        field_name = _THEME_PATH_TO_FORM_FIELD.get(path, NON_FIELD_ERRORS)
        contrast_match = _CONTRAST_ERROR_PATTERN.match(rendered)
        if contrast_match is not None:
            foreground = contrast_match.group("foreground")
            background = contrast_match.group("background")
            foreground_label = _CONTRAST_COLOR_LABELS.get(foreground)
            background_label = _CONTRAST_COLOR_LABELS.get(background)
            if (
                foreground_label is not None
                and background_label is not None
                and field_name != NON_FIELD_ERRORS
            ):
                field_errors.setdefault(field_name, []).append(
                    f"{foreground_label} is too similar to {background_label}. "
                    "Choose colors with more contrast so profile text stays "
                    f"readable (at least {MIN_CONTRAST_RATIO:g}:1 contrast)."
                )
            else:
                field_errors.setdefault(NON_FIELD_ERRORS, []).append(
                    _GENERIC_CONTRAST_MESSAGE
                )
            continue
        if "contrast" in rendered.lower():
            field_errors.setdefault(NON_FIELD_ERRORS, []).append(
                _GENERIC_CONTRAST_MESSAGE
            )
            continue
        field_errors.setdefault(field_name, []).append(_GENERIC_THEME_MESSAGE)
    return field_errors, sorted(paths)


def _normalized_theme(instance: ProfileCustomization) -> dict[str, Any]:
    raw_config = instance.theme_config
    if not isinstance(raw_config, dict):
        raw_config = {}
    try:
        return validate_theme_config(raw_config)
    except DjangoValidationError:
        return default_theme_config()


def _theme_initial_values(instance: ProfileCustomization) -> dict[str, Any]:
    theme = _normalized_theme(instance)
    preset_token = ACCENT_PRESET_TOKENS.get(
        theme["preset"], ACCENT_PRESET_TOKENS[DEFAULT_ACCENT_PRESET]
    )
    accent_color = theme["colors"]["accent"]
    return {
        "color_bg": theme["colors"]["bg"],
        "color_surface": theme["colors"]["surface"],
        "color_text": theme["colors"]["text"],
        "color_muted": theme["colors"]["muted"],
        "color_accent": "" if accent_color == preset_token else accent_color,
        "heading_font": theme["typography"]["heading"],
        "body_font": theme["typography"]["body"],
        "typography_scale": theme["typography"]["scale"],
        "hero_style": theme["layout"]["hero_style"],
        "density": theme["layout"]["density"],
        "section_order": list(theme["layout"]["section_order"]),
        "show_forums": theme["visibility"]["show_forums"],
        "show_about": theme["visibility"]["show_about"],
    }


def _stored_theme_preset(instance: ProfileCustomization) -> str:
    preset = _normalized_theme(instance)["preset"]
    if not isinstance(preset, str) or preset not in ACCENT_PRESET_TOKENS:
        return DEFAULT_ACCENT_PRESET
    return preset


def _stored_theme_colors(instance: ProfileCustomization) -> dict[str, str]:
    theme = _normalized_theme(instance)
    preset = _stored_theme_preset(instance)
    accent_token = theme["colors"]["accent"]
    return {
        "bg": theme["colors"]["bg"],
        "surface": theme["colors"]["surface"],
        "text": theme["colors"]["text"],
        "muted": theme["colors"]["muted"],
        "accent": (
            accent_token
            if accent_token in COLOR_PALETTE
            else ACCENT_PRESET_TOKENS[preset]
        ),
    }


def _color_field_choices(
    slot: str,
    scheme: dict[str, str],
    *,
    preset: str,
    include_blank: bool = False,
) -> list[Any]:
    recommended = recommended_color_tokens(
        COLOR_FIELD_NAMES[slot], scheme, preset=preset
    )
    recommended_set = set(recommended)
    remaining = [token for token in COLOR_PALETTE if token not in recommended_set]
    choices: list[Any] = []
    if include_blank:
        choices.append(("", "Use accent preset"))
    choices.append(
        (
            "Recommended",
            [(token, COLOR_TOKEN_LABELS[token]) for token in recommended],
        )
    )
    choices.append(
        (
            "All colors",
            [(token, COLOR_TOKEN_LABELS[token]) for token in remaining],
        )
    )
    return choices


class SignUpForm(forms.Form):
    email = forms.EmailField(
        required=True,
        widget=forms.EmailInput(
            attrs={
                "class": "w-full px-4 py-3 rounded-lg bg-gray-50 border border-gray-300 focus:border-blue-500 focus:bg-white focus:ring-2 focus:ring-blue-200 transition duration-200 outline-none",
                "placeholder": "you@example.com",
                "autocomplete": "email",
            }
        ),
    )

    invite_code = forms.CharField(widget=forms.HiddenInput(), required=False)

    class Meta:
        model = User
        fields = ("email", "invite_code")

    def clean_email(self):
        email = self.cleaned_data.get("email")
        if not email:
            raise forms.ValidationError("Email is required.")
        email = email.lower()
        if User.objects.filter(email=email).exists():
            raise forms.ValidationError("This email is already registered.")
        return email


class ProfileSetupForm(UserCreationForm):
    class Meta:
        model = User
        fields = ["username", "bio", "password1", "password2"]

        widgets = {
            "username": forms.TextInput(
                attrs={
                    "class": "w-full px-4 py-3 rounded-lg bg-gray-50 border border-gray-300 focus:border-blue-500 focus:bg-white focus:ring-2 focus:ring-blue-200 transition duration-200 outline-none",
                    "placeholder": "Choose a username...",
                }
            ),
            "password1": forms.PasswordInput(
                attrs={
                    "class": "w-full px-4 py-3 rounded-lg bg-gray-50 border border-gray-300 focus:border-blue-500 focus:bg-white focus:ring-2 focus:ring-blue-200 transition duration-200 outline-none",
                    "placeholder": "Create a password...",
                }
            ),
            "password2": forms.PasswordInput(
                attrs={
                    "class": "w-full px-4 py-3 rounded-lg bg-gray-50 border border-gray-300 focus:border-blue-500 focus:bg-white focus:ring-2 focus:ring-blue-200 transition duration-200 outline-none",
                    "placeholder": "Re-enter password...",
                }
            ),
            "bio": forms.Textarea(
                attrs={
                    "rows": 4,
                    "class": "w-full px-4 py-3 rounded-lg bg-gray-50 border border-gray-300 focus:border-blue-500 focus:bg-white transition outline-none resize-none",
                    "placeholder": "Tell the network who you are...",
                }
            ),
        }

    def save(self, commit=True):
        user = super().save(commit=False)
        password = self.cleaned_data.get("password1")
        if password:
            user.set_password(password)

        if commit:
            user.save()
        return user


class ProfileEditForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ["bio"]

        widgets = {
            "bio": forms.Textarea(
                attrs={
                    "rows": 4,
                    "class": "w-full bg-slate-800/50 rounded-lg px-4 py-3 text-slate-200 placeholder-slate-500 border border-slate-700 focus:border-nex-primary focus:outline-none transition resize-none",
                    "placeholder": "Tell the network who you are...",
                }
            )
        }

    def save(self, commit=True):
        user = super().save(commit=False)
        if commit:
            user.save()
        return user


class PrivacySettingsForm(forms.ModelForm):
    """Plain-language controls for who can see and interact with a user."""

    class Meta:
        model = UserPrivacySettings
        fields = [
            "profile_visibility",
            "profile_posts_visibility",
            "who_can_post_on_profile",
            "who_can_reply_to_my_threads",
            "who_can_mention_me",
            "show_activity",
        ]
        labels = {
            "profile_visibility": "Who can see your profile?",
            "profile_posts_visibility": "Who can see posts in your space?",
            "who_can_post_on_profile": "Who can post in your space?",
            "who_can_reply_to_my_threads": "Who can reply to your threads?",
            "who_can_mention_me": "Who can mention you?",
            "show_activity": "Show your activity",
        }
        help_texts = {
            "profile_visibility": (
                "Choose who can open your profile page. You can change this at "
                "any time."
            ),
            "profile_posts_visibility": (
                "Choose who can see posts in your profile space. This only "
                "affects your space, not public forums."
            ),
            "who_can_post_on_profile": (
                "Choose who can start a conversation in your profile space."
            ),
            "who_can_reply_to_my_threads": (
                "Choose who can reply to discussions you start."
            ),
            "who_can_mention_me": ("Choose who can mention you in posts and replies."),
            "show_activity": (
                "Let others see which forums you have been active in. Keep this "
                "off if you would rather not share that."
            ),
        }
        widgets = {
            "profile_visibility": forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
            "profile_posts_visibility": forms.Select(
                attrs={"class": _FORM_FIELD_CLASS}
            ),
            "who_can_post_on_profile": forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
            "who_can_reply_to_my_threads": forms.Select(
                attrs={"class": _FORM_FIELD_CLASS}
            ),
            "who_can_mention_me": forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
            "show_activity": forms.CheckboxInput(attrs={"class": _CHECKBOX_CLASS}),
        }


class ProfileCustomizationForm(forms.ModelForm):
    """Owner-only profile presentation settings backed by allowlisted tokens."""

    FIELD_GROUPS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
        (
            "appearance",
            "Appearance",
            "Choose a curated accent preset and, if you like, fine-tune the palette colors.",
            (
                "accent_preset",
                "color_accent",
                "color_bg",
                "color_surface",
                "color_text",
                "color_muted",
            ),
        ),
        (
            "typography",
            "Typography",
            "Pick fonts and text size for your profile.",
            ("heading_font", "body_font", "typography_scale"),
        ),
        (
            "layout",
            "Layout",
            "Choose how sections are arranged, how your header looks, and how compact the page feels.",
            ("profile_layout", "hero_style", "density", "section_order"),
        ),
        (
            "sections",
            "Sections",
            "Choose which profile sections appear.",
            ("show_forums", "show_about"),
        ),
        (
            "profile",
            "Profile info",
            "Optional details shown on your profile.",
            ("display_name", "tagline", "location_text", "website_url"),
        ),
    )

    website_url = forms.CharField(
        required=False,
        max_length=200,
        label="Website",
        help_text="Optional. Must start with http:// or https://.",
        widget=forms.URLInput(
            attrs={
                "class": _FORM_FIELD_CLASS,
                "placeholder": "https://example.com",
                "autocomplete": "url",
            }
        ),
        validators=[_HTTP_URL_VALIDATOR],
        error_messages={"invalid": "Enter a complete http:// or https:// web address."},
    )
    color_bg = forms.ChoiceField(
        choices=_COLOR_CHOICES,
        initial=DEFAULT_COLORS["bg"],
        label="Page background",
        error_messages={"invalid_choice": _COLOR_INVALID_CHOICE_MESSAGE},
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    color_surface = forms.ChoiceField(
        choices=_COLOR_CHOICES,
        initial=DEFAULT_COLORS["surface"],
        label="Card surface",
        error_messages={"invalid_choice": _COLOR_INVALID_CHOICE_MESSAGE},
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    color_text = forms.ChoiceField(
        choices=_COLOR_CHOICES,
        initial=DEFAULT_COLORS["text"],
        label="Text color",
        error_messages={"invalid_choice": _COLOR_INVALID_CHOICE_MESSAGE},
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    color_muted = forms.ChoiceField(
        choices=_COLOR_CHOICES,
        initial=DEFAULT_COLORS["muted"],
        label="Muted text color",
        error_messages={"invalid_choice": _COLOR_INVALID_CHOICE_MESSAGE},
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    color_accent = forms.ChoiceField(
        choices=[("", "Use accent preset"), *_COLOR_CHOICES],
        required=False,
        initial="",
        label="Accent color override",
        help_text="Leave this on the preset unless you want a specific accent color.",
        error_messages={"invalid_choice": _COLOR_INVALID_CHOICE_MESSAGE},
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    changed_color = forms.CharField(
        required=False,
        label="Changed color",
        widget=forms.HiddenInput(),
    )
    heading_font = forms.ChoiceField(
        choices=_choice_pairs(ALLOWED_FONTS, _FONT_LABELS),
        initial=DEFAULT_HEADING_FONT,
        label="Heading font",
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    body_font = forms.ChoiceField(
        choices=_choice_pairs(ALLOWED_FONTS, _FONT_LABELS),
        initial=DEFAULT_BODY_FONT,
        label="Body font",
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    typography_scale = forms.ChoiceField(
        choices=_choice_pairs(ALLOWED_TYPOGRAPHY_SCALES, _SCALE_LABELS),
        initial="md",
        label="Text size",
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    hero_style = forms.ChoiceField(
        choices=_choice_pairs(ALLOWED_HERO_STYLES, _HERO_STYLE_LABELS),
        initial=DEFAULT_HERO_STYLE,
        label="Header style",
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    density = forms.ChoiceField(
        choices=_choice_pairs(ALLOWED_DENSITIES, _DENSITY_LABELS),
        initial=DEFAULT_DENSITY,
        label="Spacing density",
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    section_order = forms.MultipleChoiceField(
        choices=_choice_pairs(ALLOWED_PROFILE_SECTIONS, _SECTION_LABELS),
        required=False,
        initial=list(DEFAULT_SECTION_ORDER),
        label="Section order",
        help_text="Checked sections appear first on your profile.",
        widget=forms.CheckboxSelectMultiple,
    )
    show_forums = forms.BooleanField(
        required=False,
        initial=True,
        label="Show forums on your profile",
        help_text="Display the Forums section on your profile.",
        widget=forms.CheckboxInput(attrs={"class": _CHECKBOX_CLASS}),
    )
    show_about = forms.BooleanField(
        required=False,
        initial=True,
        label="Show about section on your profile",
        help_text="Display the About section on your profile.",
        widget=forms.CheckboxInput(attrs={"class": _CHECKBOX_CLASS}),
    )

    class Meta:
        model = ProfileCustomization
        fields = [
            "display_name",
            "tagline",
            "location_text",
            "website_url",
            "accent_preset",
            "profile_layout",
        ]
        labels = {
            "display_name": "Display name",
            "tagline": "Tagline",
            "location_text": "Location",
            "website_url": "Website",
            "accent_preset": "Accent preset",
            "profile_layout": "Profile layout",
        }
        help_texts = {
            "display_name": (
                "Shown at the top of your profile. Leave blank to use your username."
            ),
            "tagline": "A short line about you.",
            "location_text": "Optional, for example a city or region.",
            "website_url": "Optional. Must start with http:// or https://.",
            "accent_preset": "A curated set of theme colors.",
            "profile_layout": "How sections are arranged on your profile.",
        }
        widgets = {
            "display_name": forms.TextInput(
                attrs={
                    "class": _FORM_FIELD_CLASS,
                    "autocomplete": "nickname",
                    "placeholder": "How you want to be shown",
                }
            ),
            "tagline": forms.TextInput(
                attrs={
                    "class": _FORM_FIELD_CLASS,
                    "placeholder": "A line about you",
                }
            ),
            "location_text": forms.TextInput(
                attrs={
                    "class": _FORM_FIELD_CLASS,
                    "autocomplete": "address-level2",
                    "placeholder": "City, region",
                }
            ),
            "accent_preset": forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
            "profile_layout": forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            self.initial = {
                **self.initial,
                **_theme_initial_values(self.instance),
            }
        self.color_adjustments: list[dict[str, str]] = []
        self.resolved_changed_color: str | None = None
        preset = self._current_accent_preset()
        self.adjusted_colors: dict[str, str] = self._current_color_scheme(preset)
        self._configure_color_choices(self.adjusted_colors, preset)

    def _current_accent_preset(self) -> str:
        preset: object = None
        if self.is_bound:
            preset = self.data.get("accent_preset")
        if not isinstance(preset, str) or preset not in ACCENT_PRESET_TOKENS:
            initial_preset = self.initial.get("accent_preset")
            if (
                isinstance(initial_preset, str)
                and initial_preset in ACCENT_PRESET_TOKENS
            ):
                return initial_preset
            return _stored_theme_preset(self.instance)
        return preset

    def _current_color_scheme(self, preset: str) -> dict[str, str]:
        scheme = _stored_theme_colors(self.instance)
        if not self.is_bound:
            return scheme
        for field_name, key in COLOR_FIELD_TO_KEY.items():
            if key == "accent":
                continue
            raw_value = self.data.get(field_name)
            if isinstance(raw_value, str) and raw_value in COLOR_PALETTE:
                scheme[key] = raw_value
        raw_accent = self.data.get("color_accent")
        if isinstance(raw_accent, str) and raw_accent in COLOR_PALETTE:
            scheme["accent"] = raw_accent
        else:
            scheme["accent"] = ACCENT_PRESET_TOKENS[preset]
        return scheme

    def _configure_color_choices(self, scheme: dict[str, str], preset: str) -> None:
        for field_name, key in COLOR_FIELD_TO_KEY.items():
            field = cast(forms.ChoiceField, self.fields[field_name])
            field.choices = _color_field_choices(
                key,
                scheme,
                preset=preset,
                include_blank=(key == "accent"),
            )

    @property
    def field_groups(self) -> list[dict[str, Any]]:
        return [
            {
                "key": key,
                "legend": legend,
                "help": help_text,
                "fields": [self[name] for name in field_names],
            }
            for key, legend, help_text, field_names in self.FIELD_GROUPS
        ]

    def clean_website_url(self) -> str:
        url = str(self.cleaned_data.get("website_url") or "").strip()
        if not url:
            return ""
        try:
            _HTTP_URL_VALIDATOR(url)
        except DjangoValidationError as error:
            raise forms.ValidationError(
                "Enter a complete http:// or https:// web address."
            ) from error
        return url

    def clean(self) -> dict[str, Any]:
        cleaned_data = super().clean() or {}
        required_fields = (
            "accent_preset",
            "profile_layout",
            "color_bg",
            "color_surface",
            "color_text",
            "color_muted",
            "heading_font",
            "body_font",
            "typography_scale",
            "hero_style",
            "density",
        )
        if any(name not in cleaned_data for name in required_fields):
            return cleaned_data

        accent_preset = str(cleaned_data["accent_preset"])
        if accent_preset not in ACCENT_PRESET_TOKENS:
            accent_preset = DEFAULT_ACCENT_PRESET
        submitted_colors: dict[str, str] = {
            "bg": str(cleaned_data["color_bg"]),
            "surface": str(cleaned_data["color_surface"]),
            "text": str(cleaned_data["color_text"]),
            "muted": str(cleaned_data["color_muted"]),
        }
        submitted_accent = str(cleaned_data.get("color_accent") or "")
        if submitted_accent:
            submitted_colors["accent"] = submitted_accent
        raw_changed_color = str(cleaned_data.get("changed_color") or "").strip()
        if raw_changed_color and raw_changed_color not in ALLOWED_CHANGED_COLOR_FIELDS:
            logger.warning(
                "identity.profile_customization.unknown_changed_color",
                extra={
                    "user_id": getattr(self.instance, "user_id", None),
                    "field": "changed_color",
                },
            )
            changed_field = None
        else:
            changed_field = normalize_color_field_name(raw_changed_color)
        previous_colors = _stored_theme_colors(self.instance)
        try:
            fit_result = auto_fit_theme_colors(
                submitted_colors,
                changed_field=changed_field,
                previous_colors=previous_colors,
                preset=accent_preset,
            )
        except ValueError as error:
            logger.warning(
                "identity.profile_customization.invalid_theme",
                extra={
                    "user_id": getattr(self.instance, "user_id", None),
                    "fields": "theme_config.colors",
                },
            )
            raise forms.ValidationError(_GENERIC_THEME_MESSAGE) from error
        if fit_result["error"]:
            logger.warning(
                "identity.profile_customization.auto_fit_failed",
                extra={"user_id": getattr(self.instance, "user_id", None)},
            )
            raise forms.ValidationError(str(fit_result["error"]))

        adjusted_colors = {
            key: str(fit_result["colors"][key]) for key in ALLOWED_THEME_COLOR_KEYS
        }
        selected_sections = set(cleaned_data.get("section_order") or [])
        section_order = [
            section
            for section in ALLOWED_PROFILE_SECTIONS
            if section in selected_sections
        ] or list(DEFAULT_SECTION_ORDER)

        theme_config = {
            "version": THEME_CONFIG_VERSION,
            "preset": accent_preset,
            "colors": adjusted_colors,
            "typography": {
                "heading": str(cleaned_data["heading_font"]),
                "body": str(cleaned_data["body_font"]),
                "scale": str(cleaned_data["typography_scale"]),
            },
            "layout": {
                "hero_style": str(cleaned_data["hero_style"]),
                "section_order": section_order,
                "density": str(cleaned_data["density"]),
            },
            "visibility": {
                "show_forums": bool(cleaned_data.get("show_forums")),
                "show_about": bool(cleaned_data.get("show_about")),
            },
        }
        try:
            validated = validate_theme_config(theme_config)
        except DjangoValidationError as error:
            field_errors, paths = _theme_form_errors(error)
            logger.warning(
                "identity.profile_customization.invalid_theme",
                extra={
                    "user_id": getattr(self.instance, "user_id", None),
                    "fields": ", ".join(paths),
                },
            )
            raise forms.ValidationError(field_errors) from error

        self.color_adjustments = list(fit_result["adjustments"])
        self.resolved_changed_color = fit_result["changed_field"]
        self.adjusted_colors = adjusted_colors
        cleaned_data["theme_config"] = validated
        self.instance.theme_config = validated
        self._apply_adjusted_color_values(
            cleaned_data, adjusted_colors, accent_preset, submitted_accent
        )
        return cleaned_data

    def _apply_adjusted_color_values(
        self,
        cleaned_data: dict[str, Any],
        adjusted_colors: dict[str, str],
        accent_preset: str,
        submitted_accent: str,
    ) -> None:
        self._configure_color_choices(adjusted_colors, accent_preset)
        display_values: dict[str, str] = {
            COLOR_FIELD_NAMES[key]: adjusted_colors[key]
            for key in ALLOWED_THEME_COLOR_KEYS
            if key != "accent"
        }
        preset_accent = ACCENT_PRESET_TOKENS.get(
            accent_preset, ACCENT_PRESET_TOKENS[DEFAULT_ACCENT_PRESET]
        )
        display_values["color_accent"] = (
            ""
            if not submitted_accent and adjusted_colors["accent"] == preset_accent
            else adjusted_colors["accent"]
        )
        display_values["changed_color"] = self.resolved_changed_color or ""
        for field_name, value in display_values.items():
            cleaned_data[field_name] = value
        if self.is_bound and self.data is not None:
            data_copy: Any = self.data
            if hasattr(data_copy, "copy"):
                data_copy = data_copy.copy()
            else:
                data_copy = dict(data_copy)
            for field_name, value in display_values.items():
                data_copy[field_name] = value
            self.data = data_copy
