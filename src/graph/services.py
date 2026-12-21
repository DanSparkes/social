"""Social graph service layer: atomic relationship, tier, and block operations.

Relationship direction contract
-------------------------------
A pair of users has at most one ``Relationship`` row (the model's unique
constraint is on ``(from_user, to_user)`` and the service always looks up a
pair in both directions). The user who initiates a connection is stored in
``from_user`` / ``requested_by``; the other user is ``to_user``. Reads such as
``get_relationship``, ``get_relationship_tier``, ``is_blocked``, and
``can_interact`` are symmetric and check both directions.

Lifecycle:
* Request: row with ``from_user=actor``, ``to_user=target``,
  ``requested_by=actor``, ``status=PENDING``, ``tier=KNOWN``.
* Accept (by the pending request's ``to_user``): flips that row to
  ``status=ACTIVE``, ``tier=MUTUAL`` with ``accepted_at`` set.
* Decline (by the pending request's ``to_user``): ``status=DECLINED``.
* Tier changes: ``TRUSTED`` requires an existing ``ACTIVE``/``MUTUAL``
  relationship and an explicit owner action; downgrades/trust removal are
  quiet (no loud notification hook).
* Block: creates a private ``Block`` and clears active relationship state in
  both directions by marking the pair row ``BLOCKED``; new requests are
  rejected in either direction until unblocked.

Every mutating function is atomic, appends a ``RelationshipEvent``, and calls
a no-op hook in :mod:`graph.notifications`. Logs contain only transition
metadata and numeric counters (never usernames, emails, or interaction
scores).
"""

from __future__ import annotations

import logging
from typing import Any, cast

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from graph import notifications
from graph.models import (
    Block,
    Relationship,
    RelationshipEvent,
    Status,
    Tier,
)

logger = logging.getLogger(__name__)

__all__ = [
    "InvalidTierError",
    "SelfRelationshipError",
    "accept_connection",
    "block_user",
    "can_interact",
    "decline_connection",
    "get_relationship",
    "get_relationship_tier",
    "is_blocked",
    "remove_connection",
    "request_connection",
    "set_tier",
    "unblock_user",
]

_TIER_RANK = {
    Tier.KNOWN: 0,
    Tier.MUTUAL: 1,
    Tier.TRUSTED: 2,
}


class SelfRelationshipError(PermissionDenied, ValueError):
    """Raised when a user attempts a relationship operation on themselves."""


class InvalidTierError(PermissionDenied, ValueError):
    """Raised when an unknown relationship tier value is supplied."""


def _user_pk(user: Any) -> Any:
    return getattr(user, "pk", None)


def _ensure_pair(actor: Any, target: Any) -> tuple[Any, Any]:
    """Validate a pair of user objects for a mutating relationship operation."""
    actor_pk = _user_pk(actor)
    target_pk = _user_pk(target)
    if actor_pk is None or target_pk is None:
        raise PermissionDenied(
            "Both users must be saved before modifying a relationship."
        )
    if actor_pk == target_pk:
        raise SelfRelationshipError("Self-relationships are not allowed.")
    return actor_pk, target_pk


def _pair_queryset(user_a_pk: Any, user_b_pk: Any):
    return Relationship.objects.filter(
        Q(from_user_id=user_a_pk, to_user_id=user_b_pk)
        | Q(from_user_id=user_b_pk, to_user_id=user_a_pk)
    )


def _get_pair(
    user_a_pk: Any, user_b_pk: Any, *, for_update: bool = False
) -> Relationship | None:
    queryset = _pair_queryset(user_a_pk, user_b_pk).order_by("pk")
    if for_update:
        queryset = queryset.select_for_update()
    return cast(Relationship | None, queryset.first())


def _party_has_block(user_a_pk: Any, user_b_pk: Any) -> bool:
    """Return True if either user has an active block against the other."""
    return Block.objects.filter(
        Q(blocker_id=user_a_pk, blocked_id=user_b_pk)
        | Q(blocker_id=user_b_pk, blocked_id=user_a_pk),
        removed_at__isnull=True,
    ).exists()


