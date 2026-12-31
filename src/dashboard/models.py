"""User subscriptions and mutes for the personal feed.

Targets are stored via GenericForeignKey and restricted to an allowlist of
content types so callers cannot subscribe to or mute arbitrary models.
"""

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models

ALLOWED_TARGET_MODELS: frozenset[str] = frozenset(
    {"identity.user", "forum.forumcategory", "forum.thread"}
)


def validate_target(content_type: ContentType | None, object_id: int) -> None:
    """Validate that a target's content type is allowed and its object exists."""
    if content_type is None:
        raise ValidationError({"content_type": "Content type is required."})

    label = f"{content_type.app_label}.{content_type.model}"
    if label not in ALLOWED_TARGET_MODELS:
        raise ValidationError({"content_type": "Unsupported target type."})

    if not object_id:
        raise ValidationError({"object_id": "Object id is required."})

    try:
        content_type.get_object_for_this_type(pk=object_id)
    except (ObjectDoesNotExist, ValueError, TypeError) as exc:
        raise ValidationError({"object_id": "Target object does not exist."}) from exc


class Subscription(models.Model):
    """A user's subscription to a person, forum category, or thread."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="subscriptions",
    )
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "content_type", "object_id"],
                name="subscription_user_target_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["content_type", "object_id"],
                name="subscription_target_idx",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        try:
            content_type = self.content_type
        except ObjectDoesNotExist as exc:
            raise ValidationError(
                {"content_type": "Content type is required."}
            ) from exc
        validate_target(content_type, self.object_id)

    def __str__(self) -> str:
        return (
            f"Subscription {self.pk}: user {self.user_id} on "
            f"{self.content_type_id}:{self.object_id}"
        )


class Mute(models.Model):
    """A user's mute of a person, forum category, or thread."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="mutes",
    )
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")
    reason = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "content_type", "object_id"],
                name="mute_user_target_uniq",
            ),
        ]
        indexes = [
            models.Index(
                fields=["content_type", "object_id"],
                name="mute_target_idx",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        try:
            content_type = self.content_type
        except ObjectDoesNotExist as exc:
            raise ValidationError(
                {"content_type": "Content type is required."}
            ) from exc
        validate_target(content_type, self.object_id)

    def __str__(self) -> str:
        return (
            f"Mute {self.pk}: user {self.user_id} on "
            f"{self.content_type_id}:{self.object_id}"
        )


class Notification(models.Model):
    """An in-app notification addressed to a single recipient.

    Targets use a nullable GenericForeignKey so notices can point at forum
    threads, posts, users, or other models. Access is always re-checked at
    render time because targets can be deleted or become private later.
    """

    class Verb(models.TextChoices):
        REPLY = "reply", "Reply"
        MENTION = "mention", "Mention"
        LIKE = "like", "Like"
        CONNECTION_REQUEST = "connection_request", "Connection request"
        CONNECTION_ACCEPTED = "connection_accepted", "Connection accepted"
        PROFILE_POST = "profile_post", "Profile post"
        MODERATION_ACTION = "moderation_action", "Moderation action"

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="actor_notifications",
    )
    verb = models.CharField(max_length=32, choices=Verb.choices)
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    object_id = models.PositiveBigIntegerField(null=True, blank=True)
    target = GenericForeignKey("content_type", "object_id")
    data = models.JSONField(default=dict, blank=True)
    is_read = models.BooleanField(default=False)
    read_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(
                fields=["recipient", "is_read", "-created_at"],
                name="notif_rec_unread_created_idx",
            ),
            models.Index(
                fields=["recipient", "-created_at"],
                name="notif_rec_created_idx",
            ),
            models.Index(
                fields=["content_type", "object_id"],
                name="notif_target_idx",
            ),
        ]

    def __str__(self) -> str:
        # Numeric ids only: recipient/actor usernames are PII.
        return (
            f"Notification {self.pk}: recipient {self.recipient_id} "
            f"verb {self.verb}"
        )


class NotificationPreference(models.Model):
    """Per-user in-app notification toggles and email placeholders.

    In-app notifications default to enabled for every verb. Email toggles are
    placeholders for a later digest feature and default to disabled.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notification_preference",
    )
    in_app_replies = models.BooleanField(default=True)
    in_app_mentions = models.BooleanField(default=True)
    in_app_connection_requests = models.BooleanField(default=True)
    in_app_connection_accepted = models.BooleanField(default=True)
    in_app_profile_posts = models.BooleanField(default=True)
    in_app_moderation_actions = models.BooleanField(default=True)
    in_app_likes = models.BooleanField(default=True)
    email_replies = models.BooleanField(default=False)
    email_mentions = models.BooleanField(default=False)
    email_connection_requests = models.BooleanField(default=False)
    email_connection_accepted = models.BooleanField(default=False)
    email_profile_posts = models.BooleanField(default=False)
    email_moderation_actions = models.BooleanField(default=False)
    email_likes = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        # User PK only: username and email are PII.
        return f"Notification preferences for user {self.user_id}"
