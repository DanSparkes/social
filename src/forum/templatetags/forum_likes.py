from typing import cast

import redis
from django import template
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from forum.models import Like

register = template.Library()

_redis = redis.Redis.from_url(settings.CELERY_BROKER_URL, decode_responses=True)


@register.inclusion_tag("forum/partials/like_button.html", takes_context=True)
def like_button(context, obj):
    """Render the like button for a Thread or Post instance."""
    request = context["request"]
    ct = ContentType.objects.get_for_model(obj)
    content_type_id = ct.pk
    object_id = obj.pk

    redis_like_key = f"likes:{content_type_id}:{object_id}"
    redis_unlike_key = f"unlikes:{content_type_id}:{object_id}"
    user_id_str = str(request.user.pk)

    try:
        # Pending (unsynced) likes live in Redis; fall back to the DB
        # alone when Redis is unreachable so page renders never 500.
        pending_unlike = bool(_redis.sismember(redis_unlike_key, user_id_str))
        pending_like = bool(_redis.sismember(redis_like_key, user_id_str))
        redis_likes = {
            int(uid) for uid in cast(set[str], _redis.smembers(redis_like_key))
        }
        redis_unlikes = {
            int(uid) for uid in cast(set[str], _redis.smembers(redis_unlike_key))
        }
    except redis.exceptions.RedisError:
        pending_unlike = pending_like = False
        redis_likes = set()
        redis_unlikes = set()

    # Check liked state: pending unlike overrides DB
    if pending_unlike:
        liked = False
    elif pending_like:
        liked = True
    else:
        liked = Like.objects.filter(
            user_id=request.user.pk,
            content_type_id=content_type_id,
            object_id=object_id,
        ).exists()

    # Count: (DB users ∪ Redis likes) − Redis unlikes
    db_user_ids = set(
        Like.objects.filter(
            content_type_id=content_type_id,
            object_id=object_id,
        ).values_list("user_id", flat=True)
    )
    like_count = len((db_user_ids | redis_likes) - redis_unlikes)

    return {
        "liked": liked,
        "like_count": like_count,
        "content_type_id": content_type_id,
        "object_id": object_id,
    }