def _emit_event(
    relationship: Relationship,
    event_type: str,
    metadata: dict[str, Any] | None = None,
    *,
    actor: Any = None,
) -> RelationshipEvent:
    return RelationshipEvent.objects.create(
        relationship=relationship,
        event_type=event_type,
        metadata=metadata or {},
        actor=actor,
    )


def _log_transition(event_type: str, relationship: Relationship, **extra: Any) -> None:
    """Log a relationship transition without usernames, emails, or PII."""
    logger.info(
        "graph.transition.%s",
        event_type,
        extra={
            "graph_event_type": str(event_type),
            "relationship_id": relationship.pk,
            "status": str(relationship.status),
            "tier": str(relationship.tier),
            **extra,
        },
    )


def _log_counter(name: str) -> None:
    logger.info("graph.counter.%s", name, extra={"graph_counter": name})


def _notify(
    actor: Any,
    target: Any,
    event_type: str,
    relationship: Relationship,
    metadata: dict[str, Any] | None = None,
    *,
    quiet: bool = False,
) -> None:
    notifications.notify_relationship_event(
        actor,
        target,
        event_type,
        relationship=relationship,
        metadata=metadata or {},
        quiet=quiet,
    )


def _coerce_tier(value: Any) -> Tier:
    if isinstance(value, Tier):
        return value
    try:
        return Tier(str(value).upper())
    except (TypeError, ValueError) as exc:
        raise InvalidTierError("Unknown relationship tier.") from exc


def get_relationship(viewer: Any, target: Any) -> Relationship | None:
    """Return the single relationship row for a pair, checking both directions."""
    viewer_pk = _user_pk(viewer)
    target_pk = _user_pk(target)
    if viewer_pk is None or target_pk is None or viewer_pk == target_pk:
        return None
    return _get_pair(viewer_pk, target_pk)


def get_relationship_tier(viewer: Any, target: Any) -> Tier | None:
    """Return the active tier for a pair, or ``None`` if not active/unblocked."""
    viewer_pk = _user_pk(viewer)
    target_pk = _user_pk(target)
    if viewer_pk is None or target_pk is None or viewer_pk == target_pk:
        return None
    if _party_has_block(viewer_pk, target_pk):
        return None
    relationship = _get_pair(viewer_pk, target_pk)
    if relationship is None or relationship.status != Status.ACTIVE:
        return None
    try:
        return Tier(relationship.tier)
    except ValueError:
        return None


@transaction.atomic
def request_connection(actor: Any, target: Any) -> Relationship:
    """Request a connection from ``actor`` to ``target`` (own outgoing request)."""
    actor_pk, target_pk = _ensure_pair(actor, target)
    if _party_has_block(actor_pk, target_pk):
        raise PermissionDenied("Cannot request a connection while blocked.")

    relationship = _get_pair(actor_pk, target_pk, for_update=True)
    metadata: dict[str, Any] = {}

    if relationship is None:
        relationship = Relationship.objects.create(
            from_user=actor,
            to_user=target,
            requested_by=actor,
            status=Status.PENDING,
            tier=Tier.KNOWN,
        )
    else:
        if relationship.status == Status.BLOCKED:
            raise PermissionDenied("Cannot request a connection while blocked.")
        if relationship.status == Status.PENDING:
            raise PermissionDenied("A connection request is already pending.")
        if relationship.status == Status.ACTIVE:
            raise PermissionDenied("A connection between these users already exists.")
        if relationship.status != Status.DECLINED:
            raise PermissionDenied(
                "Relationship cannot be requested in its current state."
            )

        metadata["previous_status"] = str(relationship.status)
        relationship.from_user = actor
        relationship.to_user = target
        relationship.requested_by = actor
        relationship.status = Status.PENDING
        relationship.tier = Tier.KNOWN
        relationship.accepted_at = None
        relationship.save()

    event_type = RelationshipEvent.EventType.REQUESTED
    metadata.update(
        {"status": str(relationship.status), "tier": str(relationship.tier)}
    )
    _emit_event(relationship, event_type, metadata, actor=actor)
    _log_transition(event_type, relationship)
    _log_counter("request_sent")
    _notify(actor, target, event_type, relationship, metadata, quiet=False)
    return relationship


