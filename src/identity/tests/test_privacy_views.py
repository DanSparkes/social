from __future__ import annotations

import logging
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from forum.models import Post, Thread
from forum.tests.test_forum import FakeRedis
from graph.models import Block, Relationship, Status, Tier
from identity.models import UserPrivacySettings
from identity.services import contrast_ratio
from nexopia.test_css import normalize_css

User = get_user_model()

Vis = UserPrivacySettings.Visibility
PostChoice = UserPrivacySettings.PostOnProfile

VALID_PRIVACY_POST = {
    "profile_visibility": "trusted",
    "profile_posts_visibility": "mutuals",
    "who_can_post_on_profile": "no_one",
    "who_can_reply_to_my_threads": "trusted",
    "who_can_mention_me": "no_one",
    "show_activity": "on",
}

MIN_CONTRAST_RATIO = 4.5


class _FormControlCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.controls: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"select", "input", "textarea"}:
            attributes = dict(attrs)
            if attributes.get("type") != "hidden":
                self.controls.append((tag, attributes))


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def _fake_redis():
    fake = FakeRedis()
    with patch("forum.templatetags.forum_likes._redis", fake):
        yield fake


@pytest.fixture
def client():
    return Client()


@pytest.fixture
def owner(db):
    return _make_user("owner")


@pytest.fixture
def viewer(db):
    return _make_user("viewer")


def _make_user(username: str, **extra: Any) -> Any:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
        **extra,
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


def _client_for(user: Any) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _set_privacy(user: Any, **fields: Any) -> None:
    UserPrivacySettings.objects.filter(user=user).update(**fields)
    user.refresh_from_db()


def _privacy_values(user: Any) -> dict[str, Any]:
    return (
        UserPrivacySettings.objects.filter(user=user)
        .values(
            "profile_visibility",
            "profile_posts_visibility",
            "who_can_post_on_profile",
            "who_can_reply_to_my_threads",
            "who_can_mention_me",
            "show_activity",
        )
        .get()
    )


def _relate(
    viewer: Any, owner: Any, tier: Tier, *, from_owner: bool = True
) -> Relationship:
    from_user, to_user = (owner, viewer) if from_owner else (viewer, owner)
    return Relationship.objects.create(
        from_user=from_user,
        to_user=to_user,
        requested_by=from_user,
        tier=tier,
        status=Status.ACTIVE,
        accepted_at=timezone.now(),
    )


def _block(blocker: Any, blocked: Any) -> Block:
    return Block.objects.create(blocker=blocker, blocked=blocked)


def _profile_url(user: Any) -> str:
    return reverse("profile", kwargs={"username": user.username})


def _make_profile_thread(
    owner: Any,
    *,
    title: str = "Profile thread",
    content: str = "<p>Profile post body</p>",
) -> tuple[Thread, Post]:
    content_type = ContentType.objects.get_for_model(User)
    thread = Thread.objects.create(
        title=title,
        author=owner,
        content_type=content_type,
        object_id=owner.pk,
    )
    post = Post.objects.create(thread=thread, author=owner, content=content)
    return thread, post


