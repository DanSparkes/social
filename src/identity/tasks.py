import logging
import smtplib
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.urls import reverse
from identity.models import Invitation, InvitationStatus, User
from nexopia.celery import app

logger = logging.getLogger(__name__)

_EMAIL_TEMPLATE_DIR = "identity/emails"
_ACTIVE_INVITATION_STATUSES: frozenset[str] = frozenset(
    {InvitationStatus.PENDING.value, InvitationStatus.SENT.value}
)
_RETRYABLE_EMAIL_EXCEPTIONS: tuple[type[Exception], ...] = (
    smtplib.SMTPException,
    OSError,
)


def _render_subject(template_name: str, context: dict[str, Any]) -> str:
    return " ".join(render_to_string(template_name, context).split())


def _format_timeout(seconds: int) -> str:
    if seconds >= 3600:
        hours = seconds // 3600
        return f"{hours} hour" if hours == 1 else f"{hours} hours"
    minutes = max(1, (seconds + 59) // 60)
    return f"{minutes} minute" if minutes == 1 else f"{minutes} minutes"


def _send_template_email(
    *,
    subject_template: str,
    body_template: str,
    context: dict[str, Any],
    recipient_list: list[str],
) -> None:
    send_mail(
        subject=_render_subject(subject_template, context),
        message=render_to_string(body_template, context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=recipient_list,
        fail_silently=False,
    )


@app.task(name="identity.tasks.track_signup")
def track_signup(user_id, source="organic"):
    """
    Handles background processing after a user registers.
    Arguments:
    - user_id: We pass ID, not the User object, to avoid 'Pickling' errors.
    - source: Where they came from (invite, organic, ads).
    """

    User = get_user_model()
    try:
        user = User.objects.get(pk=user_id)
    except User.DoesNotExist:
        logger.error(
            "track_signup failed: user not found",
            extra={"user_id": user_id, "source": source},
        )
        return

    logger.info(
        "New user signup recorded",
        extra={"user_id": user.pk, "source": source},
    )

    try:
        send_mail(
            subject="Welcome to Nexopia!",
            message="A new user has requested access to the network.",
            from_email=settings.NEXOPIA_EMAIL,
            recipient_list=[settings.NEXOPIA_EMAIL],
            fail_silently=False,
        )
    except Exception:
        logger.exception(
            "Failed to send welcome email",
            extra={"user_id": user_id},
        )
        raise


@app.task(
    name="identity.tasks.send_request_access_emails",
    autoretry_for=_RETRYABLE_EMAIL_EXCEPTIONS,
    retry_backoff=True,
    max_retries=3,
)
def send_request_access_emails(invitation_id: int) -> None:
    invitation = Invitation.objects.filter(pk=invitation_id).first()
    if invitation is None:
        logger.warning(
            "identity.request_access_email.skipped_missing_invitation",
            extra={"invitation_id": invitation_id},
        )
        return
    recipient = (invitation.recipient_email or "").strip()
    if not recipient:
        logger.warning(
            "identity.request_access_email.skipped_missing_recipient",
            extra={"invitation_id": invitation.pk},
        )
        return
    context: dict[str, Any] = {
        "site_url": settings.SITE_URL,
        "invitation_id": invitation.pk,
        "recipient_email": recipient,
        "notes": invitation.notes,
    }
    # Notify admins first so an admin-send failure retries before the applicant
    # acknowledgement is ever delivered, avoiding duplicate ack emails.
    admin_recipient = (settings.NEXOPIA_EMAIL or "").strip()
    if admin_recipient:
        try:
            _send_template_email(
                subject_template=(
                    f"{_EMAIL_TEMPLATE_DIR}/request_access_admin_subject.txt"
                ),
                body_template=f"{_EMAIL_TEMPLATE_DIR}/request_access_admin_body.txt",
                context=context,
                recipient_list=[admin_recipient],
            )
        except Exception as error:
            logger.error(
                "identity.request_access_email.admin_notification_failed",
                extra={
                    "invitation_id": invitation.pk,
                    "error_type": type(error).__name__,
                },
            )
            raise
    else:
        logger.warning(
            "identity.request_access_email.skipped_missing_admin_recipient",
            extra={"invitation_id": invitation.pk},
        )
    try:
        _send_template_email(
            subject_template=f"{_EMAIL_TEMPLATE_DIR}/request_access_ack_subject.txt",
            body_template=f"{_EMAIL_TEMPLATE_DIR}/request_access_ack_body.txt",
            context=context,
            recipient_list=[recipient],
        )
    except Exception as error:
        logger.error(
            "identity.request_access_email.ack_failed",
            extra={
                "invitation_id": invitation.pk,
                "error_type": type(error).__name__,
            },
        )
        raise


@app.task(
    name="identity.tasks.send_invitation_email",
    autoretry_for=_RETRYABLE_EMAIL_EXCEPTIONS,
    retry_backoff=True,
    max_retries=3,
)
def send_invitation_email(invitation_id: int) -> None:
    invitation = Invitation.objects.filter(pk=invitation_id).first()
    if invitation is None:
        logger.warning(
            "identity.invitation_email.skipped_missing_invitation",
            extra={"invitation_id": invitation_id},
        )
        return
    if invitation.status not in _ACTIVE_INVITATION_STATUSES:
        logger.warning(
            "identity.invitation_email.skipped_stale_status",
            extra={
                "invitation_id": invitation.pk,
                "status": invitation.status,
            },
        )
        return
    recipient = (invitation.recipient_email or "").strip()
    if not recipient:
        logger.warning(
            "identity.invitation_email.skipped_missing_recipient",
            extra={"invitation_id": invitation.pk},
        )
        return
    try:
        registration_path = reverse("register", kwargs={"invite_code": invitation.code})
        context: dict[str, Any] = {
            "site_url": settings.SITE_URL,
            "registration_url": f"{settings.SITE_URL}{registration_path}",
            "expires_at": invitation.expires_at,
        }
        _send_template_email(
            subject_template=f"{_EMAIL_TEMPLATE_DIR}/invitation_subject.txt",
            body_template=f"{_EMAIL_TEMPLATE_DIR}/invitation_body.txt",
            context=context,
            recipient_list=[recipient],
        )
    except Exception as error:
        logger.error(
            "identity.invitation_email.send_failed",
            extra={
                "invitation_id": invitation.pk,
                "error_type": type(error).__name__,
            },
        )
        raise


@app.task(
    name="identity.tasks.send_email_verification",
    autoretry_for=_RETRYABLE_EMAIL_EXCEPTIONS,
    retry_backoff=True,
    max_retries=3,
)
def send_email_verification(user_id: int, token: str) -> None:
    user = User.objects.filter(pk=user_id).first()
    if user is None:
        logger.warning(
            "identity.email_verification.skipped_missing_user",
            extra={"user_id": user_id},
        )
        return
    if not token or not token.strip():
        logger.warning(
            "identity.email_verification.skipped_missing_token",
            extra={"user_id": user.pk},
        )
        return
    recipient = (user.email or "").strip()
    if not recipient:
        logger.warning(
            "identity.email_verification.skipped_missing_recipient",
            extra={"user_id": user.pk},
        )
        return
    if user.email_verified_at is not None:
        logger.warning(
            "identity.email_verification.skipped_already_verified",
            extra={"user_id": user.pk},
        )
        return
    try:
        verification_path = reverse("verify_email_token", kwargs={"token": token})
        timeout = int(settings.EMAIL_VERIFICATION_TOKEN_TIMEOUT)
        context: dict[str, Any] = {
            "site_url": settings.SITE_URL,
            "verification_url": f"{settings.SITE_URL}{verification_path}",
            "expires_in": _format_timeout(timeout),
        }
        _send_template_email(
            subject_template=f"{_EMAIL_TEMPLATE_DIR}/email_verification_subject.txt",
            body_template=f"{_EMAIL_TEMPLATE_DIR}/email_verification_body.txt",
            context=context,
            recipient_list=[recipient],
        )
    except Exception as error:
        logger.error(
            "identity.email_verification.send_failed",
            extra={
                "user_id": user.pk,
                "error_type": type(error).__name__,
            },
        )
        raise


@app.task(
    name="identity.tasks.send_password_reset_email",
    autoretry_for=_RETRYABLE_EMAIL_EXCEPTIONS,
    retry_backoff=True,
    max_retries=3,
)
def send_password_reset_email(user_id: int, uidb64: str, token: str) -> None:
    user = User.objects.filter(pk=user_id).first()
    if user is None:
        logger.warning(
            "identity.password_reset.skipped_missing_user",
            extra={"user_id": user_id},
        )
        return
    if not user.is_active:
        logger.warning(
            "identity.password_reset.skipped_inactive_user",
            extra={"user_id": user.pk},
        )
        return
    if not user.has_usable_password():
        logger.warning(
            "identity.password_reset.skipped_unusable_password",
            extra={"user_id": user.pk},
        )
        return
    recipient = (user.email or "").strip()
    if not recipient:
        logger.warning(
            "identity.password_reset.skipped_missing_recipient",
            extra={"user_id": user.pk},
        )
        return
    if not uidb64.strip() or not token.strip():
        logger.warning(
            "identity.password_reset.skipped_missing_token",
            extra={"user_id": user.pk},
        )
        return
    try:
        reset_path = reverse(
            "password_reset_confirm",
            kwargs={"uidb64": uidb64, "token": token},
        )
        timeout = int(settings.PASSWORD_RESET_TIMEOUT)
        context: dict[str, Any] = {
            "site_url": settings.SITE_URL,
            "reset_url": f"{settings.SITE_URL}{reset_path}",
            "expires_in": _format_timeout(timeout),
        }
        _send_template_email(
            subject_template=f"{_EMAIL_TEMPLATE_DIR}/password_reset_subject.txt",
            body_template=f"{_EMAIL_TEMPLATE_DIR}/password_reset_body.txt",
            context=context,
            recipient_list=[recipient],
        )
    except Exception as error:
        logger.error(
            "identity.password_reset.send_failed",
            extra={
                "user_id": user.pk,
                "error_type": type(error).__name__,
            },
        )
        raise
