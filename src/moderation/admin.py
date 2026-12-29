"""Django admin registration for moderation records.

All moderation models are read-only for staff: state changes and audit rows
must flow through ``moderation.services`` so admin cannot fabricate, edit, or
delete audit entries.
"""

from __future__ import annotations

from django.contrib import admin
from graph.admin import ReadOnlyStaffAdmin
from moderation.models import (
    ContentSafetyAssessment,
    ModerationAction,
    Report,
    UserSafetyState,
)


@admin.register(Report)
class ReportAdmin(ReadOnlyStaffAdmin):
    list_display = (
        "id",
        "reporter",
        "content_type",
        "object_id",
        "reason_code",
        "status",
        "severity",
        "created_at",
        "resolved_at",
        "resolved_by",
    )
    list_filter = ("status", "severity", "reason_code", "content_type", "created_at")
    search_fields = ("reporter__username", "details", "reason_code")
    readonly_fields = (
        "id",
        "reporter",
        "content_type",
        "object_id",
        "reason_code",
        "details",
        "status",
        "severity",
        "created_at",
        "updated_at",
        "resolved_at",
        "resolved_by",
    )
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-id")
    list_select_related = ("reporter", "resolved_by", "content_type")


@admin.register(ModerationAction)
class ModerationActionAdmin(ReadOnlyStaffAdmin):
    list_display = (
        "id",
        "report",
        "action_type",
        "source",
        "actor",
        "target_user",
        "target_content_type",
        "object_id",
        "reason_code",
        "created_at",
    )
    list_filter = ("action_type", "source", "target_content_type", "created_at")
    search_fields = (
        "actor__username",
        "target_user__username",
        "report__reporter__username",
        "action_type",
        "reason_code",
    )
    readonly_fields = (
        "id",
        "report",
        "target_content_type",
        "object_id",
        "target_user",
        "action_type",
        "source",
        "actor",
        "reason_code",
        "notes",
        "before_state",
        "after_state",
        "created_at",
    )
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-id")
    list_select_related = ("report", "actor", "target_user", "target_content_type")


@admin.register(ContentSafetyAssessment)
class ContentSafetyAssessmentAdmin(ReadOnlyStaffAdmin):
    list_display = (
        "id",
        "content_type",
        "object_id",
        "provider",
        "decision",
        "toxicity_score",
        "spam_score",
        "sentiment_label",
        "created_at",
    )
    list_filter = ("decision", "provider", "content_type", "created_at")
    search_fields = ("provider", "sentiment_label", "content_type__model")
    readonly_fields = (
        "id",
        "content_type",
        "object_id",
        "provider",
        "toxicity_score",
        "sentiment_score",
        "spam_score",
        "sentiment_label",
        "labels",
        "decision",
        "raw_response",
        "created_at",
    )
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-id")
    list_select_related = ("content_type",)


@admin.register(UserSafetyState)
class UserSafetyStateAdmin(ReadOnlyStaffAdmin):
    list_display = (
        "id",
        "user",
        "is_limited",
        "limited_until",
        "warning_count",
        "last_flagged_at",
        "is_banned",
    )
    list_filter = ("is_limited", "is_banned", "last_flagged_at")
    search_fields = ("user__username",)
    readonly_fields = (
        "id",
        "user",
        "is_limited",
        "limited_until",
        "warning_count",
        "last_flagged_at",
        "is_banned",
    )
    ordering = ("-last_flagged_at", "-id")
    list_select_related = ("user",)