@pytest.mark.django_db
class TestProfileVisibility:
    def test_owner_can_view_own_private_profile(self, owner):
        _set_privacy(owner, profile_visibility=Vis.PRIVATE)

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        assert response.context["can_view_profile"] is True
        assert response.context["is_own_profile"] is True

    def test_authenticated_viewer_can_view_default_profile(self, owner, viewer):
        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        assert response.context["can_view_profile"] is True
        assert response.context["is_own_profile"] is False

    def test_anonymous_viewer_redirected_to_login(self, client, owner):
        response = client.get(_profile_url(owner))

        assert response.status_code == 302
        assert response.url.startswith("/login/")

    @pytest.mark.parametrize(
        ("tier", "expected_status"),
        [
            (None, 404),
            (Tier.KNOWN, 404),
            (Tier.MUTUAL, 200),
            (Tier.TRUSTED, 200),
        ],
    )
    def test_mutuals_visibility(self, owner, viewer, tier, expected_status):
        _set_privacy(owner, profile_visibility=Vis.MUTUALS)
        if tier is not None:
            _relate(viewer, owner, tier)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == expected_status

    @pytest.mark.parametrize(
        ("tier", "expected_status"),
        [
            (None, 404),
            (Tier.KNOWN, 404),
            (Tier.MUTUAL, 404),
            (Tier.TRUSTED, 200),
        ],
    )
    def test_trusted_visibility(self, owner, viewer, tier, expected_status):
        _set_privacy(owner, profile_visibility=Vis.TRUSTED)
        if tier is not None:
            _relate(viewer, owner, tier)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == expected_status

    def test_private_profile_hidden_even_from_trusted(self, owner, viewer):
        _set_privacy(owner, profile_visibility=Vis.PRIVATE)
        _relate(viewer, owner, Tier.TRUSTED)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "direction",
        ["owner_blocks_viewer", "viewer_blocks_owner"],
    )
    def test_blocked_either_direction_returns_404(self, owner, viewer, direction):
        _relate(viewer, owner, Tier.MUTUAL)
        if direction == "owner_blocks_viewer":
            _block(owner, viewer)
        else:
            _block(viewer, owner)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 404

    @pytest.mark.parametrize(
        "extra",
        [
            {"is_staff": True},
            {"is_superuser": True, "is_staff": True},
        ],
    )
    def test_staff_override_can_view_private_profile(self, owner, extra):
        _set_privacy(owner, profile_visibility=Vis.PRIVATE)
        staff = _make_user("staff", **extra)

        response = _client_for(staff).get(_profile_url(owner))

        assert response.status_code == 200

    def test_missing_settings_denies_other_viewer(self, owner, viewer):
        UserPrivacySettings.objects.filter(user=owner).delete()

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 404


@pytest.mark.django_db
class TestProfilePostsVisibility:
    def test_private_posts_hidden_from_viewer(self, owner, viewer):
        _set_privacy(owner, profile_posts_visibility=Vis.PRIVATE)
        _make_profile_thread(owner, content="<p>secret profile post</p>")

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "secret profile post" not in content
        assert 'id="thread-feed"' not in content
        assert response.context["threads"] == []
        assert response.context["can_view_profile_posts"] is False

    def test_private_posts_visible_to_owner(self, owner):
        _set_privacy(owner, profile_posts_visibility=Vis.PRIVATE)
        _make_profile_thread(owner, content="<p>owner profile post</p>")

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "owner profile post" in content
        assert 'id="thread-feed"' in content
        assert response.context["can_view_profile_posts"] is True

    @pytest.mark.parametrize(
        ("tier", "expected_visible"),
        [
            (None, False),
            (Tier.KNOWN, False),
            (Tier.MUTUAL, True),
            (Tier.TRUSTED, True),
        ],
    )
    def test_mutuals_posts_visibility(self, owner, viewer, tier, expected_visible):
        _set_privacy(owner, profile_posts_visibility=Vis.MUTUALS)
        _make_profile_thread(owner, content="<p>mutuals profile post</p>")
        if tier is not None:
            _relate(viewer, owner, tier)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert ("mutuals profile post" in content) is expected_visible
        assert bool(response.context["threads"]) is expected_visible
        assert response.context["can_view_profile_posts"] is expected_visible


