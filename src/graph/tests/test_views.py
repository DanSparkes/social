import re
from html import unescape
from html.parser import HTMLParser
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, override_settings
from django.urls import resolve, reverse
from graph import services
from graph.models import Block, Relationship, Status, Tier
from nexopia.test_css import normalize_css

User = get_user_model()

RELATIONSHIP_CONTEXT_KEYS = {
    "viewer",
    "target_user",
    "relationship",
    "tier",
    "status",
    "is_blocked",
    "can_request",
    "can_accept",
    "can_decline",
    "can_remove",
    "can_set_tier",
    "can_block",
    "can_unblock",
    "error",
}

MUTATION_ENDPOINTS = [
    ("graph:relationship_request", {}),
    ("graph:relationship_accept", {}),
    ("graph:relationship_decline", {}),
    ("graph:relationship_remove", {}),
    ("graph:relationship_set_tier", {"tier": "TRUSTED"}),
    ("graph:block_user", {}),
    ("graph:unblock_user", {}),
]


@pytest.fixture(autouse=True)
def _clear_rate_limit_cache():
    cache.clear()
    yield
    cache.clear()


def _make_user(username, email):
    user = User.objects.create_user(
        username=username, email=email, password="password123"
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


VOID_HTML_TAGS = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}


class _HTMLNode:
    __slots__ = ("attrs", "children", "tag", "text")

    def __init__(self, tag, attrs):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []
        self.text = ""


class _FragmentParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _HTMLNode("root", [])
        self._stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _HTMLNode(tag, attrs)
        self._stack[-1].children.append(node)
        if tag not in VOID_HTML_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self._stack[-1].children.append(_HTMLNode(tag, attrs))

    def handle_endtag(self, tag):
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                break

    def handle_data(self, data):
        self._stack[-1].text += data


def _parse_html(content):
    parser = _FragmentParser()
    parser.feed(content)
    parser.close()
    return parser.root


def _descendants(node, predicate=None):
    found = []
    for child in node.children:
        if predicate is None or predicate(child):
            found.append(child)
        found.extend(_descendants(child, predicate))
    return found


def _find_by_attr(node, name, value=None):
    return _descendants(
        node,
        lambda child: name in child.attrs
        and (value is None or child.attrs[name] == value),
    )


def _raw_text(node):
    return node.text + "".join(_raw_text(child) for child in node.children)


def _node_text(node):
    return re.sub(r"\s+", " ", unescape(_raw_text(node))).strip()


def _button_labels(content):
    root = _parse_html(content)
    actions = _find_by_attr(root, "data-relationship-zone", "actions")
    scope = actions[0] if actions else root
    return [
        _node_text(node)
        for node in _descendants(scope, lambda child: child.tag == "button")
    ]


def _badge_labels(content):
    root = _parse_html(content)
    badges = _descendants(
        root,
        lambda child: child.tag == "span" and "data-relationship-badge" in child.attrs,
    )
    return [_node_text(node) for node in badges]


def _has_button(content, label):
    return label in _button_labels(content)


def _heading_count(content, label):
    return len(re.findall(r">\s*" + re.escape(label) + r"\s*</h3>", content, re.DOTALL))


def _visible_text(content):
    stripped = re.sub(
        r"<(head|script|style)\b.*?</\1>", " ", content, flags=re.DOTALL | re.IGNORECASE
    )
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    return re.sub(r"\s+", " ", unescape(stripped)).strip()


def _cluster_root(content):
    root = _parse_html(content)
    clusters = _find_by_attr(root, "id", "relationship-actions")
    assert len(clusters) == 1
    return root, clusters[0]


def _assert_full_cluster(content):
    root, cluster = _cluster_root(content)
    assert cluster.tag == "div"
    assert "relationship-actions" in cluster.attrs.get("class", "").split()
    assert "data-relationship-cluster" in cluster.attrs
    assert cluster.attrs.get("hx-target") == "this"
    assert cluster.attrs.get("hx-swap") == "outerHTML"
    assert len(_find_by_attr(root, "data-relationship-cluster")) == 1

    status_zones = _find_by_attr(root, "data-relationship-zone", "status")
    assert len(status_zones) <= 1
    if status_zones:
        status_zone = status_zones[0]
        assert status_zone in cluster.children
        assert not _descendants(status_zone, lambda child: child.tag == "button")
        badges = _descendants(
            status_zone,
            lambda child: "data-relationship-badge" in child.attrs,
        )
        assert len(badges) == 1
        assert badges[0].tag == "span"

    actions_zones = _find_by_attr(root, "data-relationship-zone", "actions")
    assert len(actions_zones) == 1
    actions_zone = actions_zones[0]
    assert actions_zone in cluster.children
    assert all(child.tag == "button" for child in actions_zone.children)
    assert not _descendants(
        actions_zone,
        lambda child: child.tag in {"input", "form", "textarea", "select"},
    )

    block_zones = _find_by_attr(root, "data-relationship-zone", "block")
    reason_inputs = _find_by_attr(root, "name", "reason")
    assert len(block_zones) <= 1
    if block_zones:
        block_zone = block_zones[0]
        assert block_zone in cluster.children
        assert block_zone.tag == "form"
        assert "relationship-block-form" in block_zone.attrs.get("class", "").split()
        assert block_zone.attrs.get("x-show") == "blockFormOpen"
        assert "x-cloak" in block_zone.attrs
        assert not _descendants(actions_zone, lambda child: child in reason_inputs)
        assert all(
            reason_input in _descendants(block_zone) for reason_input in reason_inputs
        )
        submit_buttons = _descendants(block_zone, lambda child: child.tag == "button")
        assert len(submit_buttons) == 1
        assert _node_text(submit_buttons[0]) == "Block"
    else:
        assert reason_inputs == []
    return root, cluster


def _assert_state_cluster(content, *, badge, buttons, block_form):
    _assert_full_cluster(content)
    root, cluster = _cluster_root(content)
    assert _badge_labels(content) == ([badge] if badge else [])
    assert _button_labels(content) == buttons

    status_zones = _find_by_attr(root, "data-relationship-zone", "status")
    if badge is None:
        assert status_zones == []
        assert (
            _descendants(root, lambda child: "data-relationship-badge" in child.attrs)
            == []
        )
    else:
        assert len(status_zones) == 1
        status_zone = status_zones[0]
        assert status_zone in cluster.children
        assert not _descendants(status_zone, lambda child: child.tag == "button")
        badge_nodes = _find_by_attr(status_zone, "data-relationship-badge")
        assert len(badge_nodes) == 1
        assert badge_nodes[0].tag == "span"
        assert _node_text(badge_nodes[0]) == badge

    block_zones = _find_by_attr(root, "data-relationship-zone", "block")
    actions_zone = _find_by_attr(root, "data-relationship-zone", "actions")[0]
    triggers = _find_by_attr(root, "data-relationship-block-trigger")
    if block_form:
        assert len(block_zones) == 1
        assert "blockFormOpen: false" in cluster.attrs.get("x-data", "")
        block_zone = block_zones[0]
        assert block_zone in cluster.children
        assert len(triggers) == 1
        trigger = triggers[0]
        assert trigger in actions_zone.children
        assert _node_text(trigger) == "Block"
        assert trigger.attrs.get("@click") == "blockFormOpen = !blockFormOpen"
        assert trigger.attrs.get("aria-controls") == block_zone.attrs.get("id")
        reason_inputs = _find_by_attr(root, "name", "reason")
        assert len(reason_inputs) == 1
        reason_input = reason_inputs[0]
        assert reason_input in _descendants(block_zone)
        assert reason_input not in _descendants(actions_zone)
        assert reason_input.attrs.get("placeholder") == "Reason (optional)"
    else:
        assert block_zones == []
        assert triggers == []
        assert _find_by_attr(root, "name", "reason") == []


