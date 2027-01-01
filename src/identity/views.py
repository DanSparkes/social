import json
import logging
from types import SimpleNamespace
from typing import Any, cast

from django.conf import settings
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
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.views.decorators.http import require_http_methods, require_POST
from forum.content import (
    MentionRenderContext,
    is_empty_rich_text,
    resolve_mention_users,
)
from forum.models import Thread
from forum.utils import (
    can_delete_post,
    create_reply,
    create_thread_for_parent,
    get_recent_activity_for_user,
    get_recent_forums_for_user,
    get_threads_for_parent,
    prefetch_thread_posts,
)
from graph.permissions import (
    action_flags,
    can_manage_profile_thread,
    can_post_on_profile,
    can_reply_to_thread,
    can_view_activity,
    can_view_profile,
    can_view_profile_posts,
)
from graph.services import is_blocked
from identity.access import (
    ACCOUNT_STATE_ACTIVE,
    accept_invitation,
    consume_email_verification_token,
    get_account_state,
    issue_email_verification_token,
    transition_onboarding_step,
    validate_pending_invitation,
)
from identity.forms import (
    PrivacySettingsForm,
    ProfileActivationForm,
    ProfileCustomizationForm,
    ProfileEditForm,
    ProfileSetupForm,
)
from identity.models import (
    ProfileCustomization,
    User,
    UserPrivacySettings,
)
from identity.services import (
    ACCENT_PRESET_TOKENS,
    DEFAULT_ACCENT_PRESET,
    DEFAULT_PROFILE_LAYOUT,
    default_theme_config,
    increment_profile_theme_counter,
    resolve_profile_theme,
)
from identity.tasks import send_email_verification, track_signup
from identity.throttling import check_rate_limit, rate_limit_key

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


_REGISTRATION_SUCCESS_MESSAGE = (
    "Your account has been created. Please check your email to verify your address."
)
_INVALID_INVITATION_MESSAGE = (
    "This invitation link is no longer available. You can request access to join."
)
_ONBOARDING_PROFILE_SAVED_MESSAGE = "Your profile is ready. Welcome to Nexopia!"
_ONBOARDING_INVALID_FORM_MESSAGE = "Please correct the errors below."
_VERIFY_EMAIL_RESEND_SCOPE = "verify_email_resend"
_VERIFY_EMAIL_RESEND_SUCCESS_MESSAGE = (
    "We've sent a new verification email. Please check your inbox."
)
_VERIFY_EMAIL_ALREADY_VERIFIED_MESSAGE = "Your email address is already verified."
_VERIFY_EMAIL_RESEND_RATE_LIMITED_MESSAGE = (
    "Too many verification email requests. Please try again later."
)


def _safe_next_url(request: HttpRequest) -> str | None:
    candidate = request.POST.get("next") or request.GET.get("next")
    if not candidate:
        return None
    if not url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return None
    return candidate


def _redirect_with_next(url_name: str, next_url: str | None) -> HttpResponse:
    target = reverse(url_name)
    if next_url:
        target = f"{target}?{urlencode({'next': next_url})}"
    return redirect(target)


def _schedule_email_verification(user_id: int, raw_token: str) -> None:
    try:
        send_email_verification.delay(user_id, raw_token)
    except Exception as error:
        logger.error(
            "identity.email_verification.enqueue_failed",
            extra={"user_id": user_id, "error_type": type(error).__name__},
        )


def _schedule_track_signup(user_id: int) -> None:
    try:
        track_signup.delay(user_id, source="invite")
    except Exception as error:
        logger.error(
            "identity.registration.track_signup_enqueue_failed",
            extra={"user_id": user_id, "error_type": type(error).__name__},
        )


def _after_registration_commit(user_id: int, raw_token: str) -> None:
    _schedule_email_verification(user_id, raw_token)
    _schedule_track_signup(user_id)


