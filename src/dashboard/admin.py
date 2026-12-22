from django.contrib import admin

from .models import Mute, Subscription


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
