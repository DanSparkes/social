from __future__ import annotations

from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.utils.safestring import SafeString
from forum.content import (
    MentionRenderContext,
    extract_mentions,
    is_empty_rich_text,
    notify_mentions,
    render_post_content,
    resolve_mention_users,
)
from forum.models import Post, Thread
from forum.templatetags.forum_content import (
    render_post_content as render_post_content_filter,
)
from graph.models import Block, Relationship, Status, Tier
from identity.models import UserPrivacySettings

User = get_user_model()


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    cache.clear()
    yield
    cache.clear()


def _make_user(username: str, **extra: object) -> User:
    user = User.objects.create_user(
        username=username,
        email=f"{username}@example.com",
        password="password123",  # nosec B106
        **extra,
    )
    user.onboarding_step = User.OnboardingStep.COMPLETED
    user.save()
    return user


def _set_privacy(user: User, **fields: object) -> None:
    UserPrivacySettings.objects.filter(user=user).update(**fields)
    user.refresh_from_db()


def _make_thread(author: User) -> Thread:
    return Thread.objects.create(
        title="t",
        author=author,
        content_type=ContentType.objects.get_for_model(User),
        object_id=author.pk,
    )


def _make_post(author: User) -> Post:
    return Post.objects.create(thread=_make_thread(author), author=author, content="hi")


@pytest.mark.parametrize(
    "content",
    [
        "",
        "   ",
        "<p></p>",
        "<p><br></p>",
        "<p> </p>",
        "<p>&nbsp;</p>",
        "<p><br></p><p></p>",
        "<p>\n\t</p>",
    ],
)
def test_is_empty_rich_text_accepts_blank_markup(content: str) -> None:
    assert is_empty_rich_text(content) is True


@pytest.mark.parametrize(
    "content",
    [
        "hello",
        "<p>hello</p>",
        "<p>&amp;</p>",
        "<p><strong>hi</strong></p>",
    ],
)
def test_is_empty_rich_text_rejects_content(content: str) -> None:
    assert is_empty_rich_text(content) is False