def _assert_relationship_response(response, *, buttons, badges):
    assert response.status_code == 200
    assert response["HX-Trigger"] == "relationshipChanged"
    content = response.content.decode()
    assert _button_labels(content) == buttons
    assert _badge_labels(content) == badges
    _assert_full_cluster(content)
    return content


def _assert_status_response(response, *, buttons, badges):
    assert response.status_code == 200
    assert not response.has_header("HX-Trigger")
    content = response.content.decode()
    assert _button_labels(content) == buttons
    assert _badge_labels(content) == badges
    _assert_full_cluster(content)
    return content


@pytest.fixture
def client():
    return Client()


@pytest.fixture
def alice(db):
    return _make_user("alice", "alice@example.com")


@pytest.fixture
def bob(db):
    return _make_user("bob", "bob@example.com")


@pytest.fixture
def carol(db):
    return _make_user("carol", "carol@example.com")


@pytest.fixture
def alice_client(alice):
    client = Client()
    client.force_login(alice)
    return client


@pytest.fixture
def bob_client(bob):
    client = Client()
    client.force_login(bob)
    return client


@pytest.fixture
def csrf_client(alice):
    client = Client(enforce_csrf_checks=True)
    client.force_login(alice)
    return client


@pytest.mark.parametrize(
    ("name", "kwargs", "expected"),
    [
        (
            "graph:relationship_request",
            {"username": "bob"},
            "/graph/relationships/bob/request/",
        ),
        (
            "graph:relationship_accept",
            {"username": "bob"},
            "/graph/relationships/bob/accept/",
        ),
        (
            "graph:relationship_decline",
            {"username": "bob"},
            "/graph/relationships/bob/decline/",
        ),
        (
            "graph:relationship_remove",
            {"username": "bob"},
            "/graph/relationships/bob/remove/",
        ),
        (
            "graph:relationship_set_tier",
            {"username": "bob"},
            "/graph/relationships/bob/tier/",
        ),
        ("graph:block_user", {"username": "bob"}, "/graph/relationships/bob/block/"),
        (
            "graph:unblock_user",
            {"username": "bob"},
            "/graph/relationships/bob/unblock/",
        ),
        (
            "graph:relationship_status",
            {"username": "bob"},
            "/graph/relationships/bob/status/",
        ),
        ("graph:relationship_settings", {}, "/settings/relationships/"),
    ],
)
def test_url_resolution(name, kwargs, expected):
    assert reverse(name, kwargs=kwargs) == expected
    assert resolve(expected).view_name == name


@pytest.mark.django_db
class TestAuthAndMethodEnforcement:
    @pytest.mark.parametrize(("name", "data"), MUTATION_ENDPOINTS)
    def test_anonymous_mutation_requests_redirect_to_login(
        self, client, bob, name, data
    ):
        url = reverse(name, kwargs={"username": bob.username})
        get_response = client.get(url)
        assert get_response.status_code == 302
        assert get_response.url.startswith("/login/")
        post_response = client.post(url, data)
        assert post_response.status_code == 302
        assert post_response.url.startswith("/login/")
        assert Relationship.objects.count() == 0
        assert Block.objects.count() == 0

    @pytest.mark.parametrize("name", [name for name, _ in MUTATION_ENDPOINTS])
    def test_authenticated_get_on_mutation_returns_405(self, alice_client, alice, name):
        url = reverse(name, kwargs={"username": alice.username})
        response = alice_client.get(url)
        assert response.status_code == 405

    def test_status_requires_login_and_post_is_405(self, client, alice_client, bob):
        url = reverse("graph:relationship_status", kwargs={"username": bob.username})
        anonymous_response = client.get(url)
        assert anonymous_response.status_code == 302
        assert anonymous_response.url.startswith("/login/")
        post_response = alice_client.post(url)
        assert post_response.status_code == 405

    def test_settings_requires_login_and_post_is_405(self, client, alice_client):
        url = reverse("graph:relationship_settings")
        anonymous_response = client.get(url)
        assert anonymous_response.status_code == 302
        assert anonymous_response.url.startswith("/login/")
        post_response = alice_client.post(url)
        assert post_response.status_code == 405


@pytest.mark.django_db
class TestCsrfEnforcement:
    @pytest.mark.parametrize(("name", "data"), MUTATION_ENDPOINTS)
    def test_mutation_without_csrf_token_returns_403(
        self, csrf_client, alice, bob, name, data
    ):
        relationship_count = Relationship.objects.count()
        block_count = Block.objects.count()
        url = reverse(name, kwargs={"username": bob.username})
        response = csrf_client.post(url, data)
        assert response.status_code == 403
        assert not response.has_header("HX-Trigger")
        assert "CSRF" in response.content.decode()
        assert Relationship.objects.count() == relationship_count
        assert Block.objects.count() == block_count

    def test_valid_csrf_token_allows_mutation(self, csrf_client, alice, bob):
        settings_response = csrf_client.get(reverse("graph:relationship_settings"))
        assert settings_response.status_code == 200
        token = csrf_client.cookies["csrftoken"].value
        response = csrf_client.post(
            reverse("graph:relationship_request", kwargs={"username": bob.username}),
            HTTP_X_CSRFTOKEN=token,
        )
        assert response.status_code == 200
        assert response["HX-Trigger"] == "relationshipChanged"
        assert Relationship.objects.filter(
            from_user=alice,
            to_user=bob,
            status=Status.PENDING,
        ).exists()


