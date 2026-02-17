from django import template
from django.contrib.contenttypes.models import ContentType

from forum.models import ForumCategory, Post, Thread

register = template.Library()


@register.simple_tag
def thread_count(category):
    """Return the number of threads in a ForumCategory."""
    content_type = ContentType.objects.get_for_model(ForumCategory)
    return Thread.objects.filter(
        content_type=content_type, object_id=category.pk
    ).count()


@register.simple_tag
def post_count(category):
    """Return the number of posts across all threads in a ForumCategory."""
    content_type = ContentType.objects.get_for_model(ForumCategory)
    thread_ids = Thread.objects.filter(
        content_type=content_type, object_id=category.pk
    ).values_list("pk", flat=True)
    return Post.objects.filter(thread_id__in=thread_ids).count()