@pytest.mark.django_db
class TestRenderPostContent:
    def test_renders_quill_html_rich_text(self) -> None:
        content = (
            "<p>Hello <strong>bold</strong> <em>italic</em> <u>under</u> "
            "<s>strike</s></p><blockquote>quote</blockquote>"
            "<ol><li>one</li></ol><ul><li>bullet</li></ul>"
        )

        rendered = render_post_content(content)

        assert isinstance(rendered, SafeString)
        assert str(rendered) == content

    def test_preserves_plain_text_linebreaks_and_paragraphs(self) -> None:
        rendered = render_post_content("line1\nline2\n\npara2")

        assert isinstance(rendered, SafeString)
        assert str(rendered) == "<p>line1<br>line2</p><p>para2</p>"

    def test_escapes_text_inside_html(self) -> None:
        rendered = str(render_post_content("<p>2 &lt; 3 &amp; &lt;script&gt;</p>"))

        assert rendered == "<p>2 &lt; 3 &amp; &lt;script&gt;</p>"

    def test_drops_script_and_event_handlers(self) -> None:
        rendered = str(
            render_post_content('<p onclick="evil()">safe<script>alert(1)</script></p>')
        )

        assert rendered == "<p>safe</p>"

    def test_removes_unsafe_links(self) -> None:
        rendered = str(
            render_post_content(
                '<p><a href="javascript:alert(1)">click</a> '
                '<a href="data:text/html,x">data</a></p>'
            )
        )

        assert "javascript" not in rendered
        assert "data:" not in rendered
        assert "click" in rendered
        assert "data" in rendered
        assert "<a" not in rendered

    def test_preserves_safe_link_with_noopener(self) -> None:
        rendered = str(
            render_post_content(
                '<p><a href="https://example.com/x?q=1" target="_blank" '
                'onclick="evil()">site</a></p>'
            )
        )

        assert (
            '<a href="https://example.com/x?q=1" rel="noopener noreferrer">site</a>'
            in rendered
        )
        assert "onclick" not in rendered
        assert "target" not in rendered

    def test_strips_images_and_unknown_tags_but_keeps_text(self) -> None:
        rendered = str(
            render_post_content(
                "<p>hi<img src=x onerror=alert(1)> there</p><custom>ok</custom>"
            )
        )

        assert rendered == "<p>hi there</p>ok"

    def test_links_mentions_inside_rich_text(self) -> None:
        _make_user("alice")

        rendered = str(render_post_content("<p>hi @alice</p>"))

        assert rendered == '<p>hi <a class="mention" href="/u/alice/">@alice</a></p>'

    def test_mention_policy_is_enforced_inside_rich_text(self) -> None:
        viewer = _make_user("viewer")
        target = _make_user("target")
        _set_privacy(
            target, who_can_mention_me=UserPrivacySettings.MentionChoice.NO_ONE
        )

        rendered = str(render_post_content("<p>hi @target</p>", viewer=viewer))

        assert rendered == "<p>hi @target</p>"

    def test_closes_unclosed_tags(self) -> None:
        rendered = str(render_post_content("<p>hi <strong>there"))

        assert rendered == "<p>hi <strong>there</strong></p>"

    def test_links_existing_mention(self) -> None:
        _make_user("alice")

        rendered = str(render_post_content("hello @alice!"))

        assert '<a class="mention" href="/u/alice/">@alice</a>' in rendered

    def test_unknown_mention_is_not_linked(self) -> None:
        rendered = str(render_post_content("hello @ghost"))

        assert "@ghost" in rendered
        assert "<a" not in rendered

    def test_blocks_forbidden_mention_when_viewer_present(self) -> None:
        viewer = _make_user("viewer")
        target = _make_user("target")
        _set_privacy(
            target, who_can_mention_me=UserPrivacySettings.MentionChoice.NO_ONE
        )

        rendered = str(render_post_content("hi @target", viewer=viewer))

        assert "@target" in rendered
        assert "<a" not in rendered

    def test_blocks_blocked_user_mention_when_viewer_present(self) -> None:
        viewer = _make_user("viewer")
        target = _make_user("target")
        Block.objects.create(blocker=target, blocked=viewer)

        rendered = str(render_post_content("hi @target", viewer=viewer))

        assert "@target" in rendered
        assert "<a" not in rendered

    def test_allows_mention_without_viewer(self) -> None:
        _make_user("alice")

        rendered = str(render_post_content("hi @alice", viewer=None))

        assert '<a class="mention" href="/u/alice/">@alice</a>' in rendered

    def test_anonymous_viewer_respects_mention_policy(self) -> None:
        target = _make_user("target")
        _set_privacy(
            target,
            who_can_mention_me=UserPrivacySettings.MentionChoice.EVERYONE_AUTHENTICATED,
        )

        rendered = str(render_post_content("hi @target", viewer=AnonymousUser()))

        assert "@target" in rendered
        assert "<a" not in rendered

    def test_render_post_content_filter_accepts_mention_context(self) -> None:
        viewer = _make_user("viewer")
        target = _make_user("target")
        _set_privacy(
            target,
            who_can_mention_me=UserPrivacySettings.MentionChoice.EVERYONE_AUTHENTICATED,
        )
        users_by_name = resolve_mention_users(["hi @target"])
        context = MentionRenderContext(viewer, users_by_name)

        with patch("forum.content._users_by_name") as lookup:
            rendered = str(render_post_content_filter("hi @target", context))

        lookup.assert_not_called()
        assert '<a class="mention" href="/u/target/">@target</a>' in rendered

    def test_render_post_content_filter_accepts_plain_viewer(self) -> None:
        _make_user("alice")

        rendered = str(render_post_content_filter("hi @alice", AnonymousUser()))

        assert "@alice" in rendered
        assert "<a" not in rendered


