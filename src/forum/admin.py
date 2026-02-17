from django.contrib import admin

from .models import ForumCategory, Post, Thread


@admin.register(ForumCategory)
class ForumCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "description")
    search_fields = ("name", "description")
    prepopulated_fields = {"slug": ("name",)}


@admin.register(Thread)
class ThreadAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "author",
        "is_locked",
        "is_sticky",
        "created_at",
        "updated_at",
    )
    search_fields = ("title", "author__username")
    list_filter = ("is_locked", "is_sticky", "created_at")


@admin.register(Post)
class PostAdmin(admin.ModelAdmin):
    list_display = ("thread", "author", "created_at", "updated_at")
    search_fields = ("content", "author__username", "thread__title")
    list_filter = ("created_at",)