@pytest.mark.django_db
class TestTargetResolutionAndErrors:
    @pytest.mark.parametrize(("name", "data"), MUTATION_ENDPOINTS)
    def test_unknown_username_mutation_returns_404(self, alice_client, name, data):
        url = reverse(name, kwargs={"username": "ghost"})
        response = alice_client.post(url, data)
        assert response.status_code == 404

    def test_unknown_username_status_returns_404(self, alice_client):
        url = reverse("graph:relationship_status", kwargs={"username": "ghost"})
        response = alice_client.get(url)
        assert response.status_code == 404

    @pytest.mark.parametrize(("name", "data"), MUTATION_ENDPOINTS)
    def test_self_target_mutation_returns_403(self, alice_client, alice, name, data):
        url = reverse(name, kwargs={"username": alice.username})
        response = alice_client.post(url, data)
        assert response.status_code == 403
        assert not response.has_header("HX-Trigger")
        assert 'id="relationship-actions"' not in response.content.decode()

    def test_status_self_returns_200_without_actions(self, alice_client, alice):
        url = reverse("graph:relationship_status", kwargs={"username": alice.username})
        response = alice_client.get(url)
        assert response.status_code == 200
        assert not response.has_header("HX-Trigger")
        content = response.content.decode()
        assert 'id="relationship-actions"' in content
        assert _button_labels(content) == []
        assert _badge_labels(content) == []

    def test_permission_denied_returns_plain_403(self, alice_client, bob):
        url = reverse("graph:relationship_accept", kwargs={"username": bob.username})
        response = alice_client.post(url)
        assert response.status_code == 403
        assert response.content == b"No pending connection request to accept."
        assert not response.has_header("HX-Trigger")
        assert 'id="relationship-actions"' not in response.content.decode()

    def test_invalid_tier_returns_plain_400(self, alice_client, alice, bob):
        services.request_connection(alice, bob)
        services.accept_connection(bob, alice)
        url = reverse("graph:relationship_set_tier", kwargs={"username": bob.username})
        for data in ({"tier": "bogus"}, {"tier": ""}, {}):
            response = alice_client.post(url, data)
            assert response.status_code == 400
            assert response.content == b"Unknown relationship tier."
            assert not response.has_header("HX-Trigger")
            assert 'id="relationship-actions"' not in response.content.decode()
        relationship = services.get_relationship(alice, bob)
        assert relationship.tier == Tier.MUTUAL

    def test_tier_input_is_normalized_and_case_insensitive(
        self, alice_client, alice, bob
    ):
        services.request_connection(alice, bob)
        services.accept_connection(bob, alice)
        url = reverse("graph:relationship_set_tier", kwargs={"username": bob.username})

        response = alice_client.post(url, {"tier": "  trusted  "})
        content = _assert_relationship_response(
            response,
            buttons=["Remove", "Remove Trust", "Block"],
            badges=["Trusted"],
        )
        assert "Remove Trust" in content
        relationship = services.get_relationship(alice, bob)
        assert relationship.tier == Tier.TRUSTED

        response = alice_client.post(url, {"tier": "\tmutual\n"})
        _assert_relationship_response(
            response,
            buttons=["Remove", "Mark Trusted", "Block"],
            badges=["Connected"],
        )
        relationship.refresh_from_db()
        assert relationship.tier == Tier.MUTUAL


