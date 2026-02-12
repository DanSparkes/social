import logging

from django.contrib import messages
from django.contrib.auth import authenticate, login
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from identity.forms import ProfileEditForm, ProfileSetupForm, SignUpForm
from identity.models import Invitation, User, generate_invite_code
from identity.tasks import track_signup


def register(request, invite_code):
    try:
        invite = Invitation.objects.get(code=invite_code, used_at__isnull=True)
    except Invitation.DoesNotExist:
        return redirect("request_access")
    if request.method == "POST":
        form = ProfileSetupForm(request.POST)
        logging.info(
            f"Registration attempt with email: {request.POST.get('username')} and invite code: {invite_code}"
        )
        if form.is_valid():
            logging.info(
                f"Registration form valid for email: {form.cleaned_data['username']}"
            )
            with transaction.atomic():
                user = form.save(commit=False)
                user.onboarding_step = User.OnboardingStep.PROFILE_SETUP
                user.email = invite.recipient_email
                user.save()
                raw_password = form.cleaned_data["password1"]
                user = authenticate(
                    request, username=user.username, password=raw_password
                )

                invite.used_by = user
                invite.used_at = timezone.now()
                invite.save()

                logging.info(
                    f"User {user.email} registered successfully with invite code: {invite_code}"
                )

                track_signup(user.id, source="invite")

            if user:
                login(request, user)
            return redirect("home")
        else:
            messages.error(request, form.errors)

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
    logging.info(f"Login view accessed with method: {request.method}")
    if request.user.is_authenticated:
        return redirect("home")

    # Resolve 'next' from POST (preferred) or GET and pass to template
    next_param = None
    if request.method == "POST":
        next_param = request.POST.get("next") or request.GET.get("next")
        username = request.POST.get("username")
        password = request.POST.get("password")
        logging.info(f"Login attempt for username: {username} with password {password}")

        user = authenticate(request, username=username, password=password)

        logging.info(
            f"Authentication result for {username}: {'Success' if user else 'Failure'}"
        )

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
            logging.info(f"Access request received from: {email}")
            Invitation.objects.create(
                recipient_email=email, code=generate_invite_code(email)
            )
            messages.success(
                request, "Thank you for your interest! We will get back to you soon."
            )
            return redirect("login")
        else:
            messages.error(request, form.errors)
    else:
        form = SignUpForm()

    return render(request, "identity/request_access.html", {"form": form})


@login_required
def profile_view(request, username):
    """
    Public user profile page.
    """
    profile_user = get_object_or_404(User, username=username)
    return render(request, "identity/profile.html", {"profile_user": profile_user})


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
