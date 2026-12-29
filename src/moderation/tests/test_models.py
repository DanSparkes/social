"""Model defaults, relations, and choice values for moderation."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from forum.models import ForumCategory, Post, Thread
from moderation.models import (
    ContentSafetyAssessment,
    ModerationAction,
    Report,
    UserSafetyState,
)

User = get_user_model()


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


@pytest.fixture
def category(db) -> ForumCategory:
    return ForumCategory.objects.create(
        name="Technology", slug="technology", description="Tech talk"
    )


@pytest.fixture
def thread(db, category) -> Thread:
    author = _make_user("author")
    return Thread.objects.create(
        title="Test thread",
        author=author,
        content_type=ContentType.objects.get_for_model(ForumCategory),
        object_id=category.pk,
    )


@pytest.mark.django_db
class TestReportModel:
    def test_defaults_and_relations(self, category):
        reporter = _make_user("reporter")
        post = Post.objects.create(
            thread=Thread.objects.create(
                title="T",
                author=reporter,
                content_type=ContentType.objects.get_for_model(ForumCategory),
                object_id=category.pk,
            ),
            author=reporter,
            content="<p>Hello</p>",
        )
        report = Report.objects.create(
            reporter=reporter,
            content_type=ContentType.objects.get_for_model(Post),
            object_id=post.pk,
            reason_code=Report.ReasonCode.SPAM,
            details="  spammy  ",
        )
        assert report.status == Report.Status.OPEN
        assert report.severity == Report.Severity.LOW
        assert report.resolved_at is None
        assert report.resolved_by is None
        assert report.created_at is not None
        assert report.updated_at is not None
        assert report.content_object == post
        assert report.reporter == reporter
        assert reporter.moderation_reports_filed.get(pk=report.pk) == report
        assert (
            str(report)
            == f"Report {report.pk}: spam on {report.content_type_id}:{post.pk}"
        )
        assert "reporter@example.com" not in str(report)

    def test_choice_values(self):
        assert [c.value for c in Report.ReasonCode] == [
            "spam",
            "harassment",
            "hate",
            "sexual",
            "violence",
            "other",
        ]
        assert [c.value for c in Report.Status] == [
            "open",
            "triaged",
            "actioned",
            "dismissed",
        ]
        assert [c.value for c in Report.Severity] == [
            "low",
            "medium",
            "high",
            "critical",
        ]


@pytest.mark.django_db
class TestModerationActionModel:
    def test_defaults(self, thread):
        actor = _make_user("actor")
        action = ModerationAction.objects.create(
            actor=actor,
            action_type=ModerationAction.ActionType.HIDE,
            target_content_type=ContentType.objects.get_for_model(Thread),
            object_id=thread.pk,
        )
        assert action.report is None
        assert action.target_user is None
        assert action.source == ModerationAction.Source.ADMIN
        assert action.reason_code == ""
        assert action.notes == ""
        assert action.before_state == {}
        assert action.after_state == {}
        assert action.created_at is not None
        assert action.target_object == thread
        assert str(action).startswith(f"ModerationAction {action.pk}: hide")

    def test_choice_values(self):
        assert [c.value for c in ModerationAction.ActionType] == [
            "hide",
            "unhide",
            "warn",
            "limit",
            "ban",
            "unban",
            "dismiss_report",
        ]
        assert [c.value for c in ModerationAction.Source] == [
            "ai",
            "admin",
            "system",
        ]


@pytest.mark.django_db
class TestContentSafetyAssessmentModel:
    def test_defaults(self, thread):
        assessment = ContentSafetyAssessment.objects.create(
            content_type=ContentType.objects.get_for_model(Thread),
            object_id=thread.pk,
            provider="stub",
        )
        assert assessment.decision == ContentSafetyAssessment.Decision.ALLOW
        assert assessment.labels == {}
        assert assessment.raw_response == {}
        assert assessment.toxicity_score is None
        assert assessment.sentiment_score is None
        assert assessment.spam_score is None
        assert assessment.sentiment_label == ""
        assert assessment.created_at is not None
        assert assessment.content_object == thread

    def test_choice_values(self):
        assert [c.value for c in ContentSafetyAssessment.Decision] == [
            "allow",
            "flag",
            "hold",
            "reject",
        ]


@pytest.mark.django_db
class TestUserSafetyStateModel:
    def test_defaults_and_one_to_one(self):
        user = _make_user("target")
        state = UserSafetyState.objects.create(user=user)
        assert state.is_limited is False
        assert state.limited_until is None
        assert state.warning_count == 0
        assert state.last_flagged_at is None
        assert state.is_banned is False
        assert user.safety_state == state
        assert str(state) == f"UserSafetyState: user {user.pk}"
        assert "target@example.com" not in str(state)
