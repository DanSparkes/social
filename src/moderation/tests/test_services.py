"""Tests for moderation services and hidden-content enforcement."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from dashboard.models import Notification
from dashboard.notifications import NotificationAccessContext, target_is_accessible
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from forum.search import explore_sections, forum_categories_for_list, search
from forum.tests.test_forum import FakeRedis
from forum.views import _can_view_thread
from moderation.models import ModerationAction, Report, UserSafetyState
from moderation.services import (
    ReportRateLimitExceeded,
    apply_moderation_action,
    create_report,
    record_action,
)

User = get_user_model()


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def fake_redis():
    return FakeRedis()


@pytest.fixture
def patched_redis(fake_redis):
    with (
        patch("forum.views._redis", fake_redis),
        patch("forum.templatetags.forum_likes._redis", fake_redis),
    ):
        yield fake_redis


@pytest.fixture
def category(db) -> ForumCategory:
    return ForumCategory.objects.create(
        name="Technology", slug="technology", description="Tech talk"
    )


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


def _client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def _make_thread(
    author: User, category: ForumCategory, *, title: str = "Test thread"
) -> tuple[Thread, Post]:
    thread = Thread.objects.create(
        title=title,
        author=author,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )
    post = Post.objects.create(thread=thread, author=author, content="<p>Original</p>")
    return thread, post


def _make_report(reporter: User, target: object, reason_code: str = "spam") -> Report:
    return Report.objects.create(
        reporter=reporter,
        content_type=ContentType.objects.get_for_model(target),
        object_id=target.pk,
        reason_code=reason_code,
    )


@pytest.mark.django_db
class TestCreateReport:
    def test_creates_report(self, category, caplog):
        reporter = _make_user("reporter")
        author = _make_user("author")
        _, post = _make_thread(author, category)
        with caplog.at_level(logging.INFO, logger="moderation.services"):
            report, created = create_report(
                reporter=reporter,
                content_object=post,
                reason_code="harassment",
                details="  rude  ",
            )
        assert created is True
        assert report.reporter == reporter
        assert report.content_object == post
        assert report.reason_code == "harassment"
        assert report.details == "rude"
        assert report.status == Report.Status.OPEN
        assert any(
            record.getMessage() == "moderation.report.created"
            and getattr(record, "report_id", None) == report.pk
            for record in caplog.records
        )

    def test_dedupes_same_reporter_and_target_within_24h(self, category, caplog):
        reporter = _make_user("reporter")
        author = _make_user("author")
        _, post = _make_thread(author, category)
        first, created_first = create_report(
            reporter=reporter, content_object=post, reason_code="spam"
        )
        with caplog.at_level(logging.INFO, logger="moderation.services"):
            second, created_second = create_report(
                reporter=reporter, content_object=post, reason_code="spam"
            )
        assert created_first is True
        assert created_second is False
        assert second.pk == first.pk
        assert Report.objects.count() == 1
        assert any(
            record.getMessage() == "moderation.report.deduplicated"
            for record in caplog.records
        )

    def test_allows_new_report_after_dedupe_window(self, category):
        reporter = _make_user("reporter")
        author = _make_user("author")
        _, post = _make_thread(author, category)
        first, _ = create_report(
            reporter=reporter, content_object=post, reason_code="spam"
        )
        Report.objects.filter(pk=first.pk).update(
            created_at=timezone.now() - timedelta(hours=25)
        )
        second, created = create_report(
            reporter=reporter, content_object=post, reason_code="spam"
        )
        assert created is True
        assert second.pk != first.pk

    def test_different_reporter_creates_new_report(self, category):
        reporter_one = _make_user("reporter_one")
        reporter_two = _make_user("reporter_two")
        author = _make_user("author")
        _, post = _make_thread(author, category)
        first, created_first = create_report(
            reporter=reporter_one, content_object=post, reason_code="spam"
        )
        second, created_second = create_report(
            reporter=reporter_two, content_object=post, reason_code="spam"
        )
        assert created_first is True
        assert created_second is True
        assert first.pk != second.pk

    def test_rate_limit_rejects_excess_reports(self, category, settings):
        reporter = _make_user("reporter")
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        targets = [
            Post.objects.create(thread=thread, author=author, content=f"<p>{i}</p>")
            for i in range(3)
        ]
        settings.MODERATION_REPORT_RATE_LIMIT = 2
        settings.MODERATION_REPORT_RATE_WINDOW = 60
        create_report(reporter=reporter, content_object=targets[0], reason_code="spam")
        create_report(reporter=reporter, content_object=targets[1], reason_code="spam")
        with pytest.raises(ReportRateLimitExceeded) as exc_info:
            create_report(
                reporter=reporter, content_object=targets[2], reason_code="spam"
            )
        assert exc_info.value.retry_after >= 1
        assert Report.objects.count() == 2

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"reason_code": "not-a-reason"},
            {"reason_code": "spam", "details": 123},
        ],
    )
    def test_validates_input(self, category, kwargs):
        reporter = _make_user("reporter")
        author = _make_user("author")
        _, post = _make_thread(author, category)
        with pytest.raises(ValueError):
            create_report(reporter=reporter, content_object=post, **kwargs)

    def test_rejects_unsaved_reporter_or_target(self, category):
        reporter = _make_user("reporter")
        author = _make_user("author")
        _, post = _make_thread(author, category)
        with pytest.raises(ValueError):
            create_report(
                reporter=User(username="unsaved"),
                content_object=post,
                reason_code="spam",
            )
        with pytest.raises(ValueError):
            create_report(
                reporter=reporter,
                content_object=Post(
                    content="<p>unsaved</p>", thread_id=1, author=author
                ),
                reason_code="spam",
            )


@pytest.mark.django_db
class TestRecordAction:
    def test_records_action_and_logs(self, category, caplog):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        report = _make_report(author, thread)
        with caplog.at_level(logging.INFO, logger="moderation.services"):
            action = record_action(
                report=report,
                actor=actor,
                action_type="hide",
                notes="  policy breach  ",
                target_content_type=ContentType.objects.get_for_model(Thread),
                object_id=thread.pk,
                target_user=author,
                reason_code="harassment",
                before_state={"is_hidden": False},
                after_state={"is_hidden": True},
            )
        assert action.report == report
        assert action.actor == actor
        assert action.target_content_type == ContentType.objects.get_for_model(Thread)
        assert action.object_id == thread.pk
        assert action.target_user == author
        assert action.action_type == "hide"
        assert action.source == "admin"
        assert action.reason_code == "harassment"
        assert action.notes == "policy breach"
        assert action.before_state == {"is_hidden": False}
        assert action.after_state == {"is_hidden": True}
        assert any(
            record.getMessage() == "moderation.action.recorded"
            and getattr(record, "action_id", None) == action.pk
            and getattr(record, "actor_id", None) == actor.pk
            for record in caplog.records
        )

    @pytest.mark.parametrize("action_type", ["hide", "limit", "ban", "warn"])
    @pytest.mark.parametrize("notes", ["", "   "])
    def test_destructive_actions_require_notes(self, category, action_type, notes):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        report = _make_report(author, thread)
        with pytest.raises(ValueError):
            record_action(
                report=report,
                actor=actor,
                action_type=action_type,
                notes=notes,
            )

    @pytest.mark.parametrize("action_type", ["unhide", "unban", "dismiss_report"])
    def test_non_destructive_actions_allow_blank_notes(self, category, action_type):
        actor = _make_user("staff", is_staff=True)
        action = record_action(
            report=None,
            actor=actor,
            action_type=action_type,
            notes="",
        )
        assert action.notes == ""
        assert action.action_type == action_type

    def test_validates_action_type_and_source(self):
        actor = _make_user("staff", is_staff=True)
        with pytest.raises(ValueError):
            record_action(
                report=None,
                actor=actor,
                action_type="explode",
                notes="note",
            )
        with pytest.raises(ValueError):
            record_action(
                report=None,
                actor=actor,
                action_type="hide",
                notes="note",
                source="robot",
            )

    def test_admin_source_requires_actor_but_system_allows_none(self):
        with pytest.raises(ValueError):
            record_action(
                report=None,
                actor=None,
                action_type="hide",
                notes="note",
                source="admin",
            )
        action = record_action(
            report=None,
            actor=None,
            action_type="hide",
            notes="auto",
            source="system",
        )
        assert action.actor is None
        assert action.source == "system"

    def test_validates_target_pair_and_states(self):
        actor = _make_user("staff", is_staff=True)
        content_type = ContentType.objects.get_for_model(Thread)
        with pytest.raises(ValueError):
            record_action(
                report=None,
                actor=actor,
                action_type="hide",
                notes="note",
                target_content_type=content_type,
            )
        with pytest.raises(ValueError):
            record_action(
                report=None,
                actor=actor,
                action_type="hide",
                notes="note",
                object_id=1,
            )
        with pytest.raises(ValueError):
            record_action(
                report=None,
                actor=actor,
                action_type="hide",
                notes="note",
                before_state=["not", "a", "dict"],  # type: ignore[arg-type]
            )


@pytest.mark.django_db
class TestApplyModerationAction:
    def test_hide_thread_updates_content_report_and_audit(self, category):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        report = _make_report(author, thread)
        action = apply_moderation_action(
            report=report,
            actor=actor,
            action_type="hide",
            notes="Hateful content",
            reason_code="hate",
        )
        thread.refresh_from_db()
        report.refresh_from_db()
        action.refresh_from_db()
        assert thread.is_hidden is True
        assert thread.hidden_at is not None
        assert thread.hidden_by == actor
        assert report.status == Report.Status.ACTIONED
        assert report.resolved_at is not None
        assert report.resolved_by == actor
        assert action.action_type == "hide"
        assert action.report_id == report.pk
        assert action.target_content_type == ContentType.objects.get_for_model(Thread)
        assert action.object_id == thread.pk
        assert action.actor == actor
        assert action.reason_code == "hate"
        assert action.before_state["is_hidden"] is False
        assert action.after_state["is_hidden"] is True
        assert action.before_state["report_status"] == "open"
        assert action.after_state["report_status"] == "actioned"

    def test_hide_post_via_report_target(self, category):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        _, post = _make_thread(author, category)
        report = _make_report(author, post)
        action = apply_moderation_action(
            report=report,
            actor=actor,
            action_type="hide",
            notes="Spam post",
        )
        post.refresh_from_db()
        assert post.is_hidden is True
        assert post.hidden_by == actor
        assert action.target_content_type == ContentType.objects.get_for_model(Post)
        assert action.object_id == post.pk
        assert action.target_user == author

    def test_unhide_restores_visibility_fields(self, category):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        thread.is_hidden = True
        thread.hidden_at = timezone.now()
        thread.hidden_by = actor
        thread.save(update_fields=["is_hidden", "hidden_at", "hidden_by"])
        report = _make_report(author, thread, reason_code="other")
        action = apply_moderation_action(
            report=report,
            actor=actor,
            action_type="unhide",
            notes="Appeal accepted",
        )
        thread.refresh_from_db()
        assert thread.is_hidden is False
        assert thread.hidden_at is None
        assert thread.hidden_by is None
        assert action.before_state["is_hidden"] is True
        assert action.after_state["is_hidden"] is False

    def test_hide_allows_explicit_target_without_report(self, category):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        _, post = _make_thread(author, category)
        action = apply_moderation_action(
            report=None,
            actor=actor,
            action_type="hide",
            notes="Proactive hide",
            target_content_type=ContentType.objects.get_for_model(Post),
            object_id=post.pk,
        )
        post.refresh_from_db()
        assert post.is_hidden is True
        assert action.report is None
        assert action.object_id == post.pk
        assert action.target_user == author

    def test_warn_increments_warning_count_on_content_author(self, category):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        _, post = _make_thread(author, category)
        report = _make_report(author, post)
        action = apply_moderation_action(
            report=report,
            actor=actor,
            action_type="warn",
            notes="First warning",
        )
        state = UserSafetyState.objects.get(user=author)
        assert state.warning_count == 1
        assert state.last_flagged_at is not None
        assert state.is_limited is False
        assert state.is_banned is False
        assert action.target_user == author
        assert action.before_state["warning_count"] == 0
        assert action.after_state["warning_count"] == 1
        report.refresh_from_db()
        assert report.status == Report.Status.ACTIONED

    def test_limit_sets_limit_state_and_expiry(self, category):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        _, post = _make_thread(author, category)
        report = _make_report(author, post)
        until = timezone.now() + timedelta(days=3)
        apply_moderation_action(
            report=report,
            actor=actor,
            action_type="limit",
            notes="Cooling off period",
            limited_until=until,
        )
        state = UserSafetyState.objects.get(user=author)
        assert state.is_limited is True
        assert state.limited_until == until
        assert state.last_flagged_at is not None

    def test_limit_rejects_naive_limited_until(self, category):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        _, post = _make_thread(author, category)
        report = _make_report(author, post)
        with pytest.raises(ValueError):
            apply_moderation_action(
                report=report,
                actor=actor,
                action_type="limit",
                notes="Cooling off period",
                limited_until=datetime(2030, 1, 1, 12, 0),
            )
        assert not UserSafetyState.objects.filter(user=author).exists()
        assert not ModerationAction.objects.exists()

    def test_ban_and_unban_are_staff_only(self, category):
        actor = _make_user("staff", is_staff=True)
        non_staff = _make_user("member")
        author = _make_user("author")
        _, post = _make_thread(author, category)
        report = _make_report(author, post)
        with pytest.raises(PermissionDenied):
            apply_moderation_action(
                report=report,
                actor=non_staff,
                action_type="ban",
                notes="Not allowed",
            )
        assert not UserSafetyState.objects.filter(user=author).exists()
        assert not ModerationAction.objects.exists()

        apply_moderation_action(
            report=report,
            actor=actor,
            action_type="ban",
            notes="Repeated abuse",
        )
        state = UserSafetyState.objects.get(user=author)
        assert state.is_banned is True
        assert state.last_flagged_at is not None

        report_two = _make_report(author, post, reason_code="other")
        with pytest.raises(PermissionDenied):
            apply_moderation_action(
                report=report_two,
                actor=non_staff,
                action_type="unban",
                notes="",
            )
        state.refresh_from_db()
        assert state.is_banned is True

        apply_moderation_action(
            report=report_two,
            actor=actor,
            action_type="unban",
            notes="",
        )
        state.refresh_from_db()
        assert state.is_banned is False

    def test_dismiss_report_requires_report_and_marks_dismissed(self, category):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        report = _make_report(author, thread, reason_code="other")
        with pytest.raises(ValueError):
            apply_moderation_action(
                report=None,
                actor=actor,
                action_type="dismiss_report",
                notes="No report",
            )
        action = apply_moderation_action(
            report=report,
            actor=actor,
            action_type="dismiss_report",
            notes="No violation",
        )
        report.refresh_from_db()
        thread.refresh_from_db()
        assert report.status == Report.Status.DISMISSED
        assert report.resolved_at is not None
        assert report.resolved_by == actor
        assert thread.is_hidden is False
        assert action.action_type == "dismiss_report"
        assert action.before_state["report_status"] == "open"
        assert action.after_state["report_status"] == "dismissed"

    @pytest.mark.parametrize("action_type", ["hide", "warn", "limit", "ban"])
    def test_destructive_actions_require_notes_without_side_effects(
        self, category, action_type
    ):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        _, post = _make_thread(author, category)
        report = _make_report(author, post)
        with pytest.raises(ValueError):
            apply_moderation_action(
                report=report,
                actor=actor,
                action_type=action_type,
                notes="   ",
            )
        post.refresh_from_db()
        report.refresh_from_db()
        assert post.is_hidden is False
        assert report.status == Report.Status.OPEN
        assert not UserSafetyState.objects.filter(user=author).exists()
        assert not ModerationAction.objects.exists()

    def test_hide_requires_supported_existing_target(self, category):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        report = _make_report(author, category)
        with pytest.raises(ValueError):
            apply_moderation_action(
                report=report,
                actor=actor,
                action_type="hide",
                notes="Unsupported target",
            )
        assert not ModerationAction.objects.exists()
        report.refresh_from_db()
        assert report.status == Report.Status.OPEN

        with pytest.raises(ValueError):
            apply_moderation_action(
                report=None,
                actor=actor,
                action_type="hide",
                notes="Missing target",
            )
        assert not ModerationAction.objects.exists()

    def test_rolls_back_content_and_report_when_audit_write_fails(self, category):
        actor = _make_user("staff", is_staff=True)
        author = _make_user("author")
        thread, _ = _make_thread(author, category)
        report = _make_report(author, thread)
        with (
            patch(
                "moderation.services.record_action",
                side_effect=RuntimeError("audit unavailable"),
            ),
            pytest.raises(RuntimeError),
        ):
            apply_moderation_action(
                report=report,
                actor=actor,
                action_type="hide",
                notes="Policy breach",
            )
        thread.refresh_from_db()
        report.refresh_from_db()
        assert thread.is_hidden is False
        assert report.status == Report.Status.OPEN
        assert report.resolved_at is None
        assert not ModerationAction.objects.exists()


@pytest.mark.django_db
class TestHiddenContentEnforcement:
    def test_hidden_thread_detail_404_for_member_and_200_for_staff(
        self, category, patched_redis
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        thread, _ = _make_thread(author, category, title="Hidden thread")
        Thread.objects.filter(pk=thread.pk).update(is_hidden=True)
        thread.refresh_from_db()
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        member_response = _client_for(viewer).get(url)
        assert member_response.status_code == 404
        assert b"Hidden thread" not in member_response.content
        staff_response = _client_for(staff).get(url)
        assert staff_response.status_code == 200
        assert b"Hidden thread" in staff_response.content
        assert _can_view_thread(viewer, thread) is False
        assert _can_view_thread(staff, thread) is True

    def test_hidden_thread_excluded_from_listing_for_members_only(
        self, category, patched_redis
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        thread, _ = _make_thread(author, category, title="Hidden thread")
        visible_thread, _ = _make_thread(author, category, title="Visible thread")
        Thread.objects.filter(pk=thread.pk).update(is_hidden=True)
        listing_url = reverse("forum_detail", args=[category.slug])
        member_listing = _client_for(viewer).get(listing_url)
        member_threads = list(member_listing.context["threads"])
        assert thread not in member_threads
        assert visible_thread in member_threads
        assert "Hidden thread" not in member_listing.content.decode()
        staff_listing = _client_for(staff).get(listing_url)
        assert thread in list(staff_listing.context["threads"])

    def test_hidden_post_excluded_from_thread_detail_for_members_only(
        self, category, patched_redis
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        thread, op = _make_thread(author, category)
        hidden_reply = Post.objects.create(
            thread=thread, author=author, content="<p>Hidden reply secretword</p>"
        )
        Post.objects.filter(pk=hidden_reply.pk).update(is_hidden=True)
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        member_response = _client_for(viewer).get(url)
        assert member_response.status_code == 200
        assert member_response.context["op"].pk == op.pk
        assert list(member_response.context["replies"]) == []
        assert member_response.context["reply_count"] == 0
        assert "Hidden reply secretword" not in member_response.content.decode()
        staff_response = _client_for(staff).get(url)
        assert [reply.pk for reply in staff_response.context["replies"]] == [
            hidden_reply.pk
        ]
        assert staff_response.context["reply_count"] == 1
        assert "Hidden reply secretword" in staff_response.content.decode()

    def test_member_reply_to_hidden_thread_is_404(self, category, patched_redis):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread, _ = _make_thread(author, category)
        Thread.objects.filter(pk=thread.pk).update(is_hidden=True)
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        before = Post.objects.filter(thread=thread).count()
        response = _client_for(viewer).post(url, {"content": "<p>Sneaky</p>"})
        assert response.status_code == 404
        assert Post.objects.filter(thread=thread).count() == before

    def test_hidden_thread_and_post_not_searchable_for_members(
        self, category, patched_redis
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        thread, post = _make_thread(author, category, title="Hidden threadword")
        hidden_post = Post.objects.create(
            thread=thread, author=author, content="<p>needlephrase</p>"
        )
        Thread.objects.filter(pk=thread.pk).update(is_hidden=True)
        Post.objects.filter(pk=hidden_post.pk).update(is_hidden=True)

        assert search(viewer, "threadword", "threads").total_count == 0
        assert search(staff, "threadword", "threads").total_count == 1
        assert search(viewer, "needlephrase", "posts").total_count == 0
        assert search(staff, "needlephrase", "posts").total_count == 1
        # A visible thread's hidden post is also excluded from post search.
        visible_thread, _ = _make_thread(author, category, title="Visible thread")
        hidden_visible_post = Post.objects.create(
            thread=visible_thread, author=author, content="<p>needlephrase</p>"
        )
        Post.objects.filter(pk=hidden_visible_post.pk).update(is_hidden=True)
        assert search(viewer, "needlephrase", "posts").total_count == 0
        assert search(staff, "needlephrase", "posts").total_count == 2

    def test_hidden_threads_excluded_from_explore_and_activity_for_members(
        self, category, patched_redis
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        thread, _ = _make_thread(author, category, title="Hidden thread")
        Thread.objects.filter(pk=thread.pk).update(is_hidden=True)

        member_sections = explore_sections(viewer)
        member_recent = next(
            section for section in member_sections if section.key == "recent_threads"
        )
        assert member_recent.items == []
        assert forum_categories_for_list(viewer)[0].topic_count == 0

        staff_sections = explore_sections(staff)
        staff_recent = next(
            section for section in staff_sections if section.key == "recent_threads"
        )
        assert [item.object_id for item in staff_recent.items] == [thread.pk]
        assert forum_categories_for_list(staff)[0].topic_count == 1

    def test_hidden_targets_blocked_in_notifications_for_members_only(
        self, category, patched_redis
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        thread, _ = _make_thread(author, category)
        hidden_post = Post.objects.create(
            thread=thread, author=author, content="<p>Hidden</p>"
        )
        Thread.objects.filter(pk=thread.pk).update(is_hidden=True)
        Post.objects.filter(pk=hidden_post.pk).update(is_hidden=True)
        thread_notification = Notification.objects.create(
            recipient=viewer,
            verb=Notification.Verb.MODERATION_ACTION,
            content_type=ContentType.objects.get_for_model(Thread),
            object_id=thread.pk,
        )
        post_notification = Notification.objects.create(
            recipient=viewer,
            verb=Notification.Verb.MODERATION_ACTION,
            content_type=ContentType.objects.get_for_model(Post),
            object_id=hidden_post.pk,
        )
        assert target_is_accessible(thread_notification, viewer) is False
        assert target_is_accessible(post_notification, viewer) is False
        context = NotificationAccessContext.for_notifications(
            [thread_notification, post_notification], viewer
        )
        assert (
            target_is_accessible(thread_notification, viewer, context=context) is False
        )
        assert target_is_accessible(thread_notification, staff) is True
        assert target_is_accessible(post_notification, staff) is True

    def test_hidden_content_cannot_be_liked_by_members(self, category, patched_redis):
        author = _make_user("author")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        _, post = _make_thread(author, category)
        Post.objects.filter(pk=post.pk).update(is_hidden=True)
        content_type = ContentType.objects.get_for_model(Post)
        url = reverse("toggle_like", args=[content_type.pk, post.pk])
        assert _client_for(viewer).post(url).status_code == 404
        assert _client_for(staff).post(url).status_code == 200

    def test_apply_hide_enforces_visibility_end_to_end(self, category, patched_redis):
        author = _make_user("author")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        thread, _ = _make_thread(author, category, title="Reported thread")
        report = _make_report(viewer, thread)
        apply_moderation_action(
            report=report,
            actor=staff,
            action_type="hide",
            notes="Removed after review",
        )
        url = reverse("thread_detail", args=[category.slug, thread.pk])
        assert _client_for(viewer).get(url).status_code == 404
        assert _client_for(staff).get(url).status_code == 200
