"""Orphan detection and reaping for Like rows.

The Like model uses a GenericForeignKey, so no database FK guards
``object_id``. This module provides existence checks and orphan detection
used by the view layer, sync task, and management command.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from .models import Like


@dataclass(frozen=True)
class OrphanedLike:
    like: Like


def content_type_target_exists(content_type: ContentType, object_id: int) -> bool:
    """Return True when the target object exists for a resolved content type."""
    model_class = content_type.model_class()
    if model_class is None:
        return False
    return model_class._base_manager.filter(pk=object_id).exists()


def target_exists(content_type_id: int, object_id: int) -> bool:
    """Return True when the (content_type, object_id) pair still resolves."""
    try:
        content_type = ContentType.objects.get(pk=content_type_id)
    except ContentType.DoesNotExist:
        return False
    return content_type_target_exists(content_type, object_id)


def like_target_exists(like: Like) -> bool:
    """Return True when the like's (content_type, object_id) still resolves."""
    return target_exists(like.content_type_id, like.object_id)


def find_orphaned_likes() -> list[OrphanedLike]:
    """Return Like rows whose target object no longer exists."""
    orphans: list[OrphanedLike] = []
    likes_by_ct: dict[int, list[Like]] = {}
    for like in Like.objects.select_related("content_type").all():
        likes_by_ct.setdefault(like.content_type_id, []).append(like)

    for _ct_id, likes in likes_by_ct.items():
        content_type = likes[0].content_type
        model_class = content_type.model_class()
        if model_class is None:
            orphans.extend(OrphanedLike(like=like) for like in likes)
            continue
        object_ids = {like.object_id for like in likes}
        existing_ids = set(
            model_class._base_manager.filter(pk__in=object_ids).values_list(
                "pk", flat=True
            )
        )
        orphan_ids = object_ids - existing_ids
        orphans.extend(
            OrphanedLike(like=like) for like in likes if like.object_id in orphan_ids
        )
    return orphans


def reap_orphaned_likes(dry_run: bool = True) -> list[int]:
    """Delete orphaned Like rows, or report them in dry-run mode.

    Returns the list of orphaned Like ids (deleted, or only reported when
    ``dry_run`` is True).
    """
    orphans = find_orphaned_likes()
    ids = [orphan.like.pk for orphan in orphans]
    if not dry_run and ids:
        with transaction.atomic():
            # Re-check inside the transaction so a target recreated after the
            # initial scan is not deleted from a stale snapshot.
            still_orphaned = [
                orphan.like.pk
                for orphan in find_orphaned_likes()
                if orphan.like.pk in set(ids)
            ]
            if still_orphaned:
                Like.objects.filter(pk__in=still_orphaned).delete()
        ids = still_orphaned
    return ids
