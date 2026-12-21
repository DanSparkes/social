"""Read-only orphan detection for relationship rows.

The service layer in :mod:`graph.services` maintains a single ``Relationship``
row per unordered user pair. This module inspects rows for states that the
service layer never creates, without modifying any data.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from django.db.models import Exists, F, OuterRef, Q
from graph.models import Block, Relationship, Status, Tier

REASON_MISSING_FROM_USER = "missing or dangling from_user"
REASON_MISSING_TO_USER = "missing or dangling to_user"
REASON_MISSING_REQUESTER_USER = "missing or dangling requested_by"
REASON_SELF_RELATIONSHIP = "self relationship"
REASON_DUPLICATE_PAIR = "duplicate relationship pair"
REASON_PENDING_MISSING_REQUESTER = "pending relationship missing requested_by"
REASON_ACTIVE_MISSING_REQUESTER = "active relationship missing requested_by"
REASON_REQUESTER_MISMATCH = "requested_by does not match from_user"
REASON_ACTIVE_MISSING_ACCEPTED_AT = "active relationship missing accepted_at"
REASON_PENDING_HAS_ACCEPTED_AT = "pending relationship has accepted_at"
REASON_INACTIVE_HAS_ACCEPTED_AT = "declined or blocked relationship has accepted_at"
REASON_NON_ACTIVE_HIGH_TIER = "non-active relationship has MUTUAL or TRUSTED tier"
REASON_BLOCKED_WITHOUT_BLOCK = "blocked relationship has no active Block row"
REASON_NON_BLOCKED_WITH_BLOCK = "non-blocked relationship has an active Block row"
REASON_INVALID_STATUS = "invalid status"
REASON_INVALID_TIER = "invalid tier"


@dataclass(frozen=True)
class OrphanedRelationship:
    relationship: Relationship
    reasons: tuple[str, ...]


def _user_model():
    return Relationship._meta.get_field("from_user").related_model


def resolve_usernames(user_ids: Iterable[int | None]) -> dict[int, str]:
    """Map user primary keys to usernames without loading full user objects."""
    ids = {user_id for user_id in user_ids if user_id is not None}
    if not ids:
        return {}
    user_model = _user_model()
    return dict(
        user_model._base_manager.filter(pk__in=ids).values_list(
            "pk", user_model.USERNAME_FIELD
        )
    )


def find_orphaned_relationships() -> list[OrphanedRelationship]:
    """Return relationship rows that violate service-layer invariants.

    Intended for admin/CLI use only; do not call from request-handling paths.
    This function performs multiple full-table scans.
    """
    findings: dict[int, tuple[Relationship, list[str]]] = {}

    def record(queryset, reason: str) -> None:
        for relationship in queryset:
            existing = findings.get(relationship.pk)
            if existing is None:
                findings[relationship.pk] = (relationship, [reason])
            elif reason not in existing[1]:
                existing[1].append(reason)

    user_model = _user_model()
    from_user_exists = user_model._base_manager.filter(pk=OuterRef("from_user_id"))
    to_user_exists = user_model._base_manager.filter(pk=OuterRef("to_user_id"))
    requested_by_exists = user_model._base_manager.filter(
        pk=OuterRef("requested_by_id")
    )

    record(
        Relationship.objects.annotate(
            _orphan_from_exists=Exists(from_user_exists)
        ).filter(_orphan_from_exists=False),
        REASON_MISSING_FROM_USER,
    )
    record(
        Relationship.objects.annotate(_orphan_to_exists=Exists(to_user_exists)).filter(
            _orphan_to_exists=False
        ),
        REASON_MISSING_TO_USER,
    )
    record(
        Relationship.objects.filter(requested_by_id__isnull=False)
        .annotate(_orphan_requester_exists=Exists(requested_by_exists))
        .filter(_orphan_requester_exists=False),
        REASON_MISSING_REQUESTER_USER,
    )
    record(
        Relationship.objects.filter(from_user_id=F("to_user_id")),
        REASON_SELF_RELATIONSHIP,
    )

    reverse_pair_exists = Relationship.objects.filter(
        from_user_id=OuterRef("to_user_id"),
        to_user_id=OuterRef("from_user_id"),
    )
    record(
        Relationship.objects.annotate(_orphan_has_reverse=Exists(reverse_pair_exists))
        .filter(_orphan_has_reverse=True)
        .exclude(from_user_id=F("to_user_id")),
        REASON_DUPLICATE_PAIR,
    )

    record(
        Relationship.objects.filter(
            status=Status.PENDING, requested_by_id__isnull=True
        ),
        REASON_PENDING_MISSING_REQUESTER,
    )
    record(
        Relationship.objects.filter(status=Status.ACTIVE, requested_by_id__isnull=True),
        REASON_ACTIVE_MISSING_REQUESTER,
    )
    record(
        Relationship.objects.filter(
            status__in=[Status.PENDING, Status.ACTIVE],
            requested_by_id__isnull=False,
        ).exclude(requested_by_id=F("from_user_id")),
        REASON_REQUESTER_MISMATCH,
    )

    record(
        Relationship.objects.filter(status=Status.ACTIVE, accepted_at__isnull=True),
        REASON_ACTIVE_MISSING_ACCEPTED_AT,
    )
    record(
        Relationship.objects.filter(status=Status.PENDING, accepted_at__isnull=False),
        REASON_PENDING_HAS_ACCEPTED_AT,
    )
    record(
        Relationship.objects.filter(
            status__in=[Status.DECLINED, Status.BLOCKED],
            accepted_at__isnull=False,
        ),
        REASON_INACTIVE_HAS_ACCEPTED_AT,
    )
    record(
        Relationship.objects.exclude(status=Status.ACTIVE).filter(
            tier__in=[Tier.MUTUAL, Tier.TRUSTED]
        ),
        REASON_NON_ACTIVE_HIGH_TIER,
    )

    pair_block_exists = Block.objects.filter(
        Q(blocker_id=OuterRef("from_user_id"), blocked_id=OuterRef("to_user_id"))
        | Q(blocker_id=OuterRef("to_user_id"), blocked_id=OuterRef("from_user_id")),
        removed_at__isnull=True,
    )
    record(
        Relationship.objects.filter(status=Status.BLOCKED)
        .annotate(_orphan_pair_block=Exists(pair_block_exists))
        .filter(_orphan_pair_block=False),
        REASON_BLOCKED_WITHOUT_BLOCK,
    )
    record(
        Relationship.objects.exclude(status=Status.BLOCKED)
        .annotate(_orphan_pair_block=Exists(pair_block_exists))
        .filter(_orphan_pair_block=True),
        REASON_NON_BLOCKED_WITH_BLOCK,
    )

    record(
        Relationship.objects.exclude(status__in=Status.values),
        REASON_INVALID_STATUS,
    )
    record(
        Relationship.objects.exclude(tier__in=Tier.values),
        REASON_INVALID_TIER,
    )

    return [
        OrphanedRelationship(relationship=relationship, reasons=tuple(reasons))
        for relationship, reasons in sorted(
            findings.values(), key=lambda item: item[0].pk
        )
    ]