@pytest.mark.django_db
class TestCreateProfileThread:
    def _post(self, client, owner, data=None):
        url = reverse("create_profile_thread", kwargs={"user_id": owner.pk})
        payload = {"title": "Hello", "content": "<p>Hello from viewer</p>"}
        if data:
            payload.update(data)
        return client.post(url, payload)

    def test_mutual_can_create_profile_thread(self, owner, viewer):
        _relate(viewer, owner, Tier.MUTUAL)

        response = self._post(_client_for(viewer), owner)

        assert response.status_code == 200
        assert "threadCreated" in response["HX-Trigger"]
        assert Thread.objects.count() == 1
        thread = Thread.objects.get()
        assert thread.object_id == owner.pk
        assert Post.objects.count() == 1
        assert Post.objects.get().content == "<p>Hello from viewer</p>"

    def test_profile_post_creation_thread_detail_and_reply_round_trip(
        self, owner, viewer
    ):
        _relate(viewer, owner, Tier.MUTUAL)
        viewer_client = _client_for(viewer)

        create_response = self._post(viewer_client, owner)
        assert create_response.status_code == 200
        thread = Thread.objects.get()
        assert Post.objects.get().content == "<p>Hello from viewer</p>"

        detail_url = reverse(
            "profile_thread_detail",
            kwargs={"username": owner.username, "thread_pk": thread.pk},
        )
        detail_response = viewer_client.get(detail_url)
        assert detail_response.status_code == 200
        detail_content = detail_response.content.decode()
        assert "Hello from viewer" in detail_content
        assert (
            f'href="{reverse("profile", kwargs={"username": owner.username})}"'
            in detail_content
        )

        reply_response = viewer_client.post(
            detail_url, {"content": "<p>Reply from thread detail</p>"}
        )
        assert reply_response.status_code == 200
        assert "Reply from thread detail" in reply_response.content.decode()
        assert Post.objects.filter(
            thread=thread,
            author=viewer,
            content="<p>Reply from thread detail</p>",
        ).exists()

    def test_owner_can_post_in_own_space_even_when_no_one_allowed(self, owner):
        _set_privacy(owner, who_can_post_on_profile=PostChoice.NO_ONE)

        response = self._post(_client_for(owner), owner)

        assert response.status_code == 200
        assert Thread.objects.count() == 1

    def test_created_profile_post_response_renders_like_but_not_report(self, owner):
        response = self._post(_client_for(owner), owner)

        assert response.status_code == 200
        assert "threadCreated" in response["HX-Trigger"]
        post = Post.objects.get()
        post_ct = ContentType.objects.get_for_model(Post)
        like_url = reverse(
            "toggle_like",
            kwargs={"content_type_id": post_ct.pk, "object_id": post.pk},
        )
        content = response.content.decode()
        assert like_url in content
        assert "Report</button>" not in content
        assert response.context["post"].can_like is True
        assert response.context["post"].can_report is False
        thread = Thread.objects.get()
        reply_url = reverse("profile_thread_reply", kwargs={"thread_pk": thread.pk})
        assert 'hx-swap-oob="afterbegin:#thread-list"' in content
        assert f'id="thread-{thread.pk}"' in content
        assert f'action="{reply_url}"' in content
        assert f'hx-post="{reply_url}"' in content
        assert "data-reply-input" in content
        assert response.context["can_reply_threads"][thread.pk] is True

    def test_known_can_post_when_owner_allows_known(self, owner, viewer):
        _set_privacy(owner, who_can_post_on_profile=PostChoice.KNOWN)
        _relate(viewer, owner, Tier.KNOWN)

        response = self._post(_client_for(viewer), owner)

        assert response.status_code == 200
        assert Thread.objects.count() == 1

    def test_trusted_can_post_when_owner_allows_trusted(self, owner, viewer):
        _set_privacy(owner, who_can_post_on_profile=PostChoice.TRUSTED)
        _relate(viewer, owner, Tier.TRUSTED)

        response = self._post(_client_for(viewer), owner)

        assert response.status_code == 200
        assert Thread.objects.count() == 1

    def test_staff_can_post_despite_setting(self, owner):
        _set_privacy(owner, who_can_post_on_profile=PostChoice.NO_ONE)
        staff = _make_user("staff", is_staff=True)

        response = self._post(_client_for(staff), owner)

        assert response.status_code == 200
        assert Thread.objects.count() == 1

    @pytest.mark.parametrize(
        "content",
        ["<p> </p>", "<p>&nbsp;</p>", "<p><br></p><p></p>"],
    )
    def test_blank_rich_text_content_is_rejected(self, owner, content):
        response = self._post(_client_for(owner), owner, {"content": content})

        assert response.status_code == 200
        assert "Post content is required." in response.content.decode()
        assert Thread.objects.count() == 0
        assert Post.objects.count() == 0

    @pytest.mark.parametrize(
        ("setting", "tier", "block"),
        [
            (PostChoice.MUTUALS, None, None),
            (PostChoice.MUTUALS, Tier.KNOWN, None),
            (PostChoice.NO_ONE, Tier.MUTUAL, None),
            (PostChoice.TRUSTED, Tier.MUTUAL, None),
            (PostChoice.MUTUALS, Tier.MUTUAL, "owner_blocks_viewer"),
            (PostChoice.MUTUALS, Tier.MUTUAL, "viewer_blocks_owner"),
        ],
    )
    def test_denied_direct_post_returns_403_and_creates_nothing(
        self, owner, viewer, setting, tier, block
    ):
        _set_privacy(owner, who_can_post_on_profile=setting)
        if tier is not None:
            _relate(viewer, owner, tier)
        if block == "owner_blocks_viewer":
            _block(owner, viewer)
        elif block == "viewer_blocks_owner":
            _block(viewer, owner)

        response = self._post(_client_for(viewer), owner)

        assert response.status_code == 403
        assert Thread.objects.count() == 0
        assert Post.objects.count() == 0

    def test_anonymous_post_redirects_to_login(self, client, owner):
        url = reverse("create_profile_thread", kwargs={"user_id": owner.pk})

        response = client.post(url, {"title": "Hi", "content": "<p>Hi</p>"})

        assert response.status_code == 302
        assert response.url.startswith("/login/")
        assert Thread.objects.count() == 0
        assert Post.objects.count() == 0

    def test_denied_get_returns_403(self, owner, viewer):
        _set_privacy(owner, who_can_post_on_profile=PostChoice.NO_ONE)
        url = reverse("create_profile_thread", kwargs={"user_id": owner.pk})

        response = _client_for(viewer).get(url)

        assert response.status_code == 403

    def test_allowed_get_returns_form(self, owner, viewer):
        _relate(viewer, owner, Tier.MUTUAL)
        url = reverse("create_profile_thread", kwargs={"user_id": owner.pk})

        response = _client_for(viewer).get(url)

        assert response.status_code == 200
        content = response.content.decode()
        assert "<form" in content
        assert ">Post</button>" in content
        assert "Post in owner&#x27;s space" in content
        assert "Create Topic" not in content

    def test_post_creation_logs_structured_ids_without_pii(self, owner, viewer, caplog):
        _relate(viewer, owner, Tier.MUTUAL)

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = self._post(
                _client_for(viewer),
                owner,
                {
                    "title": "private title words",
                    "content": "<p>private body content</p>",
                },
            )

        assert response.status_code == 200
        thread = Thread.objects.get()
        post = Post.objects.get()
        records = [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.profile_post.created"
        ]
        assert len(records) == 1
        record = records[0]
        assert getattr(record, "actor_id", None) == viewer.pk
        assert getattr(record, "profile_owner_id", None) == owner.pk
        assert getattr(record, "thread_id", None) == thread.pk
        assert getattr(record, "post_id", None) == post.pk
        rendered = " ".join(
            str(value) for record in records for value in vars(record).values()
        )
        assert "private title words" not in rendered
        assert "private body content" not in rendered
        assert "viewer@example.com" not in rendered