@transaction.atomic
def accept_connection(actor: Any, target: Any) -> Relationship:
    """Accept a pending request; ``actor`` is the request recipient (to_user)."""
    actor_pk, target_pk = _ensure_pair(actor, target)
    if _party_has_block(actor_pk, target_pk):
        raise PermissionDenied("Cannot accept a connection while blocked.")

    relationship = _get_pair(actor_pk, target_pk, for_update=True)
    if relationship is None or relationship.status != Status.PENDING:
        raise PermissionDenied("No pending connection request to accept.")
    if relationship.to_user_id != actor_pk or relationship.from_user_id != target_pk:
        raise PermissionDenied("Only the recipient can accept a connection request.")
    if relationship.requested_by_id not in (None, target_pk):
        raise PermissionDenied("Only the original requester's request can be accepted.")

    relationship.status = Status.ACTIVE
    relationship.tier = Tier.MUTUAL
    relationship.accepted_at = timezone.now()
    relationship.save()

    event_type = RelationshipEvent.EventType.ACCEPTED
    metadata = {"status": str(relationship.status), "tier": str(relationship.tier)}
    _emit_event(relationship, event_type, metadata, actor=actor)
    _log_transition(event_type, relationship)
    _log_counter("request_accepted")
    _notify(actor, target, event_type, relationship, metadata, quiet=False)
    return relationship


@transaction.atomic
def decline_connection(actor: Any, target: Any) -> Relationship:
    """Decline a pending request; ``actor`` is the request recipient (to_user)."""
    actor_pk, target_pk = _ensure_pair(actor, target)
    if _party_has_block(actor_pk, target_pk):
        raise PermissionDenied("Cannot decline a connection while blocked.")

    relationship = _get_pair(actor_pk, target_pk, for_update=True)
    if relationship is None or relationship.status != Status.PENDING:
        raise PermissionDenied("No pending connection request to decline.")
    if relationship.to_user_id != actor_pk or relationship.from_user_id != target_pk:
        raise PermissionDenied("Only the recipient can decline a connection request.")
    if relationship.requested_by_id not in (None, target_pk):
        raise PermissionDenied("Only the original requester's request can be declined.")

    relationship.status = Status.DECLINED
    relationship.tier = Tier.KNOWN
    relationship.accepted_at = None
    relationship.save()

    event_type = RelationshipEvent.EventType.DECLINED
    metadata = {"status": str(relationship.status), "tier": str(relationship.tier)}
    _emit_event(relationship, event_type, metadata, actor=actor)
    _log_transition(event_type, relationship)
    _log_counter("request_declined")
    _notify(actor, target, event_type, relationship, metadata, quiet=False)
    return relationship


