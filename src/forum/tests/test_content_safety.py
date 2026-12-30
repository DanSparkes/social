from __future__ import annotations

import logging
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

    def test_escapes_plain_text_and_preserves_linebreaks(self) -> None:
        rendered = render_post_content("2 < 3 & 4\nline2\n\npara2")

        assert isinstance(rendered, SafeString)
        assert rendered == "<p>2 &lt; 3 &amp; 4<br>line2</p><p>para2</p>"

    def test_plain_text_is_not_double_escaped(self) -> None:
        rendered = render_post_content("Hello & friends")

        assert rendered == "<p>Hello &amp; friends</p>"
        assert "&amp;amp;" not in rendered

    def test_renders_quill_html_without_double_wrapping(self) -> None:
        rendered = render_post_content(
            "<p>Hello <strong>world</strong> &amp; friends</p>"
        )

        assert isinstance(rendered, SafeString)
        assert rendered == "<p>Hello <strong>world</strong> &amp; friends</p>"
        assert "<p><p>" not in rendered

    def test_renders_quill_formatting_links_and_code(self) -> None:
        rendered = str(
            render_post_content(
                '<p>Hello <em>there</em> <a href="https://example.com" '
                'rel="noopener noreferrer" target="_blank">link</a></p>'
                "<ul><li>one</li></ul>"
                '<pre class="ql-syntax" spellcheck="false">code</pre>'
            )
        )

        assert "<em>there</em>" in rendered
        assert (
            '<a href="https://example.com" rel="noopener noreferrer">link</a>'
            in rendered
        )
        assert "<ul><li>one</li></ul>" in rendered
        assert "<pre>code</pre>" in rendered

    def test_strips_script_and_event_handlers(self) -> None:
        rendered = str(
            render_post_content(
                "<p>hi</p><script>alert(1)</script>"
                "<img src=x onerror=alert(1)>"
                '<p onclick="alert(1)">bye</p>'
            )
        )

        assert rendered == "<p>hi</p><p>bye</p>"
        assert "script" not in rendered
        assert "alert(1)" not in rendered
        assert "onerror" not in rendered
        assert "onclick" not in rendered

    def test_blocks_javascript_urls(self) -> None:
        rendered = str(
            render_post_content('<p><a href="javascript:alert(1)">click</a></p>')
        )

        assert "javascript:" not in rendered
        assert "href=" not in rendered
        assert "click" in rendered

    def test_removes_dangerous_tags(self) -> None:
        rendered = str(
            render_post_content(
                '<iframe src="https://evil.example"></iframe>'
                '<object data="x"></object><style>body{}</style>'
                "<svg onload=alert(1)></svg><p>safe</p>"
            )
        )

        assert rendered == "<p>safe</p>"

    def test_escaped_angle_brackets_stay_escaped(self) -> None:
        rendered = str(
            render_post_content("<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>")
        )

        assert rendered == "<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>"
        assert "<script" not in rendered

    @pytest.mark.parametrize(
        "content",
        ["hello @alice.", "<p>hello @alice.</p>"],
    )
    def test_links_mention_with_trailing_period(self, content: str) -> None:
        _make_user("alice")

        rendered = str(render_post_content(content))

        assert '<a class="mention" href="/u/alice/">@alice</a>.' in rendered
        assert "@alice." not in rendered

    def test_links_mention_with_internal_dot_and_trailing_period(self) -> None:
        _make_user("alice.smith")

        rendered = str(render_post_content("hi @alice.smith."))

        assert '<a class="mention" href="/u/alice.smith/">@alice.smith</a>.' in rendered
        assert "@alice.smith." not in rendered

    def test_links_mention_inside_quill_formatting(self) -> None:
        _make_user("alice")

        rendered = str(render_post_content("<p>Hello <strong>@alice</strong>!</p>"))

        assert rendered == (
            '<p>Hello <strong><a class="mention" href="/u/alice/">@alice</a>'
            "</strong>!</p>"
        )

    def test_mention_markup_is_sanitized_and_not_nested(self) -> None:
        _make_user("alice")

        rendered = str(
            render_post_content(
                '<p><a href="javascript:alert(1)" onclick="alert(2)">@alice</a> '
                "@alice.</p>"
            )
        )

        assert "javascript:" not in rendered
        assert "onclick" not in rendered
        assert rendered.count('<a class="mention"') == 1
        assert '<a class="mention" href="/u/alice/">@alice</a>.' in rendered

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

    def test_escapes_rendered_link_attributes(self) -> None:
        rendered = str(
            render_post_content(
                '<p><a href="https://example.com/?a=1&amp;b=2" '
                "title=\"say &quot;hi&quot; &amp; 'bye'\">link</a></p>"
            )
        )

        assert (
            '<a href="https://example.com/?a=1&amp;b=2" '
            'title="say &quot;hi&quot; &amp; &#x27;bye&#x27;" '
            'rel="noopener noreferrer">link</a>'
        ) in rendered

    def test_escaped_link_title_cannot_break_out_of_attribute(self) -> None:
        rendered = str(
            render_post_content(
                '<p><a href="https://example.com" '
                'title="safe&quot; onmouseover=&quot;alert(1)">link</a></p>'
            )
        )

        assert 'title="safe&quot; onmouseover=&quot;alert(1)"' in rendered
        assert '" onmouseover="' not in rendered

    def test_preserves_anchor_and_renders_void_tags(self) -> None:
        _make_user("alice")

        rendered = str(
            render_post_content('<p><a href="https://example.com">@alice</a><br/></p>')
        )

        assert rendered == (
            '<p><a href="https://example.com" rel="noopener noreferrer">'
            "@alice</a><br></p>"
        )
        assert 'class="mention"' not in rendered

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

    def test_excludes_trailing_sentence_period(self) -> None:
        alice = _make_user("alice")

        mentions = extract_mentions("hello @alice. and @alice!")

        assert mentions == [alice]

    def test_keeps_internal_dots_in_usernames(self) -> None:
        user = _make_user("alice.smith")

        mentions = extract_mentions("hello @alice.smith.")

        assert mentions == [user]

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

    def test_does_not_log_processed_without_mentions(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        actor = _make_user("actor")
        post = _make_post(actor)

        with caplog.at_level(logging.INFO, logger="forum.content"):
            notified = notify_mentions(
                actor=actor,
                content="hello world",
                target=post,
                viewer=actor,
            )

        assert notified == []
        records = [
            record for record in caplog.records if record.name == "forum.content"
        ]
        assert [
            record
            for record in records
            if record.getMessage() == "forum.mentions.processed"
        ] == []

    def test_logs_mention_usage_without_pii(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        actor = _make_user("actor-secret")
        mentioned = _make_user("mentioned-secret")
        post = _make_post(actor)
        _set_privacy(
            mentioned,
            who_can_mention_me=(
                UserPrivacySettings.MentionChoice.EVERYONE_AUTHENTICATED
            ),
        )

        with caplog.at_level(logging.INFO, logger="forum.content"):
            notified = notify_mentions(
                actor=actor,
                content="hello @mentioned-secret private body text",
                target=post,
                viewer=actor,
            )

        assert [u.pk for u in notified] == [mentioned.pk]
        records = [
            record for record in caplog.records if record.name == "forum.content"
        ]
        processed = [
            record
            for record in records
            if record.getMessage() == "forum.mentions.processed"
        ]
        assert len(processed) == 1
        assert getattr(processed[0], "actor_id", None) == actor.pk
        assert getattr(processed[0], "target_type", None) == "forum.post"
        assert getattr(processed[0], "target_id", None) == post.pk
        assert getattr(processed[0], "mention_count", None) == 1
        assert getattr(processed[0], "notified_count", None) == 1
        notified_records = [
            record
            for record in records
            if record.getMessage() == "forum.mentions.notified"
        ]
        assert len(notified_records) == 1
        assert getattr(notified_records[0], "actor_id", None) == actor.pk
        assert getattr(notified_records[0], "recipient_id", None) == mentioned.pk
        assert getattr(notified_records[0], "target_type", None) == "forum.post"
        assert getattr(notified_records[0], "target_id", None) == post.pk
        rendered = " ".join(
            str(value) for record in records for value in vars(record).values()
        )
        assert "actor-secret" not in rendered
        assert "mentioned-secret" not in rendered
        assert "private body" not in rendered
