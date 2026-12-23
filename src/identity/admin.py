from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import Invitation, ProfileCustomization, User


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    model = User
    list_display = (
        "username",
        "email",
        "is_active",
        "is_staff",
        "onboarding_step",
    )
    list_filter = ("is_staff", "is_superuser", "is_active", "onboarding_step")
    search_fields = ("username", "email")
    ordering = ("-date_joined",)

    fieldsets = (
        (None, {"fields": ("username", "password")}),
        (_("Personal info"), {"fields": ("first_name", "last_name", "email", "bio")}),
        (_("Onboarding"), {"fields": ("onboarding_step",)}),
        (
            _("Permissions"),
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        (_("Important dates"), {"fields": ("last_login", "date_joined")}),
    )

    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("username", "email"),
            },
        ),
    )


@admin.register(Invitation)
class InvitationAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "recipient_email",
        "created_at",
        "used_at",
        "used_by",
        "expires_at",
    )
    search_fields = ("code", "recipient_email")
    list_filter = ("created_at", "used_at", "expires_at")
    readonly_fields = ("created_at",)
    actions = ["mark_used"]

    @admin.action(description="Mark selected invitations as used")
    def mark_used(self, request, queryset):
        for invite in queryset:
            if not invite.used_at:
                invite.used_at = timezone.now()
                invite.save()


@admin.register(ProfileCustomization)
class ProfileCustomizationAdmin(admin.ModelAdmin):
    list_display = ("user", "accent_preset", "profile_layout", "updated_at")
    list_filter = ("accent_preset", "profile_layout")
    search_fields = ("user__username",)
    readonly_fields = ("created_at", "updated_at")
