"""Orphan detection and reaping for Like rows.

The Like model uses a GenericForeignKey, so no database FK guards
``object_id``. This module provides the read-only detection used by the
``reap_orphaned_likes`` command and the write-time validation used by
``Like.clean()``.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.contrib.contenttypes.models import ContentType

from .models import Like


@dataclass(frozen=True)
class OrphanedLike:
    like: Like


def target_exists(content_type_id: int, object_id: int) -> bool:
    """Return True when the (content_type, object_id) pair still resolves."""
    try:
        ct = ContentType.objects.get(pk=content_type_id)
    except ContentType.DoesNotExist:
        return False
    model_class = ct.model_class()
    if model_class is None:
        return False
    return model_class._base_manager.filter(pk=object_id).exists()


def like_target_exists(like: Like) -> bool:
    """Return True when the like's (content_type, object_id) still resolves."""
    return target_exists(like.content_type_id, like.object_id)


def find_orphaned_likes() -> list[OrphanedLike]:
    """Return Like rows whose target object no longer exists."""
    orphans = []
    for like in Like.objects.select_related("content_type").all():
        if not like_target_exists(like):
            orphans.append(OrphanedLike(like=like))
    return orphans


def reap_orphaned_likes(dry_run: bool = True) -> list[int]:
    """Delete orphaned Like rows, or report them in dry-run mode.

    Returns the list of orphaned Like ids (deleted, or only reported when
    ``dry_run`` is True).
    """
    orphans = find_orphaned_likes()
    ids = [orphan.like.pk for orphan in orphans]
    if not dry_run and ids:
        Like.objects.filter(pk__in=ids).delete()
    return ids
