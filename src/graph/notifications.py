"""No-op notification hooks for social graph transitions.

Ticket 006 (notifications and realtime) owns delivery. Graph services call
this module after persisting a transition so delivery can be wired in later
without changing service semantics. Hooks are intentionally side-effect free
for now and must never include usernames, emails, or other PII in payloads.
"""

from __future__ import annotations

from typing import Any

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
    """No-op notification hook for a relationship state transition.

    ``quiet`` marks neutral transitions (downgrades and trust removal) that
    must not produce a loud user-facing notification once delivery exists.
    """
    return None


def notify(
    actor: Any,
    target: Any,
    event_type: str,
    *,
    relationship: Any = None,
    metadata: dict[str, Any] | None = None,
    quiet: bool = False,
) -> None:
    """Short alias for :func:`notify_relationship_event` (no-op)."""
    return notify_relationship_event(
        actor,
        target,
        event_type,
        relationship=relationship,
        metadata=metadata,
        quiet=quiet,
    )