def register(request: HttpRequest, invite_code: str) -> HttpResponse:
    try:
        invitation = validate_pending_invitation(invite_code)
    except ValueError:
        logger.info("identity.registration.invalid_invitation")
        messages.info(request, _INVALID_INVITATION_MESSAGE)
        return redirect("request_access")

    if request.method == "POST":
        form = ProfileSetupForm(request.POST)
        if not form.is_valid():
            logger.info(
                "identity.registration.invalid_form",
                extra={
                    "invitation_id": invitation.pk,
                    "fields": ", ".join(sorted(form.errors.keys())),
                },
            )
        else:
            accept_failed = False
            user = None
            with transaction.atomic():
                user = form.save(commit=False)
                user.email = form.cleaned_data["email"]
                user.onboarding_step = User.OnboardingStep.VERIFY_EMAIL
                user.email_verified_at = None
                user.save()
                try:
                    accept_invitation(invitation.pk, user)
                except ValueError:
                    logger.info(
                        "identity.registration.invitation_accept_failed",
                        extra={"invitation_id": invitation.pk},
                    )
                    transaction.set_rollback(True)
                    accept_failed = True
                else:
                    _, raw_token = issue_email_verification_token(user)
                    transaction.on_commit(
                        lambda: _after_registration_commit(user.pk, raw_token)
                    )
            if accept_failed or user is None:
                messages.error(request, _INVALID_INVITATION_MESSAGE)
                return redirect("request_access")
            logger.info(
                "identity.registration.completed",
                extra={
                    "user_id": user.pk,
                    "invitation_id": invitation.pk,
                },
            )
            messages.success(request, _REGISTRATION_SUCCESS_MESSAGE)
            return redirect("verify_email")
    else:
        form = ProfileSetupForm(initial={"email": invitation.recipient_email or ""})

    return render(
        request, "identity/register.html", {"form": form, "invite_code": invite_code}
    )


@login_required
def verify_email_pending(request: HttpRequest) -> HttpResponse:
    user = cast(User, request.user)
    if user.email_verified_at is not None:
        return redirect("home")
    return render(request, "identity/verify_email_pending.html")


def _verify_email_resend_rate_limited_response(
    retry_after: int,
) -> HttpResponse:
    response = HttpResponse(_VERIFY_EMAIL_RESEND_RATE_LIMITED_MESSAGE, status=429)
    response["Retry-After"] = str(max(1, int(retry_after)))
    return response


@login_required
@require_http_methods(["GET", "POST"])
def verify_email_resend(request: HttpRequest) -> HttpResponse:
    user = cast(User, request.user)
    if request.method == "POST":
        limit = int(settings.VERIFY_EMAIL_RESEND_RATE_LIMIT)
        window = max(1, int(settings.VERIFY_EMAIL_RESEND_RATE_WINDOW))
        try:
            allowed, retry_after = check_rate_limit(
                rate_limit_key(
                    request, _VERIFY_EMAIL_RESEND_SCOPE, identifier=str(user.pk)
                ),
                limit=limit,
                window=window,
            )
        except Exception as error:
            logger.error(
                "identity.email_verification.resend_rate_limit_unavailable",
                extra={
                    "user_id": user.pk,
                    "error_type": type(error).__name__,
                },
            )
            return _verify_email_resend_rate_limited_response(window)
        if not allowed:
            logger.warning(
                "identity.email_verification.resend_rate_limited",
                extra={"user_id": user.pk, "retry_after": retry_after},
            )
            return _verify_email_resend_rate_limited_response(retry_after)

        if user.email_verified_at is not None:
            logger.info(
                "identity.email_verification.resend_skipped_verified",
                extra={"user_id": user.pk},
            )
            messages.info(request, _VERIFY_EMAIL_ALREADY_VERIFIED_MESSAGE)
            return redirect("home")

        _, raw_token = issue_email_verification_token(user)
        transaction.on_commit(lambda: _schedule_email_verification(user.pk, raw_token))
        logger.info("identity.email_verification.resent", extra={"user_id": user.pk})
        messages.success(request, _VERIFY_EMAIL_RESEND_SUCCESS_MESSAGE)
        return redirect("verify_email")

    if user.email_verified_at is not None:
        messages.info(request, _VERIFY_EMAIL_ALREADY_VERIFIED_MESSAGE)
        return redirect("home")
    return render(request, "identity/verify_email_resend.html")


@require_http_methods(["GET"])
def verify_email_token(request: HttpRequest, token: str) -> HttpResponse:
    user = consume_email_verification_token(token)
    if user is None:
        logger.info("identity.email_verification.invalid_token")
        is_authenticated = bool(request.user.is_authenticated)
        return render(
            request,
            "identity/verify_email_invalid.html",
            {
                "is_authenticated": is_authenticated,
                "is_verified": is_authenticated
                and cast(User, request.user).email_verified_at is not None,
            },
        )
    logger.info("identity.email_verification.verified", extra={"user_id": user.pk})
    if request.user.is_authenticated and request.user.pk == user.pk:
        return redirect("onboarding")
    login_url = reverse("login")
    next_url = reverse("onboarding")
    return redirect(f"{login_url}?{urlencode({'next': next_url})}")


