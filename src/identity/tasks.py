import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from nexopia.celery import app

logger = logging.getLogger(__name__)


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
