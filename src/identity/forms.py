from __future__ import annotations

import logging
from typing import Any

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from identity.models import ProfileCustomization, UserPrivacySettings
from identity.services import (
    ACCENT_PRESET_TOKENS,
    ALLOWED_DENSITIES,
    ALLOWED_FONTS,
    ALLOWED_HERO_STYLES,
    ALLOWED_PROFILE_SECTIONS,
    ALLOWED_TYPOGRAPHY_SCALES,
    COLOR_PALETTE,
    DEFAULT_ACCENT_PRESET,
    DEFAULT_BODY_FONT,
    DEFAULT_COLORS,
    DEFAULT_DENSITY,
    DEFAULT_HEADING_FONT,
    DEFAULT_HERO_STYLE,
    DEFAULT_SECTION_ORDER,
    THEME_CONFIG_VERSION,
    default_theme_config,
    validate_theme_config,
)

User = get_user_model()
logger = logging.getLogger(__name__)

_PRIVACY_SELECT_CLASS = (
    "w-full bg-slate-800/50 rounded-lg px-4 py-3 text-slate-200 "
    "border border-slate-700 focus:border-nex-primary focus:outline-none transition"
)
_PRIVACY_CHECKBOX_CLASS = (
    "h-4 w-4 rounded border-slate-600 bg-slate-800 text-nex-primary "
    "focus:ring-nex-primary"
)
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
_COLOR_CHOICES: list[tuple[str, str]] = [
    (key, key.replace("-", " ").title()) for key in COLOR_PALETTE
]


def _choice_pairs(
    allowed: tuple[str, ...], labels: dict[str, str] | None = None
) -> list[tuple[str, str]]:
    return [
        (value, labels.get(value, value) if labels is not None else value)
        for value in allowed
    ]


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
            "profile_visibility": forms.Select(attrs={"class": _PRIVACY_SELECT_CLASS}),
            "profile_posts_visibility": forms.Select(
                attrs={"class": _PRIVACY_SELECT_CLASS}
            ),
            "who_can_post_on_profile": forms.Select(
                attrs={"class": _PRIVACY_SELECT_CLASS}
            ),
            "who_can_reply_to_my_threads": forms.Select(
                attrs={"class": _PRIVACY_SELECT_CLASS}
            ),
            "who_can_mention_me": forms.Select(attrs={"class": _PRIVACY_SELECT_CLASS}),
            "show_activity": forms.CheckboxInput(
                attrs={"class": _PRIVACY_CHECKBOX_CLASS}
            ),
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
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    color_surface = forms.ChoiceField(
        choices=_COLOR_CHOICES,
        initial=DEFAULT_COLORS["surface"],
        label="Card surface",
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    color_text = forms.ChoiceField(
        choices=_COLOR_CHOICES,
        initial=DEFAULT_COLORS["text"],
        label="Text color",
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    color_muted = forms.ChoiceField(
        choices=_COLOR_CHOICES,
        initial=DEFAULT_COLORS["muted"],
        label="Muted text color",
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
    )
    color_accent = forms.ChoiceField(
        choices=[("", "Use accent preset"), *_COLOR_CHOICES],
        required=False,
        initial="",
        label="Accent color override",
        help_text="Leave this on the preset unless you want a specific accent color.",
        widget=forms.Select(attrs={"class": _FORM_FIELD_CLASS}),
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
        colors: dict[str, str] = {
            "bg": str(cleaned_data["color_bg"]),
            "surface": str(cleaned_data["color_surface"]),
            "text": str(cleaned_data["color_text"]),
            "muted": str(cleaned_data["color_muted"]),
        }
        accent_color = cleaned_data.get("color_accent")
        if accent_color:
            colors["accent"] = str(accent_color)

        selected_sections = set(cleaned_data.get("section_order") or [])
        section_order = [
            section
            for section in ALLOWED_PROFILE_SECTIONS
            if section in selected_sections
        ] or list(DEFAULT_SECTION_ORDER)

        theme_config = {
            "version": THEME_CONFIG_VERSION,
            "preset": accent_preset,
            "colors": colors,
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
            paths = sorted(
                {
                    str(message).split(":", 1)[0].strip() or "theme_config"
                    for message in error.messages
                }
            )
            logger.warning(
                "identity.profile_customization.invalid_theme",
                extra={
                    "user_id": getattr(self.instance, "user_id", None),
                    "fields": ", ".join(paths),
                },
            )
            raise forms.ValidationError({"theme_config": error.messages}) from error

        cleaned_data["theme_config"] = validated
        self.instance.theme_config = validated
        return cleaned_data