@pytest.mark.django_db
class TestRelationshipStateFlow:
    def test_mutation_response_context_and_template(self, alice_client, alice, bob):
        url = reverse("graph:relationship_request", kwargs={"username": bob.username})
        response = alice_client.post(url)
        assert response.status_code == 200
        assert [template.name for template in response.templates] == [
            "graph/partials/relationship_actions.html"
        ]
        assert response["HX-Trigger"] == "relationshipChanged"
        context = response.context.flatten()
        assert RELATIONSHIP_CONTEXT_KEYS <= set(context)
        assert context["viewer"] == alice
        assert context["target_user"] == bob
        assert context["relationship"] is not None
        assert context["tier"] is None
        assert context["status"] == Status.PENDING
        assert context["is_blocked"] is False
        assert context["can_request"] is False
        assert context["can_accept"] is False
        assert context["can_decline"] is False
        assert context["can_remove"] is True
        assert context["can_set_tier"] is False
        assert context["can_block"] is True
        assert context["can_unblock"] is False
        assert context["error"] is None

    def test_request_accept_trust_downgrade_remove_block_unblock(
        self, alice_client, bob_client, alice, bob
    ):
        status_bob = reverse(
            "graph:relationship_status", kwargs={"username": bob.username}
        )
        status_alice = reverse(
            "graph:relationship_status", kwargs={"username": alice.username}
        )
        request_bob = reverse(
            "graph:relationship_request", kwargs={"username": bob.username}
        )
        request_alice = reverse(
            "graph:relationship_request", kwargs={"username": alice.username}
        )
        accept_alice = reverse(
            "graph:relationship_accept", kwargs={"username": alice.username}
        )
        tier_bob = reverse(
            "graph:relationship_set_tier", kwargs={"username": bob.username}
        )
        remove_bob = reverse(
            "graph:relationship_remove", kwargs={"username": bob.username}
        )
        block_bob = reverse("graph:block_user", kwargs={"username": bob.username})
        unblock_bob = reverse("graph:unblock_user", kwargs={"username": bob.username})
        unblock_alice = reverse(
            "graph:unblock_user", kwargs={"username": alice.username}
        )

        _assert_status_response(
            alice_client.get(status_bob),
            buttons=["Connect", "Block"],
            badges=[],
        )
        assert Relationship.objects.count() == 0

        _assert_relationship_response(
            alice_client.post(request_bob),
            buttons=["Remove", "Block"],
            badges=["Pending"],
        )
        relationship = Relationship.objects.get(from_user=alice, to_user=bob)
        assert relationship.status == Status.PENDING
        assert relationship.tier == Tier.KNOWN
        assert relationship.requested_by_id == alice.pk

        _assert_status_response(
            bob_client.get(status_alice),
            buttons=["Accept", "Decline", "Block"],
            badges=["Pending"],
        )

        _assert_relationship_response(
            bob_client.post(accept_alice),
            buttons=["Remove", "Mark Trusted", "Block"],
            badges=["Connected"],
        )
        relationship.refresh_from_db()
        assert relationship.status == Status.ACTIVE
        assert relationship.tier == Tier.MUTUAL
        assert relationship.tier != Tier.TRUSTED
        assert relationship.accepted_at is not None

        _assert_status_response(
            alice_client.get(status_bob),
            buttons=["Remove", "Mark Trusted", "Block"],
            badges=["Connected"],
        )

        _assert_relationship_response(
            alice_client.post(tier_bob, {"tier": "TRUSTED"}),
            buttons=["Remove", "Remove Trust", "Block"],
            badges=["Trusted"],
        )
        relationship.refresh_from_db()
        assert relationship.tier == Tier.TRUSTED

        _assert_relationship_response(
            alice_client.post(tier_bob, {"tier": "MUTUAL"}),
            buttons=["Remove", "Mark Trusted", "Block"],
            badges=["Connected"],
        )
        relationship.refresh_from_db()
        assert relationship.tier == Tier.MUTUAL

        _assert_relationship_response(
            alice_client.post(remove_bob),
            buttons=["Connect", "Block"],
            badges=[],
        )
        relationship.refresh_from_db()
        assert relationship.status == Status.DECLINED
        assert relationship.tier == Tier.KNOWN

        _assert_relationship_response(
            alice_client.post(block_bob, {"reason": "spam"}),
            buttons=["Unblock"],
            badges=["Blocked"],
        )
        block = Block.objects.get(blocker=alice, blocked=bob)
        assert block.reason == "spam"
        relationship.refresh_from_db()
        assert relationship.status == Status.BLOCKED
        assert relationship.tier == Tier.KNOWN

        _assert_status_response(
            bob_client.get(status_alice),
            buttons=["Block"],
            badges=["Blocked"],
        )
        assert alice_client.post(request_bob).status_code == 403
        assert bob_client.post(request_alice).status_code == 403
        assert not alice_client.post(request_bob).has_header("HX-Trigger")
        assert not bob_client.post(request_alice).has_header("HX-Trigger")

        response = bob_client.post(unblock_alice)
        assert response.status_code == 403
        assert not response.has_header("HX-Trigger")
        assert Block.objects.filter(
            blocker=alice, blocked=bob, removed_at__isnull=True
        ).exists()

        _assert_relationship_response(
            alice_client.post(unblock_bob),
            buttons=["Connect", "Block"],
            badges=[],
        )
        block.refresh_from_db()
        assert block.removed_at is not None
        assert block.removed_by == alice
        assert Block.objects.count() == 1
        assert not Block.objects.filter(
            blocker=alice, blocked=bob, removed_at__isnull=True
        ).exists()
        relationship.refresh_from_db()
        assert relationship.status == Status.DECLINED
        assert relationship.tier == Tier.KNOWN

        _assert_relationship_response(
            alice_client.post(request_bob),
            buttons=["Remove", "Block"],
            badges=["Pending"],
        )

    def test_decline_re_request_and_requester_only_actions(
        self, alice_client, bob_client, alice, bob
    ):
        request_bob = reverse(
            "graph:relationship_request", kwargs={"username": bob.username}
        )
        request_alice = reverse(
            "graph:relationship_request", kwargs={"username": alice.username}
        )
        accept_bob = reverse(
            "graph:relationship_accept", kwargs={"username": bob.username}
        )
        decline_bob = reverse(
            "graph:relationship_decline", kwargs={"username": bob.username}
        )
        remove_alice = reverse(
            "graph:relationship_remove", kwargs={"username": alice.username}
        )
        decline_alice = reverse(
            "graph:relationship_decline", kwargs={"username": alice.username}
        )
        remove_bob = reverse(
            "graph:relationship_remove", kwargs={"username": bob.username}
        )
        status_bob = reverse(
            "graph:relationship_status", kwargs={"username": bob.username}
        )
        _assert_relationship_response(
            alice_client.post(request_bob),
            buttons=["Remove", "Block"],
            badges=["Pending"],
        )

        response = alice_client.post(accept_bob)
        assert response.status_code == 403
        assert not response.has_header("HX-Trigger")
        response = alice_client.post(decline_bob)
        assert response.status_code == 403
        assert not response.has_header("HX-Trigger")
        response = bob_client.post(remove_alice)
        assert response.status_code == 403
        assert not response.has_header("HX-Trigger")
        relationship = services.get_relationship(alice, bob)
        assert relationship.status == Status.PENDING

        _assert_relationship_response(
            bob_client.post(decline_alice),
            buttons=["Connect", "Block"],
            badges=[],
        )
        relationship.refresh_from_db()
        assert relationship.status == Status.DECLINED
        assert relationship.tier == Tier.KNOWN

        _assert_status_response(
            alice_client.get(status_bob),
            buttons=["Connect", "Block"],
            badges=[],
        )

        _assert_relationship_response(
            alice_client.post(request_bob),
            buttons=["Remove", "Block"],
            badges=["Pending"],
        )
        relationship.refresh_from_db()
        assert relationship.status == Status.PENDING
        assert relationship.from_user_id == alice.pk
        assert relationship.to_user_id == bob.pk
        assert relationship.requested_by_id == alice.pk
        assert Relationship.objects.count() == 1

        _assert_relationship_response(
            alice_client.post(remove_bob),
            buttons=["Connect", "Block"],
            badges=[],
        )
        relationship.refresh_from_db()
        assert relationship.status == Status.DECLINED
        assert relationship.requested_by_id is None

        _assert_relationship_response(
            bob_client.post(request_alice),
            buttons=["Remove", "Block"],
            badges=["Pending"],
        )
        relationship.refresh_from_db()
        assert relationship.status == Status.PENDING
        assert relationship.from_user_id == bob.pk
        assert relationship.to_user_id == alice.pk
        assert relationship.requested_by_id == bob.pk

        _assert_status_response(
            alice_client.get(status_bob),
            buttons=["Accept", "Decline", "Block"],
            badges=["Pending"],
        )
        response = alice_client.post(remove_bob)
        assert response.status_code == 403
        assert not response.has_header("HX-Trigger")


