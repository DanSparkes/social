import io
import logging
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.db.models import Q
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from graph.integrity import (
    REASON_ACTIVE_MISSING_ACCEPTED_AT,
    REASON_ACTIVE_MISSING_REQUESTER,
    REASON_BLOCKED_WITHOUT_BLOCK,
    REASON_DUPLICATE_PAIR,
    REASON_INACTIVE_HAS_ACCEPTED_AT,
    REASON_INVALID_STATUS,
    REASON_INVALID_TIER,
    REASON_NON_ACTIVE_HIGH_TIER,
    REASON_NON_BLOCKED_WITH_BLOCK,
    REASON_PENDING_HAS_ACCEPTED_AT,
    REASON_PENDING_MISSING_REQUESTER,
    REASON_REQUESTER_MISMATCH,
    find_orphaned_relationships,
)
from graph.models import (
    Block,
    Relationship,
    RelationshipEvent,
    Status,
    Tier,
)
from graph.services import (
    InvalidTierError,
    SelfRelationshipError,
    accept_connection,
    block_user,
    can_interact,
    decline_connection,
    get_relationship,
    get_relationship_tier,
    is_blocked,
    remove_connection,
    request_connection,
    set_tier,
    unblock_user,
)

User = get_user_model()


def _make_user(username, email):
    user = User.objects.create_user(
        username=username, email=email, password="password123"
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


def _event_types(relationship):
    return list(
        RelationshipEvent.objects.filter(relationship_id=relationship.pk)
        .order_by("pk")
        .values_list("event_type", flat=True)
    )


def _latest_event(relationship):
    return (
        RelationshipEvent.objects.filter(relationship_id=relationship.pk)
        .order_by("-pk")
        .first()
    )


_METADATA_KEY_TYPES: dict[str, type] = {
    "status": str,
    "tier": str,
    "previous_status": str,
    "previous_tier": str,
    "action": str,
    "still_blocked": bool,
}

_FORBIDDEN_METADATA_KEYS = ("username", "email", "interaction_score")


def _assert_payload_conforms(payload: dict[str, object]) -> None:
    assert isinstance(payload, dict)
    for key, value in payload.items():
        assert isinstance(key, str)
        assert key in _METADATA_KEY_TYPES, f"unexpected metadata key {key!r}"
        expected_type = _METADATA_KEY_TYPES[key]
        if expected_type is bool:
            assert isinstance(value, bool)
        else:
            assert isinstance(value, str)
    if "status" in payload:
        assert payload["status"] in Status.values
    if "tier" in payload:
        assert payload["tier"] in Tier.values
    if "previous_status" in payload:
        assert payload["previous_status"] in Status.values
    if "previous_tier" in payload:
        assert payload["previous_tier"] in Tier.values
    if "action" in payload:
        assert payload["action"] in {"withdrawn", "removed"}
    for forbidden_key in _FORBIDDEN_METADATA_KEYS:
        assert forbidden_key not in payload


def _assert_metadata_matches_contract(
    event: RelationshipEvent | None,
    expected_event_type: str,
    expected_payload: dict[str, object],
) -> None:
    assert event is not None
    assert event.event_type == expected_event_type
    assert event.metadata == expected_payload
    assert set(event.metadata) == set(expected_payload)
    _assert_payload_conforms(event.metadata)


def _orphan_reasons_by_pk():
    return {
        item.relationship.pk: item.reasons for item in find_orphaned_relationships()
    }


def _staff_client():
    staff = _make_user("graph_staff", "graph_staff@example.com")
    staff.is_staff = True
    staff.save()
    client = Client()
    client.force_login(staff)
    return client


@pytest.fixture
def alice(db):
    return _make_user("alice", "alice@example.com")


@pytest.fixture
def bob(db):
    return _make_user("bob", "bob@example.com")


@pytest.fixture
def carol(db):
    return _make_user("carol", "carol@example.com")


@pytest.mark.django_db
class TestRelationshipModel:
    def test_defaults(self, alice, bob):
        relationship = Relationship.objects.create(from_user=alice, to_user=bob)
        assert relationship.tier == Tier.KNOWN
        assert relationship.status == Status.PENDING
        assert relationship.requested_by is None
        assert relationship.accepted_at is None
        assert relationship.interaction_score == 0
        assert relationship.last_interaction_at is None
        assert relationship.is_muted is False
        assert relationship.created_at is not None
        assert relationship.updated_at is not None

    def test_str_includes_pair_and_tier(self, alice, bob):
        relationship = Relationship.objects.create(from_user=alice, to_user=bob)
        expected = (
            f"Relationship {relationship.pk}: {alice.pk} -> {bob.pk} ({Tier.KNOWN})"
        )
        assert str(relationship) == expected

    def test_str_excludes_interaction_score(self, alice, bob):
        relationship = Relationship.objects.create(
            from_user=alice, to_user=bob, interaction_score=424242
        )
        rendered = str(relationship)
        assert "424242" not in rendered
        assert "interaction_score" not in rendered

    def test_meta_constraints_and_indexes(self):
        assert {constraint.name for constraint in Relationship._meta.constraints} == {
            "graph_rel_from_to_uniq",
            "graph_rel_no_self",
        }
        assert {index.name for index in Relationship._meta.indexes} == {
            "graph_rel_to_tier_status_idx",
            "graph_rel_from_status_idx",
        }

    def test_duplicate_ordered_pair_raises_integrity_error(self, alice, bob):
        Relationship.objects.create(from_user=alice, to_user=bob)
        with pytest.raises(IntegrityError), transaction.atomic():
            Relationship.objects.create(from_user=alice, to_user=bob)
        assert Relationship.objects.count() == 1

    def test_duplicate_ordered_pair_full_clean_raises_validation_error(
        self, alice, bob
    ):
        Relationship.objects.create(from_user=alice, to_user=bob)
        duplicate = Relationship(from_user=alice, to_user=bob)
        with pytest.raises(ValidationError):
            duplicate.full_clean()

    def test_self_relationship_save_raises_integrity_error(self, alice):
        with pytest.raises(IntegrityError), transaction.atomic():
            Relationship.objects.create(from_user=alice, to_user=alice)
        assert Relationship.objects.count() == 0

    def test_self_relationship_full_clean_raises_validation_error(self, alice):
        relationship = Relationship(from_user=alice, to_user=alice)
        with pytest.raises(ValidationError):
            relationship.full_clean()

    def test_negative_interaction_score_rejected_by_validation(self, alice, bob):
        relationship = Relationship(from_user=alice, to_user=bob, interaction_score=-1)
        with pytest.raises(ValidationError):
            relationship.full_clean()

    def test_choice_values(self):
        assert set(Tier.values) == {"KNOWN", "MUTUAL", "TRUSTED"}
        assert set(Status.values) == {"active", "pending", "declined", "blocked"}
        assert set(RelationshipEvent.EventType.values) == {
            "requested",
            "accepted",
            "declined",
            "upgraded",
            "downgraded",
            "blocked",
            "unblocked",
            "interaction",
        }


@pytest.mark.django_db
class TestBlockModel:
    def test_defaults_and_str(self, alice, bob):
        block = Block.objects.create(blocker=alice, blocked=bob)
        assert block.reason == ""
        assert block.created_at is not None
        assert block.removed_at is None
        assert block.removed_by is None
        assert str(block) == f"Block {block.pk}: {alice.pk} blocked {bob.pk}"

    def test_meta_constraints(self):
        constraints = {
            constraint.name: constraint for constraint in Block._meta.constraints
        }
        assert set(constraints) == {
            "graph_block_active_unique_pair",
            "graph_block_no_self",
        }
        active_unique = constraints["graph_block_active_unique_pair"]
        assert active_unique.fields == ("blocker", "blocked")
        assert active_unique.condition == Q(removed_at__isnull=True)

    def test_duplicate_block_raises_integrity_error(self, alice, bob):
        Block.objects.create(blocker=alice, blocked=bob)
        with pytest.raises(IntegrityError), transaction.atomic():
            Block.objects.create(blocker=alice, blocked=bob)
        assert Block.objects.count() == 1

    def test_multiple_removed_blocks_for_same_pair_allowed(self, alice, bob):
        removed_at = timezone.now()
        first = Block.objects.create(
            blocker=alice, blocked=bob, removed_at=removed_at, removed_by=alice
        )
        second = Block.objects.create(
            blocker=alice, blocked=bob, removed_at=removed_at, removed_by=alice
        )
        assert first.pk != second.pk
        assert (
            Block.objects.filter(
                blocker=alice, blocked=bob, removed_at__isnull=False
            ).count()
            == 2
        )

    def test_one_active_block_allowed_with_removed_history(self, alice, bob):
        Block.objects.create(
            blocker=alice,
            blocked=bob,
            removed_at=timezone.now(),
            removed_by=alice,
        )
        active = Block.objects.create(blocker=alice, blocked=bob)
        with pytest.raises(IntegrityError), transaction.atomic():
            Block.objects.create(blocker=alice, blocked=bob)
        active_blocks = Block.objects.filter(
            blocker=alice, blocked=bob, removed_at__isnull=True
        )
        assert list(active_blocks) == [active]

    def test_removed_by_becomes_null_when_removing_user_deleted(
        self, alice, bob, carol
    ):
        block = Block.objects.create(
            blocker=alice,
            blocked=bob,
            removed_at=timezone.now(),
            removed_by=carol,
        )
        assert list(carol.blocks_removed.all()) == [block]
        carol.delete()
        block.refresh_from_db()
        assert Block.objects.filter(pk=block.pk).exists()
        assert block.removed_at is not None
        assert block.removed_by_id is None

    def test_duplicate_block_full_clean_raises_validation_error(self, alice, bob):
        Block.objects.create(blocker=alice, blocked=bob)
        duplicate = Block(blocker=alice, blocked=bob)
        with pytest.raises(ValidationError):
            duplicate.full_clean()

    def test_self_block_raises_integrity_error(self, alice):
        with pytest.raises(IntegrityError), transaction.atomic():
            Block.objects.create(blocker=alice, blocked=alice)
        assert Block.objects.count() == 0

    def test_self_block_full_clean_raises_validation_error(self, alice):
        block = Block(blocker=alice, blocked=alice)
        with pytest.raises(ValidationError):
            block.full_clean()


@pytest.mark.django_db
class TestRelationshipEventModel:
    def test_defaults_and_str(self, alice, bob):
        relationship = Relationship.objects.create(from_user=alice, to_user=bob)
        event = RelationshipEvent.objects.create(
            relationship=relationship,
            event_type=RelationshipEvent.EventType.REQUESTED,
        )
        assert event.metadata == {}
        assert event.actor is None
        assert event.created_at is not None
        assert str(event) == f"{relationship.pk}: requested"


@pytest.mark.django_db
class TestRelationshipEventMetadataContract:
    """Characterization tests for docs/relationship-event-metadata-contract.md."""

    def test_requested_new_request_payload(self, alice, bob):
        relationship = request_connection(alice, bob)
        _assert_metadata_matches_contract(
            _latest_event(relationship),
            RelationshipEvent.EventType.REQUESTED,
            {"status": "pending", "tier": "KNOWN"},
        )

    def test_requested_re_request_after_decline_payload(self, alice, bob):
        request_connection(alice, bob)
        decline_connection(bob, alice)
        relationship = request_connection(bob, alice)
        _assert_metadata_matches_contract(
            _latest_event(relationship),
            RelationshipEvent.EventType.REQUESTED,
            {"previous_status": "declined", "status": "pending", "tier": "KNOWN"},
        )

    def test_accepted_payload(self, alice, bob):
        request_connection(alice, bob)
        relationship = accept_connection(bob, alice)
        _assert_metadata_matches_contract(
            _latest_event(relationship),
            RelationshipEvent.EventType.ACCEPTED,
            {"status": "active", "tier": "MUTUAL"},
        )

    def test_declined_payload(self, alice, bob):
        request_connection(alice, bob)
        relationship = decline_connection(bob, alice)
        _assert_metadata_matches_contract(
            _latest_event(relationship),
            RelationshipEvent.EventType.DECLINED,
            {"status": "declined", "tier": "KNOWN"},
        )

    def test_declined_withdrawal_payload(self, alice, bob):
        request_connection(alice, bob)
        relationship = remove_connection(alice, bob)
        _assert_metadata_matches_contract(
            _latest_event(relationship),
            RelationshipEvent.EventType.DECLINED,
            {
                "action": "withdrawn",
                "previous_status": "pending",
                "status": "declined",
                "tier": "KNOWN",
            },
        )

    def test_upgraded_payload(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        relationship = set_tier(alice, bob, Tier.TRUSTED)
        _assert_metadata_matches_contract(
            _latest_event(relationship),
            RelationshipEvent.EventType.UPGRADED,
            {"previous_tier": "MUTUAL", "tier": "TRUSTED", "status": "active"},
        )

    def test_downgraded_via_set_tier_payload(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        set_tier(alice, bob, Tier.TRUSTED)
        relationship = set_tier(alice, bob, Tier.MUTUAL)
        _assert_metadata_matches_contract(
            _latest_event(relationship),
            RelationshipEvent.EventType.DOWNGRADED,
            {"previous_tier": "TRUSTED", "tier": "MUTUAL", "status": "active"},
        )

    def test_downgraded_via_active_removal_payload(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        set_tier(alice, bob, Tier.TRUSTED)
        relationship = remove_connection(alice, bob)
        _assert_metadata_matches_contract(
            _latest_event(relationship),
            RelationshipEvent.EventType.DOWNGRADED,
            {
                "action": "removed",
                "previous_status": "active",
                "previous_tier": "TRUSTED",
                "status": "declined",
                "tier": "KNOWN",
            },
        )

    def test_blocked_without_existing_relationship_payload(self, alice, bob):
        block_user(alice, bob)
        relationship = get_relationship(alice, bob)
        _assert_metadata_matches_contract(
            _latest_event(relationship),
            RelationshipEvent.EventType.BLOCKED,
            {"status": "blocked"},
        )

    def test_blocked_with_existing_relationship_payload(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        set_tier(alice, bob, Tier.TRUSTED)
        block_user(alice, bob)
        relationship = get_relationship(alice, bob)
        _assert_metadata_matches_contract(
            _latest_event(relationship),
            RelationshipEvent.EventType.BLOCKED,
            {
                "status": "blocked",
                "previous_status": "active",
                "previous_tier": "TRUSTED",
            },
        )

    def test_unblocked_still_blocked_true_payload(self, alice, bob):
        block_user(alice, bob)
        block_user(bob, alice)
        relationship = unblock_user(alice, bob)
        _assert_metadata_matches_contract(
            _latest_event(relationship),
            RelationshipEvent.EventType.UNBLOCKED,
            {"status": "blocked", "still_blocked": True},
        )

    def test_unblocked_still_blocked_false_payload(self, alice, bob):
        block_user(alice, bob)
        relationship = unblock_user(alice, bob)
        _assert_metadata_matches_contract(
            _latest_event(relationship),
            RelationshipEvent.EventType.UNBLOCKED,
            {"status": "declined", "still_blocked": False},
        )

    def test_interaction_has_no_service_producer_and_allows_empty_payload(
        self, alice, bob
    ):
        relationship = request_connection(alice, bob)
        accept_connection(bob, alice)
        set_tier(alice, bob, Tier.TRUSTED)
        set_tier(alice, bob, Tier.MUTUAL)
        remove_connection(alice, bob)
        request_connection(alice, bob)
        decline_connection(bob, alice)
        request_connection(alice, bob)
        block_user(alice, bob)
        unblock_user(alice, bob)

        emitted_types = set(
            RelationshipEvent.objects.values_list("event_type", flat=True)
        )
        assert emitted_types == set(RelationshipEvent.EventType.values) - {
            "interaction"
        }

        direct = RelationshipEvent.objects.create(
            relationship=relationship,
            event_type=RelationshipEvent.EventType.INTERACTION,
        )
        assert direct.metadata == {}
        _assert_payload_conforms(direct.metadata)

    def test_no_emitted_payload_contains_pii_or_interaction_score(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        set_tier(alice, bob, Tier.TRUSTED)
        set_tier(alice, bob, Tier.MUTUAL)
        remove_connection(alice, bob)
        request_connection(alice, bob)
        decline_connection(bob, alice)
        request_connection(alice, bob)
        block_user(alice, bob)
        unblock_user(alice, bob)
        block_user(bob, alice)
        block_user(alice, bob)
        unblock_user(alice, bob)
        unblock_user(bob, alice)

        events = list(RelationshipEvent.objects.all())
        assert events
        forbidden_tokens = {alice.username, bob.username, alice.email, bob.email}
        for event in events:
            _assert_payload_conforms(event.metadata)
            rendered = " ".join(str(value) for value in event.metadata.values())
            for token in forbidden_tokens:
                assert token not in rendered


@pytest.mark.django_db
class TestRelationshipEventActorAttribution:
    """Ticket 013: mutating services persist the acting user on each event."""

    def test_request_connection_records_requester_as_actor(self, alice, bob):
        relationship = request_connection(alice, bob)
        event = _latest_event(relationship)
        assert event.event_type == RelationshipEvent.EventType.REQUESTED
        assert event.actor == alice

    def test_accept_connection_records_recipient_as_actor(self, alice, bob):
        request_connection(alice, bob)
        relationship = accept_connection(bob, alice)
        event = _latest_event(relationship)
        assert event.event_type == RelationshipEvent.EventType.ACCEPTED
        assert event.actor == bob

    def test_decline_connection_records_recipient_as_actor(self, alice, bob):
        request_connection(alice, bob)
        relationship = decline_connection(bob, alice)
        event = _latest_event(relationship)
        assert event.event_type == RelationshipEvent.EventType.DECLINED
        assert event.actor == bob

    def test_set_tier_records_owner_as_actor(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        relationship = set_tier(bob, alice, Tier.TRUSTED)
        event = _latest_event(relationship)
        assert event.event_type == RelationshipEvent.EventType.UPGRADED
        assert event.actor == bob

    def test_remove_connection_records_acting_party_as_actor(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        relationship = remove_connection(bob, alice)
        event = _latest_event(relationship)
        assert event.event_type == RelationshipEvent.EventType.DOWNGRADED
        assert event.actor == bob

    def test_block_user_records_blocker_as_actor(self, alice, bob):
        block_user(alice, bob)
        relationship = get_relationship(alice, bob)
        event = _latest_event(relationship)
        assert event.event_type == RelationshipEvent.EventType.BLOCKED
        assert event.actor == alice

    def test_unblock_user_records_unblocker_as_actor(self, alice, bob):
        block_user(alice, bob)
        relationship = unblock_user(alice, bob)
        event = _latest_event(relationship)
        assert event.event_type == RelationshipEvent.EventType.UNBLOCKED
        assert event.actor == alice

    def test_actor_becomes_null_when_acting_user_deleted(self, alice, bob, carol):
        relationship = Relationship.objects.create(from_user=bob, to_user=carol)
        event = RelationshipEvent.objects.create(
            relationship=relationship,
            event_type=RelationshipEvent.EventType.INTERACTION,
            actor=alice,
        )
        assert list(alice.graph_events.all()) == [event]
        alice.delete()
        event.refresh_from_db()
        assert RelationshipEvent.objects.filter(pk=event.pk).exists()
        assert event.actor_id is None
        assert event.actor is None


class TestServiceErrors:
    def test_error_inheritance(self):
        assert issubclass(SelfRelationshipError, PermissionDenied)
        assert issubclass(SelfRelationshipError, ValueError)
        assert issubclass(InvalidTierError, PermissionDenied)
        assert issubclass(InvalidTierError, ValueError)


@pytest.mark.django_db
class TestRelationshipReads:
    def test_get_relationship_is_symmetric(self, alice, bob):
        relationship = request_connection(alice, bob)
        assert get_relationship(alice, bob) == relationship
        assert get_relationship(bob, alice) == relationship

    def test_get_relationship_none_for_missing_or_self(self, alice, bob):
        assert get_relationship(alice, bob) is None
        assert get_relationship(alice, alice) is None

    def test_get_relationship_tier_requires_active_state(self, alice, bob):
        assert get_relationship_tier(alice, bob) is None
        request_connection(alice, bob)
        assert get_relationship_tier(alice, bob) is None
        assert get_relationship_tier(bob, alice) is None
        accept_connection(bob, alice)
        assert get_relationship_tier(alice, bob) == Tier.MUTUAL
        assert get_relationship_tier(bob, alice) == Tier.MUTUAL
        set_tier(alice, bob, Tier.TRUSTED)
        assert get_relationship_tier(alice, bob) == Tier.TRUSTED
        assert get_relationship_tier(bob, alice) == Tier.TRUSTED
        remove_connection(alice, bob)
        assert get_relationship_tier(alice, bob) is None
        assert get_relationship_tier(bob, alice) is None

    def test_get_relationship_tier_none_when_blocked_or_self(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        block_user(alice, bob)
        assert get_relationship_tier(alice, bob) is None
        assert get_relationship_tier(bob, alice) is None
        assert get_relationship_tier(alice, alice) is None

    def test_is_blocked_is_symmetric(self, alice, bob, carol):
        assert is_blocked(alice, bob) is False
        assert is_blocked(alice, alice) is False
        block_user(alice, bob)
        assert is_blocked(alice, bob) is True
        assert is_blocked(bob, alice) is True
        assert is_blocked(alice, carol) is False
        assert is_blocked(bob, carol) is False

    def test_can_interact_allows_self_and_unblocked_pairs(self, alice, bob):
        assert can_interact(alice, alice, "view") is True
        assert can_interact(alice, bob, "view") is True

    def test_can_interact_denies_blocked_pairs_in_both_directions(self, alice, bob):
        block_user(alice, bob)
        for viewer, owner in ((alice, bob), (bob, alice)):
            assert can_interact(viewer, owner, "view") is False
            assert can_interact(viewer, owner, "comment") is False
            assert can_interact(viewer, owner, "message") is False

    def test_can_interact_denies_unauthenticated_and_unsaved_users(self, alice, bob):
        assert can_interact(AnonymousUser(), alice, "view") is False
        assert can_interact(alice, AnonymousUser(), "view") is False
        assert can_interact(User(username="unsaved"), alice, "view") is False
        assert can_interact(alice, User(username="unsaved"), "view") is False


@pytest.mark.django_db
class TestRequestConnection:
    def test_request_creates_pending_known_row(self, alice, bob):
        relationship = request_connection(alice, bob)
        assert relationship.pk is not None
        assert relationship.from_user == alice
        assert relationship.to_user == bob
        assert relationship.requested_by == alice
        assert relationship.status == Status.PENDING
        assert relationship.tier == Tier.KNOWN
        assert relationship.accepted_at is None
        assert relationship.interaction_score == 0
        assert Relationship.objects.count() == 1
        assert _event_types(relationship) == ["requested"]
        event = _latest_event(relationship)
        assert event.metadata["status"] == "pending"
        assert event.metadata["tier"] == "KNOWN"

    def test_request_self_raises_self_relationship_error(self, alice):
        with pytest.raises(SelfRelationshipError):
            request_connection(alice, alice)
        assert Relationship.objects.count() == 0
        assert RelationshipEvent.objects.count() == 0

    def test_request_duplicate_pending_same_direction_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        with pytest.raises(PermissionDenied):
            request_connection(alice, bob)
        assert Relationship.objects.count() == 1
        assert _event_types(relationship) == ["requested"]

    def test_request_duplicate_pending_reverse_direction_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        with pytest.raises(PermissionDenied):
            request_connection(bob, alice)
        assert Relationship.objects.count() == 1
        assert _event_types(relationship) == ["requested"]

    def test_request_active_raises_in_either_direction(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        with pytest.raises(PermissionDenied):
            request_connection(alice, bob)
        with pytest.raises(PermissionDenied):
            request_connection(bob, alice)
        relationship = get_relationship(alice, bob)
        assert _event_types(relationship) == ["requested", "accepted"]

    def test_request_after_decline_reuses_and_reorients_row(self, alice, bob):
        original = request_connection(alice, bob)
        decline_connection(bob, alice)
        relationship = request_connection(bob, alice)
        assert relationship.pk == original.pk
        assert Relationship.objects.count() == 1
        assert relationship.from_user == bob
        assert relationship.to_user == alice
        assert relationship.requested_by == bob
        assert relationship.status == Status.PENDING
        assert relationship.tier == Tier.KNOWN
        assert relationship.accepted_at is None
        assert _event_types(relationship) == ["requested", "declined", "requested"]
        assert _latest_event(relationship).metadata["previous_status"] == "declined"

    def test_request_after_removal_reuses_row(self, alice, bob):
        original = request_connection(alice, bob)
        accept_connection(bob, alice)
        remove_connection(bob, alice)
        relationship = request_connection(bob, alice)
        assert relationship.pk == original.pk
        assert Relationship.objects.count() == 1
        assert relationship.from_user == bob
        assert relationship.to_user == alice
        assert relationship.status == Status.PENDING
        assert relationship.tier == Tier.KNOWN

    def test_request_blocked_by_actor_raises_both_directions(self, alice, bob):
        block_user(alice, bob)
        with pytest.raises(PermissionDenied):
            request_connection(alice, bob)
        with pytest.raises(PermissionDenied):
            request_connection(bob, alice)
        assert Relationship.objects.count() == 1
        assert _event_types(get_relationship(alice, bob)) == ["blocked"]

    def test_request_blocked_by_target_raises_both_directions(self, alice, bob):
        block_user(bob, alice)
        with pytest.raises(PermissionDenied):
            request_connection(alice, bob)
        with pytest.raises(PermissionDenied):
            request_connection(bob, alice)
        assert Relationship.objects.count() == 1
        assert _event_types(get_relationship(alice, bob)) == ["blocked"]


@pytest.mark.django_db
class TestAcceptConnection:
    def test_accept_flips_same_row_to_active_mutual(self, alice, bob):
        original = request_connection(alice, bob)
        relationship = accept_connection(bob, alice)
        assert relationship.pk == original.pk
        assert Relationship.objects.count() == 1
        assert relationship.from_user == alice
        assert relationship.to_user == bob
        assert relationship.status == Status.ACTIVE
        assert relationship.tier == Tier.MUTUAL
        assert relationship.accepted_at is not None
        assert _event_types(relationship) == ["requested", "accepted"]

    def test_accept_self_raises(self, alice):
        with pytest.raises(SelfRelationshipError):
            accept_connection(alice, alice)

    def test_accept_without_request_raises(self, alice, bob):
        with pytest.raises(PermissionDenied):
            accept_connection(alice, bob)
        assert Relationship.objects.count() == 0
        assert RelationshipEvent.objects.count() == 0

    def test_accept_by_requester_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        with pytest.raises(PermissionDenied):
            accept_connection(alice, bob)
        relationship.refresh_from_db()
        assert relationship.status == Status.PENDING
        assert relationship.tier == Tier.KNOWN
        assert relationship.accepted_at is None
        assert _event_types(relationship) == ["requested"]

    def test_accept_after_decline_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        decline_connection(bob, alice)
        with pytest.raises(PermissionDenied):
            accept_connection(bob, alice)
        relationship.refresh_from_db()
        assert relationship.status == Status.DECLINED
        assert _event_types(relationship) == ["requested", "declined"]

    def test_accept_already_active_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        accept_connection(bob, alice)
        with pytest.raises(PermissionDenied):
            accept_connection(bob, alice)
        assert _event_types(relationship) == ["requested", "accepted"]

    def test_accept_while_blocked_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        block_user(alice, bob)
        with pytest.raises(PermissionDenied):
            accept_connection(bob, alice)
        relationship.refresh_from_db()
        assert relationship.status == Status.BLOCKED
        assert _event_types(relationship) == ["requested", "blocked"]


@pytest.mark.django_db
class TestDeclineConnection:
    def test_decline_sets_declined_known(self, alice, bob):
        original = request_connection(alice, bob)
        relationship = decline_connection(bob, alice)
        assert relationship.pk == original.pk
        assert relationship.status == Status.DECLINED
        assert relationship.tier == Tier.KNOWN
        assert relationship.accepted_at is None
        assert _event_types(relationship) == ["requested", "declined"]

    def test_decline_self_raises(self, alice):
        with pytest.raises(SelfRelationshipError):
            decline_connection(alice, alice)

    def test_decline_without_request_raises(self, alice, bob):
        with pytest.raises(PermissionDenied):
            decline_connection(alice, bob)
        assert RelationshipEvent.objects.count() == 0

    def test_decline_by_requester_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        with pytest.raises(PermissionDenied):
            decline_connection(alice, bob)
        relationship.refresh_from_db()
        assert relationship.status == Status.PENDING
        assert _event_types(relationship) == ["requested"]

    def test_decline_after_accept_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        accept_connection(bob, alice)
        with pytest.raises(PermissionDenied):
            decline_connection(bob, alice)
        relationship.refresh_from_db()
        assert relationship.status == Status.ACTIVE
        assert _event_types(relationship) == ["requested", "accepted"]

    def test_decline_already_declined_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        decline_connection(bob, alice)
        with pytest.raises(PermissionDenied):
            decline_connection(bob, alice)
        assert _event_types(relationship) == ["requested", "declined"]

    def test_decline_while_blocked_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        block_user(alice, bob)
        with pytest.raises(PermissionDenied):
            decline_connection(bob, alice)
        relationship.refresh_from_db()
        assert relationship.status == Status.BLOCKED
        assert _event_types(relationship) == ["requested", "blocked"]


@pytest.mark.django_db
class TestSetTier:
    def test_set_trusted_on_mutual_upgrades(self, alice, bob):
        relationship = request_connection(alice, bob)
        accept_connection(bob, alice)
        updated = set_tier(alice, bob, Tier.TRUSTED)
        assert updated.pk == relationship.pk
        assert updated.status == Status.ACTIVE
        assert updated.tier == Tier.TRUSTED
        assert updated.accepted_at is not None
        assert _event_types(updated) == ["requested", "accepted", "upgraded"]
        event = _latest_event(updated)
        assert event.metadata["previous_tier"] == "MUTUAL"
        assert event.metadata["tier"] == "TRUSTED"

    def test_set_tier_accepts_string_value(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        relationship = set_tier(alice, bob, "trusted")
        assert relationship.tier == Tier.TRUSTED

    def test_set_tier_same_tier_is_noop_without_event(self, alice, bob):
        relationship = request_connection(alice, bob)
        accept_connection(bob, alice)
        result = set_tier(alice, bob, Tier.MUTUAL)
        assert result.pk == relationship.pk
        result.refresh_from_db()
        assert result.tier == Tier.MUTUAL
        assert _event_types(result) == ["requested", "accepted"]

    def test_set_tier_downgrade_trusted_to_mutual_explicit(self, alice, bob):
        relationship = request_connection(alice, bob)
        accept_connection(bob, alice)
        set_tier(alice, bob, Tier.TRUSTED)
        updated = set_tier(alice, bob, Tier.MUTUAL)
        assert updated.pk == relationship.pk
        assert updated.tier == Tier.MUTUAL
        assert _event_types(updated) == [
            "requested",
            "accepted",
            "upgraded",
            "downgraded",
        ]
        event = _latest_event(updated)
        assert event.metadata["previous_tier"] == "TRUSTED"
        assert event.metadata["tier"] == "MUTUAL"

    def test_set_tier_notifications_quiet_only_for_downgrade(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        with patch("graph.services.notifications.notify_relationship_event") as notify:
            set_tier(alice, bob, Tier.TRUSTED)
            assert notify.call_args.kwargs["quiet"] is False
            notify.reset_mock()
            set_tier(alice, bob, Tier.MUTUAL)
            assert notify.call_args.kwargs["quiet"] is True

    def test_set_tier_self_raises(self, alice):
        with pytest.raises(SelfRelationshipError):
            set_tier(alice, alice, Tier.MUTUAL)

    def test_set_tier_invalid_value_raises_invalid_tier_error(self, alice, bob):
        relationship = request_connection(alice, bob)
        accept_connection(bob, alice)
        with pytest.raises(InvalidTierError):
            set_tier(alice, bob, "unknown-tier")
        with pytest.raises(InvalidTierError):
            set_tier(alice, bob, None)
        relationship.refresh_from_db()
        assert relationship.tier == Tier.MUTUAL
        assert _event_types(relationship) == ["requested", "accepted"]

    def test_set_tier_requires_existing_relationship(self, alice, bob):
        with pytest.raises(PermissionDenied):
            set_tier(alice, bob, Tier.TRUSTED)
        assert Relationship.objects.count() == 0
        assert RelationshipEvent.objects.count() == 0

    def test_set_tier_pending_relationship_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        with pytest.raises(PermissionDenied):
            set_tier(alice, bob, Tier.MUTUAL)
        with pytest.raises(PermissionDenied):
            set_tier(alice, bob, Tier.TRUSTED)
        relationship.refresh_from_db()
        assert relationship.status == Status.PENDING
        assert relationship.tier == Tier.KNOWN
        assert _event_types(relationship) == ["requested"]

    def test_set_tier_active_known_requires_acceptance(self, alice, bob):
        relationship = Relationship.objects.create(
            from_user=alice,
            to_user=bob,
            requested_by=alice,
            status=Status.ACTIVE,
            tier=Tier.KNOWN,
            accepted_at=None,
        )
        with pytest.raises(PermissionDenied):
            set_tier(alice, bob, Tier.TRUSTED)
        with pytest.raises(PermissionDenied):
            set_tier(alice, bob, Tier.MUTUAL)
        relationship.refresh_from_db()
        assert relationship.tier == Tier.KNOWN
        assert _event_types(relationship) == []

    def test_set_tier_declined_relationship_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        decline_connection(bob, alice)
        with pytest.raises(PermissionDenied):
            set_tier(alice, bob, Tier.MUTUAL)
        relationship.refresh_from_db()
        assert relationship.status == Status.DECLINED
        assert _event_types(relationship) == ["requested", "declined"]

    def test_set_tier_blocked_relationship_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        accept_connection(bob, alice)
        block_user(alice, bob)
        with pytest.raises(PermissionDenied):
            set_tier(alice, bob, Tier.TRUSTED)
        relationship.refresh_from_db()
        assert relationship.status == Status.BLOCKED
        assert relationship.tier == Tier.KNOWN
        assert _event_types(relationship) == ["requested", "accepted", "blocked"]


@pytest.mark.django_db
class TestRemoveConnection:
    def test_requester_withdraws_pending(self, alice, bob):
        original = request_connection(alice, bob)
        relationship = remove_connection(alice, bob)
        assert relationship.pk == original.pk
        assert relationship.status == Status.DECLINED
        assert relationship.tier == Tier.KNOWN
        assert relationship.accepted_at is None
        assert relationship.requested_by is None
        assert _event_types(relationship) == ["requested", "declined"]
        assert _latest_event(relationship).metadata["action"] == "withdrawn"

    def test_recipient_cannot_withdraw_pending(self, alice, bob):
        relationship = request_connection(alice, bob)
        with pytest.raises(PermissionDenied):
            remove_connection(bob, alice)
        relationship.refresh_from_db()
        assert relationship.status == Status.PENDING
        assert _event_types(relationship) == ["requested"]

    @pytest.mark.parametrize("by_requester", [True, False])
    def test_active_connection_removable_by_either_party(
        self, alice, bob, by_requester
    ):
        original = request_connection(alice, bob)
        accept_connection(bob, alice)
        set_tier(alice, bob, Tier.TRUSTED)
        actor, target = (alice, bob) if by_requester else (bob, alice)
        relationship = remove_connection(actor, target)
        assert relationship.pk == original.pk
        assert relationship.status == Status.DECLINED
        assert relationship.tier == Tier.KNOWN
        assert relationship.accepted_at is None
        assert relationship.requested_by is None
        assert _event_types(relationship) == [
            "requested",
            "accepted",
            "upgraded",
            "downgraded",
        ]
        event = _latest_event(relationship)
        assert event.metadata["action"] == "removed"
        assert event.metadata["previous_status"] == "active"
        assert event.metadata["previous_tier"] == "TRUSTED"

    def test_active_removal_notification_is_quiet(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        with patch("graph.services.notifications.notify_relationship_event") as notify:
            remove_connection(alice, bob)
            assert notify.call_args.kwargs["quiet"] is True

    def test_remove_self_raises(self, alice):
        with pytest.raises(SelfRelationshipError):
            remove_connection(alice, alice)

    def test_remove_without_relationship_raises(self, alice, bob):
        with pytest.raises(PermissionDenied):
            remove_connection(alice, bob)
        assert RelationshipEvent.objects.count() == 0

    def test_remove_declined_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        decline_connection(bob, alice)
        with pytest.raises(PermissionDenied):
            remove_connection(alice, bob)
        relationship.refresh_from_db()
        assert relationship.status == Status.DECLINED
        assert _event_types(relationship) == ["requested", "declined"]

    def test_remove_blocked_raises(self, alice, bob):
        relationship = request_connection(alice, bob)
        block_user(alice, bob)
        with pytest.raises(PermissionDenied):
            remove_connection(alice, bob)
        relationship.refresh_from_db()
        assert relationship.status == Status.BLOCKED
        assert _event_types(relationship) == ["requested", "blocked"]


@pytest.mark.django_db
class TestBlockUser:
    def test_block_creates_block_and_blocked_relationship(self, alice, bob):
        block = block_user(alice, bob, reason="spam")
        assert isinstance(block, Block)
        assert block.blocker == alice
        assert block.blocked == bob
        assert block.reason == "spam"
        assert Block.objects.count() == 1
        relationship = get_relationship(alice, bob)
        assert relationship.status == Status.BLOCKED
        assert relationship.tier == Tier.KNOWN
        assert relationship.accepted_at is None
        assert relationship.requested_by is None
        assert _event_types(relationship) == ["blocked"]
        assert is_blocked(alice, bob) is True
        assert is_blocked(bob, alice) is True

    def test_block_default_reason_is_empty(self, alice, bob):
        block = block_user(alice, bob)
        assert block.reason == ""

    def test_block_clears_active_relationship_state(self, alice, bob):
        original = request_connection(alice, bob)
        accept_connection(bob, alice)
        set_tier(alice, bob, Tier.TRUSTED)
        block_user(alice, bob)
        relationship = get_relationship(alice, bob)
        assert relationship.pk == original.pk
        assert Relationship.objects.count() == 1
        assert relationship.status == Status.BLOCKED
        assert relationship.tier == Tier.KNOWN
        assert relationship.accepted_at is None
        assert relationship.requested_by is None
        assert _event_types(relationship) == [
            "requested",
            "accepted",
            "upgraded",
            "blocked",
        ]
        event = _latest_event(relationship)
        assert event.metadata["previous_status"] == "active"
        assert event.metadata["previous_tier"] == "TRUSTED"

    def test_block_clears_pending_relationship_state(self, alice, bob):
        original = request_connection(alice, bob)
        block_user(alice, bob)
        relationship = get_relationship(alice, bob)
        assert relationship.pk == original.pk
        assert relationship.status == Status.BLOCKED
        assert relationship.tier == Tier.KNOWN
        assert relationship.accepted_at is None
        assert relationship.requested_by is None
        assert _event_types(relationship) == ["requested", "blocked"]
        assert _latest_event(relationship).metadata["previous_status"] == "pending"

    def test_block_existing_block_is_idempotent(self, alice, bob):
        first = block_user(alice, bob)
        second = block_user(alice, bob, reason="ignored")
        assert second.pk == first.pk
        assert Block.objects.count() == 1
        assert Relationship.objects.count() == 1
        assert _event_types(get_relationship(alice, bob)) == ["blocked"]

    def test_block_self_raises(self, alice):
        with pytest.raises(SelfRelationshipError):
            block_user(alice, alice)
        assert Block.objects.count() == 0
        assert Relationship.objects.count() == 0

    def test_reverse_block_adds_second_block_row(self, alice, bob):
        block_user(alice, bob)
        block_user(bob, alice)
        assert Block.objects.count() == 2
        assert get_relationship(alice, bob).status == Status.BLOCKED
        assert is_blocked(alice, bob) is True
        assert _event_types(get_relationship(alice, bob)) == ["blocked", "blocked"]

    def test_blocked_pair_rejects_all_mutations_either_direction(self, alice, bob):
        request_connection(alice, bob)
        block_user(bob, alice)
        for actor, target in ((alice, bob), (bob, alice)):
            with pytest.raises(PermissionDenied):
                request_connection(actor, target)
            with pytest.raises(PermissionDenied):
                accept_connection(actor, target)
            with pytest.raises(PermissionDenied):
                decline_connection(actor, target)
            with pytest.raises(PermissionDenied):
                set_tier(actor, target, Tier.TRUSTED)
            with pytest.raises(PermissionDenied):
                remove_connection(actor, target)
        relationship = get_relationship(alice, bob)
        assert relationship.status == Status.BLOCKED
        assert relationship.tier == Tier.KNOWN
        assert _event_types(relationship) == ["requested", "blocked"]


@pytest.mark.django_db
class TestUnblockUser:
    def test_blocker_unblocks_sets_declined_state(self, alice, bob):
        block = block_user(alice, bob)
        relationship = get_relationship(alice, bob)
        unblocked = unblock_user(alice, bob)
        block.refresh_from_db()
        assert Block.objects.count() == 1
        assert block.removed_at is not None
        assert block.removed_by == alice
        assert not Block.objects.filter(removed_at__isnull=True).exists()
        assert unblocked.pk == relationship.pk
        assert unblocked.status == Status.DECLINED
        assert unblocked.tier == Tier.KNOWN
        assert unblocked.accepted_at is None
        assert unblocked.requested_by is None
        assert _event_types(unblocked) == ["blocked", "unblocked"]
        assert _latest_event(unblocked).metadata["still_blocked"] is False
        assert is_blocked(alice, bob) is False
        assert is_blocked(bob, alice) is False
        assert get_relationship_tier(alice, bob) is None

    def test_unblock_requires_blocker(self, alice, bob, carol):
        block_user(alice, bob)
        with pytest.raises(PermissionDenied):
            unblock_user(bob, alice)
        with pytest.raises(PermissionDenied):
            unblock_user(carol, alice)
        assert Block.objects.count() == 1
        block = Block.objects.get()
        assert block.removed_at is None
        assert block.removed_by is None
        relationship = get_relationship(alice, bob)
        assert relationship.status == Status.BLOCKED
        assert _event_types(relationship) == ["blocked"]

    def test_unblock_without_block_raises(self, alice, bob):
        with pytest.raises(PermissionDenied):
            unblock_user(alice, bob)
        assert RelationshipEvent.objects.count() == 0

    def test_unblock_self_raises(self, alice):
        with pytest.raises(SelfRelationshipError):
            unblock_user(alice, alice)

    def test_unblock_with_reverse_block_keeps_blocked(self, alice, bob):
        forward_block = block_user(alice, bob)
        reverse_block = block_user(bob, alice)
        relationship = get_relationship(alice, bob)
        still_blocked = unblock_user(alice, bob)
        forward_block.refresh_from_db()
        reverse_block.refresh_from_db()
        assert forward_block.removed_at is not None
        assert forward_block.removed_by == alice
        assert reverse_block.removed_at is None
        assert reverse_block.removed_by is None
        assert (
            Block.objects.filter(
                blocker=alice, blocked=bob, removed_at__isnull=True
            ).exists()
            is False
        )
        assert (
            Block.objects.filter(
                blocker=bob, blocked=alice, removed_at__isnull=True
            ).exists()
            is True
        )
        assert still_blocked.status == Status.BLOCKED
        assert still_blocked.tier == Tier.KNOWN
        assert is_blocked(alice, bob) is True
        assert _event_types(still_blocked) == ["blocked", "blocked", "unblocked"]
        assert _latest_event(still_blocked).metadata["still_blocked"] is True
        cleared = unblock_user(bob, alice)
        reverse_block.refresh_from_db()
        assert reverse_block.removed_at is not None
        assert reverse_block.removed_by == bob
        assert Block.objects.count() == 2
        assert not Block.objects.filter(removed_at__isnull=True).exists()
        assert cleared.pk == relationship.pk
        assert cleared.status == Status.DECLINED
        assert cleared.tier == Tier.KNOWN
        assert is_blocked(alice, bob) is False
        assert _event_types(cleared) == [
            "blocked",
            "blocked",
            "unblocked",
            "unblocked",
        ]
        assert _latest_event(cleared).metadata["still_blocked"] is False

    def test_unblock_creates_declined_row_when_missing(self, alice, bob):
        block = Block.objects.create(blocker=alice, blocked=bob)
        relationship = unblock_user(alice, bob)
        block.refresh_from_db()
        assert Block.objects.count() == 1
        assert block.removed_at is not None
        assert block.removed_by == alice
        assert not Block.objects.filter(removed_at__isnull=True).exists()
        assert relationship.status == Status.DECLINED
        assert relationship.tier == Tier.KNOWN
        assert relationship.requested_by is None
        assert _event_types(relationship) == ["unblocked"]

    def test_unblock_reblock_unblock_preserves_history(self, alice, bob):
        first_block = block_user(alice, bob, reason="first")
        first_unblocked = unblock_user(alice, bob)
        second_block = block_user(alice, bob, reason="second")
        assert second_block.pk != first_block.pk
        first_block.refresh_from_db()
        assert first_block.removed_at is not None
        assert first_block.removed_by == alice
        assert first_block.reason == "first"
        assert second_block.removed_at is None
        assert second_block.removed_by is None
        assert second_block.reason == "second"
        assert Block.objects.count() == 2
        assert Block.objects.filter(removed_at__isnull=True).count() == 1
        assert is_blocked(alice, bob) is True
        assert get_relationship_tier(alice, bob) is None
        relationship = get_relationship(alice, bob)
        assert relationship.status == Status.BLOCKED
        assert _event_types(relationship) == ["blocked", "unblocked", "blocked"]
        second_unblocked = unblock_user(alice, bob)
        second_block.refresh_from_db()
        assert second_block.removed_at is not None
        assert second_block.removed_by == alice
        assert Block.objects.count() == 2
        assert not Block.objects.filter(removed_at__isnull=True).exists()
        assert second_unblocked.pk == first_unblocked.pk
        assert second_unblocked.status == Status.DECLINED
        assert second_unblocked.tier == Tier.KNOWN
        assert is_blocked(alice, bob) is False
        assert get_relationship_tier(alice, bob) is None
        assert _event_types(second_unblocked) == [
            "blocked",
            "unblocked",
            "blocked",
            "unblocked",
        ]
        assert _latest_event(second_unblocked).metadata["still_blocked"] is False


@pytest.mark.django_db
class TestInteractionScore:
    def test_service_mutations_do_not_write_interaction_score(self, alice, bob):
        relationship = request_connection(alice, bob)
        assert relationship.interaction_score == 0
        Relationship.objects.filter(pk=relationship.pk).update(interaction_score=37)
        accept_connection(bob, alice)
        set_tier(alice, bob, Tier.TRUSTED)
        set_tier(alice, bob, Tier.MUTUAL)
        remove_connection(alice, bob)
        request_connection(alice, bob)
        decline_connection(bob, alice)
        request_connection(alice, bob)
        block_user(alice, bob)
        unblock_user(alice, bob)
        relationship.refresh_from_db()
        assert relationship.interaction_score == 37
        assert all(
            "interaction_score" not in event.metadata
            for event in RelationshipEvent.objects.all()
        )


@pytest.mark.django_db
class TestObservability:
    def test_service_logs_contain_no_user_identifiers(self, caplog):
        for index in range(10):
            User.objects.create_user(
                username=f"padding_{index}",
                email=f"padding_{index}@example.com",
                password="password123",
            )
        alice = _make_user("obs_alice", "obs_alice@example.com")
        bob = _make_user("obs_bob", "obs_bob@example.com")
        with caplog.at_level(logging.INFO, logger="graph.services"):
            request_connection(alice, bob)
            accept_connection(bob, alice)
            set_tier(alice, bob, Tier.TRUSTED)
            set_tier(alice, bob, Tier.MUTUAL)
            block_user(alice, bob)
            unblock_user(alice, bob)
        records = [
            record for record in caplog.records if record.name == "graph.services"
        ]
        assert records
        messages = [record.getMessage() for record in records]
        assert any(message.startswith("graph.transition.") for message in messages)
        assert any(message.startswith("graph.counter.") for message in messages)
        assert {
            "graph.counter.request_sent",
            "graph.counter.request_accepted",
            "graph.counter.blocked",
        }.issubset(set(messages))
        forbidden = {
            alice.username,
            bob.username,
            alice.email,
            bob.email,
            str(alice.pk),
            str(bob.pk),
        }
        extra_keys = {
            "graph_event_type",
            "relationship_id",
            "status",
            "tier",
            "graph_counter",
        }
        for record in records:
            for token in forbidden:
                assert token not in record.getMessage()
            rendered_extras = " ".join(
                str(value)
                for key, value in record.__dict__.items()
                if key in extra_keys
            )
            for token in forbidden:
                assert token not in rendered_extras
            for forbidden_key in (
                "username",
                "email",
                "user_id",
                "actor_id",
                "target_id",
            ):
                assert forbidden_key not in record.__dict__


@pytest.mark.django_db
class TestAtomicity:
    def test_request_rolls_back_relationship_when_event_emit_fails(self, alice, bob):
        with (
            patch("graph.services._emit_event", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError),
        ):
            request_connection(alice, bob)
        assert Relationship.objects.count() == 0
        assert RelationshipEvent.objects.count() == 0

    def test_accept_rolls_back_state_when_event_emit_fails(self, alice, bob):
        relationship = request_connection(alice, bob)
        with (
            patch("graph.services._emit_event", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError),
        ):
            accept_connection(bob, alice)
        relationship.refresh_from_db()
        assert relationship.status == Status.PENDING
        assert relationship.tier == Tier.KNOWN
        assert relationship.accepted_at is None
        assert _event_types(relationship) == ["requested"]


@pytest.mark.django_db
class TestOrphanDetection:
    def test_empty_database_has_no_orphans(self):
        assert find_orphaned_relationships() == []

    def test_healthy_service_flows_have_no_orphans(self, alice, bob):
        relationship = request_connection(alice, bob)
        assert find_orphaned_relationships() == []
        accept_connection(bob, alice)
        assert find_orphaned_relationships() == []
        set_tier(alice, bob, Tier.TRUSTED)
        assert find_orphaned_relationships() == []
        set_tier(alice, bob, Tier.MUTUAL)
        assert find_orphaned_relationships() == []
        set_tier(alice, bob, Tier.KNOWN)
        assert find_orphaned_relationships() == []
        relationship.refresh_from_db()
        assert relationship.status == Status.ACTIVE
        assert relationship.tier == Tier.KNOWN
        assert relationship.accepted_at is not None
        remove_connection(alice, bob)
        assert find_orphaned_relationships() == []
        request_connection(bob, alice)
        assert find_orphaned_relationships() == []
        decline_connection(alice, bob)
        assert find_orphaned_relationships() == []
        request_connection(alice, bob)
        assert find_orphaned_relationships() == []
        remove_connection(alice, bob)
        assert find_orphaned_relationships() == []

    def test_healthy_block_and_unblock_flows_have_no_orphans(self, alice, bob):
        block_user(alice, bob)
        assert find_orphaned_relationships() == []
        block_user(bob, alice)
        assert find_orphaned_relationships() == []
        unblock_user(alice, bob)
        assert find_orphaned_relationships() == []
        relationship = get_relationship(alice, bob)
        assert relationship.status == Status.BLOCKED
        unblock_user(bob, alice)
        assert find_orphaned_relationships() == []
        relationship.refresh_from_db()
        assert relationship.status == Status.DECLINED

    def test_healthy_block_after_trusted_relationship_has_no_orphans(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        set_tier(alice, bob, Tier.TRUSTED)
        block_user(alice, bob)
        assert find_orphaned_relationships() == []
        unblock_user(alice, bob)
        assert find_orphaned_relationships() == []

    def test_healthy_unblock_creates_declined_row_without_orphans(self, alice, bob):
        Block.objects.create(blocker=alice, blocked=bob)
        relationship = unblock_user(alice, bob)
        assert relationship.status == Status.DECLINED
        assert find_orphaned_relationships() == []

    def test_removed_block_row_does_not_orphan_active_relationship(self, alice, bob):
        relationship = request_connection(alice, bob)
        accept_connection(bob, alice)
        relationship.refresh_from_db()
        Block.objects.create(
            blocker=alice,
            blocked=bob,
            removed_at=timezone.now(),
            removed_by=alice,
        )
        assert relationship.status == Status.ACTIVE
        assert find_orphaned_relationships() == []

    def test_detects_pending_missing_requested_by(self, alice, bob):
        relationship = request_connection(alice, bob)
        Relationship.objects.filter(pk=relationship.pk).update(requested_by=None)
        assert _orphan_reasons_by_pk() == {
            relationship.pk: (REASON_PENDING_MISSING_REQUESTER,)
        }

    def test_detects_active_missing_requested_by(self, alice, bob):
        relationship = request_connection(alice, bob)
        accept_connection(bob, alice)
        Relationship.objects.filter(pk=relationship.pk).update(requested_by=None)
        assert _orphan_reasons_by_pk() == {
            relationship.pk: (REASON_ACTIVE_MISSING_REQUESTER,)
        }

    def test_detects_requested_by_mismatch(self, alice, bob, carol):
        relationship = request_connection(alice, bob)
        Relationship.objects.filter(pk=relationship.pk).update(requested_by=carol)
        assert _orphan_reasons_by_pk() == {
            relationship.pk: (REASON_REQUESTER_MISMATCH,)
        }

    def test_detects_active_missing_accepted_at(self, alice, bob):
        relationship = request_connection(alice, bob)
        accept_connection(bob, alice)
        Relationship.objects.filter(pk=relationship.pk).update(accepted_at=None)
        assert _orphan_reasons_by_pk() == {
            relationship.pk: (REASON_ACTIVE_MISSING_ACCEPTED_AT,)
        }

    def test_detects_pending_with_accepted_at(self, alice, bob):
        relationship = request_connection(alice, bob)
        Relationship.objects.filter(pk=relationship.pk).update(
            accepted_at=timezone.now()
        )
        assert _orphan_reasons_by_pk() == {
            relationship.pk: (REASON_PENDING_HAS_ACCEPTED_AT,)
        }

    def test_detects_declined_with_accepted_at(self, alice, bob):
        relationship = request_connection(alice, bob)
        decline_connection(bob, alice)
        Relationship.objects.filter(pk=relationship.pk).update(
            accepted_at=timezone.now()
        )
        assert _orphan_reasons_by_pk() == {
            relationship.pk: (REASON_INACTIVE_HAS_ACCEPTED_AT,)
        }

    def test_detects_blocked_with_accepted_at(self, alice, bob):
        block_user(alice, bob)
        relationship = get_relationship(alice, bob)
        Relationship.objects.filter(pk=relationship.pk).update(
            accepted_at=timezone.now()
        )
        assert _orphan_reasons_by_pk() == {
            relationship.pk: (REASON_INACTIVE_HAS_ACCEPTED_AT,)
        }

    def test_detects_non_active_high_tier(self, alice, bob):
        relationship = request_connection(alice, bob)
        Relationship.objects.filter(pk=relationship.pk).update(tier=Tier.MUTUAL)
        assert _orphan_reasons_by_pk() == {
            relationship.pk: (REASON_NON_ACTIVE_HIGH_TIER,)
        }

    def test_detects_blocked_trusted_tier(self, alice, bob):
        block_user(alice, bob)
        relationship = get_relationship(alice, bob)
        Relationship.objects.filter(pk=relationship.pk).update(tier=Tier.TRUSTED)
        assert _orphan_reasons_by_pk() == {
            relationship.pk: (REASON_NON_ACTIVE_HIGH_TIER,)
        }

    def test_detects_blocked_without_block_row(self, alice, bob):
        block_user(alice, bob)
        relationship = get_relationship(alice, bob)
        Block.objects.all().delete()
        assert _orphan_reasons_by_pk() == {
            relationship.pk: (REASON_BLOCKED_WITHOUT_BLOCK,)
        }

    def test_detects_blocked_without_active_block_when_only_removed_rows(
        self, alice, bob
    ):
        block = block_user(alice, bob)
        block.removed_at = timezone.now()
        block.removed_by = alice
        block.save(update_fields=["removed_at", "removed_by"])
        relationship = get_relationship(alice, bob)
        assert _orphan_reasons_by_pk() == {
            relationship.pk: (REASON_BLOCKED_WITHOUT_BLOCK,)
        }

    def test_detects_non_blocked_with_block_row(self, alice, bob):
        relationship = request_connection(alice, bob)
        accept_connection(bob, alice)
        Block.objects.create(blocker=alice, blocked=bob)
        assert _orphan_reasons_by_pk() == {
            relationship.pk: (REASON_NON_BLOCKED_WITH_BLOCK,)
        }

    def test_detects_duplicate_opposite_orientation_rows(self, alice, bob):
        forward = Relationship.objects.create(
            from_user=alice,
            to_user=bob,
            requested_by=alice,
            status=Status.PENDING,
            tier=Tier.KNOWN,
        )
        reverse_row = Relationship.objects.create(
            from_user=bob,
            to_user=alice,
            requested_by=bob,
            status=Status.PENDING,
            tier=Tier.KNOWN,
        )
        assert _orphan_reasons_by_pk() == {
            forward.pk: (REASON_DUPLICATE_PAIR,),
            reverse_row.pk: (REASON_DUPLICATE_PAIR,),
        }

    def test_detects_invalid_status_and_tier(self, alice, bob):
        relationship = request_connection(alice, bob)
        Relationship.objects.filter(pk=relationship.pk).update(
            status="bogus", tier="bogus"
        )
        assert set(_orphan_reasons_by_pk()[relationship.pk]) == {
            REASON_INVALID_STATUS,
            REASON_INVALID_TIER,
        }

    def test_reports_all_reasons_for_single_row(self, alice, bob):
        relationship = request_connection(alice, bob)
        Relationship.objects.filter(pk=relationship.pk).update(
            requested_by=None,
            tier=Tier.MUTUAL,
            accepted_at=timezone.now(),
        )
        assert set(_orphan_reasons_by_pk()[relationship.pk]) == {
            REASON_PENDING_MISSING_REQUESTER,
            REASON_PENDING_HAS_ACCEPTED_AT,
            REASON_NON_ACTIVE_HIGH_TIER,
        }


@pytest.mark.django_db
class TestOrphanAdminView:
    def test_staff_sees_clean_state(self):
        client = _staff_client()
        response = client.get(reverse("admin:graph_relationship_orphans"))
        assert response.status_code == 200
        assert "No orphaned relationships found." in response.content.decode()

    def test_staff_sees_orphan_rows_reasons_without_sensitive_fields(self, alice, bob):
        relationship = request_connection(alice, bob)
        Relationship.objects.filter(pk=relationship.pk).update(
            requested_by=None, interaction_score=987654321
        )
        client = _staff_client()
        response = client.get(reverse("admin:graph_relationship_orphans"))
        content = response.content.decode()
        assert response.status_code == 200
        assert str(relationship.pk) in content
        assert alice.username in content
        assert bob.username in content
        assert Status.PENDING in content
        assert Tier.KNOWN in content
        assert REASON_PENDING_MISSING_REQUESTER in content
        assert "alice@example.com" not in content
        assert "bob@example.com" not in content
        assert "987654321" not in content
        assert "interaction_score" not in content

    def test_anonymous_redirected_to_admin_login(self):
        client = Client()
        response = client.get(reverse("admin:graph_relationship_orphans"))
        assert response.status_code == 302
        assert reverse("admin:login") in response["Location"]

    def test_non_staff_cannot_view_orphan_rows(self, alice, bob):
        relationship = request_connection(alice, bob)
        Relationship.objects.filter(pk=relationship.pk).update(requested_by=None)
        client = Client()
        client.force_login(alice)
        response = client.get(reverse("admin:graph_relationship_orphans"))
        assert response.status_code in (302, 403)
        assert relationship.pk

    def test_orphans_view_rejects_post_without_mutation(self, alice, bob):
        relationship = request_connection(alice, bob)
        Relationship.objects.filter(pk=relationship.pk).update(requested_by=None)
        client = _staff_client()
        response = client.post(reverse("admin:graph_relationship_orphans"))
        assert response.status_code == 405
        assert (
            Relationship.objects.filter(pk=relationship.pk)
            .values_list("requested_by_id", flat=True)
            .first()
            is None
        )
        assert Relationship.objects.count() == 1

    def test_changelist_links_to_orphan_view(self):
        client = _staff_client()
        response = client.get(reverse("admin:graph_relationship_changelist"))
        content = response.content.decode()
        assert response.status_code == 200
        assert reverse("admin:graph_relationship_orphans") in content
        assert "Orphaned relationships" in content


@pytest.mark.django_db
class TestOrphanManagementCommand:
    def test_command_reports_clean_when_no_orphans(self):
        out = io.StringIO()
        call_command("find_orphaned_relationships", stdout=out)
        assert out.getvalue().strip() == "No orphaned relationships found."

    def test_command_ignores_healthy_rows(self, alice, bob):
        request_connection(alice, bob)
        accept_connection(bob, alice)
        out = io.StringIO()
        call_command("find_orphaned_relationships", stdout=out)
        assert out.getvalue().strip() == "No orphaned relationships found."

    def test_command_lists_orphaned_rows_without_sensitive_fields(self, alice, bob):
        relationship = request_connection(alice, bob)
        Relationship.objects.filter(pk=relationship.pk).update(
            requested_by=None, interaction_score=987654321
        )
        out = io.StringIO()
        call_command("find_orphaned_relationships", stdout=out)
        output = out.getvalue()
        assert f"Relationship {relationship.pk}" in output
        assert alice.username in output
        assert bob.username in output
        assert Status.PENDING in output
        assert Tier.KNOWN in output
        assert REASON_PENDING_MISSING_REQUESTER in output
        assert "alice@example.com" not in output
        assert "bob@example.com" not in output
        assert "987654321" not in output
        assert "interaction_score" not in output


@pytest.mark.django_db
class TestBlockAdmin:
    def test_staff_changelist_shows_active_and_removed_rows(self, alice, bob, carol):
        dave = _make_user("dave", "dave@example.com")
        active = Block.objects.create(
            blocker=alice, blocked=bob, reason="active reason"
        )
        removed = Block.objects.create(
            blocker=carol,
            blocked=bob,
            reason="removed reason",
            removed_at=timezone.now(),
            removed_by=dave,
        )
        client = _staff_client()
        response = client.get(reverse("admin:graph_block_changelist"))
        assert response.status_code == 200
        change_list = response.context["cl"]
        assert "removed_at" in change_list.list_display
        assert "removed_by" in change_list.list_display
        assert {block.pk for block in change_list.result_list} == {
            active.pk,
            removed.pk,
        }
        content = response.content.decode()
        assert "active reason" in content
        assert "removed reason" in content
        assert dave.username in content

    def test_non_staff_cannot_view_block_changelist(self, alice, bob):
        Block.objects.create(blocker=alice, blocked=bob)
        client = Client()
        client.force_login(alice)
        response = client.get(reverse("admin:graph_block_changelist"))
        assert response.status_code in (302, 403)


@pytest.mark.django_db
class TestBlockMigration:
    def test_fresh_database_has_migration_0002_and_active_unique_constraint(self):
        loader = MigrationLoader(connection, ignore_no_migrations=True)
        assert loader.graph.leaf_nodes("graph") == [
            ("graph", "0003_relationshipevent_actor")
        ]
        assert (
            "graph",
            "0002_block_removed_at_removed_by",
        ) in loader.applied_migrations
        call_command(
            "makemigrations",
            "graph",
            check=True,
            dry_run=True,
            verbosity=0,
        )
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(
                cursor, Block._meta.db_table
            )
            columns = {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor, Block._meta.db_table
                )
            }
        assert "graph_block_active_unique_pair" in constraints
        assert constraints["graph_block_active_unique_pair"]["unique"] is True
        assert "graph_block_unique_pair" not in constraints
        assert {"removed_at", "removed_by_id"} <= columns
