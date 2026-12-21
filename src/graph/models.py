"""Social graph models: tiered relationships, blocks, and audit events.

Tier semantics (product rules):

* ``KNOWN`` — one-way acknowledgement/subscription-level connection; low trust.
* ``MUTUAL`` — both users accepted the connection; eligible for trusted-only
  interactions when configured.
* ``TRUSTED`` — explicitly granted by the profile owner; never automatic;
  highest access tier.

``TRUSTED`` requires an existing ``MUTUAL`` relationship (enforced in the
service layer). ``interaction_score`` is strictly internal: it must never be
rendered in templates, list displays, or public APIs, and relationship counts
must not be exposed as vanity metrics.
"""

from django.conf import settings
from django.db import models


class Tier(models.TextChoices):
    """Relationship trust tiers, from lowest to highest access."""

    KNOWN = "KNOWN", "Known"
    MUTUAL = "MUTUAL", "Mutual"
    TRUSTED = "TRUSTED", "Trusted"


class Status(models.TextChoices):
    """Lifecycle state of a directed relationship row."""

    ACTIVE = "active", "Active"
    PENDING = "pending", "Pending"
    DECLINED = "declined", "Declined"
    BLOCKED = "blocked", "Blocked"


class Relationship(models.Model):
    """A directed relationship from one user to another with a trust tier.

    ``KNOWN`` is one-way acknowledgement/subscription-level and low trust.
    ``MUTUAL`` means both users accepted and is eligible for trusted-only
    interactions when configured. ``TRUSTED`` is explicitly granted by the
    profile owner, never automatic, and is the highest access tier.

    ``interaction_score`` is an internal signal only and must never be
    exposed in ``__str__``, admin list displays, templates, or APIs.
    """

    from_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="outgoing_relationships",
        on_delete=models.CASCADE,
    )
    to_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="incoming_relationships",
        on_delete=models.CASCADE,
    )
    tier = models.CharField(
        max_length=10,
        choices=Tier,
        default=Tier.KNOWN,
    )
    status = models.CharField(
        max_length=10,
        choices=Status,
        default=Status.PENDING,
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="requested_relationships",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    accepted_at = models.DateTimeField(null=True, blank=True)
    interaction_score = models.PositiveIntegerField(default=0)
    last_interaction_at = models.DateTimeField(null=True, blank=True)
    is_muted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["from_user", "to_user"],
                name="graph_rel_from_to_uniq",
            ),
            models.CheckConstraint(
                condition=~models.Q(from_user=models.F("to_user")),
                name="graph_rel_no_self",
            ),
        ]
        indexes = [
            models.Index(
                fields=["to_user", "tier", "status"],
                name="graph_rel_to_tier_status_idx",
            ),
            models.Index(
                fields=["from_user", "status"],
                name="graph_rel_from_status_idx",
            ),
        ]

    def __str__(self) -> str:
        return f"Relationship {self.pk}: {self.from_user_id} -> {self.to_user_id} ({self.tier})"


class Block(models.Model):
    """A private, directional block from ``blocker`` to ``blocked``.

    ``reason`` is optional, short, and private to the blocker. ``removed_at``
    is NULL while the block is active; unblocking sets it (along with
    ``removed_by``) so the row is retained for audit.
    """

    blocker = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="blocks_initiated",
        on_delete=models.CASCADE,
    )
    blocked = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="blocks_received",
        on_delete=models.CASCADE,
    )
    reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="blocks_removed",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["blocker", "blocked"],
                condition=models.Q(removed_at__isnull=True),
                name="graph_block_active_unique_pair",
            ),
            models.CheckConstraint(
                condition=~models.Q(blocker=models.F("blocked")),
                name="graph_block_no_self",
            ),
        ]

    def __str__(self) -> str:
        return f"Block {self.pk}: {self.blocker_id} blocked {self.blocked_id}"


class RelationshipEvent(models.Model):
    """Audit trail entry for a relationship state transition or interaction.

    ``actor`` records the user who performed the transition and survives user
    deletion via ``SET_NULL``. It is NULL for historical rows created before
    attribution existed, and for any event emitted without an acting user.
    """

    class EventType(models.TextChoices):
        REQUESTED = "requested", "Requested"
        ACCEPTED = "accepted", "Accepted"
        DECLINED = "declined", "Declined"
        UPGRADED = "upgraded", "Upgraded"
        DOWNGRADED = "downgraded", "Downgraded"
        BLOCKED = "blocked", "Blocked"
        UNBLOCKED = "unblocked", "Unblocked"
        INTERACTION = "interaction", "Interaction"

    relationship = models.ForeignKey(
        Relationship,
        related_name="events",
        on_delete=models.CASCADE,
    )
    event_type = models.CharField(
        max_length=20,
        choices=EventType.choices,
    )
    metadata = models.JSONField(default=dict, blank=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="graph_events",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"{self.relationship_id}: {self.event_type}"
