import logging

from nexopia.celery import app
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail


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
        logging.error(f"track_signup failed: User {user_id} not found.")
        return

    logging.info(f"New User Signup: {user.email} | Source: {source}")

    try:
        send_mail(
            subject="Welcome to Nexopia!",
            message=f"Hello, {user.email} has requested access to the network.",
            from_email=settings.NEXOPIA_EMAIL,
            recipient_list=[settings.NEXOPIA_EMAIL],
            fail_silently=False,
        )
    except Exception as e:
        logging.error(f"Failed to send welcome email to {user_id}: {e}")