@pytest.mark.django_db
class TestRelationshipActionClusterStructure:
    def _status_url(self, username):
        return reverse("graph:relationship_status", kwargs={"username": username})

    def test_all_states_render_three_zone_cluster(
        self, alice_client, bob_client, alice, bob
    ):
        status_bob = self._status_url(bob.username)
        status_alice = self._status_url(alice.username)

        response = alice_client.get(status_bob)
        _assert_state_cluster(
            response.content.decode(),
            badge=None,
            buttons=["Connect", "Block"],
            block_form=True,
        )

        services.request_connection(alice, bob)
        response = alice_client.get(status_bob)
        _assert_state_cluster(
            response.content.decode(),
            badge="Pending",
            buttons=["Remove", "Block"],
            block_form=True,
        )
        response = bob_client.get(status_alice)
        _assert_state_cluster(
            response.content.decode(),
            badge="Pending",
            buttons=["Accept", "Decline", "Block"],
            block_form=True,
        )

        services.accept_connection(bob, alice)
        response = alice_client.get(status_bob)
        _assert_state_cluster(
            response.content.decode(),
            badge="Connected",
            buttons=["Remove", "Mark Trusted", "Block"],
            block_form=True,
        )

        services.set_tier(alice, bob, Tier.TRUSTED)
        response = alice_client.get(status_bob)
        _assert_state_cluster(
            response.content.decode(),
            badge="Trusted",
            buttons=["Remove", "Remove Trust", "Block"],
            block_form=True,
        )

        services.block_user(alice, bob, reason="spam")
        response = alice_client.get(status_bob)
        _assert_state_cluster(
            response.content.decode(),
            badge="Blocked",
            buttons=["Unblock"],
            block_form=False,
        )

        services.unblock_user(alice, bob)
        services.block_user(bob, alice)
        response = alice_client.get(status_bob)
        _assert_state_cluster(
            response.content.decode(),
            badge="Blocked",
            buttons=["Block"],
            block_form=True,
        )

    def test_mutation_responses_replace_whole_cluster_without_stale_actions(
        self, alice_client, bob_client, alice, bob
    ):
        request_url = reverse(
            "graph:relationship_request", kwargs={"username": bob.username}
        )
        accept_url = reverse(
            "graph:relationship_accept", kwargs={"username": alice.username}
        )
        tier_url = reverse(
            "graph:relationship_set_tier", kwargs={"username": bob.username}
        )
        remove_url = reverse(
            "graph:relationship_remove", kwargs={"username": bob.username}
        )
        block_url = reverse("graph:block_user", kwargs={"username": bob.username})

        response = alice_client.post(request_url)
        assert response["HX-Trigger"] == "relationshipChanged"
        _assert_state_cluster(
            response.content.decode(),
            badge="Pending",
            buttons=["Remove", "Block"],
            block_form=True,
        )

        response = bob_client.post(accept_url)
        assert response["HX-Trigger"] == "relationshipChanged"
        content = response.content.decode()
        _assert_state_cluster(
            content,
            badge="Connected",
            buttons=["Remove", "Mark Trusted", "Block"],
            block_form=True,
        )
        assert content.count('id="relationship-actions"') == 1

        response = alice_client.post(tier_url, {"tier": "TRUSTED"})
        assert response["HX-Trigger"] == "relationshipChanged"
        content = response.content.decode()
        _assert_state_cluster(
            content,
            badge="Trusted",
            buttons=["Remove", "Remove Trust", "Block"],
            block_form=True,
        )
        assert content.count('id="relationship-actions"') == 1
        assert "Mark Trusted" not in content

        response = alice_client.post(remove_url)
        assert response["HX-Trigger"] == "relationshipChanged"
        content = response.content.decode()
        _assert_state_cluster(
            content,
            badge=None,
            buttons=["Connect", "Block"],
            block_form=True,
        )
        assert content.count('id="relationship-actions"') == 1
        for stale in ("Remove Trust", "Mark Trusted", tier_url):
            assert stale not in content

        response = alice_client.post(block_url, {"reason": "spam"})
        assert response["HX-Trigger"] == "relationshipChanged"
        content = response.content.decode()
        _assert_state_cluster(
            content,
            badge="Blocked",
            buttons=["Unblock"],
            block_form=False,
        )
        assert content.count('id="relationship-actions"') == 1
        assert Block.objects.get(blocker=alice, blocked=bob).reason == "spam"
        assert 'name="reason"' not in content
        for stale in (
            "Mark Trusted",
            "Remove Trust",
            request_url,
            tier_url,
            remove_url,
            block_url,
        ):
            assert stale not in content

    def test_cluster_has_no_counts_scores_emails_or_forbidden_wording(
        self, alice_client, alice, bob
    ):
        services.request_connection(alice, bob)
        relationship = services.accept_connection(bob, alice)
        Relationship.objects.filter(pk=relationship.pk).update(interaction_score=987654)

        response = alice_client.get(self._status_url(bob.username))
        assert response.status_code == 200
        content = response.content.decode()
        _assert_full_cluster(content)
        visible = _visible_text(content)

        assert "interaction_score" not in content
        assert "987654" not in content
        for email in (alice.email, bob.email):
            assert email not in content
        for word in (
            "friend",
            "friends",
            "follower",
            "followers",
            "following",
            "total",
            "count",
            "counts",
        ):
            assert not re.search(rf"\b{re.escape(word)}\b", visible, re.IGNORECASE)
        assert not re.search(
            r"\b\d+\s+(relationships?|connections?|pending|trusted|blocked|mutuals?)\b",
            visible,
            re.IGNORECASE,
        )
        assert content.count("Reason (optional)") == 1
        assert set(_button_labels(content)) <= {
            "Connect",
            "Accept",
            "Decline",
            "Remove",
            "Mark Trusted",
            "Remove Trust",
            "Unblock",
            "Block",
        }

    def test_block_form_is_collapsed_for_non_block_flows_and_absent_when_not_allowed(
        self, alice_client, bob_client, alice, bob
    ):
        status_bob = self._status_url(bob.username)
        connected_content = alice_client.get(status_bob).content.decode()
        _assert_full_cluster(connected_content)
        root, cluster = _cluster_root(connected_content)
        block_zone = _find_by_attr(root, "data-relationship-zone", "block")[0]
        assert block_zone.attrs["x-show"] == "blockFormOpen"
        assert "x-cloak" in block_zone.attrs
        assert "blockFormOpen: false" in cluster.attrs["x-data"]
        reason_input = _find_by_attr(block_zone, "name", "reason")[0]
        assert reason_input not in _descendants(
            _find_by_attr(root, "data-relationship-zone", "actions")[0]
        )
        assert "Reason (optional)" not in "".join(
            child.text
            for child in _find_by_attr(root, "data-relationship-zone", "actions")[
                0
            ].children
        )

        services.block_user(alice, bob)
        blocked_content = alice_client.get(status_bob).content.decode()
        _assert_full_cluster(blocked_content)
        root, cluster = _cluster_root(blocked_content)
        assert _find_by_attr(root, "data-relationship-zone", "block") == []
        assert _find_by_attr(root, "name", "reason") == []
        assert _find_by_attr(root, "data-relationship-block-trigger") == []

    def test_compiled_stylesheet_contains_scoped_cluster_rules(self):
        css_path = Path(settings.BASE_DIR) / "static" / "css" / "output.css"
        css = normalize_css(css_path.read_text(encoding="utf-8"))
        for selector in (
            ".relationship-actions {",
            ".relationship-actions [x-cloak] {",
            ".relationship-badge {",
            ".relationship-primary-actions {",
            ".relationship-action {",
            ".relationship-block-form {",
            ".relationship-block-reason {",
            ".relationship-block-submit {",
        ):
            assert selector in css
        for declaration in (
            "display: flex;",
            "align-items: center;",
            "flex-wrap: wrap;",
            "gap: 0.5rem;",
            "white-space: nowrap;",
            "flex: 0 0 auto;",
            "flex: 1;",
            "flex: none;",
        ):
            assert declaration in css


