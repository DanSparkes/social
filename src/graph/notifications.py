"""Notification hooks for social graph transitions.

Graph services call this module after persisting a transition. Only connection
request and acceptance transitions create user notifications; blocks, declines,
tier changes, removals, and unblocks are intentionally ignored. Hooks never
include usernames, emails, or other PII in payloads.
"""

from __future__ import annotations

from typing import Any

from graph.models import RelationshipEvent

__all__ = ["notify", "notify_relationship_event"]


def notify_relationship_event(
    actor: Any,
    target: Any,
    event_type: str,
    *,
    relationship: Any = None,
    metadata: dict[str, Any] | None = None,
    quiet: bool = False,
) -> None:
    """Notify ``target`` about a connection request or acceptance.

    ``actor`` initiates the transition and ``target`` is the other party, so
    ``target`` is the notification recipient. ``quiet`` transitions and event
    types other than requests/acceptances are ignored.
    """
    del relationship, metadata
    if quiet:
        return

    event_value = getattr(event_type, "value", event_type)
    if event_value not in (
        RelationshipEvent.EventType.REQUESTED.value,
        RelationshipEvent.EventType.ACCEPTED.value,
    ):
        return

    from dashboard.models import Notification
    from dashboard.notifications import notify_best_effort as notify_user

    if event_value == RelationshipEvent.EventType.REQUESTED.value:
        verb = Notification.Verb.CONNECTION_REQUEST
    else:
        verb = Notification.Verb.CONNECTION_ACCEPTED

    notify_user(target, verb, actor=actor, target=actor)


def notify(
    actor: Any,
    target: Any,
    event_type: str,
    *,
    relationship: Any = None,
    metadata: dict[str, Any] | None = None,
    quiet: bool = False,
) -> None:
    """Short alias for :func:`notify_relationship_event`."""
    return notify_relationship_event(
        actor,
        target,
        event_type,
        relationship=relationship,
        metadata=metadata,
        quiet=quiet,
    )
