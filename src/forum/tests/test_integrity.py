"""Tests for forum.integrity orphan detection and the reap command."""

from __future__ import annotations

import io

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.core.management import call_command
from forum.integrity import (
    content_type_target_exists,
    find_orphaned_likes,
    like_target_exists,
    reap_orphaned_likes,
    target_exists,
)
from forum.models import ForumCategory, Like, Thread
from identity.models import User


def _make_user(username: str) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


@pytest.fixture
def category(db) -> ForumCategory:
    return ForumCategory.objects.create(name="Tech", slug="tech")


@pytest.fixture
def thread(db, category) -> Thread:
    author = _make_user("author")
    return Thread.objects.create(
        title="Hello",
        author=author,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )


def _like(user: User, target) -> Like:
    ct = ContentType.objects.get_for_model(target)
    return Like.objects.create(user=user, content_type=ct, object_id=target.pk)


def _orphan_like(user: User, target) -> Like:
    """Create a Like whose target no longer exists (bypasses Like.clean)."""
    ct = ContentType.objects.get_for_model(target)
    like = Like.objects.create(user=user, content_type=ct, object_id=target.pk)
    target.delete()
    return like


@pytest.mark.django_db
class TestTargetExists:
    def test_existing_target(self, thread):
        ct = ContentType.objects.get_for_model(Thread)
        assert target_exists(ct.pk, thread.pk) is True
        assert content_type_target_exists(ct, thread.pk) is True

    def test_missing_target(self, thread):
        ct = ContentType.objects.get_for_model(Thread)
        assert target_exists(ct.pk, thread.pk + 999) is False
        assert content_type_target_exists(ct, thread.pk + 999) is False

    def test_unknown_content_type_id(self):
        assert target_exists(999999, 1) is False

    def test_unregistered_model_content_type(self, thread):
        ghost = ContentType.objects.create(app_label="ghost", model="ghost")
        assert content_type_target_exists(ghost, thread.pk) is False

    def test_like_target_exists(self, thread, category):
        user = _make_user("liker")
        assert like_target_exists(_like(user, thread)) is True
        # Deleting the liked thread orphans its Like; a distinct user avoids
        # the unique_user_like constraint on the same target.
        assert like_target_exists(_orphan_like(_make_user("liker2"), category)) is False


@pytest.mark.django_db
class TestFindOrphanedLikes:
    def test_returns_only_orphans(self, thread, category):
        user = _make_user("liker")
        healthy = _like(user, category)
        orphan = _orphan_like(user, thread)
        results = find_orphaned_likes()
        assert [o.like.pk for o in results] == [orphan.pk]
        assert Like.objects.filter(pk=healthy.pk).exists()

    def test_unregistered_model_likes_are_orphans(self):
        user = _make_user("liker")
        ghost = ContentType.objects.create(app_label="ghost", model="ghost")
        like = Like.objects.create(user=user, content_type=ghost, object_id=42)
        assert [o.like.pk for o in find_orphaned_likes()] == [like.pk]

    def test_no_likes(self):
        assert find_orphaned_likes() == []


@pytest.mark.django_db
class TestReapOrphanedLikes:
    def test_dry_run_reports_without_deleting(self, thread):
        user = _make_user("liker")
        orphan = _orphan_like(user, thread)
        assert reap_orphaned_likes(dry_run=True) == [orphan.pk]
        assert Like.objects.filter(pk=orphan.pk).exists()

    def test_default_is_dry_run(self, thread):
        user = _make_user("liker")
        orphan = _orphan_like(user, thread)
        assert reap_orphaned_likes() == [orphan.pk]
        assert Like.objects.filter(pk=orphan.pk).exists()

    def test_delete_removes_orphans_keeps_healthy(self, thread, category):
        user = _make_user("liker")
        healthy = _like(user, category)
        orphan = _orphan_like(user, thread)
        assert reap_orphaned_likes(dry_run=False) == [orphan.pk]
        assert not Like.objects.filter(pk=orphan.pk).exists()
        assert Like.objects.filter(pk=healthy.pk).exists()
        assert reap_orphaned_likes(dry_run=False) == []


@pytest.mark.django_db
class TestLikeClean:
    def test_missing_target_raises(self, thread):
        user = _make_user("liker")
        like = _orphan_like(user, thread)
        with pytest.raises(ValidationError) as excinfo:
            like.clean()
        assert "Like target object does not exist." in str(excinfo.value)

    def test_existing_target_passes(self, thread):
        user = _make_user("liker")
        _like(user, thread).clean()

    def test_unset_target_skips_check(self):
        user = _make_user("liker")
        Like(user=user).clean()


@pytest.mark.django_db
class TestReapCommand:
    def test_no_orphans(self, capsys):
        call_command("reap_orphaned_likes")
        assert capsys.readouterr().out == "No orphaned likes found.\n"

    def test_dry_run_default(self, thread):
        user = _make_user("liker")
        orphan = _orphan_like(user, thread)
        out = io.StringIO()
        call_command("reap_orphaned_likes", stdout=out)
        assert out.getvalue() == f"Would reap 1 orphaned like(s): [{orphan.pk}]\n"
        assert Like.objects.filter(pk=orphan.pk).exists()

    def test_no_dry_run_deletes(self, thread):
        user = _make_user("liker")
        orphan = _orphan_like(user, thread)
        out = io.StringIO()
        call_command("reap_orphaned_likes", "--no-dry-run", stdout=out)
        assert out.getvalue() == f"Reaped 1 orphaned like(s): [{orphan.pk}]\n"
        assert not Like.objects.filter(pk=orphan.pk).exists()
