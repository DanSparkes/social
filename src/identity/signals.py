from __future__ import annotations

import logging
from typing import Any

from django.db.models.signals import post_save
from django.dispatch import receiver
from identity.models import ProfileCustomization, User, UserPrivacySettings

logger = logging.getLogger(__name__)


@receiver(post_save, sender=User, dispatch_uid="identity.create_privacy_settings")
def create_privacy_settings(
    sender: type[User], instance: User, created: bool, **kwargs: Any
) -> None:
    if not created:
        return
    _, was_created = UserPrivacySettings.objects.get_or_create(user=instance)
    if not was_created:
        logger.info(
            "Privacy settings already present for user_id=%s; reused existing row",
            instance.pk,
        )


@receiver(post_save, sender=User, dispatch_uid="identity.create_profile_customization")
def create_profile_customization(
    sender: type[User], instance: User, created: bool, **kwargs: Any
) -> None:
    if not created:
        return
    _, was_created = ProfileCustomization.objects.get_or_create(user=instance)
    if not was_created:
        logger.info(
            "Profile customization already present for user_id=%s; reused existing row",
            instance.pk,
        )
