"""Signal handlers that provision default dashboard preference rows."""

from __future__ import annotations

import logging
from typing import Any

from dashboard.models import NotificationPreference
from django.db.models.signals import post_save
from django.dispatch import receiver
from identity.models import User

logger = logging.getLogger(__name__)


@receiver(
    post_save,
    sender=User,
    dispatch_uid="dashboard.create_notification_preference",
)
def create_notification_preference(
    sender: type[User], instance: User, created: bool, **kwargs: Any
) -> None:
    del sender, kwargs
    if not created:
        return
    _, was_created = NotificationPreference.objects.get_or_create(user=instance)
    if not was_created:
        logger.info(
            "dashboard.notification_preference.reused",
            extra={"user_id": instance.pk},
        )
