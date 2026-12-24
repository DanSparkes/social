from __future__ import annotations

import logging
from functools import partial

from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.db import transaction
from django.db.models import Model, QuerySet
from django.http import HttpRequest
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import (
    EmailVerificationToken,
    Invitation,
    InvitationStatus,
    ProfileCustomization,
    User,
)
from .tasks import send_invitation_email

logger = logging.getLogger(__name__)

_REVOCABLE_INVITATION_STATUSES: frozenset[str] = frozenset(
    {InvitationStatus.PENDING, InvitationStatus.SENT}
)


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    model = User
    list_display = (
        "username",
        "email",
        "is_active",
        "is_staff",
        "onboarding_step",
        "email_verified_at",
    )
    list_filter = (
        "is_staff",
        "is_superuser",
        "is_active",
        "onboarding_step",
        "email_verified_at",
    )
    search_fields = ("username", "email")
    ordering = ("-date_joined",)
    readonly_fields = ("email_verified_at",)

    fieldsets = (
        (None, {"fields": ("username", "password")}),
        (_("Personal info"), {"fields": ("first_name", "last_name", "email", "bio")}),
        (_("Onboarding"), {"fields": ("onboarding_step", "email_verified_at")}),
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
        "status",
        "invited_by",
        "created_at",
        "last_sent_at",
        "used_at",
        "used_by",
        "expires_at",
    )
    list_filter = (
        "status",
        "invited_by",
        "last_sent_at",
        "created_at",
        "used_at",
        "expires_at",
    )
    list_select_related = ("invited_by", "used_by")
    search_fields = ("code", "recipient_email")
    readonly_fields = ("created_at",)
    actions = ["mark_used", "send_invitation", "revoke_invitation"]

    @admin.action(description="Mark selected invitations as used")
    def mark_used(self, request: HttpRequest, queryset: QuerySet[Invitation]) -> None:
        for invite in queryset:
            if not invite.used_at:
                invite.used_at = timezone.now()
                invite.save()

    @admin.action(description="Send selected invitations")
    def send_invitation(
        self, request: HttpRequest, queryset: QuerySet[Invitation]
    ) -> None:
        sent_count = 0
        skipped_count = 0
        now = timezone.now()
        for invitation in queryset:
            if invitation.status != InvitationStatus.PENDING:
                skipped_count += 1
                logger.info(
                    "identity.invitation.send_skipped",
                    extra={
                        "invitation_id": invitation.pk,
                        "status": invitation.status,
                    },
                )
                continue
            with transaction.atomic():
                invitation.status = InvitationStatus.SENT
                invitation.last_sent_at = now
                if invitation.invited_by_id is None and isinstance(request.user, User):
                    invitation.invited_by = request.user
                invitation.save(update_fields=["status", "last_sent_at", "invited_by"])
                invitation_id = invitation.pk
                transaction.on_commit(
                    partial(send_invitation_email.delay, invitation_id)
                )
            sent_count += 1
            logger.info(
                "identity.invitation.sent",
                extra={
                    "invitation_id": invitation.pk,
                    "status": invitation.status,
                },
            )
        if sent_count:
            self.message_user(
                request,
                f"Sent {sent_count} invitation(s).",
                messages.SUCCESS,
            )
        if skipped_count:
            self.message_user(
                request,
                f"Skipped {skipped_count} invitation(s) that were not pending.",
                messages.WARNING,
            )

    @admin.action(description="Revoke selected invitations")
    def revoke_invitation(
        self, request: HttpRequest, queryset: QuerySet[Invitation]
    ) -> None:
        revoked_count = 0
        skipped_count = 0
        for invitation in queryset:
            if invitation.status not in _REVOCABLE_INVITATION_STATUSES:
                skipped_count += 1
                logger.info(
                    "identity.invitation.revoke_skipped",
                    extra={
                        "invitation_id": invitation.pk,
                        "status": invitation.status,
                    },
                )
                continue
            with transaction.atomic():
                invitation.status = InvitationStatus.REVOKED
                invitation.save(update_fields=["status"])
            revoked_count += 1
            logger.info(
                "identity.invitation.revoked",
                extra={
                    "invitation_id": invitation.pk,
                    "status": invitation.status,
                },
            )
        if revoked_count:
            self.message_user(
                request,
                f"Revoked {revoked_count} invitation(s).",
                messages.SUCCESS,
            )
        if skipped_count:
            self.message_user(
                request,
                f"Skipped {skipped_count} invitation(s) that were not pending or sent.",
                messages.WARNING,
            )


@admin.register(EmailVerificationToken)
class EmailVerificationTokenAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "created_at", "expires_at", "consumed_at")
    list_select_related = ("user",)
    fields = ("id", "user", "created_at", "expires_at", "consumed_at")
    readonly_fields = ("id", "user", "created_at", "expires_at", "consumed_at")
    search_fields = ("user__username",)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(
        self, request: HttpRequest, obj: Model | None = None
    ) -> bool:
        return False

    def has_delete_permission(
        self, request: HttpRequest, obj: Model | None = None
    ) -> bool:
        return False


@admin.register(ProfileCustomization)
class ProfileCustomizationAdmin(admin.ModelAdmin):
    list_display = ("user", "accent_preset", "profile_layout", "updated_at")
    list_filter = ("accent_preset", "profile_layout")
    list_select_related = ("user",)
    search_fields = ("user__username",)
    readonly_fields = ("created_at", "updated_at")
