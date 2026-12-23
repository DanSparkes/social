import json
import logging
from types import SimpleNamespace
from typing import Any

from django.contrib import messages
from django.contrib.auth import authenticate, login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.http import Http404, HttpRequest, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from forum.utils import (
    create_thread_for_parent,
    get_recent_forums_for_user,
    get_threads_for_parent,
    prefetch_thread_posts,
)
from graph.permissions import (
    action_flags,
    can_post_on_profile,
    can_view_activity,
    can_view_profile,
    can_view_profile_posts,
)
from identity.forms import (
    PrivacySettingsForm,
    ProfileCustomizationForm,
    ProfileEditForm,
    ProfileSetupForm,
    SignUpForm,
)
from identity.models import (
    Invitation,
    ProfileCustomization,
    User,
    UserPrivacySettings,
    generate_invite_code,
)
from identity.services import (
    ACCENT_PRESET_TOKENS,
    DEFAULT_ACCENT_PRESET,
    DEFAULT_PROFILE_LAYOUT,
    default_theme_config,
    increment_profile_theme_counter,
    resolve_profile_theme,
)
from identity.tasks import track_signup

logger = logging.getLogger(__name__)

PRIVACY_SETTINGS_TEMPLATE = "identity/privacy_settings.html"
PRIVACY_SETTINGS_PARTIAL_TEMPLATE = "identity/partials/privacy_settings_form.html"
PRIVACY_SETTINGS_UPDATED_EVENT = "identity.privacy_settings.updated"
PRIVACY_SETTINGS_UPDATED_COUNTER = "identity.privacy_settings.updated"
PRIVACY_SETTINGS_SAVED_MESSAGE = "Your privacy settings have been saved."

PROFILE_CUSTOMIZATION_TEMPLATE = "identity/profile_customization.html"
PROFILE_CUSTOMIZATION_PARTIAL_TEMPLATE = (
    "identity/partials/profile_customization_form.html"
)
PROFILE_CUSTOMIZATION_PREVIEW_TEMPLATE = (
    "identity/partials/profile_customization_preview.html"
)
PROFILE_CUSTOMIZATION_UPDATED_EVENT = "identity.profile_customization.updated"
PROFILE_CUSTOMIZATION_RESET_EVENT = "identity.profile_customization.reset"
PROFILE_CUSTOMIZATION_INVALID_EVENT = "identity.profile_customization.invalid"
PROFILE_CUSTOMIZATION_SAVED_MESSAGE = "Your profile customization has been saved."
PROFILE_CUSTOMIZATION_RESET_MESSAGE = (
    "Your profile customization has been reset to the default."
)
PROFILE_CUSTOMIZATION_SAVED_TRIGGER = "profileCustomizationSaved"
_HTTP_URL_VALIDATOR = URLValidator(schemes=["http", "https"])


def register(request, invite_code):
    try:
        invite = Invitation.objects.get(code=invite_code, used_at__isnull=True)
    except Invitation.DoesNotExist:
        return redirect("request_access")
    if request.method == "POST":
        form = ProfileSetupForm(request.POST)
        logger.info("Registration attempt", extra={"invite_code": invite_code})
        if form.is_valid():
            logger.info("Registration form valid", extra={"invite_code": invite_code})
            with transaction.atomic():
                user = form.save(commit=False)
                user.onboarding_step = User.OnboardingStep.PROFILE_SETUP
                user.email = invite.recipient_email
                user.save()
                raw_password = form.cleaned_data["password1"]
                authenticated_user = authenticate(
                    request, username=user.username, password=raw_password
                )
                if authenticated_user is None:
                    logger.error(
                        "Authentication failed after registration",
                        extra={"invite_code": invite_code},
                    )
                    transaction.set_rollback(True)
                    messages.error(
                        request,
                        "Registration could not be completed. Please try signing in.",
                    )
                    return redirect("login")

                invite.used_by = authenticated_user
                invite.used_at = timezone.now()
                invite.save()

                logger.info(
                    "User registered",
                    extra={
                        "user_id": authenticated_user.pk,
                        "invite_code": invite_code,
                    },
                )

                track_signup.delay(authenticated_user.id, source="invite")

            login(request, authenticated_user)
            return redirect("home")
        else:
            messages.error(request, form.errors.as_text())

    else:
        form = ProfileSetupForm(initial={"username": invite.recipient_email})

    return render(
        request, "identity/register.html", {"form": form, "invite_code": invite_code}
    )


