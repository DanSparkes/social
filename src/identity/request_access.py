"""Public request-access form and invitation intake."""

from __future__ import annotations

import logging

from django import forms
from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from identity.models import Invitation, InvitationStatus, generate_invite_code
from identity.tasks import send_request_access_emails
from identity.throttling import check_rate_limit, rate_limit_key

logger = logging.getLogger(__name__)

REQUEST_ACCESS_SCOPE = "request_access"
REQUEST_ACCESS_TEMPLATE = "identity/request_access.html"
REQUEST_ACCESS_SUCCESS_MESSAGE = (
    "Thank you for your interest! We will get back to you soon."
)
REQUEST_ACCESS_RATE_LIMITED_MESSAGE = (
    "Too many access requests. Please try again later."
)
_DEFAULT_RATE_LIMIT = 5
_DEFAULT_RATE_WINDOW = 3600


class RequestAccessForm(forms.Form):
    email = forms.EmailField(
        label="Email",
        widget=forms.EmailInput(
            attrs={
                "class": "form-field",
                "placeholder": "Enter your email",
                "autocomplete": "email",
            }
        ),
    )
    reason = forms.CharField(
        label="Reason (optional)",
        required=False,
        max_length=1000,
        widget=forms.Textarea(
            attrs={
                "class": "form-field",
                "rows": 3,
                "placeholder": "Optional - anything we should know?",
            }
        ),
    )

    def clean_email(self) -> str:
        email = str(self.cleaned_data.get("email") or "")
        return email.strip().lower()


def _rate_limited_response(retry_after: int) -> HttpResponse:
    response = HttpResponse(REQUEST_ACCESS_RATE_LIMITED_MESSAGE, status=429)
    response["Retry-After"] = str(max(1, retry_after))
    return response


def _enforce_rate_limit(request: HttpRequest) -> HttpResponse | None:
    limit = _DEFAULT_RATE_LIMIT
    window = _DEFAULT_RATE_WINDOW
    try:
        limit = int(getattr(settings, "REQUEST_ACCESS_RATE_LIMIT", _DEFAULT_RATE_LIMIT))
        window = max(
            1,
            int(
                getattr(
                    settings,
                    "REQUEST_ACCESS_RATE_WINDOW",
                    _DEFAULT_RATE_WINDOW,
                )
            ),
        )
        allowed, retry_after = check_rate_limit(
            rate_limit_key(request, REQUEST_ACCESS_SCOPE),
            limit=limit,
            window=window,
        )
    except Exception as error:
        logger.error(
            "identity.request_access.rate_limit_unavailable",
            extra={"error_type": type(error).__name__},
        )
        return _rate_limited_response(window)
    if allowed:
        return None
    logger.warning(
        "identity.request_access.rate_limited",
        extra={
            "limit": limit,
            "window": window,
            "retry_after": retry_after,
        },
    )
    return _rate_limited_response(retry_after)


def request_access_view(request: HttpRequest) -> HttpResponse:
    if request.method == "POST":
        rate_limited_response = _enforce_rate_limit(request)
        if rate_limited_response is not None:
            return rate_limited_response

        form = RequestAccessForm(request.POST)
        if form.is_valid():
            email = str(form.cleaned_data["email"]).strip().lower()
            reason = str(form.cleaned_data.get("reason") or "").strip()
            with transaction.atomic():
                invitation = Invitation.objects.create(
                    code=generate_invite_code(email),
                    recipient_email=email,
                    status=InvitationStatus.PENDING,
                    notes=reason,
                )
                invitation_id = invitation.pk
                transaction.on_commit(
                    lambda: send_request_access_emails.delay(invitation_id)
                )
            logger.info(
                "identity.request_access.submitted",
                extra={"invitation_id": invitation_id},
            )
            messages.success(request, REQUEST_ACCESS_SUCCESS_MESSAGE)
            return redirect("login")
    else:
        form = RequestAccessForm()

    return render(request, REQUEST_ACCESS_TEMPLATE, {"form": form})
