from django.apps import AppConfig
from django.db.models.signals import post_save


class ModerationConfig(AppConfig):
    name = "moderation"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from moderation.models import ModerationAction
        from moderation.notifications import handle_moderation_action_post_save

        post_save.connect(
            handle_moderation_action_post_save,
            sender=ModerationAction,
            dispatch_uid="moderation.action_outcome_notification",
        )