@login_required
def onboarding_flow(request):
    user = request.user

    if user.onboarding_step == user.OnboardingStep.COMPLETED:
        return redirect("home")

    if user.onboarding_step == user.OnboardingStep.VERIFY_EMAIL:
        # return render(request, 'identity/onboarding/verify_email_wait.html')
        return redirect("login")

    if user.onboarding_step == user.OnboardingStep.PROFILE_SETUP:
        if request.method == "POST":
            form = ProfileSetupForm(request.POST, request.FILES, instance=user)
            if form.is_valid():
                form.save()
                user.onboarding_step = user.OnboardingStep.COMPLETED
                user.save()
                return redirect("onboarding_flow")
        else:
            form = ProfileSetupForm(instance=user)

        return render(request, "identity/pending_approval.html", {"form": form})


def login_view(request):
    """Handle user login"""
    logger.info("Login view accessed", extra={"method": request.method})
    if request.user.is_authenticated:
        return redirect("home")

    # Resolve 'next' from POST (preferred) or GET and pass to template
    next_param = None
    if request.method == "POST":
        next_param = request.POST.get("next") or request.GET.get("next")
        username = request.POST.get("username")
        password = request.POST.get("password")
        logger.info("Login attempt received", extra={"method": request.method})

        user = authenticate(request, username=username, password=password)
        authenticated = user is not None

        logger.info("Authentication result", extra={"success": authenticated})

        if user is not None:
            login(request, user)
            next_url = next_param or "home"
            return redirect(next_url)
        else:
            messages.error(request, "Invalid username or password")
    else:
        next_param = request.GET.get("next")

    return render(request, "dashboard/login.html", {"next": next_param})


def request_access_view(request):
    if request.method == "POST":
        form = SignUpForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data["email"]
            invitation = Invitation.objects.create(
                recipient_email=email, code=generate_invite_code(email)
            )
            logger.info(
                "Access request recorded", extra={"invitation_id": invitation.pk}
            )
            messages.success(
                request, "Thank you for your interest! We will get back to you soon."
            )
            return redirect("login")
        else:
            messages.error(request, form.errors.as_text())
    else:
        form = SignUpForm()

    return render(request, "identity/request_access.html", {"form": form})


def _is_htmx_request(request: HttpRequest) -> bool:
    return request.headers.get("HX-Request") == "true"


def _increment_privacy_settings_counter() -> None:
    key = PRIVACY_SETTINGS_UPDATED_COUNTER
    try:
        if not cache.add(key, 1, timeout=None):
            cache.incr(key)
    except Exception:
        logger.debug(
            "identity.privacy_settings.counter_unavailable",
            extra={"counter_key": key},
        )


@login_required
def privacy_settings(request: HttpRequest) -> HttpResponse:
    """Let a signed-in user edit their own privacy controls."""
    privacy, _ = UserPrivacySettings.objects.get_or_create(user=request.user)

    if request.method == "POST":
        form = PrivacySettingsForm(request.POST, instance=privacy)
        if form.is_valid():
            with transaction.atomic():
                form.save()
            logger.info(
                PRIVACY_SETTINGS_UPDATED_EVENT,
                extra={"user_id": request.user.pk},
            )
            _increment_privacy_settings_counter()
            if _is_htmx_request(request):
                response = render(
                    request,
                    PRIVACY_SETTINGS_PARTIAL_TEMPLATE,
                    {"form": form, "saved": True},
                )
                response["HX-Trigger"] = "privacySettingsSaved"
                return response
            messages.success(request, PRIVACY_SETTINGS_SAVED_MESSAGE)
            return redirect("privacy_settings")
    else:
        form = PrivacySettingsForm(instance=privacy)

    if _is_htmx_request(request):
        return render(
            request,
            PRIVACY_SETTINGS_PARTIAL_TEMPLATE,
            {"form": form, "saved": False},
        )

    return render(
        request,
        PRIVACY_SETTINGS_TEMPLATE,
        {"form": form, "saved": False},
    )


def _is_truthy(value: object) -> bool:
    return isinstance(value, str) and value.strip().lower() in {
        "1",
        "true",
        "on",
        "yes",
    }