@pytest.mark.django_db
class TestProfileEditViewOwnerOnly:
    def test_anonymous_redirected_to_login(self, client, owner):
        url = reverse("profile_edit", kwargs={"username": owner.username})

        response = client.get(url)

        assert response.status_code == 302
        assert response.url.startswith("/login/")

    def test_other_authenticated_user_forbidden(self, owner, viewer):
        url = reverse("profile_edit", kwargs={"username": owner.username})

        response = _client_for(viewer).get(url)

        assert response.status_code == 403

    def test_owner_can_open_edit_form(self, owner):
        url = reverse("profile_edit", kwargs={"username": owner.username})

        response = _client_for(owner).get(url)

        assert response.status_code == 200


@pytest.mark.django_db
class TestPrivacySettingsPage:
    def test_url_and_name(self):
        assert reverse("privacy_settings") == "/settings/privacy/"

    def test_get_requires_login(self, client):
        response = client.get(reverse("privacy_settings"))

        assert response.status_code == 302
        assert response.url.startswith("/login/")

    def test_get_renders_page_with_labels_and_help_copy(self, owner):
        response = _client_for(owner).get(reverse("privacy_settings"))

        assert response.status_code == 200
        assert "identity/privacy_settings.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        for text in (
            "Privacy settings",
            "Who can see your profile?",
            "Who can see posts in your space?",
            "Who can post in your space?",
            "Who can reply to your threads?",
            "Who can mention you?",
            "Show your activity",
            "Choose who can open your profile page.",
            "Choose who can start a conversation in your profile space.",
        ):
            assert text in content
        for field_name in VALID_PRIVACY_POST:
            assert f'name="{field_name}"' in content

    def test_get_htmx_returns_form_partial(self, owner):
        response = _client_for(owner).get(
            reverse("privacy_settings"), HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        assert "identity/partials/privacy_settings_form.html" in [
            template.name for template in response.templates
        ]
        content = response.content.decode()
        assert "<html" not in content
        assert 'hx-post="/settings/privacy/"' in content
        assert 'hx-target="#privacy-settings-panel"' in content
        assert 'hx-swap="innerHTML"' in content

    def test_get_creates_missing_settings_row(self, owner):
        UserPrivacySettings.objects.filter(user=owner).delete()

        response = _client_for(owner).get(reverse("privacy_settings"))

        assert response.status_code == 200
        assert UserPrivacySettings.objects.filter(user=owner).exists()

    def test_form_controls_use_readable_retro_field_classes_and_tokens(self, owner):
        response = _client_for(owner).get(reverse("privacy_settings"))
        assert response.status_code == 200

        collector = _FormControlCollector()
        collector.feed(response.content.decode())
        controls = [
            (tag, attrs)
            for tag, attrs in collector.controls
            if attrs.get("name") in VALID_PRIVACY_POST
        ]
        selects = [attrs for tag, attrs in controls if tag == "select"]
        checkboxes = [
            attrs
            for tag, attrs in controls
            if tag == "input" and attrs.get("type") == "checkbox"
        ]
        assert {attrs["name"] for attrs in selects} == {
            "profile_visibility",
            "profile_posts_visibility",
            "who_can_post_on_profile",
            "who_can_reply_to_my_threads",
            "who_can_mention_me",
        }
        assert len(selects) == 5
        assert len(checkboxes) == 1
        for attrs in selects:
            assert (attrs.get("class") or "").split() == ["form-field"]
        assert (checkboxes[0].get("class") or "").split() == ["h-4", "w-4"]
        for _, attrs in controls:
            assert "slate" not in (attrs.get("class") or "")

        css_path = Path(settings.BASE_DIR) / "static" / "css" / "output.css"
        css = normalize_css(css_path.read_text(encoding="utf-8"))
        assert "color-scheme: light dark;" in css
        form_field_rule = css.split(".form-field {", 1)[1].split("}", 1)[0]
        assert "color: rgb(var(--nex-text));" in form_field_rule
        assert "background: rgb(var(--nex-card));" in form_field_rule
        option_rule = css.split(".form-field option {", 1)[1].split("}", 1)[0]
        assert "background: rgb(var(--nex-card));" in option_rule
        assert "color: rgb(var(--nex-text));" in option_rule

        light_css, dark_css = css.split("@media (prefers-color-scheme: dark)", 1)

        def _tokens(block: str) -> dict[str, str]:
            return {
                name: f"#{int(r):02x}{int(g):02x}{int(b):02x}"
                for name, r, g, b in re.findall(
                    r"--(nex-[a-z]+):\s*(\d+)\s+(\d+)\s+(\d+)", block
                )
            }

        for tokens in (_tokens(light_css), _tokens(dark_css)):
            for foreground in ("nex-text", "nex-muted", "nex-danger"):
                for background in ("nex-card", "nex-surface"):
                    assert (
                        contrast_ratio(tokens[foreground], tokens[background])
                        >= MIN_CONTRAST_RATIO
                    ), f"{foreground} on {background} failed WCAG AA"

    def test_post_updates_all_fields_and_only_request_user(self, owner, viewer, caplog):
        viewer_before = _privacy_values(viewer)
        client = _client_for(owner)

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = client.post(
                reverse("privacy_settings"),
                {**VALID_PRIVACY_POST, "user": str(viewer.pk)},
            )

        assert response.status_code == 302
        assert response.url == reverse("privacy_settings")
        assert _privacy_values(owner) == {
            "profile_visibility": "trusted",
            "profile_posts_visibility": "mutuals",
            "who_can_post_on_profile": "no_one",
            "who_can_reply_to_my_threads": "trusted",
            "who_can_mention_me": "no_one",
            "show_activity": True,
        }
        assert _privacy_values(viewer) == viewer_before

        records = [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.privacy_settings.updated"
        ]
        assert len(records) == 1
        assert vars(records[0]).get("user_id") == owner.pk
        assert cache.get("identity.privacy_settings.updated") == 1

        page = client.get(reverse("privacy_settings"))
        assert "Your privacy settings have been saved." in page.content.decode()

    def test_post_htmx_returns_partial_with_confirmation(self, owner):
        response = _client_for(owner).post(
            reverse("privacy_settings"),
            {**VALID_PRIVACY_POST, "profile_visibility": "private"},
            HTTP_HX_REQUEST="true",
        )

        assert response.status_code == 200
        assert "identity/partials/privacy_settings_form.html" in [
            template.name for template in response.templates
        ]
        assert response["HX-Trigger"] == "privacySettingsSaved"
        content = response.content.decode()
        assert "Your privacy settings have been saved." in content
        assert "<html" not in content
        assert _privacy_values(owner)["profile_visibility"] == "private"

    def test_post_invalid_choice_returns_error_and_no_db_change(self, owner, caplog):
        before = _privacy_values(owner)
        invalid = {**VALID_PRIVACY_POST, "profile_visibility": "everyone-ever"}

        with caplog.at_level(logging.INFO, logger="identity.views"):
            response = _client_for(owner).post(reverse("privacy_settings"), invalid)

        assert response.status_code == 200
        assert "profile_visibility" in response.context["form"].errors
        assert _privacy_values(owner) == before
        assert "Select a valid choice" in response.content.decode()
        assert not [
            record
            for record in caplog.records
            if record.name == "identity.views"
            and record.getMessage() == "identity.privacy_settings.updated"
        ]

    def test_post_htmx_invalid_choice_returns_partial_with_errors(self, owner):
        invalid = {**VALID_PRIVACY_POST, "profile_visibility": "bogus"}

        response = _client_for(owner).post(
            reverse("privacy_settings"), invalid, HTTP_HX_REQUEST="true"
        )

        assert response.status_code == 200
        assert "identity/partials/privacy_settings_form.html" in [
            template.name for template in response.templates
        ]
        assert "Select a valid choice" in response.content.decode()

    def test_post_requires_csrf_token(self, owner):
        before = _privacy_values(owner)
        client = Client(enforce_csrf_checks=True)
        client.force_login(owner)
        url = reverse("privacy_settings")

        response = client.post(url, VALID_PRIVACY_POST)

        assert response.status_code == 403
        assert _privacy_values(owner) == before

        get_response = client.get(url)
        assert get_response.status_code == 200
        token = client.cookies["csrftoken"].value
        response = client.post(url, VALID_PRIVACY_POST, HTTP_X_CSRFTOKEN=token)

        assert response.status_code == 302
        assert _privacy_values(owner)["profile_visibility"] == "trusted"


@pytest.mark.django_db
class TestProfileTemplateGating:
    def test_composer_hidden_when_cannot_post(self, owner, viewer):
        _set_privacy(owner, who_can_post_on_profile=PostChoice.NO_ONE)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert response.context["can_post_on_profile"] is False
        assert "New Post" not in content
        assert (
            reverse("create_profile_thread", kwargs={"user_id": owner.pk})
            not in content
        )

    def test_composer_visible_when_can_post(self, owner, viewer):
        _relate(viewer, owner, Tier.MUTUAL)

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert response.context["can_post_on_profile"] is True
        assert "New Post" in content
        assert reverse("create_profile_thread", kwargs={"user_id": owner.pk}) in content

    def test_posts_section_hidden_when_cannot_view(self, owner, viewer):
        _set_privacy(owner, profile_posts_visibility=Vis.PRIVATE)
        _make_profile_thread(owner, content="<p>hidden space post</p>")

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert response.context["can_view_profile_posts"] is False
        assert "hidden space post" not in content
        assert 'id="thread-feed"' not in content

    def test_posts_section_visible_to_owner(self, owner):
        _set_privacy(owner, profile_posts_visibility=Vis.PRIVATE)
        _make_profile_thread(owner, content="<p>owner space post</p>")

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "owner space post" in content
        assert 'id="thread-feed"' in content

    def test_activity_hidden_by_default_and_visible_to_owner(self, owner, viewer):
        viewer_response = _client_for(viewer).get(_profile_url(owner))
        assert viewer_response.context["can_view_activity"] is False
        assert "Active Forums" not in viewer_response.content.decode()

        owner_response = _client_for(owner).get(_profile_url(owner))
        assert owner_response.context["can_view_activity"] is True
        assert "Active Forums" in owner_response.content.decode()

    def test_owner_sees_only_navbar_privacy_link_on_profile(self, owner):
        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert content.count(f'href="{reverse("privacy_settings")}"') == 2
        assert content.count(">Privacy</a>") == 2
        assert "Privacy settings" not in content

    def test_non_owner_profile_has_no_owner_settings_link_text(self, owner, viewer):
        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert content.count(f'href="{reverse("privacy_settings")}"') == 2
        assert "Privacy settings" not in content

    def test_authenticated_nav_contains_privacy_link_and_anonymous_does_not(
        self, client, owner
    ):
        authenticated_response = _client_for(owner).get(_profile_url(owner))
        authenticated_content = authenticated_response.content.decode()
        assert authenticated_content.count(f'href="{reverse("privacy_settings")}"') == 2

        anonymous_response = client.get(reverse("login"))
        assert anonymous_response.status_code == 200
        assert reverse("privacy_settings") not in anonymous_response.content.decode()

    def test_relationship_actions_still_render_on_profile(self, owner, viewer):
        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert 'id="relationship-actions"' in content
        assert (
            reverse("graph:relationship_status", kwargs={"username": owner.username})
            in content
        )

    def test_non_owner_profile_does_not_render_edit_modal(self, owner, viewer):
        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        assert (
            reverse("profile_edit", kwargs={"username": owner.username})
            not in response.content.decode()
        )

    def test_owner_profile_renders_edit_modal(self, owner):
        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert reverse("profile_edit", kwargs={"username": owner.username}) in content
        assert "Edit Profile" in content


@pytest.mark.django_db
class TestProfileRenderTelemetry:
    def test_authenticated_profile_get_does_not_emit_denial_telemetry(
        self, owner, viewer, caplog
    ):
        _make_profile_thread(owner, content="<p>render telemetry post</p>")

        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        assert response.context["can_post_on_profile"] is False
        assert response.context["can_view_activity"] is False
        assert [
            record for record in caplog.records if record.name == "graph.permissions"
        ] == []
        for key in (
            "permissions:denied:tier_insufficient",
            "permissions:denied:activity_hidden",
            "permissions:denied:post_on_profile:tier_insufficient",
            "permissions:denied:view_activity:activity_hidden",
        ):
            assert cache.get(key) is None

    def test_anonymous_public_profile_get_does_not_emit_denial_telemetry(
        self, client, owner, caplog
    ):
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=Vis.PUBLIC,
        )
        _make_profile_thread(owner, content="<p>public telemetry post</p>")

        with caplog.at_level(logging.INFO, logger="graph.permissions"):
            response = client.get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "public telemetry post" in content
        assert "Report</button>" not in content
        assert "/like/" not in content
        assert [
            record for record in caplog.records if record.name == "graph.permissions"
        ] == []
        for key in (
            "permissions:denied:anonymous",
            "permissions:denied:like:anonymous",
            "permissions:denied:report:anonymous",
            "permissions:denied:post_on_profile:anonymous",
            "permissions:denied:activity_hidden",
            "permissions:denied:view_activity:activity_hidden",
        ):
            assert cache.get(key) is None