@pytest.mark.django_db
class TestRelationshipSettings:
    def _url(self):
        return reverse("graph:relationship_settings")

    def test_context_shape_and_row_fields(self, alice_client, alice, bob, carol):
        dave = _make_user("dave", "dave@example.com")
        erin = _make_user("erin", "erin@example.com")

        services.request_connection(alice, bob)
        services.request_connection(carol, alice)
        services.request_connection(alice, dave)
        services.accept_connection(dave, alice)
        services.request_connection(erin, alice)
        services.accept_connection(alice, erin)
        services.set_tier(alice, erin, Tier.TRUSTED)

        response = alice_client.get(self._url())
        assert response.status_code == 200
        assert "graph/relationships.html" in [
            template.name for template in response.templates
        ]
        rows = list(response.context["relationships"])
        assert len(rows) == 4
        assert list(response.context["blocks"]) == []
        for row in rows:
            assert set(row) == {"other_user", "tier", "status", "is_initiator"}

        by_username = {row["other_user"].username: row for row in rows}
        assert by_username["bob"]["other_user"].pk == bob.pk
        assert by_username["bob"]["tier"] is None
        assert by_username["bob"]["status"] == "pending"
        assert by_username["bob"]["is_initiator"] is True

        assert by_username["carol"]["tier"] is None
        assert by_username["carol"]["status"] == "pending"
        assert by_username["carol"]["is_initiator"] is False

        assert by_username["dave"]["tier"] == "MUTUAL"
        assert by_username["dave"]["status"] == "active"
        assert by_username["dave"]["is_initiator"] is True

        assert by_username["erin"]["tier"] == "TRUSTED"
        assert by_username["erin"]["status"] == "active"
        assert by_username["erin"]["is_initiator"] is False

    def test_incoming_pending_rows_have_accept_and_decline_controls(
        self, alice_client, alice, bob, carol
    ):
        services.request_connection(alice, bob)
        services.request_connection(carol, alice)

        response = alice_client.get(self._url())
        assert response.status_code == 200
        content = response.content.decode()

        accept_url = reverse(
            "graph:relationship_accept", kwargs={"username": carol.username}
        )
        decline_url = reverse(
            "graph:relationship_decline", kwargs={"username": carol.username}
        )
        outgoing_accept_url = reverse(
            "graph:relationship_accept", kwargs={"username": bob.username}
        )
        outgoing_decline_url = reverse(
            "graph:relationship_decline", kwargs={"username": bob.username}
        )

        assert f'hx-post="{accept_url}"' in content
        assert f'hx-post="{decline_url}"' in content
        assert _has_button(content, "Accept")
        assert _has_button(content, "Decline")
        assert f'hx-post="{outgoing_accept_url}"' not in content
        assert f'hx-post="{outgoing_decline_url}"' not in content

    def test_grouping_renders_single_headings_for_interleaved_rows(
        self, alice_client, alice, bob, carol
    ):
        dave = _make_user("dave", "dave@example.com")
        erin = _make_user("erin", "erin@example.com")
        frank = _make_user("frank", "frank@example.com")

        services.request_connection(alice, bob)
        services.request_connection(alice, carol)
        services.accept_connection(carol, alice)
        services.request_connection(dave, alice)
        services.request_connection(alice, erin)
        services.accept_connection(erin, alice)
        services.set_tier(alice, erin, Tier.TRUSTED)
        services.request_connection(frank, alice)
        services.accept_connection(alice, frank)

        response = alice_client.get(self._url())
        assert response.status_code == 200
        rows = list(response.context["relationships"])
        assert [row["status"] for row in rows] == [
            "pending",
            "active",
            "pending",
            "active",
            "active",
        ]
        assert [row["tier"] for row in rows if row["status"] == "active"] == [
            "MUTUAL",
            "TRUSTED",
            "MUTUAL",
        ]

        content = response.content.decode()
        assert _heading_count(content, "Pending") == 1
        assert _heading_count(content, "Connected") == 1
        assert _heading_count(content, "Trusted") == 1
        assert content.count("You requested") == 3
        assert content.count("They requested") == 2

    def test_blocks_are_viewer_initiated_with_unblock_control(
        self, alice_client, alice, bob, carol
    ):
        dave = _make_user("dave", "dave@example.com")

        services.request_connection(alice, bob)
        services.decline_connection(bob, alice)
        services.block_user(alice, dave, reason="private reason")
        services.block_user(carol, alice)

        response = alice_client.get(self._url())
        assert response.status_code == 200
        assert list(response.context["relationships"]) == []
        blocks = list(response.context["blocks"])
        assert len(blocks) == 1
        assert isinstance(blocks[0], Block)
        assert blocks[0].blocker_id == alice.pk
        assert blocks[0].blocked_id == dave.pk

        content = response.content.decode()
        assert f"@{dave.username}" in content
        assert f"@{bob.username}" not in content
        assert f"@{carol.username}" not in content
        assert (
            f'hx-post="{reverse("graph:unblock_user", kwargs={"username": dave.username})}"'
            in content
        )
        assert _has_button(content, "Unblock")
        assert "private reason" not in content

    def test_blocked_accounts_are_collapsed_with_neutral_summary_and_count(
        self, alice_client, alice
    ):
        dave = _make_user("dave", "dave@example.com")
        services.block_user(alice, dave, reason="private reason")

        response = alice_client.get(self._url())
        content = response.content.decode()
        assert "Blocked Accounts (1)" in content

        details_match = re.search(
            r"<details\b[^>]*\bdata-blocked-row\b[^>]*>.*?</details>",
            content,
            re.S,
        )
        assert details_match is not None
        details_markup = details_match.group(0)
        open_tag = details_markup.split(">", 1)[0]
        assert " open" not in open_tag

        summary_match = re.search(
            r"<summary\b[^>]*>(.*?)</summary>",
            details_markup,
            re.S,
        )
        assert summary_match is not None
        summary_markup = summary_match.group(1)
        assert "Blocked account" in summary_markup
        assert dave.username not in summary_markup
        assert f"@{dave.username}" in details_markup
        assert _has_button(details_markup, "Unblock")
        assert "private reason" not in details_markup

    def test_removed_block_is_hidden_and_reblock_shows_active_block(
        self, alice_client, alice, bob
    ):
        services.block_user(alice, bob, reason="first")
        services.unblock_user(alice, bob)

        response = alice_client.get(self._url())
        assert response.status_code == 200
        assert list(response.context["blocks"]) == []
        content = response.content.decode()
        assert f"@{bob.username}" not in content
        assert "No blocked accounts." in content
        assert not _has_button(content, "Unblock")

        services.block_user(alice, bob, reason="again")

        response = alice_client.get(self._url())
        assert response.status_code == 200
        blocks = list(response.context["blocks"])
        assert len(blocks) == 1
        assert blocks[0].blocked_id == bob.pk
        assert blocks[0].removed_at is None
        content = response.content.decode()
        assert f"@{bob.username}" in content
        assert _has_button(content, "Unblock")
        assert Block.objects.filter(blocker=alice, blocked=bob).count() == 2

    def test_empty_state(self, alice_client):
        response = alice_client.get(self._url())
        assert response.status_code == 200
        assert list(response.context["relationships"]) == []
        assert list(response.context["blocks"]) == []
        content = response.content.decode()
        assert "No relationships yet." in content
        assert "No blocked accounts." in content
        assert _heading_count(content, "Pending") == 0
        assert _heading_count(content, "Connected") == 0
        assert _heading_count(content, "Trusted") == 0

    def test_no_scores_counts_emails_or_forbidden_wording(
        self, alice_client, alice, bob, carol
    ):
        dave = _make_user("dave", "dave@example.com")
        erin = _make_user("erin", "erin@example.com")
        frank = _make_user("frank", "frank@example.com")

        services.request_connection(alice, bob)
        services.request_connection(alice, carol)
        services.accept_connection(carol, alice)
        services.request_connection(dave, alice)
        services.request_connection(alice, erin)
        services.accept_connection(erin, alice)
        services.set_tier(alice, erin, Tier.TRUSTED)
        services.block_user(alice, frank)
        Relationship.objects.filter(from_user=alice, to_user=carol).update(
            interaction_score=987654
        )

        response = alice_client.get(self._url())
        assert response.status_code == 200
        content = response.content.decode()
        visible = _visible_text(content)

        assert "interaction_score" not in content
        assert "987654" not in content
        for email in (
            alice.email,
            bob.email,
            carol.email,
            dave.email,
            erin.email,
            frank.email,
        ):
            assert email not in content
        for word in ("friend", "friends", "follower", "followers", "following"):
            assert not re.search(rf"\b{re.escape(word)}\b", visible, re.IGNORECASE)
        assert not re.search(r"\b(total|count|counts)\b", visible, re.IGNORECASE)
        assert not re.search(
            r"\b\d+\s+(relationships?|connections?|pending|trusted|blocked|mutuals?)\b",
            visible,
            re.IGNORECASE,
        )