def _is_reset_request(request: HttpRequest) -> bool:
    return request.POST.get("action") == "reset" or _is_truthy(
        request.POST.get("reset")
    )


def _is_preview_request(request: HttpRequest) -> bool:
    return _is_truthy(request.POST.get("preview"))


def _safe_website_url(value: str) -> str:
    candidate = (value or "").strip()
    if not candidate:
        return ""
    try:
        _HTTP_URL_VALIDATOR(candidate)
    except DjangoValidationError:
        return ""
    return candidate


def _preview_context(customization: ProfileCustomization) -> dict[str, Any]:
    theme = resolve_profile_theme(customization)
    return {
        "preview_theme": theme,
        "preview_customization": customization,
        "preview_website_url": _safe_website_url(customization.website_url),
        "preview_section_order": {
            section: index
            for index, section in enumerate(theme["layout"]["section_order"], start=1)
        },
    }


def _saved_color_tokens(customization: ProfileCustomization) -> dict[str, str]:
    initial = ProfileCustomizationForm(instance=customization).initial
    preset = initial.get("accent_preset")
    if not isinstance(preset, str) or preset not in ACCENT_PRESET_TOKENS:
        preset = DEFAULT_ACCENT_PRESET
    accent = initial.get("color_accent")
    if not isinstance(accent, str) or not accent:
        accent = ACCENT_PRESET_TOKENS[preset]
    return {
        "bg": str(initial.get("color_bg", "")),
        "surface": str(initial.get("color_surface", "")),
        "text": str(initial.get("color_text", "")),
        "muted": str(initial.get("color_muted", "")),
        "accent": accent,
    }


def _preview_trigger_payload(form: ProfileCustomizationForm) -> str:
    return json.dumps(
        {
            "profileCustomizationPreviewed": {
                "colors": dict(form.adjusted_colors),
                "adjustments": list(form.color_adjustments),
            }
        }
    )


def _log_invalid_profile_customization(
    request: HttpRequest, form: ProfileCustomizationForm
) -> None:
    logger.info(
        PROFILE_CUSTOMIZATION_INVALID_EVENT,
        extra={
            "user_id": request.user.pk,
            "fields": ", ".join(sorted(form.errors.keys())),
        },
    )


def _render_profile_customization_form(
    request: HttpRequest,
    form: ProfileCustomizationForm,
    *,
    saved: bool,
    reset: bool = False,
) -> HttpResponse:
    response = render(
        request,
        PROFILE_CUSTOMIZATION_PARTIAL_TEMPLATE,
        {
            "form": form,
            "saved": saved,
            "reset": reset,
            "color_adjustments": getattr(form, "color_adjustments", []),
            "color_values": getattr(form, "adjusted_colors", {}),
        },
    )
    if saved:
        response["HX-Trigger"] = PROFILE_CUSTOMIZATION_SAVED_TRIGGER
    return response


def _profile_customization_preview(
    request: HttpRequest, customization: ProfileCustomization
) -> HttpResponse:
    form = ProfileCustomizationForm(request.POST, instance=customization)
    if form.is_valid():
        context = {
            **_preview_context(form.instance),
            "preview_invalid": False,
            "form": form,
            "color_adjustments": form.color_adjustments,
            "color_values": form.adjusted_colors,
        }
        response = render(request, PROFILE_CUSTOMIZATION_PREVIEW_TEMPLATE, context)
        response["HX-Trigger"] = _preview_trigger_payload(form)
        return response
    customization.refresh_from_db()
    context = {
        **_preview_context(customization),
        "preview_invalid": True,
        "form": form,
        "color_adjustments": [],
        "color_values": _saved_color_tokens(customization),
    }
    return render(request, PROFILE_CUSTOMIZATION_PREVIEW_TEMPLATE, context)