@pytest.mark.django_db
class TestAnonymousPublicProfile:
    def test_anonymous_can_view_public_profile_without_owner_controls(
        self, client, owner
    ):
        owner.bio = "Public bio for anonymous visitors"
        owner.save()
        _set_privacy(owner, profile_visibility=Vis.PUBLIC)

        response = client.get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Public bio for anonymous visitors" in content
        assert (
            reverse("profile_edit", kwargs={"username": owner.username}) not in content
        )
        assert "Edit Profile" not in content
        assert "Privacy settings" not in content
        assert "New Post" not in content
        assert "/like/" not in content
        assert "Report" not in content

    def test_anonymous_public_profile_hides_authenticated_only_posts(
        self, client, owner
    ):
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=Vis.AUTHENTICATED,
        )
        _make_profile_thread(owner, content="<p>secret anonymous profile post</p>")

        response = client.get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "secret anonymous profile post" not in content
        assert 'id="thread-feed"' not in content
        assert response.context["can_view_profile_posts"] is False

    def test_anonymous_public_posts_render_without_like_or_report_actions(
        self, client, owner
    ):
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=Vis.PUBLIC,
        )
        _, post = _make_profile_thread(owner, content="<p>public space post</p>")
        post_ct = ContentType.objects.get_for_model(Post)
        like_url = reverse(
            "toggle_like",
            kwargs={"content_type_id": post_ct.pk, "object_id": post.pk},
        )

        response = client.get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "public space post" in content
        assert 'id="thread-feed"' in content
        assert like_url not in content
        assert "Report" not in content
        threads = list(response.context["threads"])
        assert len(threads) == 1
        annotated_post = threads[0].forum_posts.first()
        assert annotated_post.can_like is False
        assert annotated_post.can_report is False

    def test_authenticated_viewer_sees_like_and_report_actions_on_profile_post(
        self, owner, viewer
    ):
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=Vis.PUBLIC,
        )
        _, post = _make_profile_thread(owner, content="<p>viewer visible post</p>")
        post_ct = ContentType.objects.get_for_model(Post)
        like_url = reverse(
            "toggle_like",
            kwargs={"content_type_id": post_ct.pk, "object_id": post.pk},
        )

        response = _client_for(viewer).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "viewer visible post" in content
        assert like_url in content
        assert "Report" in content
        annotated_post = list(response.context["threads"])[0].forum_posts.first()
        assert annotated_post.can_like is True
        assert annotated_post.can_report is True

    def test_owner_sees_like_but_not_report_on_own_profile_post(self, owner):
        _set_privacy(
            owner,
            profile_visibility=Vis.PUBLIC,
            profile_posts_visibility=Vis.PUBLIC,
        )
        _, post = _make_profile_thread(owner, content="<p>owner own post</p>")
        post_ct = ContentType.objects.get_for_model(Post)
        like_url = reverse(
            "toggle_like",
            kwargs={"content_type_id": post_ct.pk, "object_id": post.pk},
        )

        response = _client_for(owner).get(_profile_url(owner))

        assert response.status_code == 200
        content = response.content.decode()
        assert "owner own post" in content
        assert like_url in content
        assert "Report" not in content
        annotated_post = list(response.context["threads"])[0].forum_posts.first()
        assert annotated_post.can_like is True
        assert annotated_post.can_report is False