@transaction.atomic
def set_tier(owner: Any, target: Any, tier: Any) -> Relationship:
    """Set the tier on an active relationship; only the profile owner may call.

    ``TRUSTED`` requires an existing ``MUTUAL`` relationship plus this explicit
    grant. Downgrades and trust removal emit a quiet notification hook.
    """
    owner_pk, target_pk = _ensure_pair(owner, target)
    new_tier = _coerce_tier(tier)
    if _party_has_block(owner_pk, target_pk):
        raise PermissionDenied("Cannot change tier while blocked.")

    relationship = _get_pair(owner_pk, target_pk, for_update=True)
    if relationship is None:
        raise PermissionDenied("No relationship exists to change tier.")
    if relationship.status != Status.ACTIVE:
        raise PermissionDenied("Tiers can only be set on an active relationship.")

    current_tier = _coerce_tier(relationship.tier)
    current_rank = _TIER_RANK[current_tier]
    new_rank = _TIER_RANK[new_tier]

    if new_tier == Tier.TRUSTED and current_tier not in (
        Tier.MUTUAL,
        Tier.TRUSTED,
    ):
        raise PermissionDenied("TRUSTED requires an existing MUTUAL relationship.")
    if (
        new_tier == Tier.MUTUAL
        and current_tier == Tier.KNOWN
        and relationship.accepted_at is None
    ):
        raise PermissionDenied("MUTUAL requires target acceptance.")

    if new_tier == current_tier:
        return relationship

    relationship.tier = new_tier
    relationship.save()

    is_downgrade = new_rank < current_rank
    event_type = (
        RelationshipEvent.EventType.DOWNGRADED
        if is_downgrade
        else RelationshipEvent.EventType.UPGRADED
    )
    metadata = {
        "previous_tier": str(current_tier),
        "tier": str(new_tier),
        "status": str(relationship.status),
    }
    _emit_event(relationship, event_type, metadata, actor=owner)
    _log_transition(event_type, relationship)
    _notify(
        owner,
        target,
        event_type,
        relationship,
        metadata,
        quiet=is_downgrade,
    )
    return relationship


@transaction.atomic
def remove_connection(actor: Any, target: Any) -> Relationship:
    """Remove/cancel a pending request or an active connection.

    A pending request can only be withdrawn by its requester. An active
    connection can be removed by either participant. Removal is quiet.
    """
    actor_pk, target_pk = _ensure_pair(actor, target)
    if _party_has_block(actor_pk, target_pk):
        raise PermissionDenied(
            "Blocked relationships cannot be removed; unblock instead."
        )

    relationship = _get_pair(actor_pk, target_pk, for_update=True)
    if relationship is None:
        raise PermissionDenied("No relationship exists to remove.")
    if relationship.status == Status.BLOCKED:
        raise PermissionDenied(
            "Blocked relationships cannot be removed; unblock instead."
        )
    if relationship.status == Status.DECLINED:
        raise PermissionDenied("Relationship is already removed or declined.")

    previous_status = relationship.status
    previous_tier = relationship.tier

    if relationship.status == Status.PENDING:
        if relationship.from_user_id != actor_pk:
            raise PermissionDenied(
                "Only the requester can withdraw a pending connection request."
            )
        relationship.status = Status.DECLINED
        relationship.tier = Tier.KNOWN
        relationship.accepted_at = None
        relationship.requested_by = None
        relationship.save()

        event_type = RelationshipEvent.EventType.DECLINED
        metadata = {
            "action": "withdrawn",
            "previous_status": str(previous_status),
            "status": str(relationship.status),
            "tier": str(relationship.tier),
        }
        quiet = True
    elif relationship.status == Status.ACTIVE:
        relationship.status = Status.DECLINED
        relationship.tier = Tier.KNOWN
        relationship.accepted_at = None
        relationship.requested_by = None
        relationship.save()

        event_type = RelationshipEvent.EventType.DOWNGRADED
        metadata = {
            "action": "removed",
            "previous_status": str(previous_status),
            "previous_tier": str(previous_tier),
            "status": str(relationship.status),
            "tier": str(relationship.tier),
        }
        quiet = True
    else:
        raise PermissionDenied("Relationship cannot be removed in its current state.")

    _emit_event(relationship, event_type, metadata, actor=actor)
    _log_transition(event_type, relationship)
    _notify(actor, target, event_type, relationship, metadata, quiet=quiet)
    return relationship


