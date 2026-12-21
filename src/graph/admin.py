from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseNotAllowed
from django.template.response import TemplateResponse
from django.urls import path

from .integrity import find_orphaned_relationships, resolve_usernames
from .models import Block, Relationship, RelationshipEvent


class ReadOnlyStaffAdmin(admin.ModelAdmin):
    """Base class providing view-only access for active staff; no mutations."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return request.user.is_active and request.user.is_staff


class RelationshipEventInline(admin.TabularInline):
    model = RelationshipEvent
    extra = 0
    can_delete = False
    fields = ("event_type", "actor", "metadata", "created_at")
    readonly_fields = ("event_type", "actor", "metadata", "created_at")
    ordering = ("-created_at",)

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Relationship)
class RelationshipAdmin(ReadOnlyStaffAdmin):
    list_display = (
        "id",
        "from_user",
        "to_user",
        "requested_by",
        "tier",
        "status",
        "is_muted",
        "accepted_at",
        "last_interaction_at",
        "created_at",
        "updated_at",
    )
    list_filter = ("tier", "status", "is_muted", "created_at", "updated_at")
    search_fields = (
        "from_user__username",
        "to_user__username",
        "requested_by__username",
    )
    readonly_fields = (
        "from_user",
        "to_user",
        "requested_by",
        "tier",
        "status",
        "is_muted",
        "accepted_at",
        "last_interaction_at",
        "created_at",
        "updated_at",
    )
    exclude = ("interaction_score",)
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-id")
    list_select_related = ("from_user", "to_user", "requested_by")
    inlines = (RelationshipEventInline,)
    change_list_template = "admin/graph/relationship/change_list.html"

    def get_urls(self):
        custom_urls = [
            path(
                "orphans/",
                self.admin_site.admin_view(self.orphans_view),
                name="graph_relationship_orphans",
            ),
        ]
        return custom_urls + super().get_urls()

    def orphans_view(self, request):
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        if not self.has_view_permission(request):
            raise PermissionDenied

        orphans = find_orphaned_relationships()
        user_ids = {
            user_id
            for orphan in orphans
            for user_id in (
                orphan.relationship.from_user_id,
                orphan.relationship.to_user_id,
                orphan.relationship.requested_by_id,
            )
        }
        usernames = resolve_usernames(user_ids)
        rows = [
            {
                "id": orphan.relationship.pk,
                "from_user_id": orphan.relationship.from_user_id,
                "from_username": usernames.get(orphan.relationship.from_user_id, ""),
                "to_user_id": orphan.relationship.to_user_id,
                "to_username": usernames.get(orphan.relationship.to_user_id, ""),
                "requested_by_id": orphan.relationship.requested_by_id,
                "requested_by_username": usernames.get(
                    orphan.relationship.requested_by_id or -1, ""
                ),
                "tier": orphan.relationship.tier,
                "status": orphan.relationship.status,
                "reasons": orphan.reasons,
            }
            for orphan in orphans
        ]
        context = {
            **self.admin_site.each_context(request),
            "title": "Orphaned relationships",
            "opts": self.model._meta,
            "orphans": rows,
        }
        return TemplateResponse(
            request,
            "admin/graph/relationship/orphans.html",
            context,
        )


@admin.register(Block)
class BlockAdmin(ReadOnlyStaffAdmin):
    list_display = (
        "id",
        "blocker",
        "blocked",
        "reason",
        "created_at",
        "removed_at",
        "removed_by",
    )
    list_filter = ("created_at", "removed_at")
    search_fields = (
        "blocker__username",
        "blocked__username",
        "removed_by__username",
        "reason",
    )
    readonly_fields = (
        "blocker",
        "blocked",
        "reason",
        "created_at",
        "removed_at",
        "removed_by",
    )
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-id")
    list_select_related = ("blocker", "blocked", "removed_by")


@admin.register(RelationshipEvent)
class RelationshipEventAdmin(ReadOnlyStaffAdmin):
    list_display = ("id", "relationship", "event_type", "actor", "created_at")
    list_filter = ("event_type", "created_at")
    search_fields = (
        "relationship__from_user__username",
        "relationship__to_user__username",
        "event_type",
    )
    readonly_fields = ("relationship", "event_type", "actor", "metadata", "created_at")
    date_hierarchy = "created_at"
    ordering = ("-created_at", "-id")
    list_select_related = (
        "relationship",
        "actor",
        "relationship__from_user",
        "relationship__to_user",
    )
