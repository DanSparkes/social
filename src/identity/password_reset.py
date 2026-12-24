"""Password reset request, confirmation, and completion views."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from django.conf import settings
from django.contrib.auth.forms import PasswordResetForm, SetPasswordForm
from django.contrib.auth.tokens import (
    PasswordResetTokenGenerator,
    default_token_generator,
)
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import DataError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods
from identity.models import User
from identity.tasks import send_password_reset_email
from identity.throttling import check_rate_limit, rate_limit_key

logger = logging.getLogger(__name__)

RESET_RATE_LIMIT_SCOPE = "password_reset"
RESET_REQUEST_TEMPLATE = "registration/password_reset_form.html"
RESET_DONE_TEMPLATE = "registration/password_reset_done.html"
RESET_CONFIRM_TEMPLATE = "registration/password_reset_confirm.html"
RESET_COMPLETE_TEMPLATE = "registration/password_reset_complete.html"
RESET_RATE_LIMIT_MESSAGE = "Too many password reset requests. Please try again later."


class AsyncPasswordResetForm(PasswordResetForm):
    """Password reset form that hands delivery to the Celery task queue."""

    def get_users(self, email: str) -> Iterable[User]:
        for user in super().get_users(email):
            if (user.email or "").strip():
                yield user

    def save(
        self,
        domain_override: str | None = None,
        subject_template_name: str = "registration/password_reset_subject.txt",
        email_template_name: str = "registration/password_reset_email.html",
        use_https: bool = False,
        token_generator: PasswordResetTokenGenerator = default_token_generator,
        from_email: str | None = None,
        request: HttpRequest | None = None,
        html_email_template_name: str | None = None,
        extra_email_context: dict[str, str] | None = None,
    ) -> None:
        email = self.cleaned_data["email"]
        users = list(self.get_users(email))
        for user in users:
            uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
            token = token_generator.make_token(user)
            send_password_reset_email.delay(user.pk, uidb64, token)
            logger.info(
                "identity.password_reset.enqueued",
                extra={"user_id": user.pk},
            )
        if not users:
            logger.info("identity.password_reset.skipped_no_eligible_user")


def _rate_limit_response(retry_after: int) -> HttpResponse:
    response = HttpResponse(RESET_RATE_LIMIT_MESSAGE, status=429)
    response["Retry-After"] = str(max(1, retry_after))
    return response


def _check_reset_request_rate_limit(request: HttpRequest) -> tuple[bool, int]:
    limit = int(settings.PASSWORD_RESET_RATE_LIMIT)
    window = int(settings.PASSWORD_RESET_RATE_WINDOW)
    key = rate_limit_key(request, RESET_RATE_LIMIT_SCOPE)
    try:
        return check_rate_limit(key, limit=limit, window=window)
    except Exception:
        logger.exception("identity.password_reset.rate_limit_unavailable")
        return False, max(1, window)


def _get_reset_user(uidb64: str) -> User | None:
    try:
        uid = urlsafe_base64_decode(uidb64).decode("utf-8")
        pk = User._meta.pk.to_python(uid)
        if not isinstance(pk, int):
            return None
        return User.objects.filter(pk=pk).first()
    except (
        DjangoValidationError,
        DataError,
        OverflowError,
        TypeError,
        ValueError,
    ):
        return None


@sensitive_post_parameters("email")
@require_http_methods(["GET", "POST"])
def password_reset_request(request: HttpRequest) -> HttpResponse:
    if request.method == "POST":
        allowed, retry_after = _check_reset_request_rate_limit(request)
        if not allowed:
            logger.warning(
                "identity.password_reset.rate_limited",
                extra={"retry_after": retry_after},
            )
            return _rate_limit_response(retry_after)

        form = AsyncPasswordResetForm(request.POST)
        if form.is_valid():
            form.save(request=request)
            return redirect("password_reset_done")
        logger.info("identity.password_reset.invalid_email")
    else:
        form = AsyncPasswordResetForm()

    return render(request, RESET_REQUEST_TEMPLATE, {"form": form})


@require_http_methods(["GET"])
def password_reset_done(request: HttpRequest) -> HttpResponse:
    return render(request, RESET_DONE_TEMPLATE)


@sensitive_post_parameters("new_password1", "new_password2")
@require_http_methods(["GET", "POST"])
@never_cache
def password_reset_confirm(
    request: HttpRequest, uidb64: str, token: str
) -> HttpResponse:
    user = _get_reset_user(uidb64)
    if user is None or not default_token_generator.check_token(user, token):
        extra: dict[str, Any] = {}
        if user is not None:
            extra["user_id"] = user.pk
        logger.info("identity.password_reset.invalid_link", extra=extra)
        return render(
            request,
            RESET_CONFIRM_TEMPLATE,
            {"validlink": False},
        )

    if request.method == "POST":
        form = SetPasswordForm(user, request.POST)
        if form.is_valid():
            saved_user = form.save()
            logger.info(
                "identity.password_reset.completed",
                extra={"user_id": saved_user.pk},
            )
            return redirect("password_reset_complete")
        logger.info(
            "identity.password_reset.invalid_password",
            extra={"user_id": user.pk},
        )
    else:
        form = SetPasswordForm(user)

    return render(
        request,
        RESET_CONFIRM_TEMPLATE,
        {
            "validlink": True,
            "form": form,
            "uidb64": uidb64,
            "token": token,
        },
    )


@require_http_methods(["GET"])
def password_reset_complete(request: HttpRequest) -> HttpResponse:
    return render(request, RESET_COMPLETE_TEMPLATE)
