"""Notification hook tests for profile-space post creation."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from dashboard import notifications as notification_service
from dashboard.models import Notification
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from forum.models import Post, Thread
from forum.tests.test_forum import FakeRedis
from forum.utils import create_thread_for_parent
from graph.models import Block, Relationship, Status, Tier
from identity.models import UserPrivacySettings

User = get_user_model()
Vis = UserPrivacySettings.Visibility


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _patch_redis():
    fake = FakeRedis()
    with patch("forum.templatetags.forum_likes._redis", fake):
        yield fake


def _make_user(username: str) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


def _client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _relate(viewer: User, owner: User, tier: Tier) -> Relationship:
    return Relationship.objects.create(
        from_user=owner,
        to_user=viewer,
        requested_by=owner,
        tier=tier,
        status=Status.ACTIVE,
        accepted_at=timezone.now(),
    )


def _set_privacy(user: User, **fields: object) -> None:
    UserPrivacySettings.objects.filter(user=user).update(**fields)
    user.refresh_from_db()


def _profile_post_url(owner: User) -> str:
    return reverse("create_profile_thread", kwargs={"user_id": owner.pk})


def _post_profile_post(client: Client, owner: User, content: str = "<p>Hi</p>"):
    return client.post(
        _profile_post_url(owner),
        {"title": "Hello", "content": content},
    )


@pytest.mark.django_db
def test_profile_post_notifies_profile_owner():
    owner = _make_user("owner")
    poster = _make_user("poster")
    _relate(poster, owner, Tier.MUTUAL)

    response = _post_profile_post(
        _client_for(poster), owner, "<p>Hello from poster</p>"
    )

    assert response.status_code == 200
    thread = Thread.objects.get()
    notification = Notification.objects.get()
    assert notification.recipient_id == owner.pk
    assert notification.actor_id == poster.pk
    assert notification.verb == Notification.Verb.PROFILE_POST
    assert notification.content_type == ContentType.objects.get_for_model(Thread)
    assert notification.object_id == thread.pk
    assert notification.target == thread
    assert notification.data == {}
    assert Notification.objects.count() == 1


@pytest.mark.django_db
def test_owner_profile_post_does_not_notify_self():
    owner = _make_user("owner")

    response = _post_profile_post(_client_for(owner), owner, "<p>My own post</p>")

    assert response.status_code == 200
    assert Thread.objects.count() == 1
    assert Post.objects.count() == 1
    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_profile_post_respects_in_app_profile_post_preference():
    owner = _make_user("owner")
    poster = _make_user("poster")
    _relate(poster, owner, Tier.MUTUAL)
    preference = notification_service.get_or_create_preference(owner)
    preference.in_app_profile_posts = False
    preference.save(update_fields=["in_app_profile_posts"])

    response = _post_profile_post(_client_for(poster), owner, "<p>Quiet post</p>")

    assert response.status_code == 200
    assert Thread.objects.count() == 1
    assert Notification.objects.count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("blocker_is_owner", [True, False])
def test_blocked_profile_post_is_denied_without_notification(blocker_is_owner):
    owner = _make_user("owner")
    poster = _make_user("poster")
    _relate(poster, owner, Tier.MUTUAL)
    blocker, blocked = (owner, poster) if blocker_is_owner else (poster, owner)
    Block.objects.create(blocker=blocker, blocked=blocked)

    response = _post_profile_post(_client_for(poster), owner, "<p>Blocked</p>")

    assert response.status_code == 403
    assert Thread.objects.count() == 0
    assert Post.objects.count() == 0
    assert Notification.objects.count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("blocker_is_owner", [True, False])
def test_profile_post_hook_suppresses_blocked_actor(blocker_is_owner):
    owner = _make_user("owner")
    poster = _make_user("poster")
    blocker, blocked = (owner, poster) if blocker_is_owner else (poster, owner)
    Block.objects.create(blocker=blocker, blocked=blocked)

    create_thread_for_parent(
        poster,
        ContentType.objects.get_for_model(User),
        owner.pk,
        "Blocked profile post",
        "<p>Still suppressed</p>",
    )

    assert Thread.objects.count() == 1
    assert Post.objects.count() == 1
    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_profile_post_target_visibility_is_checked_at_render_time():
    owner = _make_user("owner")
    poster = _make_user("poster")
    viewer = _make_user("viewer")
    _relate(poster, owner, Tier.MUTUAL)
    _set_privacy(
        owner,
        profile_visibility=Vis.AUTHENTICATED,
        profile_posts_visibility=Vis.MUTUALS,
    )

    response = _post_profile_post(_client_for(poster), owner, "<p>Mutuals only</p>")

    assert response.status_code == 200
    notification = Notification.objects.get()
    profile_url = reverse("profile", kwargs={"username": owner.username})
    assert notification_service.target_is_accessible(notification, owner) is True
    assert notification_service.notification_url(notification, owner) == profile_url

    assert notification_service.target_is_accessible(notification, viewer) is False
    assert notification_service.notification_url(notification, viewer) is None

    _relate(viewer, owner, Tier.MUTUAL)
    assert notification_service.target_is_accessible(notification, viewer) is True
    assert notification_service.notification_url(notification, viewer) == profile_url
