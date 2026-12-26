"""Notification hook tests for social graph connection transitions."""

from __future__ import annotations

import pytest
from dashboard import notifications as notification_service
from dashboard.models import Notification
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from graph.models import Block, RelationshipEvent, Tier
from graph.notifications import notify, notify_relationship_event
from graph.services import (
    accept_connection,
    block_user,
    decline_connection,
    remove_connection,
    request_connection,
    set_tier,
    unblock_user,
)

User = get_user_model()


def _make_user(username: str) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


@pytest.mark.django_db
def test_request_connection_notifies_target_from_actor():
    alice = _make_user("alice")
    bob = _make_user("bob")

    request_connection(alice, bob)

    notification = Notification.objects.get()
    assert notification.recipient_id == bob.pk
    assert notification.actor_id == alice.pk
    assert notification.verb == Notification.Verb.CONNECTION_REQUEST
    assert notification.content_type == ContentType.objects.get_for_model(User)
    assert notification.object_id == alice.pk
    assert notification.data == {}


@pytest.mark.django_db
def test_accept_connection_notifies_requester_from_accepter():
    alice = _make_user("alice")
    bob = _make_user("bob")
    request_connection(alice, bob)

    accept_connection(bob, alice)

    request_notification = Notification.objects.get(
        verb=Notification.Verb.CONNECTION_REQUEST
    )
    assert request_notification.recipient_id == bob.pk
    assert request_notification.actor_id == alice.pk
    assert request_notification.object_id == alice.pk

    accepted = Notification.objects.get(verb=Notification.Verb.CONNECTION_ACCEPTED)
    assert accepted.recipient_id == alice.pk
    assert accepted.actor_id == bob.pk
    assert accepted.content_type == ContentType.objects.get_for_model(User)
    assert accepted.object_id == bob.pk
    assert Notification.objects.count() == 2


@pytest.mark.django_db
def test_quiet_relationship_event_creates_no_notification():
    alice = _make_user("alice")
    bob = _make_user("bob")

    notify_relationship_event(
        alice,
        bob,
        RelationshipEvent.EventType.REQUESTED,
        quiet=True,
    )
    assert Notification.objects.count() == 0

    notify_relationship_event(
        alice,
        bob,
        RelationshipEvent.EventType.REQUESTED,
        quiet=False,
    )
    assert Notification.objects.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("event_type", "verb"),
    [
        ("requested", Notification.Verb.CONNECTION_REQUEST),
        ("accepted", Notification.Verb.CONNECTION_ACCEPTED),
        (RelationshipEvent.EventType.REQUESTED, Notification.Verb.CONNECTION_REQUEST),
        (RelationshipEvent.EventType.ACCEPTED, Notification.Verb.CONNECTION_ACCEPTED),
    ],
)
def test_notify_supports_enum_and_string_event_types(event_type, verb):
    alice = _make_user("alice")
    bob = _make_user("bob")

    notify(alice, bob, event_type)

    notification = Notification.objects.get()
    assert notification.recipient_id == bob.pk
    assert notification.actor_id == alice.pk
    assert notification.verb == verb
    assert notification.object_id == alice.pk


@pytest.mark.django_db
@pytest.mark.parametrize(
    "event_type",
    [
        RelationshipEvent.EventType.DECLINED,
        RelationshipEvent.EventType.UPGRADED,
        RelationshipEvent.EventType.DOWNGRADED,
        RelationshipEvent.EventType.BLOCKED,
        RelationshipEvent.EventType.UNBLOCKED,
        RelationshipEvent.EventType.INTERACTION,
        "declined",
        "unknown",
        None,
    ],
)
def test_other_relationship_event_types_create_no_notification(event_type):
    alice = _make_user("alice")
    bob = _make_user("bob")

    notify_relationship_event(alice, bob, event_type)

    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_only_request_and_accept_transitions_create_notifications():
    alice = _make_user("alice")
    bob = _make_user("bob")

    request_connection(alice, bob)
    assert Notification.objects.count() == 1

    decline_connection(bob, alice)
    assert Notification.objects.count() == 1

    request_connection(alice, bob)
    assert Notification.objects.count() == 2

    accept_connection(bob, alice)
    assert Notification.objects.count() == 3

    set_tier(alice, bob, Tier.TRUSTED)
    set_tier(alice, bob, Tier.MUTUAL)
    remove_connection(alice, bob)
    block_user(alice, bob)
    unblock_user(alice, bob)

    assert Notification.objects.count() == 3


@pytest.mark.django_db
def test_duplicate_transitions_do_not_create_duplicate_notifications():
    alice = _make_user("alice")
    bob = _make_user("bob")
    request_connection(alice, bob)

    with pytest.raises(PermissionDenied):
        request_connection(alice, bob)

    assert (
        Notification.objects.filter(verb=Notification.Verb.CONNECTION_REQUEST).count()
        == 1
    )

    accept_connection(bob, alice)
    with pytest.raises(PermissionDenied):
        accept_connection(bob, alice)

    assert (
        Notification.objects.filter(verb=Notification.Verb.CONNECTION_ACCEPTED).count()
        == 1
    )
    assert Notification.objects.count() == 2


@pytest.mark.django_db
def test_blocked_connection_request_creates_no_notification():
    alice = _make_user("alice")
    bob = _make_user("bob")
    block_user(alice, bob)
    assert Notification.objects.count() == 0

    with pytest.raises(PermissionDenied):
        request_connection(alice, bob)

    assert Notification.objects.count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("blocker_is_recipient", [True, False])
def test_relationship_hook_suppresses_blocked_pair(blocker_is_recipient):
    alice = _make_user("alice")
    bob = _make_user("bob")
    blocker, blocked = (bob, alice) if blocker_is_recipient else (alice, bob)
    Block.objects.create(blocker=blocker, blocked=blocked)

    notify_relationship_event(
        alice,
        bob,
        RelationshipEvent.EventType.REQUESTED,
    )

    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_connection_request_respects_in_app_preference():
    alice = _make_user("alice")
    bob = _make_user("bob")
    preference = notification_service.get_or_create_preference(bob)
    preference.in_app_connection_requests = False
    preference.save(update_fields=["in_app_connection_requests"])

    request_connection(alice, bob)

    assert Notification.objects.count() == 0


@pytest.mark.django_db
def test_notification_failure_does_not_roll_back_connection_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from graph.models import Relationship, Status

    alice = _make_user("alice")
    bob = _make_user("bob")

    def _boom(*args, **kwargs):
        raise RuntimeError("notification backend unavailable")

    monkeypatch.setattr(notification_service, "notify", _boom)
    request_connection(alice, bob)

    relationship = Relationship.objects.get(from_user=alice, to_user=bob)
    assert relationship.status == Status.PENDING
    assert Notification.objects.count() == 0
