import logging
from typing import cast

import redis
from celery import shared_task
from django.conf import settings

from .integrity import target_exists
from .models import Like

logger = logging.getLogger(__name__)

_redis = redis.Redis.from_url(settings.CELERY_BROKER_URL, decode_responses=True)

LIKE_KEY_PREFIX = "likes:"
UNLIKE_KEY_PREFIX = "unlikes:"


@shared_task(ignore_result=True)
def sync_likes_to_db():
    """Sync Redis like/unlike sets to the database.

    Scans ``likes:*`` and ``unlikes:*`` keys, bulk-creates new likes and
    bulk-deletes unliked records, then removes the processed keys.
    """
    # ── Collect all relevant keys ──
    like_keys: set[str] = set()
    unlike_keys: set[str] = set()

    for prefix, target_set in (
        (LIKE_KEY_PREFIX, like_keys),
        (UNLIKE_KEY_PREFIX, unlike_keys),
    ):
        cursor = 0
        while True:
            cursor, keys = cast(
                tuple[int, list[str]],
                _redis.scan(cursor=cursor, match=f"{prefix}*", count=200),
            )
            target_set.update(keys)
            if cursor == 0:
                break

    # Build set of all (ct_id, obj_id) pairs from both like and unlike keys
    all_pairs: dict[tuple[int, int], dict] = {}
    for key in like_keys | unlike_keys:
        parts = key.split(":")
        if len(parts) != 3:
            continue
        try:
            ct_id, obj_id = int(parts[1]), int(parts[2])
        except (ValueError, TypeError):
            continue
        if (ct_id, obj_id) not in all_pairs:
            all_pairs[(ct_id, obj_id)] = {"likes": set(), "unlikes": set()}

    # Atomically rename keys to temp versions so new likes/unlikes
    # that arrive during sync aren't lost or double-counted.
    temp_keys: dict[str, str] = {}
    for key in like_keys | unlike_keys:
        temp = f"_sync:{key}"
        try:
            _redis.rename(key, temp)
            temp_keys[key] = temp
        except redis.exceptions.ResponseError:
            # Key was deleted between scan and rename — skip it
            continue

    def _member_ids(key: str, temp_key: str) -> set[int]:
        members = cast(set[str], _redis.smembers(temp_key))
        user_ids: set[int] = set()
        for uid in members:
            if not str(uid).isdigit():
                logger.warning("Skipping malformed like member in %s: %s", key, uid)
                continue
            user_ids.add(int(uid))
        return user_ids

    try:
        # Populate user IDs from the temp keys
        for key in like_keys:
            parts = key.split(":")
            if len(parts) != 3:
                continue
            try:
                ct_id, obj_id = int(parts[1]), int(parts[2])
            except (ValueError, TypeError):
                continue
            temp_key = temp_keys.get(key)
            if temp_key:
                all_pairs[(ct_id, obj_id)]["likes"] = _member_ids(key, temp_key)

        for key in unlike_keys:
            parts = key.split(":")
            if len(parts) != 3:
                continue
            try:
                ct_id, obj_id = int(parts[1]), int(parts[2])
            except (ValueError, TypeError):
                continue
            temp_key = temp_keys.get(key)
            if temp_key:
                all_pairs[(ct_id, obj_id)]["unlikes"] = _member_ids(key, temp_key)

        # ── Reconcile each object ──
        for (ct_id, obj_id), data in all_pairs.items():
            redis_likes = data["likes"]
            redis_unlikes = data["unlikes"]

            # Create new likes
            if redis_likes:
                # Note: race condition exists between this check and bulk_create;
                # reap_orphaned_likes is the authoritative cleanup mechanism.
                if not target_exists(ct_id, obj_id):
                    logger.info(
                        "Skipping likes for missing target %s:%s", ct_id, obj_id
                    )
                else:
                    db_existing = set(
                        Like.objects.filter(
                            content_type_id=ct_id,
                            object_id=obj_id,
                            user_id__in=redis_likes,
                        ).values_list("user_id", flat=True)
                    )
                    to_create = redis_likes - db_existing
                    if to_create:
                        Like.objects.bulk_create(
                            [
                                Like(
                                    user_id=uid,
                                    content_type_id=ct_id,
                                    object_id=obj_id,
                                )
                                for uid in to_create
                            ],
                            ignore_conflicts=True,
                        )
                        logger.info(
                            "Created %d like(s) for %s:%s",
                            len(to_create),
                            ct_id,
                            obj_id,
                        )

            # Delete unlikes
            if redis_unlikes:
                deleted, _ = Like.objects.filter(
                    content_type_id=ct_id, object_id=obj_id, user_id__in=redis_unlikes
                ).delete()
                if deleted:
                    logger.info("Deleted %d like(s) for %s:%s", deleted, ct_id, obj_id)

        keys_processed = len(all_pairs)
        logger.info("sync_likes_to_db processed %d object(s)", keys_processed)
    finally:
        # Always clean up temp keys so failed runs don't strand _sync:* data.
        if temp_keys:
            _redis.delete(*temp_keys.values())