@login_required
def onboarding_flow(request: HttpRequest) -> HttpResponse:
    user = cast(User, request.user)
    next_url = _safe_next_url(request)
    state = get_account_state(user)

    if state == ACCOUNT_STATE_ACTIVE:
        return redirect(next_url or "home")

    if user.email_verified_at is None:
        return _redirect_with_next("verify_email", next_url)

    if user.onboarding_step == User.OnboardingStep.VERIFY_EMAIL:
        transition_onboarding_step(user, User.OnboardingStep.PROFILE_SETUP)

    if user.onboarding_step != User.OnboardingStep.PROFILE_SETUP:
        return _redirect_with_next("verify_email", next_url)

    if request.method == "POST":
        form = ProfileActivationForm(request.POST, instance=user)
        if form.is_valid():
            with transaction.atomic():
                user = form.save()
                transition_onboarding_step(user, User.OnboardingStep.COMPLETED)
            messages.success(request, _ONBOARDING_PROFILE_SAVED_MESSAGE)
            return redirect(next_url or "home")
        messages.error(request, _ONBOARDING_INVALID_FORM_MESSAGE)
    else:
        form = ProfileActivationForm(instance=user)

    return render(
        request,
        "identity/onboarding/profile_setup.html",
        {"form": form, "next": next_url or ""},
    )


