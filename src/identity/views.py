import json
import logging
from types import SimpleNamespace

from django.contrib import messages
from django.contrib.auth import authenticate, login
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from forum.utils import (
    create_thread_for_parent,
    get_recent_forums_for_user,
    get_threads_for_parent,
    prefetch_thread_posts,
)
from identity.forms import ProfileEditForm, ProfileSetupForm, SignUpForm
from identity.models import Invitation, User, generate_invite_code
from identity.tasks import track_signup

logger = logging.getLogger(__name__)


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


@login_required
def profile_view(request, username):
    """
    Public user profile page.
    """
    profile_user = get_object_or_404(User, username=username)
    content_type = ContentType.objects.get_for_model(User)
    threads = prefetch_thread_posts(
        get_threads_for_parent(content_type, profile_user.pk)
    )
    active_forums = get_recent_forums_for_user(profile_user)
    return render(
        request,
        "identity/profile.html",
        {
            "profile_user": profile_user,
            "threads": threads,
            "active_forums": active_forums,
        },
    )


def _profile_thread_parent(profile_user: User) -> SimpleNamespace:
    return SimpleNamespace(pk=profile_user.pk, slug=f"profile-{profile_user.pk}")


@login_required
def create_profile_thread(request, user_id: int):
    """Give profiles their own forum thread creation flow."""

    profile_user = get_object_or_404(User, pk=user_id)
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