def _reset_profile_customization(
    request: HttpRequest, customization: ProfileCustomization
) -> HttpResponse:
    with transaction.atomic():
        customization.display_name = ""
        customization.tagline = ""
        customization.location_text = ""
        customization.website_url = ""
        customization.accent_preset = DEFAULT_ACCENT_PRESET
        customization.profile_layout = DEFAULT_PROFILE_LAYOUT
        customization.theme_config = default_theme_config()
        customization.save()
    logger.info(
        PROFILE_CUSTOMIZATION_RESET_EVENT,
        extra={"user_id": request.user.pk},
    )
    increment_profile_theme_counter()
    if _is_htmx_request(request):
        return _render_profile_customization_form(
            request,
            ProfileCustomizationForm(instance=customization),
            saved=True,
            reset=True,
        )
    messages.success(request, PROFILE_CUSTOMIZATION_RESET_MESSAGE)
    return redirect("profile_customization")


@login_required
def profile_customization(request: HttpRequest) -> HttpResponse:
    """Let a signed-in user edit their own profile customization settings."""
    customization, _ = ProfileCustomization.objects.get_or_create(user=request.user)

    if request.method == "POST":
        if _is_preview_request(request):
            return _profile_customization_preview(request, customization)
        if _is_reset_request(request):
            return _reset_profile_customization(request, customization)

        form = ProfileCustomizationForm(request.POST, instance=customization)
        if form.is_valid():
            preset = str(form.cleaned_data["accent_preset"])
            adjustments = list(form.color_adjustments)
            with transaction.atomic():
                form.save()
            logger.info(
                PROFILE_CUSTOMIZATION_UPDATED_EVENT,
                extra={
                    "user_id": request.user.pk,
                    "preset": preset,
                    "adjusted_fields": ", ".join(
                        str(adjustment["field"]) for adjustment in adjustments
                    ),
                },
            )
            increment_profile_theme_counter(preset)
            if _is_htmx_request(request):
                return _render_profile_customization_form(request, form, saved=True)
            messages.success(request, PROFILE_CUSTOMIZATION_SAVED_MESSAGE)
            return redirect("profile_customization")

        _log_invalid_profile_customization(request, form)
        if _is_htmx_request(request):
            return _render_profile_customization_form(request, form, saved=False)
        customization.refresh_from_db()
    else:
        if _is_truthy(request.GET.get("preview")):
            stored_form = ProfileCustomizationForm(instance=customization)
            return render(
                request,
                PROFILE_CUSTOMIZATION_PREVIEW_TEMPLATE,
                {
                    **_preview_context(customization),
                    "form": stored_form,
                    "color_adjustments": [],
                    "color_values": _saved_color_tokens(customization),
                },
            )
        form = ProfileCustomizationForm(instance=customization)

    if _is_htmx_request(request):
        return _render_profile_customization_form(request, form, saved=False)

    return render(
        request,
        PROFILE_CUSTOMIZATION_TEMPLATE,
        {
            "form": form,
            "saved": False,
            "color_adjustments": getattr(form, "color_adjustments", []),
            "color_values": getattr(form, "adjusted_colors", {}),
            **_preview_context(customization),
        },
    )


def profile_view(request, username):
    """User profile page, gated by the owner's privacy settings."""
    profile_user = get_object_or_404(User, username=username)
    can_view = can_view_profile(request.user, profile_user)
    if not can_view:
        if request.user.is_authenticated:
            raise Http404
        return redirect_to_login(request.get_full_path())

    viewer = request.user
    is_own_profile = bool(viewer.is_authenticated and viewer.pk == profile_user.pk)
    if viewer.is_authenticated and not is_own_profile:
        from dashboard.services import is_muted, is_subscribed

        is_subscribed_flag = is_subscribed(viewer, profile_user)
        is_muted_flag = is_muted(viewer, profile_user)
    else:
        is_subscribed_flag = False
        is_muted_flag = False
    profile_content_type_id = ContentType.objects.get_for_model(User).pk

    can_view_posts = can_view_profile_posts(request.user, profile_user, audit=False)
    action_cache: dict[Any, tuple[bool, bool]] = {}
    if can_view_posts:
        content_type = ContentType.objects.get_for_model(User)
        threads = list(
            prefetch_thread_posts(get_threads_for_parent(content_type, profile_user.pk))
        )
        for thread in threads:
            for post in thread.forum_posts.all():
                post.can_like, post.can_report = action_flags(
                    request.user, post, action_cache
                )
    else:
        threads = []

    can_view_activity_flag = can_view_activity(request.user, profile_user, audit=False)
    profile_customization = getattr(profile_user, "profile_customization", None)
    profile_theme = resolve_profile_theme(profile_user)
    display_name = (
        (profile_customization.display_name or "").strip()
        if profile_customization is not None
        else ""
    )
    profile_display_name = display_name or profile_user.username
    profile_website_url = (
        _safe_website_url(profile_customization.website_url)
        if profile_customization is not None
        else ""
    )
    profile_section_order = {
        section: index
        for index, section in enumerate(
            profile_theme["layout"]["section_order"], start=1
        )
    }
    active_forums = (
        get_recent_forums_for_user(profile_user)
        if can_view_activity_flag and profile_theme["visibility"]["show_forums"]
        else []
    )
    return render(
        request,
        "identity/profile.html",
        {
            "profile_user": profile_user,
            "profile_theme": profile_theme,
            "profile_customization": profile_customization,
            "profile_display_name": profile_display_name,
            "profile_website_url": profile_website_url,
            "profile_section_order": profile_section_order,
            "threads": threads,
            "active_forums": active_forums,
            "can_view_profile": can_view,
            "can_view_profile_posts": can_view_posts,
            "can_post_on_profile": can_post_on_profile(
                request.user, profile_user, audit=False
            ),
            "can_view_activity": can_view_activity_flag,
            "is_own_profile": is_own_profile,
            "is_subscribed": is_subscribed_flag,
            "is_muted": is_muted_flag,
            "content_type_id": profile_content_type_id,
        },
    )


