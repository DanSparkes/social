"""Tests for moderation outcome notifications."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from dashboard.models import Notification
from dashboard.notifications import (
    get_or_create_preference,
    notification_access,
    notification_url,
)
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db.models.signals import post_save
from forum.models import ForumCategory, Post, Thread
from moderation.models import ModerationAction, Report
from moderation.notifications import (
    handle_moderation_action_post_save,
    notify_report_outcome,
)
from moderation.services import apply_moderation_action

User = get_user_model()

pytestmark = pytest.mark.django_db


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


def _make_report(reporter: User | None, target: object) -> Report:
    return Report.objects.create(
        reporter=reporter,
        content_type=ContentType.objects.get_for_model(target.__class__),
        object_id=target.pk,
        reason_code=Report.ReasonCode.SPAM,
    )


@pytest.fixture
def category() -> ForumCategory:
    return ForumCategory.objects.create(
        name="Technology", slug="technology", description="Tech talk"
    )


@pytest.fixture
def author() -> User:
    return _make_user("author")


@pytest.fixture
def reporter() -> User:
    return _make_user("tipster")


@pytest.fixture
def staff() -> User:
    return _make_user("moderator", is_staff=True)


@pytest.fixture
def post(category, author) -> Post:
    thread = Thread.objects.create(
        title="Test thread",
        author=author,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )
    return Post.objects.create(
        thread=thread,
        author=author,
        content="<p>Original post body</p>",
    )


@pytest.fixture
def report(reporter, post) -> Report:
    return _make_report(reporter, post)


class TestModerationActionNotifications:
    def test_apply_action_notifies_reporter_with_safe_link(
        self,
        report,
        reporter,
        staff,
        caplog,
    ) -> None:
        with caplog.at_level(logging.INFO, logger="moderation.notifications"):
            action = apply_moderation_action(
                report=report,
                actor=staff,
                action_type="hide",
                notes="Removed after review",
            )

        notification = Notification.objects.get(
            recipient=reporter,
            verb=Notification.Verb.MODERATION_ACTION,
        )
        assert notification.actor_id == staff.pk
        assert notification.content_type_id is None
        assert notification.object_id is None
        assert notification.data == {
            "action_id": action.pk,
            "action_type": "hide",
            "report_id": report.pk,
        }
        assert "Removed after review" not in str(notification.data)
        accessible, url = notification_access(notification, reporter)
        assert accessible is True
        assert url == "/notifications/"
        assert notification_url(notification, reporter) == "/notifications/"

        records = [
            record
            for record in caplog.records
            if record.getMessage() == "moderation.notification.dispatched"
            and getattr(record, "recipient_id", None) == reporter.pk
        ]
        assert len(records) == 1
        assert getattr(records[0], "action_id", None) == action.pk
        assert getattr(records[0], "report_id", None) == report.pk
        rendered = "\n".join(str(vars(record)) for record in caplog.records)
        assert reporter.username not in rendered
        assert "Removed after review" not in rendered

    def test_reporter_in_app_preference_disabled_suppresses_notification(
        self,
        report,
        reporter,
        staff,
    ) -> None:
        preference = get_or_create_preference(reporter)
        preference.in_app_moderation_actions = False
        preference.save(update_fields=["in_app_moderation_actions"])

        apply_moderation_action(
            report=report,
            actor=staff,
            action_type="hide",
            notes="Removed after review",
        )

        assert not Notification.objects.filter(
            recipient=reporter,
            verb=Notification.Verb.MODERATION_ACTION,
        ).exists()

    def test_author_notification_omits_staff_notes_and_reporter_identity(
        self,
        report,
        reporter,
        post,
        staff,
    ) -> None:
        action = apply_moderation_action(
            report=report,
            actor=staff,
            action_type="hide",
            notes="SECRET staff note",
        )

        author_notification = Notification.objects.get(
            recipient=post.author,
            verb=Notification.Verb.MODERATION_ACTION,
        )
        assert author_notification.data == {
            "action_id": action.pk,
            "action_type": "hide",
        }
        assert author_notification.actor_id is None
        assert "SECRET staff note" not in str(author_notification.data)
        assert reporter.username not in str(author_notification.data)
        assert "report_id" not in author_notification.data

    def test_self_reporting_creates_single_notification(
        self,
        post,
        staff,
    ) -> None:
        report = _make_report(post.author, post)

        apply_moderation_action(
            report=report,
            actor=staff,
            action_type="hide",
            notes="Self report outcome",
        )

        notifications = Notification.objects.filter(
            recipient=post.author,
            verb=Notification.Verb.MODERATION_ACTION,
        )
        assert notifications.count() == 1

    def test_missing_reporter_is_skipped_and_author_still_notified(
        self,
        post,
        staff,
        caplog,
    ) -> None:
        report = Report.objects.create(
            reporter=None,
            content_type=ContentType.objects.get_for_model(Post),
            object_id=post.pk,
            reason_code=Report.ReasonCode.SPAM,
        )

        with caplog.at_level(logging.WARNING, logger="moderation.notifications"):
            action = apply_moderation_action(
                report=report,
                actor=staff,
                action_type="dismiss_report",
                notes="No reporter on file",
            )

        notifications = Notification.objects.filter(
            verb=Notification.Verb.MODERATION_ACTION
        )
        assert notifications.count() == 1
        assert notifications.first().recipient_id == post.author_id
        records = [
            record
            for record in caplog.records
            if record.getMessage() == "moderation.notification.reporter_missing"
        ]
        assert len(records) == 1
        assert getattr(records[0], "action_id", None) == action.pk
        assert getattr(records[0], "report_id", None) == report.pk

    def test_deleted_reporter_is_handled_gracefully(
        self,
        report,
        reporter,
        staff,
    ) -> None:
        reporter_id = reporter.pk
        reporter.delete()
        report.refresh_from_db()
        assert report.reporter_id is None

        action = apply_moderation_action(
            report=report,
            actor=staff,
            action_type="dismiss_report",
            notes="Reporter account deleted",
        )

        assert action.pk is not None
        assert not Notification.objects.filter(recipient_id=reporter_id).exists()

    def test_repeated_signal_does_not_create_duplicate(
        self,
        report,
        reporter,
        staff,
    ) -> None:
        action = apply_moderation_action(
            report=report,
            actor=staff,
            action_type="hide",
            notes="Removed after review",
        )
        filter_kwargs: dict[str, Any] = {
            "recipient": reporter,
            "verb": Notification.Verb.MODERATION_ACTION,
        }
        assert Notification.objects.filter(**filter_kwargs).count() == 1

        post_save.send(
            sender=ModerationAction,
            instance=action,
            created=True,
            raw=False,
            using="default",
        )
        handle_moderation_action_post_save(
            sender=ModerationAction,
            instance=action,
            created=True,
            raw=False,
        )
        assert notify_report_outcome(action) == 0
        assert Notification.objects.filter(**filter_kwargs).count() == 1

    def test_raw_fixture_signal_is_skipped(
        self,
        report,
        staff,
    ) -> None:
        action = ModerationAction.objects.create(
            report=None,
            actor=staff,
            action_type=ModerationAction.ActionType.HIDE,
            source=ModerationAction.Source.ADMIN,
            notes="fixture row",
        )
        action.report = report
        action.report_id = report.pk
        assert not Notification.objects.filter(
            verb=Notification.Verb.MODERATION_ACTION
        ).exists()

        post_save.send(
            sender=ModerationAction,
            instance=action,
            created=True,
            raw=True,
            using="default",
        )
        assert not Notification.objects.filter(
            verb=Notification.Verb.MODERATION_ACTION
        ).exists()

    def test_action_without_report_does_not_notify(
        self,
        staff,
    ) -> None:
        ModerationAction.objects.create(
            report=None,
            actor=staff,
            action_type=ModerationAction.ActionType.WARN,
            source=ModerationAction.Source.ADMIN,
            notes="Logged without a report",
        )
        assert not Notification.objects.filter(
            verb=Notification.Verb.MODERATION_ACTION
        ).exists()

    def test_notification_failure_is_logged_without_breaking_action(
        self,
        report,
        staff,
        monkeypatch,
        caplog,
    ) -> None:
        def _boom(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("notification backend down")

        monkeypatch.setattr("dashboard.notifications.notify", _boom)
        with caplog.at_level(logging.WARNING, logger="moderation.notifications"):
            action = apply_moderation_action(
                report=report,
                actor=staff,
                action_type="hide",
                notes="Removed after review",
            )

        report.refresh_from_db()
        assert action.pk is not None
        assert report.status == Report.Status.ACTIONED
        assert not Notification.objects.filter(
            verb=Notification.Verb.MODERATION_ACTION
        ).exists()
        records = [
            record
            for record in caplog.records
            if record.getMessage() == "moderation.notification.failed"
        ]
        assert len(records) == 2
        for record in records:
            assert getattr(record, "action_id", None) == action.pk
            assert getattr(record, "report_id", None) == report.pk
            assert getattr(record, "error_type", None) == "RuntimeError"
