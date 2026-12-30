from __future__ import annotations

from io import StringIO

import pytest
from dashboard.models import Notification
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db.models import Q
from django.test import override_settings
from forum.models import ForumCategory, Like, Post, Thread
from graph.models import Block, Relationship, Status, Tier
from identity.models import (
    ProfileCustomization,
    UserPrivacySettings,
)
from identity.services import (
    ALLOWED_ACCENT_PRESETS,
    validate_theme_config,
)

User = get_user_model()


def _relationship(first_user: User, second_user: User) -> Relationship:
    relationship = Relationship.objects.filter(
        Q(from_user=first_user, to_user=second_user)
        | Q(from_user=second_user, to_user=first_user)
    ).first()
    if relationship is None:
        raise AssertionError("Expected relationship to exist.")
    return relationship


@pytest.mark.django_db
def test_seed_requires_debug_or_force():
    with override_settings(DEBUG=False):
        with pytest.raises(CommandError, match="--force"):
            call_command("seed_dev_data")
        with pytest.raises(CommandError, match="--force"):
            call_command("seed_dev_data", "--reset")


@pytest.mark.django_db
def test_seed_prints_demo_credentials_only_when_debug_enabled():
    output = StringIO()
    with override_settings(DEBUG=True):
        call_command("seed_dev_data", stdout=output)

    assert "  alice / SeedPass123!" in output.getvalue()
    assert "  bob / SeedPass123!" in output.getvalue()


@pytest.mark.django_db
def test_seed_is_idempotent_and_realistic():
    output = StringIO()
    with override_settings(DEBUG=False):
        call_command("seed_dev_data", "--force", stdout=output)

    assert "SeedPass123!" not in output.getvalue()
    assert "  alice" in output.getvalue()
    assert "  bob" in output.getvalue()

    alice = User.objects.get(username="alice")
    bob = User.objects.get(username="bob")
    assert alice.check_password("SeedPass123!")
    assert alice.onboarding_step == User.OnboardingStep.COMPLETED
    assert alice.email_verified_at is not None
    assert User.objects.filter(email__endswith="@seed.nexopia.dev").count() == 14

    first_counts = {
        "users": User.objects.count(),
        "categories": ForumCategory.objects.count(),
        "threads": Thread.objects.count(),
        "posts": Post.objects.count(),
        "likes": Like.objects.count(),
        "relationships": Relationship.objects.count(),
        "blocks": Block.objects.count(),
        "notifications": Notification.objects.count(),
    }
    first_ids = {
        "threads": set(Thread.objects.values_list("pk", flat=True)),
        "posts": set(Post.objects.values_list("pk", flat=True)),
        "likes": set(Like.objects.values_list("pk", flat=True)),
    }
    with override_settings(DEBUG=False):
        call_command("seed_dev_data", "--force")

    second_counts = {
        "users": User.objects.count(),
        "categories": ForumCategory.objects.count(),
        "threads": Thread.objects.count(),
        "posts": Post.objects.count(),
        "likes": Like.objects.count(),
        "relationships": Relationship.objects.count(),
        "blocks": Block.objects.count(),
        "notifications": Notification.objects.count(),
    }
    assert second_counts == first_counts
    assert set(Thread.objects.values_list("pk", flat=True)) == first_ids["threads"]
    assert set(Post.objects.values_list("pk", flat=True)) == first_ids["posts"]
    assert set(Like.objects.values_list("pk", flat=True)) == first_ids["likes"]

    categories = ForumCategory.objects.filter(slug__startswith="seed-")
    assert categories.count() == 4
    category_type = ContentType.objects.get_for_model(ForumCategory)
    user_type = ContentType.objects.get_for_model(User)
    assert Thread.objects.filter(content_type=category_type).count() == 7
    assert Thread.objects.filter(content_type=user_type).count() == 3

    pinned = Thread.objects.get(title="Welcome to the new Nexopia forums!")
    assert pinned.is_pinned
    assert pinned.pinned_at is not None
    locked = Thread.objects.get(title="Recovering an old account?")
    assert locked.is_locked
    assert Post.objects.filter(thread=locked).count() == 3

    trusted = _relationship(alice, bob)
    assert trusted.status == Status.ACTIVE
    assert trusted.tier == Tier.TRUSTED
    assert trusted.accepted_at is not None
    assert trusted.events.filter(event_type="upgraded").exists()

    carol = User.objects.get(username="carol")
    dave = User.objects.get(username="dave")
    pending = _relationship(carol, dave)
    assert pending.status == Status.PENDING
    assert _relationship(alice, carol).tier == Tier.MUTUAL
    emma = User.objects.get(username="emma")
    liam = User.objects.get(username="liam")
    assert _relationship(emma, liam).status == Status.DECLINED
    kira = User.objects.get(username="kira")
    known = _relationship(kira, liam)
    assert known.status == Status.ACTIVE
    assert known.tier == Tier.KNOWN

    maya = User.objects.get(username="maya")
    dave = User.objects.get(username="dave")
    assert Block.objects.get(blocker=maya, blocked=dave, removed_at__isnull=True).reason
    frankie = User.objects.get(username="frankie")
    liam = User.objects.get(username="liam")
    assert (
        Block.objects.get(
            blocker=frankie, blocked=liam, removed_at__isnull=False
        ).removed_by
        == frankie
    )

    for customization in ProfileCustomization.objects.select_related("user"):
        assert customization.accent_preset in ALLOWED_ACCENT_PRESETS
        assert customization.website_url == (
            f"https://example.com/{customization.user.username}"
        )
        assert validate_theme_config(customization.theme_config) == (
            customization.theme_config
        )
    assert set(UserPrivacySettings.objects.values_list("show_activity", flat=True)) == {
        True,
        False,
    }

    thread_like_count = Like.objects.filter(
        content_type=ContentType.objects.get_for_model(Thread)
    ).count()
    post_like_count = Like.objects.filter(
        content_type=ContentType.objects.get_for_model(Post)
    ).count()
    assert thread_like_count > 0
    assert post_like_count > 0
    for like in Like.objects.select_related("user").all():
        target = like.content_object
        assert target is not None
        assert target.author_id != like.user_id

    notifications = Notification.objects.filter(
        recipient_id__in=User.objects.values("pk")
    )
    assert notifications.filter(verb=Notification.Verb.MENTION).exists()
    assert notifications.filter(verb=Notification.Verb.REPLY).exists()
    assert notifications.filter(is_read=True).exists()
    assert notifications.filter(is_read=False).exists()