@transaction.atomic
def block_user(actor: Any, target: Any, reason: str = "") -> Block:
    """Block ``target`` for ``actor`` and clear active relationship state."""
    actor_pk, target_pk = _ensure_pair(actor, target)

    # Only an active row is idempotent; removed rows remain as history and
    # must not prevent re-blocking.
    existing = (
        Block.objects.select_for_update()
        .filter(
            blocker_id=actor_pk,
            blocked_id=target_pk,
            removed_at__isnull=True,
        )
        .first()
    )
    if existing is not None:
        return existing

    block = Block.objects.create(
        blocker=actor,
        blocked=target,
        reason=reason or "",
    )

    relationship = _get_pair(actor_pk, target_pk, for_update=True)
    previous_status = None
    previous_tier = None
    if relationship is None:
        relationship = Relationship.objects.create(
            from_user=actor,
            to_user=target,
            requested_by=None,
            status=Status.BLOCKED,
            tier=Tier.KNOWN,
        )
    else:
        previous_status = relationship.status
        previous_tier = relationship.tier
        relationship.status = Status.BLOCKED
        relationship.tier = Tier.KNOWN
        relationship.accepted_at = None
        relationship.requested_by = None
        relationship.save()

    event_type = RelationshipEvent.EventType.BLOCKED
    metadata = {"status": str(relationship.status)}
    if previous_status is not None:
        metadata["previous_status"] = str(previous_status)
        metadata["previous_tier"] = str(previous_tier)
    _emit_event(relationship, event_type, metadata, actor=actor)
    _log_transition(event_type, relationship)
    _log_counter("blocked")
    _notify(actor, target, event_type, relationship, metadata, quiet=False)
    return block


@transaction.atomic
def unblock_user(actor: Any, target: Any) -> Relationship:
    """Soft-remove ``actor``'s own block on ``target`` and clear blocked state."""
    actor_pk, target_pk = _ensure_pair(actor, target)

    block = (
        Block.objects.select_for_update()
        .filter(
            blocker_id=actor_pk,
            blocked_id=target_pk,
            removed_at__isnull=True,
        )
        .first()
    )
    if block is None:
        raise PermissionDenied("Only the blocker can remove their own block.")

    block.removed_at = timezone.now()
    block.removed_by = actor
    block.save(update_fields=["removed_at", "removed_by"])
    still_blocked = _party_has_block(actor_pk, target_pk)

    relationship = _get_pair(actor_pk, target_pk, for_update=True)
    if relationship is None:
        relationship = Relationship.objects.create(
            from_user=actor,
            to_user=target,
            requested_by=None,
            status=Status.BLOCKED if still_blocked else Status.DECLINED,
            tier=Tier.KNOWN,
        )
    elif still_blocked:
        if relationship.status != Status.BLOCKED:
            relationship.status = Status.BLOCKED
            relationship.tier = Tier.KNOWN
            relationship.accepted_at = None
            relationship.requested_by = None
            relationship.save()
    else:
        relationship.status = Status.DECLINED
        relationship.tier = Tier.KNOWN
        relationship.accepted_at = None
        relationship.requested_by = None
        relationship.save()

    event_type = RelationshipEvent.EventType.UNBLOCKED
    metadata = {
        "status": str(relationship.status),
        "still_blocked": still_blocked,
    }
    _emit_event(relationship, event_type, metadata, actor=actor)
    _log_transition(event_type, relationship)
    _notify(actor, target, event_type, relationship, metadata, quiet=False)
    return relationship


def is_blocked(actor: Any, target: Any) -> bool:
    """Return True if either user has blocked the other."""
    actor_pk = _user_pk(actor)
    target_pk = _user_pk(target)
    if actor_pk is None or target_pk is None or actor_pk == target_pk:
        return False
    return _party_has_block(actor_pk, target_pk)


def can_interact(viewer: Any, owner: Any, action: str) -> bool:
    """Basic block-aware interaction hook for profile/forum permissions.

    Self-interaction is allowed; blocks in either direction deny all actions.
    Finer-grained tier/privacy rules can build on ``get_relationship_tier``.
    """
    del action  # Reserved for finer-grained policy in ticket 002.
    viewer_pk = _user_pk(viewer)
    owner_pk = _user_pk(owner)
    if viewer_pk is None or owner_pk is None:
        return False
    if not getattr(viewer, "is_authenticated", False):
        return False
    if viewer_pk == owner_pk:
        return True
    if _party_has_block(viewer_pk, owner_pk):
        return False
    return True