def _profile_thread_parent(profile_user: User) -> SimpleNamespace:
    return SimpleNamespace(pk=profile_user.pk, slug=f"profile-{profile_user.pk}")


@login_required
def create_profile_thread(request, user_id: int):
    """Give profiles their own forum thread creation flow."""

    profile_user = get_object_or_404(User, pk=user_id)
    if not can_post_on_profile(request.user, profile_user):
        raise PermissionDenied("You cannot post in this profile space.")
    content_type = ContentType.objects.get_for_model(User)
    category_proxy = _profile_thread_parent(profile_user)

    if request.method == "POST":
        title = request.POST.get("title", "").strip()
        content = request.POST.get("content", "").strip()

        empty_quill = {"<p><br></p>", "<p></p>", ""}
        content_is_empty = content in empty_quill

        errors = {}
        if not title:
            title = f"Post in {profile_user.username}'s space"
        if content_is_empty:
            errors["content"] = "Post content is required."

        if errors:
            return render(
                request,
                "forum/partials/create_thread_form.html",
                {
                    "errors": errors,
                    "title": title,
                    "content": content,
                    "category": category_proxy,
                    "hide_title": True,
                    "default_title": title,
                },
            )

        with transaction.atomic():
            thread, post = create_thread_for_parent(
                request.user,
                content_type,
                profile_user.pk,
                title,
                content,
            )

        post.can_like, post.can_report = action_flags(request.user, post)

        response = render(
            request,
            "forum/partials/thread_created_response.html",
            {
                "thread": thread,
                "category": category_proxy,
                "include_post_card_oob": True,
                "post": post,
                "hide_title": True,
                "default_title": title,
            },
        )
        response["HX-Trigger"] = json.dumps(
            {"threadCreated": {"id": thread.pk}, "close-modal": True}
        )
        return response

    return render(
        request,
        "forum/partials/create_thread_form.html",
        {
            "category": category_proxy,
            "hide_title": True,
            "default_title": f"Post in {profile_user.username}'s space",
        },
    )


@login_required
def profile_edit_view(request, username):
    """
    HTMX endpoint to render and handle profile edit form.
    """
    profile_user = get_object_or_404(User, username=username)

    # Only allow users to edit their own profile
    if request.user != profile_user:
        return HttpResponseForbidden("You cannot edit another user's profile.")

    if request.method == "POST":
        form = ProfileEditForm(request.POST, instance=profile_user)
        if form.is_valid():
            form.save()
            messages.success(request, "Profile updated successfully!")
            return render(
                request,
                "identity/partials/profile_edit_form.html",
                {
                    "form": ProfileEditForm(instance=profile_user),
                    "profile_user": profile_user,
                },
            )
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        form = ProfileEditForm(instance=profile_user)

    return render(
        request,
        "identity/partials/profile_edit_form.html",
        {"form": form, "profile_user": profile_user},
    )