@pytest.mark.django_db
def test_seed_reset_preserves_non_seeded_and_superusers():
    superuser = User.objects.create_superuser(
        username="root",
        email="root@seed.nexopia.dev",
        password="admin-password",
    )
    outsider = User.objects.create_user(
        username="outsider",
        email="outsider@example.com",
        password="outsider-password",
    )
    outsider_category = ForumCategory.objects.create(
        name="Outsider Club",
        slug="outside-club",
        description="Not seeded.",
    )

    with override_settings(DEBUG=False):
        call_command("seed_dev_data", "--force")
    old_alice = User.objects.get(username="alice")

    with override_settings(DEBUG=False):
        call_command("seed_dev_data", "--force", "--reset")

    assert User.objects.filter(pk=superuser.pk, is_superuser=True).exists()
    assert User.objects.filter(pk=outsider.pk).exists()
    assert ForumCategory.objects.filter(pk=outsider_category.pk).exists()
    assert (
        User.objects.filter(
            email__endswith="@seed.nexopia.dev", is_superuser=False
        ).count()
        == 14
    )
    assert (
        User.objects.filter(
            email__endswith="@seed.nexopia.dev", is_superuser=True
        ).count()
        == 1
    )
    new_alice = User.objects.get(username="alice")
    assert new_alice.pk != old_alice.pk
    assert (
        Thread.objects.filter(
            content_type=ContentType.objects.get_for_model(ForumCategory)
        ).count()
        == 7
    )
    assert (
        Thread.objects.filter(
            content_type=ContentType.objects.get_for_model(User)
        ).count()
        == 3
    )
