from django.contrib import admin
from django.db.models import Model
from django.http import HttpRequest

from .models import Mute, Notification, NotificationPreference, Subscription


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "content_type", "object_id", "created_at")
    list_filter = ("content_type", "created_at")
    search_fields = ("user__username", "content_type__model")
    readonly_fields = ("created_at",)
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-id")
    list_select_related = ("user", "content_type")


@admin.register(Mute)
class MuteAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "content_type", "object_id", "reason", "created_at")
    list_filter = ("content_type", "created_at")
    search_fields = ("user__username", "content_type__model", "reason")
    readonly_fields = ("created_at",)
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-id")
    list_select_related = ("user", "content_type")


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "recipient",
        "actor",
        "verb",
        "content_type",
        "object_id",
        "is_read",
        "created_at",
    )
    list_filter = ("verb", "is_read", "content_type", "created_at")
    search_fields = ("recipient__username", "actor__username", "verb")
    readonly_fields = (
        "recipient",
        "actor",
        "verb",
        "content_type",
        "object_id",
        "data",
        "is_read",
        "read_at",
        "created_at",
    )
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-id")
    list_select_related = ("recipient", "actor", "content_type")

    def has_add_permission(self, request: HttpRequest) -> bool:
        del request
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: Model | None = None
    ) -> bool:
        del request, obj
        return False


@admin.register(NotificationPreference)
class NotificationPreferenceAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "in_app_replies",
        "in_app_mentions",
        "in_app_connection_requests",
        "in_app_connection_accepted",
        "in_app_profile_posts",
        "in_app_moderation_actions",
        "in_app_likes",
        "updated_at",
    )
    list_filter = (
        "in_app_replies",
        "in_app_mentions",
        "in_app_connection_requests",
        "in_app_connection_accepted",
        "in_app_profile_posts",
        "in_app_moderation_actions",
        "in_app_likes",
    )
    search_fields = ("user__username",)
    readonly_fields = ("created_at", "updated_at")
    list_select_related = ("user",)

    def has_add_permission(self, request: HttpRequest) -> bool:
        del request
        return False