@pytest.mark.django_db
class TestProfileRelationshipActions:
    def test_authenticated_non_self_profile_includes_lazy_loader(
        self, alice_client, bob
    ):
        response = alice_client.get(
            reverse("profile", kwargs={"username": bob.username})
        )
        assert response.status_code == 200
        content = response.content.decode()
        status_url = reverse(
            "graph:relationship_status", kwargs={"username": bob.username}
        )
        assert 'id="relationship-actions"' in content
        assert f'hx-get="{status_url}"' in content
        assert 'hx-trigger="load"' in content
        assert 'hx-target="this"' in content
        assert 'hx-swap="outerHTML"' in content
        assert "Loading" in content
        assert (
            f'hx-post="{reverse("graph:relationship_request", kwargs={"username": bob.username})}"'
            not in content
        )

    def test_self_profile_does_not_include_relationship_actions(
        self, alice_client, alice
    ):
        response = alice_client.get(
            reverse("profile", kwargs={"username": alice.username})
        )
        assert response.status_code == 200
        content = response.content.decode()
        assert 'id="relationship-actions"' not in content
        assert (
            reverse("graph:relationship_status", kwargs={"username": alice.username})
            not in content
        )
        assert "Edit Profile" in content

    def test_anonymous_profile_request_redirects_without_fragment(self, client, bob):
        response = client.get(reverse("profile", kwargs={"username": bob.username}))
        assert response.status_code == 302
        assert response.url.startswith("/login/")
        assert b'id="relationship-actions"' not in response.content
        assert (
            reverse(
                "graph:relationship_status", kwargs={"username": bob.username}
            ).encode()
            not in response.content
        )


@pytest.mark.django_db
class TestNavbarRelationshipsLink:
    def test_authenticated_navbar_includes_link_desktop_and_mobile(self, alice_client):
        response = alice_client.get(reverse("home"))
        assert response.status_code == 200
        content = response.content.decode()
        settings_url = reverse("graph:relationship_settings")
        assert content.count(f'href="{settings_url}"') == 2
        assert content.count(">Relationships</a>") == 2

    def test_anonymous_navbar_hides_link(self):
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        content = render_to_string("partials/navbar.html", {"request": request})
        assert reverse("graph:relationship_settings") not in content
        assert "Relationships" not in content
        assert "Forums" in content


@pytest.mark.django_db
class TestRegression:
    def test_existing_pages_load_without_relationships(self, alice_client, alice, bob):
        assert Relationship.objects.count() == 0
        assert alice_client.get(reverse("home")).status_code == 200
        assert (
            alice_client.get(
                reverse("profile", kwargs={"username": alice.username})
            ).status_code
            == 200
        )
        assert (
            alice_client.get(
                reverse("profile", kwargs={"username": bob.username})
            ).status_code
            == 200
        )
        assert alice_client.get(reverse("forums")).status_code == 200