@pytest.mark.django_db
class TestResolveMentionUsers:
    def test_resolves_unique_usernames_across_contents_in_one_query(
        self, django_assert_num_queries
    ) -> None:
        alice = _make_user("Alice")
        bob = _make_user("bob")

        with django_assert_num_queries(1):
            users_by_name = resolve_mention_users(
                ["hi @alice and @bob", "@ALICE again", "no mentions", ""]
            )

        assert users_by_name == {"alice": alice, "bob": bob}
        with django_assert_num_queries(0):
            rendered = str(
                render_post_content(
                    "hi @alice", viewer=alice, users_by_name=users_by_name
                )
            )
        assert '<a class="mention" href="/u/Alice/">@Alice</a>' in rendered

    def test_empty_contents_returns_empty_map_without_query(
        self, django_assert_num_queries
    ) -> None:
        with django_assert_num_queries(0):
            assert resolve_mention_users(["", "plain text"]) == {}


@pytest.mark.django_db
class TestExtractMentions:
    def test_returns_unique_existing_users_in_order(self) -> None:
        alice = _make_user("alice")
        bob = _make_user("bob")

        mentions = extract_mentions("@alice hi @bob and @alice again @ghost")

        assert mentions == [alice, bob]

    def test_ignores_email_like_text(self) -> None:
        _make_user("alice")

        mentions = extract_mentions("email test@example.com and @alice")

        assert [u.username for u in mentions] == ["alice"]

    def test_resolves_case_insensitively(self) -> None:
        alice = _make_user("Alice")

        mentions = extract_mentions("hi @alice")

        assert mentions == [alice]


@pytest.mark.django_db
class TestNotifyMentions:
    def test_notifies_allowed_mentioned_user(self) -> None:
        from dashboard.models import Notification

        actor = _make_user("actor")
        mentioned = _make_user("mentioned")
        post = _make_post(actor)
        _set_privacy(
            mentioned,
            who_can_mention_me=UserPrivacySettings.MentionChoice.EVERYONE_AUTHENTICATED,
        )

        notified = notify_mentions(
            actor=actor,
            content="hello @mentioned",
            target=post,
            viewer=actor,
        )

        assert [u.pk for u in notified] == [mentioned.pk]
        note = Notification.objects.get()
        assert note.recipient_id == mentioned.pk
        assert note.actor_id == actor.pk
        assert note.verb == Notification.Verb.MENTION

    def test_skips_self_forbidden_and_missing_mentions(self) -> None:
        from dashboard.models import Notification

        actor = _make_user("actor")
        forbidden = _make_user("forbidden")
        _set_privacy(
            forbidden, who_can_mention_me=UserPrivacySettings.MentionChoice.NO_ONE
        )
        post = _make_post(actor)

        notified = notify_mentions(
            actor=actor,
            content="@actor @forbidden @missing",
            target=post,
            viewer=actor,
        )

        assert notified == []
        assert Notification.objects.count() == 0

    def test_skips_blocked_mention(self) -> None:
        from dashboard.models import Notification

        actor = _make_user("actor")
        mentioned = _make_user("mentioned")
        Block.objects.create(blocker=mentioned, blocked=actor)
        post = _make_post(actor)

        notified = notify_mentions(
            actor=actor,
            content="hi @mentioned",
            target=post,
            viewer=actor,
        )

        assert notified == []
        assert Notification.objects.count() == 0

    def test_allows_tier_mention(self) -> None:
        actor = _make_user("actor")
        mentioned = _make_user("mentioned")
        _set_privacy(
            mentioned, who_can_mention_me=UserPrivacySettings.MentionChoice.MUTUALS
        )
        Relationship.objects.create(
            from_user=mentioned,
            to_user=actor,
            requested_by=mentioned,
            tier=Tier.MUTUAL,
            status=Status.ACTIVE,
        )
        post = _make_post(actor)

        notified = notify_mentions(
            actor=actor,
            content="hi @mentioned",
            target=post,
            viewer=actor,
        )

        assert [u.pk for u in notified] == [mentioned.pk]
