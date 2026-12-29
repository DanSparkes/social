"""Moderation data foundation: reports, actions, safety assessments, user state."""

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models
from identity.models import User


class Report(models.Model):
    """A user-submitted report about a piece of content."""

    class ReasonCode(models.TextChoices):
        SPAM = "spam", "Spam"
        HARASSMENT = "harassment", "Harassment"
        HATE = "hate", "Hate"
        SEXUAL = "sexual", "Sexual"
        VIOLENCE = "violence", "Violence"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        TRIAGED = "triaged", "Triaged"
        ACTIONED = "actioned", "Actioned"
        DISMISSED = "dismissed", "Dismissed"

    class Severity(models.TextChoices):
        LOW = "low", "Low"
        MEDIUM = "medium", "Medium"
        HIGH = "high", "High"
        CRITICAL = "critical", "Critical"

    reporter: models.ForeignKey[User | None, User | None] = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="moderation_reports_filed",
    )
    content_type: models.ForeignKey = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        related_name="moderation_reports",
    )
    object_id: models.PositiveIntegerField = models.PositiveIntegerField()
    content_object: GenericForeignKey = GenericForeignKey("content_type", "object_id")
    reason_code: models.CharField = models.CharField(
        max_length=16,
        choices=ReasonCode.choices,
        db_index=True,
    )
    details: models.TextField = models.TextField(blank=True)
    status: models.CharField = models.CharField(
        max_length=16,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
    )
    severity: models.CharField = models.CharField(
        max_length=16,
        choices=Severity.choices,
        default=Severity.LOW,
        db_index=True,
    )
    created_at: models.DateTimeField = models.DateTimeField(auto_now_add=True)
    updated_at: models.DateTimeField = models.DateTimeField(auto_now=True)
    resolved_at: models.DateTimeField = models.DateTimeField(null=True, blank=True)
    resolved_by: models.ForeignKey[User | None, User | None] = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="moderation_reports_resolved",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["content_type", "object_id"],
                name="mod_report_target_idx",
            ),
            models.Index(
                fields=["reporter", "content_type", "object_id", "status"],
                name="mod_report_dedupe_idx",
            ),
            models.Index(
                fields=["status", "created_at"],
                name="mod_report_status_idx",
            ),
        ]

    def __str__(self) -> str:
        # Numeric ids only: avoid leaking reporter or content PII into logs.
        return (
            f"Report {self.pk}: {self.reason_code} on "
            f"{self.content_type_id}:{self.object_id}"
        )


class ModerationAction(models.Model):
    """An auditable moderation action, optionally tied to a report."""

    class ActionType(models.TextChoices):
        HIDE = "hide", "Hide"
        UNHIDE = "unhide", "Unhide"
        WARN = "warn", "Warn"
        LIMIT = "limit", "Limit"
        BAN = "ban", "Ban"
        UNBAN = "unban", "Unban"
        DISMISS_REPORT = "dismiss_report", "Dismiss report"

    class Source(models.TextChoices):
        AI = "ai", "AI"
        ADMIN = "admin", "Admin"
        SYSTEM = "system", "System"

    report: models.ForeignKey[Report | None, Report | None] = models.ForeignKey(
        Report,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="actions",
    )
    target_content_type: models.ForeignKey[ContentType | None, ContentType | None] = (
        models.ForeignKey(
            ContentType,
            on_delete=models.SET_NULL,
            null=True,
            blank=True,
            related_name="+",
        )
    )
    object_id: models.PositiveIntegerField = models.PositiveIntegerField(
        null=True, blank=True
    )
    target_object: GenericForeignKey = GenericForeignKey(
        "target_content_type", "object_id"
    )
    target_user: models.ForeignKey[User | None, User | None] = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="moderation_actions_received",
    )
    action_type: models.CharField = models.CharField(
        max_length=20,
        choices=ActionType.choices,
        db_index=True,
    )
    source: models.CharField = models.CharField(
        max_length=16,
        choices=Source.choices,
        default=Source.ADMIN,
    )
    actor: models.ForeignKey[User | None, User | None] = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="moderation_actions_performed",
    )
    reason_code: models.CharField = models.CharField(max_length=32, blank=True)
    notes: models.TextField = models.TextField(blank=True)
    before_state: models.JSONField = models.JSONField(default=dict)
    after_state: models.JSONField = models.JSONField(default=dict)
    created_at: models.DateTimeField = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["target_content_type", "object_id"],
                name="mod_action_target_idx",
            ),
            models.Index(
                fields=["action_type", "created_at"],
                name="mod_action_type_idx",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"ModerationAction {self.pk}: {self.action_type} "
            f"({self.source}) actor {self.actor_id}"
        )


class ContentSafetyAssessment(models.Model):
    """A stored result from a content safety provider."""

    class Decision(models.TextChoices):
        ALLOW = "allow", "Allow"
        FLAG = "flag", "Flag"
        HOLD = "hold", "Hold"
        REJECT = "reject", "Reject"

    content_type: models.ForeignKey[ContentType | None, ContentType | None] = (
        models.ForeignKey(
            ContentType,
            on_delete=models.SET_NULL,
            null=True,
            blank=True,
            related_name="+",
        )
    )
    object_id: models.PositiveIntegerField = models.PositiveIntegerField(
        null=True, blank=True
    )
    content_object: GenericForeignKey = GenericForeignKey("content_type", "object_id")
    provider: models.CharField = models.CharField(max_length=64)
    toxicity_score: models.FloatField = models.FloatField(null=True, blank=True)
    sentiment_score: models.FloatField = models.FloatField(null=True, blank=True)
    spam_score: models.FloatField = models.FloatField(null=True, blank=True)
    sentiment_label: models.CharField = models.CharField(max_length=32, blank=True)
    labels: models.JSONField = models.JSONField(default=dict)
    decision: models.CharField = models.CharField(
        max_length=16,
        choices=Decision.choices,
        default=Decision.ALLOW,
        db_index=True,
    )
    raw_response: models.JSONField = models.JSONField(default=dict)
    created_at: models.DateTimeField = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["content_type", "object_id"],
                name="mod_assessment_target_idx",
            ),
            models.Index(
                fields=["decision", "created_at"],
                name="mod_assessment_dec_idx",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"ContentSafetyAssessment {self.pk}: {self.provider} "
            f"-> {self.decision} on {self.content_type_id}:{self.object_id}"
        )


class UserSafetyState(models.Model):
    """Per-user safety enforcement state (limits, warnings, bans)."""

    user: models.OneToOneField = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="safety_state",
    )
    is_limited: models.BooleanField = models.BooleanField(default=False)
    limited_until: models.DateTimeField = models.DateTimeField(null=True, blank=True)
    warning_count: models.PositiveIntegerField = models.PositiveIntegerField(default=0)
    last_flagged_at: models.DateTimeField = models.DateTimeField(null=True, blank=True)
    is_banned: models.BooleanField = models.BooleanField(default=False)

    def __str__(self) -> str:
        return f"UserSafetyState: user {self.user_id}"