@pytest.mark.django_db
class TestMutationRateLimiting:
    @override_settings(
        RELATIONSHIP_MUTATION_RATE_LIMIT=2,
        RELATIONSHIP_MUTATION_RATE_WINDOW=60,
    )
    def test_requests_up_to_limit_succeed_then_next_returns_429(
        self, alice_client, alice, bob
    ):
        url = reverse("graph:block_user", kwargs={"username": bob.username})

        first = alice_client.post(url, {"reason": "spam"})
        assert first.status_code == 200
        assert first["HX-Trigger"] == "relationshipChanged"

        second = alice_client.post(url, {"reason": "spam"})
        assert second.status_code == 200
        assert second["HX-Trigger"] == "relationshipChanged"

        third = alice_client.post(url, {"reason": "spam"})
        assert third.status_code == 429
        assert third["Retry-After"] == "60"
        assert not third.has_header("HX-Trigger")
        assert 'id="relationship-actions"' not in third.content.decode()

    @override_settings(
        RELATIONSHIP_MUTATION_RATE_LIMIT=1,
        RELATIONSHIP_MUTATION_RATE_WINDOW=30,
    )
    def test_429_does_not_mutate_database_or_call_service(
        self, alice_client, alice, bob, carol
    ):
        bob_url = reverse(
            "graph:relationship_request", kwargs={"username": bob.username}
        )
        carol_url = reverse(
            "graph:relationship_request", kwargs={"username": carol.username}
        )

        first = alice_client.post(bob_url)
        assert first.status_code == 200
        relationship_count = Relationship.objects.count()
        block_count = Block.objects.count()

        limited = alice_client.post(carol_url)
        assert limited.status_code == 429
        assert limited["Retry-After"] == "30"
        assert not limited.has_header("HX-Trigger")
        assert (
            limited.content == b"Too many relationship actions. Please try again later."
        )
        assert Relationship.objects.count() == relationship_count
        assert Block.objects.count() == block_count
        assert not Relationship.objects.filter(from_user=alice, to_user=carol).exists()

    @override_settings(
        RELATIONSHIP_MUTATION_RATE_LIMIT=1,
        RELATIONSHIP_MUTATION_RATE_WINDOW=60,
    )
    def test_cache_clear_resets_counter(self, alice_client, bob):
        url = reverse("graph:block_user", kwargs={"username": bob.username})

        assert alice_client.post(url).status_code == 200
        assert alice_client.post(url).status_code == 429

        cache.clear()

        response = alice_client.post(url)
        assert response.status_code == 200
        assert response["HX-Trigger"] == "relationshipChanged"

    def test_counter_resets_after_window(self, monkeypatch, alice_client, bob):
        clock = {"now": 1000.0}

        class _FakeTime:
            @staticmethod
            def time():
                return clock["now"]

        monkeypatch.setattr("django.core.cache.backends.base.time", _FakeTime)
        monkeypatch.setattr("django.core.cache.backends.locmem.time", _FakeTime)
        url = reverse("graph:block_user", kwargs={"username": bob.username})

        with override_settings(
            RELATIONSHIP_MUTATION_RATE_LIMIT=1,
            RELATIONSHIP_MUTATION_RATE_WINDOW=10,
        ):
            assert alice_client.post(url).status_code == 200
            assert alice_client.post(url).status_code == 429

            clock["now"] += 11.0

            response = alice_client.post(url)
            assert response.status_code == 200
            assert response["HX-Trigger"] == "relationshipChanged"

    @override_settings(
        RELATIONSHIP_MUTATION_RATE_LIMIT=1,
        RELATIONSHIP_MUTATION_RATE_WINDOW=60,
    )
    def test_users_have_separate_buckets(self, alice_client, bob_client, bob, carol):
        alice_url = reverse(
            "graph:relationship_request", kwargs={"username": bob.username}
        )
        bob_url = reverse(
            "graph:relationship_request", kwargs={"username": carol.username}
        )

        assert alice_client.post(alice_url).status_code == 200
        assert alice_client.post(alice_url).status_code == 429

        bob_response = bob_client.post(bob_url)
        assert bob_response.status_code == 200
        assert bob_response["HX-Trigger"] == "relationshipChanged"
        assert bob_client.post(bob_url).status_code == 429

    @override_settings(
        RELATIONSHIP_MUTATION_RATE_LIMIT=1,
        RELATIONSHIP_MUTATION_RATE_WINDOW=60,
    )
    def test_rate_limit_buckets_are_per_endpoint(self, alice_client, bob):
        request_url = reverse(
            "graph:relationship_request", kwargs={"username": bob.username}
        )
        block_url = reverse("graph:block_user", kwargs={"username": bob.username})

        assert alice_client.post(request_url).status_code == 200
        assert alice_client.post(request_url).status_code == 429

        block_response = alice_client.post(block_url)
        assert block_response.status_code == 200
        assert block_response["HX-Trigger"] == "relationshipChanged"
        assert alice_client.post(block_url).status_code == 429

    @pytest.mark.parametrize(("name", "data"), MUTATION_ENDPOINTS)
    @override_settings(
        RELATIONSHIP_MUTATION_RATE_LIMIT=2,
        RELATIONSHIP_MUTATION_RATE_WINDOW=60,
    )
    def test_every_mutating_endpoint_is_throttled(self, alice_client, bob, name, data):
        url = reverse(name, kwargs={"username": bob.username})

        for _ in range(2):
            response = alice_client.post(url, data)
            assert response.status_code != 429

        limited = alice_client.post(url, data)
        assert limited.status_code == 429
        assert limited["Retry-After"] == "60"
        assert not limited.has_header("HX-Trigger")

    @override_settings(
        RELATIONSHIP_MUTATION_RATE_LIMIT=5,
        RELATIONSHIP_MUTATION_RATE_WINDOW=60,
    )
    def test_throttle_key_uses_view_name_and_user_pk_only(
        self, alice_client, alice, bob
    ):
        url = reverse("graph:relationship_request", kwargs={"username": bob.username})
        assert alice_client.post(url).status_code == 200

        key = f"graph:throttle:relationship_request:{alice.pk}"
        assert cache.get(key) == 1
        assert alice.username not in key
        assert alice.email not in key
        assert bob.username not in key
        assert bob.email not in key

    @override_settings(
        RELATIONSHIP_MUTATION_RATE_LIMIT=1,
        RELATIONSHIP_MUTATION_RATE_WINDOW=60,
    )
    def test_anonymous_requests_still_redirect_and_do_not_consume_quota(
        self, client, alice_client, bob
    ):
        url = reverse("graph:relationship_request", kwargs={"username": bob.username})

        for _ in range(3):
            post_response = client.post(url)
            assert post_response.status_code == 302
            assert post_response.url.startswith("/login/")
            get_response = client.get(url)
            assert get_response.status_code == 302
            assert get_response.url.startswith("/login/")

        assert alice_client.post(url).status_code == 200
        assert alice_client.post(url).status_code == 429

    @override_settings(
        RELATIONSHIP_MUTATION_RATE_LIMIT=1,
        RELATIONSHIP_MUTATION_RATE_WINDOW=60,
    )
    def test_get_returns_405_without_consuming_quota(self, alice_client, bob):
        url = reverse("graph:relationship_request", kwargs={"username": bob.username})

        for _ in range(3):
            response = alice_client.get(url)
            assert response.status_code == 405

        assert alice_client.post(url).status_code == 200
        assert alice_client.post(url).status_code == 429

    @override_settings(
        RELATIONSHIP_MUTATION_RATE_LIMIT=1,
        RELATIONSHIP_MUTATION_RATE_WINDOW=60,
    )
    def test_invalid_csrf_returns_403_without_consuming_quota(self, csrf_client, bob):
        url = reverse("graph:relationship_request", kwargs={"username": bob.username})

        for _ in range(3):
            response = csrf_client.post(url)
            assert response.status_code == 403
            assert "CSRF" in response.content.decode()

        csrf_client.get(reverse("graph:relationship_settings"))
        token = csrf_client.cookies["csrftoken"].value

        assert csrf_client.post(url, HTTP_X_CSRFTOKEN=token).status_code == 200
        assert csrf_client.post(url, HTTP_X_CSRFTOKEN=token).status_code == 429

    @override_settings(
        RELATIONSHIP_MUTATION_RATE_LIMIT=5,
        RELATIONSHIP_MUTATION_RATE_WINDOW=60,
    )
    def test_relationship_flow_and_tier_normalization_still_work(
        self, alice_client, bob_client, alice, bob
    ):
        request_url = reverse(
            "graph:relationship_request", kwargs={"username": bob.username}
        )
        accept_url = reverse(
            "graph:relationship_accept", kwargs={"username": alice.username}
        )
        tier_url = reverse(
            "graph:relationship_set_tier", kwargs={"username": bob.username}
        )

        assert alice_client.post(request_url).status_code == 200
        assert bob_client.post(accept_url).status_code == 200

        response = alice_client.post(tier_url, {"tier": "  trusted  "})
        assert response.status_code == 200
        assert response["HX-Trigger"] == "relationshipChanged"
        relationship = services.get_relationship(alice, bob)
        assert relationship.tier == Tier.TRUSTED

    def test_incr_value_error_fails_closed(self, monkeypatch, alice_client, alice, bob):
        """When incr raises ValueError and the retry add also fails, the request is
        rejected (fail-closed) rather than silently resetting the counter to 1."""
        url = reverse("graph:block_user", kwargs={"username": bob.username})
        assert alice_client.post(url).status_code == 200

        real_cache = cache

        class _FlakyCache:
            """add() delegates to real cache; incr() always raises ValueError."""

            def add(self, key, value, timeout=None):
                return real_cache.add(key, value, timeout=timeout)

            def incr(self, key):
                raise ValueError("expired")

            def set(self, key, value, timeout=None):
                return real_cache.set(key, value, timeout=timeout)

        monkeypatch.setattr("graph.throttling.cache", _FlakyCache())

        with override_settings(
            RELATIONSHIP_MUTATION_RATE_LIMIT=1,
            RELATIONSHIP_MUTATION_RATE_WINDOW=60,
        ):
            response = alice_client.post(url)

        # The key already exists (from the first post), so retry add() returns False →
        # fail-closed → 429, no mutation, no HX-Trigger.
        assert response.status_code == 429
        assert "HX-Trigger" not in response
