from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models


class ForumCategory(models.Model):
    name: models.CharField = models.CharField(max_length=50)
    slug: models.SlugField = models.SlugField(unique=True)
    description: models.TextField = models.TextField(blank=True)

    class Meta:
        verbose_name_plural = "forum categories"

    def __str__(self):
        return self.name


class Thread(models.Model):
    title: models.CharField = models.CharField(max_length=255)
    author: models.ForeignKey = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="forum_threads",
    )
    is_locked: models.BooleanField = models.BooleanField(default=False)
    is_sticky: models.BooleanField = models.BooleanField(default=False)
    created_at: models.DateTimeField = models.DateTimeField(auto_now_add=True)
    updated_at: models.DateTimeField = models.DateTimeField(auto_now=True)

    content_type: models.ForeignKey = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        related_name="forum_threads",
    )
    object_id: models.PositiveIntegerField = models.PositiveIntegerField()
    parent_object: GenericForeignKey = GenericForeignKey("content_type", "object_id")

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["content_type", "object_id"],
                name="thread_parent_idx",
            ),
        ]

    def __str__(self):
        return self.title


class Post(models.Model):
    thread: models.ForeignKey["Thread", "Thread"] = models.ForeignKey(
        Thread,
        on_delete=models.CASCADE,
        related_name="forum_posts",
    )
    author: models.ForeignKey = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="forum_posts",
    )
    content: models.TextField = models.TextField()
    created_at: models.DateTimeField = models.DateTimeField(auto_now_add=True)
    updated_at: models.DateTimeField = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"Post by {self.author} on {self.thread}"


class Like(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="forum_likes",
    )
    content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        related_name="forum_likes",
    )
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey("content_type", "object_id")

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "content_type", "object_id"],
                name="unique_user_like",
            ),
        ]
        indexes = [
            models.Index(
                fields=["content_type", "object_id"],
                name="like_target_idx",
            ),
        ]

    def clean(self):
        super().clean()
        if self.content_type_id and self.object_id:
            model_class = self.content_type.model_class()
            if model_class is None or not model_class._base_manager.filter(pk=self.object_id).exists():
                raise ValidationError(
                    {"object_id": "Like target object does not exist."}
                )

    def __str__(self):
        return f"Like by {self.user} on {self.content_type}:{self.object_id}"
