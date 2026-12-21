"""Views for the social graph: relationship tier controls, blocks, and settings.

These views are thin wrappers around :mod:`graph.services`; business rules and
atomic writes live in the service layer. Every mutation requires an
authenticated session, POST, and CSRF protection. Successful mutations render
the shared relationship actions partial and signal HTMX with
``HX-Trigger: relationshipChanged``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_POST
from graph import services
from graph.models import Block, Relationship, Status, Tier
from graph.throttling import relationship_mutation_throttle
from identity.models import User as UserModel

User = get_user_model()
USERNAME_FIELD = getattr(User, "USERNAME_FIELD", "username")

RELATIONSHIP_ACTIONS_TEMPLATE = "graph/partials/relationship_actions.html"
RELATIONSHIP_SETTINGS_TEMPLATE = "graph/relationships.html"
RELATIONSHIP_CHANGED_EVENT = "relationshipChanged"


def _viewer_has_block(viewer: Any, target: Any) -> bool:
    """Return True only when ``viewer`` has an active Block row for ``target``."""
    viewer_pk = getattr(viewer, "pk", None)
    target_pk = getattr(target, "pk", None)
    if viewer_pk is None or target_pk is None or viewer_pk == target_pk:
        return False
    return Block.objects.filter(
        blocker_id=viewer_pk,
        blocked_id=target_pk,
        removed_at__isnull=True,
    ).exists()


def build_relationship_context(viewer: Any, target: Any) -> dict[str, Any]:
    """Build the relationship actions context shared by profile and partial views.

    Read-only: all flags are derived from :mod:`graph.services` (plus a
    read-only check for the viewer's own block row) so templates never need to
    inspect internal fields such as ``interaction_score``.
    """
    viewer_pk = getattr(viewer, "pk", None)
    target_pk = getattr(target, "pk", None)
    is_self = viewer_pk is not None and viewer_pk == target_pk

    relationship = services.get_relationship(viewer, target)
    tier = services.get_relationship_tier(viewer, target)
    is_blocked = services.is_blocked(viewer, target)
    viewer_has_block = _viewer_has_block(viewer, target)

    status = str(relationship.status) if relationship is not None else None
    tier_value = str(tier) if tier is not None else None

    if is_self:
        # No self-relationships (and no self-blocks) are permitted.
        can_request = can_accept = can_decline = False
        can_remove = can_set_tier = can_block = can_unblock = False
    else:
        can_request = not is_blocked and (
            relationship is None or relationship.status == Status.DECLINED
        )
        viewer_is_pending_recipient = (
            relationship is not None
            and relationship.status == Status.PENDING
            and relationship.to_user_id == viewer_pk
            and relationship.from_user_id == target_pk
            and relationship.requested_by_id in (None, target_pk)
        )
        can_accept = viewer_is_pending_recipient
        can_decline = viewer_is_pending_recipient

        if relationship is None or is_blocked:
            can_remove = False
        elif relationship.status == Status.PENDING:
            can_remove = relationship.from_user_id == viewer_pk
        elif relationship.status == Status.ACTIVE:
            can_remove = viewer_pk in (
                relationship.from_user_id,
                relationship.to_user_id,
            )
        else:
            can_remove = False

        can_set_tier = (
            not is_blocked
            and relationship is not None
            and relationship.status == Status.ACTIVE
            and viewer_pk in (relationship.from_user_id, relationship.to_user_id)
        )
        can_block = not viewer_has_block
        can_unblock = viewer_has_block

    return {
        "viewer": viewer,
        "target_user": target,
        "relationship": relationship,
        "tier": tier_value,
        "status": status,
        "is_blocked": is_blocked,
        "can_request": can_request,
        "can_accept": can_accept,
        "can_decline": can_decline,
        "can_remove": can_remove,
        "can_set_tier": can_set_tier,
        "can_block": can_block,
        "can_unblock": can_unblock,
        "error": None,
    }


def _get_target_user(request: HttpRequest, username: str) -> Any:
    target_user = get_object_or_404(User, **{USERNAME_FIELD: username})
    if target_user.pk == request.user.pk:
        raise PermissionDenied("Self-relationships are not allowed.")
    return target_user


def _relationship_actions_response(
    request: HttpRequest, target_user: Any
) -> HttpResponse:
    response = render(
        request,
        RELATIONSHIP_ACTIONS_TEMPLATE,
        build_relationship_context(request.user, target_user),
    )
    response["HX-Trigger"] = RELATIONSHIP_CHANGED_EVENT
    return response


def _run_relationship_action(
    request: HttpRequest,
    username: str,
    action: Callable[[Any, Any], Any],
) -> HttpResponse:
    try:
        target_user = _get_target_user(request, username)
        action(request.user, target_user)
    except PermissionDenied as exc:
        return HttpResponse(str(exc), status=403)
    except ValueError as exc:
        return HttpResponse(str(exc), status=400)
    return _relationship_actions_response(request, target_user)


@login_required
@require_POST
@csrf_protect
@relationship_mutation_throttle
def relationship_request(request: HttpRequest, username: str) -> HttpResponse:
    return _run_relationship_action(request, username, services.request_connection)


@login_required
@require_POST
@csrf_protect
@relationship_mutation_throttle
def relationship_accept(request: HttpRequest, username: str) -> HttpResponse:
    return _run_relationship_action(request, username, services.accept_connection)


@login_required
@require_POST
@csrf_protect
@relationship_mutation_throttle
def relationship_decline(request: HttpRequest, username: str) -> HttpResponse:
    return _run_relationship_action(request, username, services.decline_connection)


@login_required
@require_POST
@csrf_protect
@relationship_mutation_throttle
def relationship_remove(request: HttpRequest, username: str) -> HttpResponse:
    return _run_relationship_action(request, username, services.remove_connection)


@login_required
@require_POST
@csrf_protect
@relationship_mutation_throttle
def relationship_set_tier(request: HttpRequest, username: str) -> HttpResponse:
    try:
        target_user = _get_target_user(request, username)
    except PermissionDenied as exc:
        return HttpResponse(str(exc), status=403)

    tier_value = request.POST.get("tier", "").strip().upper()
    if tier_value not in Tier.values:
        return HttpResponse("Unknown relationship tier.", status=400)

    try:
        services.set_tier(request.user, target_user, tier_value)
    except PermissionDenied as exc:
        return HttpResponse(str(exc), status=403)
    except ValueError as exc:
        return HttpResponse(str(exc), status=400)
    return _relationship_actions_response(request, target_user)


@login_required
@require_POST
@csrf_protect
@relationship_mutation_throttle
def block_user(request: HttpRequest, username: str) -> HttpResponse:
    reason = request.POST.get("reason", "").strip()
    return _run_relationship_action(
        request,
        username,
        lambda actor, target: services.block_user(actor, target, reason=reason),
    )


@login_required
@require_POST
@csrf_protect
@relationship_mutation_throttle
def unblock_user(request: HttpRequest, username: str) -> HttpResponse:
    return _run_relationship_action(request, username, services.unblock_user)


@login_required
@require_GET
def relationship_status(request: HttpRequest, username: str) -> HttpResponse:
    target_user = get_object_or_404(User, **{USERNAME_FIELD: username})
    return render(
        request,
        RELATIONSHIP_ACTIONS_TEMPLATE,
        build_relationship_context(request.user, target_user),
    )


@login_required
@require_GET
def relationship_settings(request: HttpRequest) -> HttpResponse:
    viewer = cast(UserModel, request.user)
    relationship_rows = (
        Relationship.objects.filter(Q(from_user=viewer) | Q(to_user=viewer))
        .exclude(status__in=[Status.DECLINED, Status.BLOCKED])
        .select_related("from_user", "to_user")
        .order_by("created_at", "pk")
    )

    relationships = []
    for relationship in relationship_rows:
        other_user = (
            relationship.to_user
            if relationship.from_user_id == viewer.pk
            else relationship.from_user
        )
        tier = relationship.tier if relationship.status == Status.ACTIVE else None
        if relationship.requested_by_id is not None:
            is_initiator = relationship.requested_by_id == viewer.pk
        else:
            is_initiator = relationship.from_user_id == viewer.pk
        relationships.append(
            {
                "other_user": other_user,
                "tier": str(tier) if tier is not None else None,
                "status": str(relationship.status),
                "is_initiator": is_initiator,
            }
        )

    blocks = list(
        Block.objects.filter(blocker=viewer, removed_at__isnull=True)
        .select_related("blocked")
        .order_by("-created_at", "-pk")
    )

    return render(
        request,
        RELATIONSHIP_SETTINGS_TEMPLATE,
        {"relationships": relationships, "blocks": blocks},
    )