def login_view(request: HttpRequest) -> HttpResponse:
    """Handle user login"""
    logger.info("Login view accessed", extra={"method": request.method})
    next_url = _safe_next_url(request)
    if request.user.is_authenticated:
        return redirect(next_url or "home")

    if request.method == "POST":
        username = request.POST.get("username")
        password = request.POST.get("password")
        logger.info("Login attempt received", extra={"method": request.method})

        user = authenticate(request, username=username, password=password)
        if user is not None:
            login(request, user)
            logger.info("identity.login.succeeded", extra={"user_id": user.pk})
            return redirect(next_url or "home")
        logger.warning("identity.login.failed")
        messages.error(request, "Invalid username or password")

    return render(request, "dashboard/login.html", {"next": next_url or ""})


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
    # Post-save preview refreshes post only {"preview": "1"}; render the saved
    # state instead of validating a form with no submitted customization fields.
    has_form_fields = any(
        name in request.POST for name in ProfileCustomizationForm.base_fields
    )
    if not has_form_fields:
        return render(
            request,
            PROFILE_CUSTOMIZATION_PREVIEW_TEMPLATE,
            {
                **_preview_context(customization),
                "preview_invalid": False,
                "form": ProfileCustomizationForm(instance=customization),
                "color_adjustments": [],
                "color_values": _saved_color_tokens(customization),
            },
        )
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
            return render(request, "identity/profile_unavailable.html", status=404)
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
    pinned_threads: list[Any] = []
    threads: list[Any] = []
    can_manage_threads: dict[int, bool] = {}
    can_reply_threads: dict[int, bool] = {}
    mention_context = MentionRenderContext(request.user)
    if can_view_posts:
        content_type = ContentType.objects.get_for_model(User)
        is_owner_or_staff = bool(
            request.user.is_authenticated
            and (
                request.user.pk == profile_user.pk
                or request.user.is_staff
                or request.user.is_superuser
            )
        )
        can_see_hidden_posts = is_owner_or_staff
        all_threads = list(
            prefetch_thread_posts(
                get_threads_for_parent(content_type, profile_user.pk),
                include_hidden=can_see_hidden_posts,
            )
        )
        is_staff_viewer = bool(
            getattr(request.user, "is_staff", False)
            or getattr(request.user, "is_superuser", False)
        )
        blocked_authors: dict[Any, bool] = {}
        visible_threads: list[Any] = []
        for thread in all_threads:
            if not is_owner_or_staff and thread.is_hidden:
                continue
            if not is_staff_viewer:
                author_id = getattr(thread.author, "pk", None)
                if author_id not in blocked_authors:
                    blocked_authors[author_id] = is_blocked(viewer, thread.author)
                if blocked_authors[author_id]:
                    continue
            visible_threads.append(thread)
        pinned_threads = sorted(
            [thread for thread in visible_threads if thread.is_pinned],
            key=lambda thread: (
                thread.pinned_at or thread.created_at,
                thread.created_at,
            ),
            reverse=True,
        )
        threads = [thread for thread in visible_threads if not thread.is_pinned]
        threads.sort(key=lambda thread: thread.created_at, reverse=True)
        post_contents: list[str] = []
        for thread in [*pinned_threads, *threads]:
            thread_posts = list(thread.forum_posts.all())
            thread_has_replies = len(thread_posts) > 1
            for index, post in enumerate(thread_posts):
                post.can_like, post.can_report = action_flags(
                    request.user, post, action_cache
                )
                post.can_delete = can_delete_post(
                    request.user,
                    post,
                    thread=thread,
                    is_op=index == 0,
                    thread_has_replies=thread_has_replies,
                )
                post_contents.append(post.content)
            can_manage_threads[thread.pk] = can_manage_profile_thread(
                request.user, thread, audit=False
            )
            can_reply_threads[thread.pk] = can_reply_to_thread(
                request.user, thread, audit=False
            )
        mention_context = MentionRenderContext(
            request.user, resolve_mention_users(post_contents)
        )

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
    recent_activity = (
        get_recent_activity_for_user(request.user, profile_user)
        if can_view_activity_flag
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
            "pinned_threads": pinned_threads,
            "threads": threads,
            "can_manage_threads": can_manage_threads,
            "can_reply_threads": can_reply_threads,
            "mention_context": mention_context,
            "active_forums": active_forums,
            "recent_activity": recent_activity,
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


def _profile_thread_reply_context(
    request: HttpRequest,
    thread: Thread,
    *,
    profile_user: User,
    can_see_hidden_posts: bool,
    reply_error: str = "",
    reply_content: str = "",
) -> dict[str, Any]:
    posts_queryset = thread.forum_posts.select_related("author").order_by("created_at")
    if not can_see_hidden_posts:
        posts_queryset = posts_queryset.filter(is_hidden=False)
    posts = list(posts_queryset)
    action_cache: dict[Any, tuple[bool, bool]] = {}
    thread_has_replies = (
        bool(posts) and thread.forum_posts.exclude(pk=posts[0].pk).exists()
    )
    for index, post in enumerate(posts):
        post_target = cast(Any, post)
        post_target.can_like, post_target.can_report = action_flags(
            request.user, post, action_cache
        )
        post_target.can_delete = can_delete_post(
            request.user,
            post,
            thread=thread,
            is_op=index == 0,
            thread_has_replies=thread_has_replies,
        )
    return {
        "profile_user": profile_user,
        "thread": thread,
        "thread_posts": posts,
        "mention_context": MentionRenderContext(
            request.user, resolve_mention_users([post.content for post in posts])
        ),
        "can_manage_threads": {
            thread.pk: can_manage_profile_thread(request.user, thread, audit=False)
        },
        "can_reply_threads": {
            thread.pk: can_reply_to_thread(request.user, thread, audit=False)
        },
        "reply_error": reply_error,
        "reply_content": reply_content,
    }


PROFILE_THREAD_ACTIONS = {"pin", "unpin", "hide", "unhide", "lock", "unlock"}


@require_POST
def profile_thread_action(
    request: HttpRequest, thread_pk: int, action: str
) -> HttpResponse:
    content_type = ContentType.objects.get_for_model(User)
    with transaction.atomic():
        thread = get_object_or_404(
            Thread.objects.select_related("author").select_for_update(),
            pk=thread_pk,
            content_type=content_type,
        )
        if not request.user.is_authenticated or not can_manage_profile_thread(
            request.user, thread
        ):
            raise Http404
        if action not in PROFILE_THREAD_ACTIONS:
            logger.info(
                "identity.profile_thread.invalid_action",
                extra={
                    "user_id": request.user.pk,
                    "thread_id": thread.pk,
                    "action": action[:50],
                },
            )
            return HttpResponse(status=400)

        update_fields = ["updated_at"]
        if action == "pin":
            thread.is_pinned = True
            thread.pinned_at = timezone.now()
            update_fields.extend(["is_pinned", "pinned_at"])
        elif action == "unpin":
            thread.is_pinned = False
            thread.pinned_at = None
            update_fields.extend(["is_pinned", "pinned_at"])
        elif action == "hide":
            thread.is_hidden = True
            thread.hidden_at = timezone.now()
            thread.hidden_by = request.user
            update_fields.extend(["is_hidden", "hidden_at", "hidden_by"])
        elif action == "unhide":
            thread.is_hidden = False
            thread.hidden_at = None
            thread.hidden_by = None
            update_fields.extend(["is_hidden", "hidden_at", "hidden_by"])
        elif action == "lock":
            thread.is_locked = True
            update_fields.append("is_locked")
        elif action == "unlock":
            thread.is_locked = False
            update_fields.append("is_locked")
        thread.save(update_fields=update_fields)
        logger.info(
            "identity.profile_thread.action",
            extra={
                "user_id": request.user.pk,
                "thread_id": thread.pk,
                "action": action,
            },
        )

    if _is_htmx_request(request):
        response = HttpResponse(status=204)
        response["HX-Refresh"] = "true"
        return response
    owner = get_object_or_404(User, pk=thread.object_id)
    return redirect(reverse("profile", kwargs={"username": owner.username}))


@login_required
@require_POST
def profile_thread_reply(request: HttpRequest, thread_pk: int) -> HttpResponse:
    content_type = ContentType.objects.get_for_model(User)
    thread = get_object_or_404(
        Thread.objects.select_related("author"),
        pk=thread_pk,
        content_type=content_type,
    )
    profile_user = get_object_or_404(User, pk=thread.object_id)
    is_owner_or_staff = bool(
        request.user.pk == profile_user.pk
        or request.user.is_staff
        or request.user.is_superuser
    )
    if not can_view_profile_posts(request.user, profile_user, audit=False):
        logger.info(
            "identity.profile_thread.reply_denied",
            extra={
                "user_id": request.user.pk,
                "thread_id": thread.pk,
                "reason": "profile_posts_hidden",
            },
        )
        raise Http404
    if thread.is_hidden and not is_owner_or_staff:
        logger.info(
            "identity.profile_thread.reply_denied",
            extra={
                "user_id": request.user.pk,
                "thread_id": thread.pk,
                "reason": "hidden_thread",
            },
        )
        raise Http404
    if not can_reply_to_thread(request.user, thread):
        logger.info(
            "identity.profile_thread.reply_denied",
            extra={
                "user_id": request.user.pk,
                "thread_id": thread.pk,
                "reason": "reply_not_permitted",
            },
        )
        raise PermissionDenied

    content = request.POST.get("content", "").strip()
    if is_empty_rich_text(content):
        logger.info(
            "identity.profile_thread.reply_invalid",
            extra={"user_id": request.user.pk, "thread_id": thread.pk},
        )
        status = 200 if _is_htmx_request(request) else 400
        return render(
            request,
            "identity/partials/profile_thread.html",
            _profile_thread_reply_context(
                request,
                thread,
                profile_user=profile_user,
                can_see_hidden_posts=is_owner_or_staff,
                reply_error="Reply content cannot be empty.",
                reply_content=content,
            ),
            status=status,
        )

    viewer = cast(User, request.user)
    post = create_reply(thread, viewer, content)
    logger.info(
        "identity.profile_thread.reply",
        extra={
            "user_id": request.user.pk,
            "thread_id": thread.pk,
            "post_id": post.pk,
        },
    )
    if _is_htmx_request(request):
        return render(
            request,
            "identity/partials/profile_thread.html",
            _profile_thread_reply_context(
                request,
                thread,
                profile_user=profile_user,
                can_see_hidden_posts=is_owner_or_staff,
            ),
        )
    profile_url = reverse("profile", kwargs={"username": profile_user.username})
    return redirect(f"{profile_url}#thread-{thread.pk}")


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

        content_is_empty = is_empty_rich_text(content)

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
                    "submit_label": "Post",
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
        logger.info(
            "identity.profile_post.created",
            extra={
                "actor_id": request.user.pk,
                "profile_owner_id": profile_user.pk,
                "thread_id": thread.pk,
                "post_id": post.pk,
            },
        )

        post_target = cast(Any, post)
        post_target.can_like, post_target.can_report = action_flags(request.user, post)
        post_target.can_delete = can_delete_post(
            request.user,
            post,
            thread=thread,
            is_op=True,
            thread_has_replies=False,
        )

        response = render(
            request,
            "forum/partials/thread_created_response.html",
            {
                "profile_user": profile_user,
                "thread": thread,
                "category": category_proxy,
                "profile_thread_oob": True,
                "thread_posts": [post],
                "can_reply_threads": {
                    thread.pk: can_reply_to_thread(request.user, thread, audit=False)
                },
                "can_manage_threads": {
                    thread.pk: can_manage_profile_thread(
                        request.user, thread, audit=False
                    )
                },
                "post": post,
                "mention_context": MentionRenderContext(
                    request.user, resolve_mention_users([post.content])
                ),
                "hide_title": True,
                "default_title": title,
                "submit_label": "Post",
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
            "submit_label": "Post",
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
