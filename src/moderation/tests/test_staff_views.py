"""Tests for staff moderation dashboard, queue, detail, and action views."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from forum.models import ForumCategory, Post, Thread
from moderation import queries
from moderation.models import (
    ContentSafetyAssessment,
    ModerationAction,
    Report,
    UserSafetyState,
)

User = get_user_model()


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


def _client_for(user: User, *, enforce_csrf: bool = False) -> Client:
    client = Client(enforce_csrf_checks=enforce_csrf)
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
    post = Post.objects.create(
        thread=thread, author=author, content="<p>Original post body</p>"
    )
    return thread, post


def _make_report(
    reporter: User | None,
    target: object,
    *,
    reason_code: str = "spam",
    severity: str = "low",
    status: str = Report.Status.OPEN,
    details: str = "",
    created_at: object | None = None,
) -> Report:
    report = Report.objects.create(
        reporter=reporter,
        content_type=ContentType.objects.get_for_model(target),
        object_id=target.pk,
        reason_code=reason_code,
        severity=severity,
        status=status,
        details=details,
    )
    if created_at is not None:
        Report.objects.filter(pk=report.pk).update(created_at=created_at)
        report.refresh_from_db()
    return report


def _make_assessment(
    target: object,
    *,
    decision: str = "flag",
    toxicity_score: float | None = 0.8,
    spam_score: float | None = 0.1,
    sentiment_label: str = "negative",
    labels: dict[str, object] | None = None,
    provider: str = "test-provider",
    created_at: object | None = None,
) -> ContentSafetyAssessment:
    assessment = ContentSafetyAssessment.objects.create(
        content_type=ContentType.objects.get_for_model(target),
        object_id=target.pk,
        provider=provider,
        toxicity_score=toxicity_score,
        spam_score=spam_score,
        sentiment_label=sentiment_label,
        labels=labels or {},
        decision=decision,
    )
    if created_at is not None:
        ContentSafetyAssessment.objects.filter(pk=assessment.pk).update(
            created_at=created_at
        )
        assessment.refresh_from_db()
    return assessment


def _detail_url(report: Report) -> str:
    return reverse("moderation_report_detail", args=[report.pk])


def _action_url(report: Report) -> str:
    return reverse("moderation_report_action", args=[report.pk])


def _action_setup(
    category: ForumCategory,
) -> tuple[User, User, User, Thread, Post, Report]:
    author = _make_user("author")
    reporter = _make_user("reporter")
    staff = _make_user("staff", is_staff=True)
    thread, post = _make_thread(author, category)
    report = _make_report(reporter, post, reason_code="harassment")
    return author, reporter, staff, thread, post, report


@pytest.mark.django_db
class TestStaffAccessControl:
    @pytest.mark.parametrize(
        "url_name",
        ["moderation_dashboard", "moderation_report_queue"],
    )
    def test_anonymous_redirected_to_login(self, url_name):
        response = Client().get(reverse(url_name))
        assert response.status_code == 302
        assert "/login" in response["Location"]

    @pytest.mark.parametrize(
        "url_name",
        ["moderation_dashboard", "moderation_report_queue"],
    )
    def test_non_staff_forbidden_without_leaking_report_data(self, url_name, category):
        author = _make_user("author")
        reporter = _make_user("secret-reporter")
        member = _make_user("member")
        _, post = _make_thread(author, category)
        _make_report(reporter, post, details="secret report detail")
        response = _client_for(member).get(reverse(url_name))
        assert response.status_code == 403
        body = response.content.decode()
        assert "secret-reporter" not in body
        assert "secret report detail" not in body

    @pytest.mark.parametrize("flag", ["is_staff", "is_superuser"])
    def test_staff_and_superuser_allowed(self, flag, category):
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staffer", **{flag: True})
        _, post = _make_thread(author, category)
        _make_report(reporter, post)
        client = _client_for(staff)
        assert client.get(reverse("moderation_dashboard")).status_code == 200
        assert client.get(reverse("moderation_report_queue")).status_code == 200

    def test_detail_requires_staff_and_hides_reporter_identity(self, category):
        author = _make_user("author")
        reporter = _make_user("secret-reporter")
        member = _make_user("member")
        staff = _make_user("staff", is_staff=True)
        _, post = _make_thread(author, category)
        report = _make_report(reporter, post, details="secret report detail")
        url = _detail_url(report)

        anonymous = Client().get(url)
        assert anonymous.status_code == 302
        assert "/login" in anonymous["Location"]

        denied = _client_for(member).get(url)
        assert denied.status_code == 403
        body = denied.content.decode()
        assert "secret-reporter" not in body
        assert "secret report detail" not in body

        allowed = _client_for(staff).get(url)
        assert allowed.status_code == 200
        assert "secret report detail" in allowed.content.decode()

    def test_action_requires_staff(self, category):
        author, reporter, _staff, _thread, post, report = _action_setup(category)
        member = _make_user("member")
        url = _action_url(report)

        anonymous = Client().post(url, {"action_type": "dismiss"})
        assert anonymous.status_code == 302
        assert "/login" in anonymous["Location"]

        denied = _client_for(member).post(url, {"action_type": "dismiss"})
        assert denied.status_code == 403

        report.refresh_from_db()
        post.refresh_from_db()
        assert report.status == Report.Status.OPEN
        assert post.is_hidden is False
        assert not ModerationAction.objects.exists()


@pytest.mark.django_db
class TestModerationDashboard:
    def test_dashboard_counts_stale_reports_and_renders(self, category, caplog):
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        _, post = _make_thread(author, category, title="Thread title")
        old_report = _make_report(
            reporter,
            post,
            created_at=timezone.now() - timedelta(hours=72),
        )
        _make_report(reporter, post)
        _make_report(reporter, post, status=Report.Status.DISMISSED)

        with caplog.at_level(logging.INFO, logger="moderation.staff_views"):
            response = _client_for(staff).get(reverse("moderation_dashboard"))

        assert response.status_code == 200
        stats = response.context["stats"]
        assert stats.queue_size == 2
        assert stats.status_counts["open"] == 2
        assert stats.status_counts["dismissed"] == 1
        assert stats.stale_count == 1
        assert [row.report.pk for row in stats.stale_reports] == [old_report.pk]
        body = response.content.decode()
        assert "Moderation dashboard" in body
        assert "Report queue" in body
        assert f"#{old_report.pk}" in body
        assert reporter.username not in body
        assert any(
            record.getMessage() == "moderation.dashboard.viewed"
            and getattr(record, "actor_id", None) == staff.pk
            and getattr(record, "queue_size", None) == 2
            and getattr(record, "stale_count", None) == 1
            for record in caplog.records
        )

    def test_dashboard_metrics_compute_triage_resolution_and_action_counts(
        self, category
    ):
        now = timezone.now()
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        _, post = _make_thread(author, category)
        first = _make_report(reporter, post, created_at=now - timedelta(hours=10))
        second = _make_report(reporter, post, created_at=now - timedelta(hours=20))

        hide_action = ModerationAction.objects.create(
            report=first,
            actor=staff,
            action_type=ModerationAction.ActionType.HIDE.value,
            notes="hide",
            target_content_type=ContentType.objects.get_for_model(Post),
            object_id=post.pk,
            target_user=author,
        )
        ModerationAction.objects.filter(pk=hide_action.pk).update(
            created_at=now - timedelta(hours=8)
        )
        warn_action = ModerationAction.objects.create(
            report=second,
            actor=staff,
            action_type=ModerationAction.ActionType.WARN.value,
            notes="warn",
            target_user=author,
        )
        ModerationAction.objects.filter(pk=warn_action.pk).update(
            created_at=now - timedelta(hours=14)
        )
        Report.objects.filter(pk=first.pk).update(
            status=Report.Status.ACTIONED,
            resolved_at=now - timedelta(hours=6),
        )
        Report.objects.filter(pk=second.pk).update(
            status=Report.Status.ACTIONED,
            resolved_at=now - timedelta(hours=2),
        )

        stats = queries.dashboard_stats(now=now)

        assert stats.time_to_triage == timedelta(hours=4)
        assert stats.time_to_resolution == timedelta(hours=11)
        assert stats.time_to_triage_hours == 4.0
        assert stats.time_to_resolution_hours == 11.0
        assert stats.actions_by_type["hide"] == 1
        assert stats.actions_by_type["warn"] == 1
        assert stats.actions_by_type["ban"] == 0
        assert stats.total_actions == 2


@pytest.mark.django_db
class TestReportQueue:
    @pytest.mark.parametrize(
        ("params", "expected_keys"),
        [
            ({"status": "triaged"}, ("triaged",)),
            ({"reason": "spam"}, ("old",)),
            ({"severity": "low"}, ("recent",)),
            ({"age": "48h"}, ("old",)),
            ({"content_type": "forum.post"}, ("old",)),
            ({"content_type": "forum.thread"}, ("recent",)),
            ({"content_type": "identity.user"}, ("triaged",)),
            (
                {"status": "open", "reason": "harassment", "severity": "low"},
                ("recent",),
            ),
        ],
    )
    def test_queue_filters(self, category, params, expected_keys):
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        thread, post = _make_thread(author, category)
        profile = _make_user("profile-target")
        reports = {
            "old": _make_report(
                reporter,
                post,
                reason_code="spam",
                severity="high",
                created_at=timezone.now() - timedelta(hours=72),
            ),
            "recent": _make_report(
                reporter,
                thread,
                reason_code="harassment",
                severity="low",
            ),
            "triaged": _make_report(
                reporter,
                profile,
                reason_code="hate",
                severity="medium",
                status=Report.Status.TRIAGED,
            ),
        }
        response = _client_for(staff).get(reverse("moderation_report_queue"), params)
        assert response.status_code == 200
        assert {row.report.pk for row in response.context["rows"]} == {
            reports[key].pk for key in expected_keys
        }

    def test_unknown_filter_values_are_ignored(self, category):
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        _, post = _make_thread(author, category)
        first = _make_report(reporter, post)
        second = _make_report(reporter, post, reason_code="harassment")
        response = _client_for(staff).get(
            reverse("moderation_report_queue"),
            {
                "status": "bogus",
                "reason": "nope",
                "severity": "super",
                "age": "999d",
                "content_type": "bad.thing",
            },
        )
        assert response.status_code == 200
        assert {row.report.pk for row in response.context["rows"]} == {
            first.pk,
            second.pk,
        }

    def test_status_counts_include_every_status(self, category):
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        _, post = _make_thread(author, category)
        for status in Report.Status:
            _make_report(reporter, post, status=status.value)
        response = _client_for(staff).get(reverse("moderation_report_queue"))
        counts = {
            value: count for value, _label, count in response.context["status_rows"]
        }
        assert counts == {
            "open": 1,
            "triaged": 1,
            "actioned": 1,
            "dismissed": 1,
        }

    def test_queue_rows_aggregate_counts_safety_and_last_activity(self, category):
        author = _make_user("author")
        reporter_one = _make_user("reporter-one")
        reporter_two = _make_user("reporter-two-secret")
        staff = _make_user("staff", is_staff=True)
        _, post = _make_thread(author, category, title="Visible title")
        first = _make_report(reporter_one, post, details="secret report detail")
        _make_report(reporter_one, post)
        _make_report(reporter_two, post)
        _make_assessment(
            post,
            decision="allow",
            toxicity_score=0.2,
            labels={"abuse": 0.1},
            created_at=timezone.now() - timedelta(hours=2),
        )
        _make_assessment(
            post,
            decision="flag",
            toxicity_score=0.91,
            spam_score=0.42,
            sentiment_label="negative",
            labels={"abuse": 0.9, "spam": 0.4},
            created_at=timezone.now(),
        )
        action = ModerationAction.objects.create(
            report=first,
            actor=staff,
            action_type=ModerationAction.ActionType.HIDE.value,
            notes="hide",
            target_content_type=ContentType.objects.get_for_model(Post),
            object_id=post.pk,
            target_user=author,
        )

        response = _client_for(staff).get(reverse("moderation_report_queue"))

        assert response.status_code == 200
        rows = list(response.context["rows"])
        assert len(rows) == 3
        row = next(item for item in rows if item.report.pk == first.pk)
        assert row.target.kind == "post"
        assert row.target.kind_label == "Post"
        assert row.target.snippet == "Original post body"
        assert row.target.author_username == author.username
        assert row.target_report_count == 3
        assert row.target_reporter_count == 2
        assert row.latest_assessment is not None
        assert row.latest_assessment.decision == "flag"
        assert row.latest_assessment.toxicity_score == 0.91
        assert set(row.latest_assessment.flags) == {"abuse", "spam"}
        assert row.last_activity >= action.created_at
        body = response.content.decode()
        assert "Original post body" in body
        assert "2 reporters" in body
        assert "0.91" in body
        assert "FLAG" in body
        assert reporter_one.username not in body
        assert reporter_two.username not in body
        assert "secret report detail" not in body


@pytest.mark.django_db
class TestReportDetail:
    def test_detail_context_includes_content_history_and_safety(self, category, caplog):
        author = _make_user("author")
        reporter_one = _make_user("reporter-one")
        reporter_two = _make_user("reporter-two")
        staff = _make_user("staff", is_staff=True)
        thread, post = _make_thread(author, category, title="Thread context title")
        report = _make_report(
            reporter_one,
            post,
            reason_code="harassment",
            details="reported detail",
        )
        prior_target = _make_report(reporter_two, post, reason_code="spam")
        other_post = Post.objects.create(
            thread=thread, author=author, content="<p>Another post</p>"
        )
        prior_author = _make_report(reporter_two, other_post, reason_code="hate")
        assessment = _make_assessment(
            post,
            decision="flag",
            toxicity_score=0.77,
            labels={"abuse": 0.9},
        )
        prior_action = ModerationAction.objects.create(
            report=prior_target,
            actor=staff,
            action_type=ModerationAction.ActionType.WARN.value,
            notes="Prior warning",
            target_user=author,
        )
        UserSafetyState.objects.create(
            user=author,
            warning_count=2,
            is_limited=True,
            limited_until=timezone.now() + timedelta(days=1),
        )

        with caplog.at_level(logging.INFO, logger="moderation.staff_views"):
            response = _client_for(staff).get(_detail_url(report))

        assert response.status_code == 200
        detail = response.context["detail"]
        assert detail.target_exists is True
        assert detail.target_kind == "post"
        assert detail.target_title == "Thread context title"
        assert detail.target_body == "<p>Original post body</p>"
        assert detail.target_author_id == author.pk
        assert detail.target_author_username == author.username
        assert detail.target_is_hidden is False
        assert detail.latest_assessment is not None
        assert detail.latest_assessment.decision == "flag"
        assert detail.latest_assessment.toxicity_score == 0.77
        assert detail.assessments == [assessment]
        assert [item.pk for item in detail.prior_target_reports] == [prior_target.pk]
        assert {item.pk for item in detail.prior_author_reports} == {
            prior_target.pk,
            prior_author.pk,
        }
        assert prior_action in detail.prior_actions
        assert detail.user_safety_state is not None
        assert detail.user_safety_state.warning_count == 2
        body = response.content.decode()
        assert "Thread context title" in body
        assert "Original post body" in body
        assert reporter_two.username in body
        assert "Prior warning" in body
        assert any(
            record.getMessage() == "moderation.report.viewed"
            and getattr(record, "actor_id", None) == staff.pk
            and getattr(record, "report_id", None) == report.pk
            and getattr(record, "content_type_id", None) == report.content_type_id
            and getattr(record, "object_id", None) == post.pk
            for record in caplog.records
        )

    def test_detail_thread_target_includes_thread_posts(self, category):
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        thread, post = _make_thread(author, category, title="Thread target title")
        report = _make_report(reporter, thread, reason_code="spam")

        response = _client_for(staff).get(_detail_url(report))

        assert response.status_code == 200
        detail = response.context["detail"]
        assert detail.target_kind == "thread"
        assert detail.target_title == "Thread target title"
        assert [item.pk for item in detail.thread_posts] == [post.pk]
        body = response.content.decode()
        assert "Thread target title" in body
        assert "Original post body" in body

    def test_detail_sanitizes_reported_post_content(self, category):
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        _, post = _make_thread(author, category)
        post.content = (
            "<p>Hello <strong>world</strong></p>"
            "<script>alert(1)</script>"
            "<img src=x onerror=alert(1)>"
        )
        post.save(update_fields=["content"])
        report = _make_report(reporter, post, reason_code="harassment")

        response = _client_for(staff).get(_detail_url(report))

        assert response.status_code == 200
        body = response.content.decode()
        assert "<p>Hello <strong>world</strong></p>" in body
        assert "alert(1)" not in body
        assert "onerror" not in body

    def test_detail_sanitizes_thread_post_content(self, category):
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        thread, post = _make_thread(author, category, title="Thread title")
        post.content = (
            "<p>Thread <strong>safe</strong></p>"
            "<script>alert(1)</script>"
            "<img src=x onerror=alert(1)>"
        )
        post.save(update_fields=["content"])
        report = _make_report(reporter, thread, reason_code="spam")

        response = _client_for(staff).get(_detail_url(report))

        assert response.status_code == 200
        body = response.content.decode()
        assert "<p>Thread <strong>safe</strong></p>" in body
        assert "alert(1)" not in body
        assert "onerror" not in body

    def test_detail_profile_target_shows_bio(self, category):
        target = _make_user("target-user")
        target.bio = "Profile bio text"
        target.save(update_fields=["bio"])
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        report = _make_report(reporter, target, reason_code="other")

        response = _client_for(staff).get(_detail_url(report))

        assert response.status_code == 200
        detail = response.context["detail"]
        assert detail.target_kind == "user"
        assert detail.target_title == target.username
        assert detail.target_body == "Profile bio text"
        assert detail.target_is_hidden is None
        assert detail.target_author_id == target.pk
        assert "Profile bio text" in response.content.decode()

    def test_detail_handles_deleted_target(self, category):
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        _, post = _make_thread(author, category)
        report = _make_report(reporter, post)
        post.delete()

        response = _client_for(staff).get(_detail_url(report))

        assert response.status_code == 200
        detail = response.context["detail"]
        assert detail.target_exists is False
        assert detail.target_kind == "post"
        assert "no longer exists" in response.content.decode()

    def test_detail_404_for_unknown_report(self):
        staff = _make_user("staff", is_staff=True)
        response = _client_for(staff).get(
            reverse("moderation_report_detail", args=[999999])
        )
        assert response.status_code == 404


@pytest.mark.django_db
class TestModerationReportAction:
    def test_hide_action_updates_report_hides_post_and_records_audit(
        self, category, caplog
    ):
        author, _reporter, staff, _thread, post, report = _action_setup(category)
        with caplog.at_level(logging.INFO, logger="moderation.staff_views"):
            response = _client_for(staff).post(
                _action_url(report),
                {"action_type": "hide", "notes": "Removing policy breach"},
                follow=True,
            )

        assert response.status_code == 200
        assert response.redirect_chain == [(_detail_url(report), 302)]
        report.refresh_from_db()
        post.refresh_from_db()
        assert report.status == Report.Status.ACTIONED
        assert report.resolved_at is not None
        assert report.resolved_by_id == staff.pk
        assert post.is_hidden is True
        assert post.hidden_by_id == staff.pk
        assert post.hidden_at is not None
        action = ModerationAction.objects.get()
        assert action.report_id == report.pk
        assert action.action_type == ModerationAction.ActionType.HIDE.value
        assert action.actor_id == staff.pk
        assert action.notes == "Removing policy breach"
        assert action.reason_code == "harassment"
        assert action.target_content_type == ContentType.objects.get_for_model(Post)
        assert action.object_id == post.pk
        assert action.target_user_id == author.pk
        assert action.before_state["is_hidden"] is False
        assert action.after_state["is_hidden"] is True
        assert (
            f"Applied hide content to report #{report.pk}." in response.content.decode()
        )
        assert any(
            record.getMessage() == "moderation.report.action.applied"
            and getattr(record, "actor_id", None) == staff.pk
            and getattr(record, "report_id", None) == report.pk
            and getattr(record, "action_type", None) == "hide"
            for record in caplog.records
        )

    @pytest.mark.parametrize("action_type", ["dismiss", "dismiss_report"])
    def test_dismiss_marks_report_dismissed(self, category, action_type):
        _author, _reporter, staff, _thread, _post, report = _action_setup(category)
        response = _client_for(staff).post(
            _action_url(report), {"action_type": action_type, "notes": ""}
        )
        assert response.status_code == 302
        report.refresh_from_db()
        assert report.status == Report.Status.DISMISSED
        assert report.resolved_at is not None
        assert report.resolved_by_id == staff.pk
        action = ModerationAction.objects.get()
        assert action.action_type == ModerationAction.ActionType.DISMISS_REPORT.value
        assert action.actor_id == staff.pk

    def test_unhide_restores_visibility(self, category):
        _author, _reporter, staff, _thread, post, report = _action_setup(category)
        Post.objects.filter(pk=post.pk).update(
            is_hidden=True,
            hidden_at=timezone.now(),
            hidden_by=staff,
        )

        response = _client_for(staff).post(
            _action_url(report), {"action_type": "unhide", "notes": ""}
        )

        assert response.status_code == 302
        post.refresh_from_db()
        report.refresh_from_db()
        assert post.is_hidden is False
        assert post.hidden_at is None
        assert post.hidden_by_id is None
        assert report.status == Report.Status.ACTIONED
        assert ModerationAction.objects.filter(
            action_type=ModerationAction.ActionType.UNHIDE.value
        ).exists()

    def test_warn_action_updates_user_safety_state(self, category):
        author, _reporter, staff, _thread, _post, report = _action_setup(category)
        response = _client_for(staff).post(
            _action_url(report), {"action_type": "warn", "notes": "First warning"}
        )
        assert response.status_code == 302
        state = UserSafetyState.objects.get(user=author)
        assert state.warning_count == 1
        assert state.last_flagged_at is not None
        action = ModerationAction.objects.get()
        assert action.action_type == ModerationAction.ActionType.WARN.value
        assert action.target_user_id == author.pk
        assert action.notes == "First warning"

    def test_limit_action_accepts_limited_until(self, category):
        author, _reporter, staff, _thread, _post, report = _action_setup(category)
        limited_until = (timezone.now() + timedelta(days=3)).replace(microsecond=0)
        response = _client_for(staff).post(
            _action_url(report),
            {
                "action_type": "limit",
                "notes": "Cooldown",
                "limited_until": limited_until.isoformat(),
            },
        )
        assert response.status_code == 302
        state = UserSafetyState.objects.get(user=author)
        assert state.is_limited is True
        assert state.limited_until == limited_until
        action = ModerationAction.objects.get()
        assert action.action_type == ModerationAction.ActionType.LIMIT.value
        assert action.target_user_id == author.pk

    def test_limit_action_interprets_naive_datetime_local(self, category):
        author, _reporter, staff, _thread, _post, report = _action_setup(category)
        naive = (timezone.now() + timedelta(days=1)).replace(
            microsecond=0, second=0, tzinfo=None
        )
        response = _client_for(staff).post(
            _action_url(report),
            {
                "action_type": "limit",
                "notes": "Cooldown",
                "limited_until": naive.strftime("%Y-%m-%dT%H:%M"),
            },
        )
        assert response.status_code == 302
        state = UserSafetyState.objects.get(user=author)
        assert state.limited_until == timezone.make_aware(
            naive, timezone.get_current_timezone()
        )

    def test_ban_and_unban_actions_toggle_ban_state(self, category):
        author, _reporter, staff, _thread, _post, report = _action_setup(category)
        client = _client_for(staff)
        ban_response = client.post(
            _action_url(report), {"action_type": "ban", "notes": "Repeat abuse"}
        )
        assert ban_response.status_code == 302
        state = UserSafetyState.objects.get(user=author)
        assert state.is_banned is True

        unban_response = client.post(
            _action_url(report), {"action_type": "unban", "notes": "Appeal accepted"}
        )
        assert unban_response.status_code == 302
        state.refresh_from_db()
        assert state.is_banned is False
        actions = list(
            ModerationAction.objects.order_by("created_at", "pk").values_list(
                "action_type", flat=True
            )
        )
        assert actions == ["ban", "unban"]

    def test_action_on_profile_report_bans_profile_owner(self, category):
        target = _make_user("target-user")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        report = _make_report(reporter, target, reason_code="other")
        response = _client_for(staff).post(
            _action_url(report),
            {"action_type": "ban", "notes": "Profile abuse"},
        )
        assert response.status_code == 302
        state = UserSafetyState.objects.get(user=target)
        assert state.is_banned is True

    @pytest.mark.parametrize("action_type", ["hide", "warn", "limit", "ban"])
    def test_destructive_actions_reject_blank_notes(self, category, action_type):
        _author, _reporter, staff, _thread, post, report = _action_setup(category)
        response = _client_for(staff).post(
            _action_url(report), {"action_type": action_type, "notes": "   "}
        )
        assert response.status_code == 400
        assert (
            "A note is required for destructive moderation actions."
            in response.content.decode()
        )
        report.refresh_from_db()
        post.refresh_from_db()
        assert report.status == Report.Status.OPEN
        assert report.resolved_at is None
        assert post.is_hidden is False
        assert not ModerationAction.objects.exists()
        assert not UserSafetyState.objects.exists()

    def test_destructive_action_rejects_missing_notes_field(self, category):
        _author, _reporter, staff, _thread, post, report = _action_setup(category)
        response = _client_for(staff).post(_action_url(report), {"action_type": "hide"})
        assert response.status_code == 400
        assert (
            "A note is required for destructive moderation actions."
            in response.content.decode()
        )
        report.refresh_from_db()
        post.refresh_from_db()
        assert report.status == Report.Status.OPEN
        assert post.is_hidden is False
        assert not ModerationAction.objects.exists()

    def test_invalid_action_type_rejected_without_side_effects(self, category):
        _author, _reporter, staff, _thread, post, report = _action_setup(category)
        response = _client_for(staff).post(
            _action_url(report), {"action_type": "explode", "notes": "x"}
        )
        assert response.status_code == 400
        assert "Invalid action type." in response.content.decode()
        report.refresh_from_db()
        post.refresh_from_db()
        assert report.status == Report.Status.OPEN
        assert post.is_hidden is False
        assert not ModerationAction.objects.exists()

    def test_invalid_limited_until_rejected(self, category):
        _author, _reporter, staff, _thread, _post, report = _action_setup(category)
        response = _client_for(staff).post(
            _action_url(report),
            {
                "action_type": "limit",
                "notes": "Cooldown",
                "limited_until": "not-a-timestamp",
            },
        )
        assert response.status_code == 400
        assert "Invalid limited_until timestamp." in response.content.decode()
        assert not UserSafetyState.objects.exists()
        assert not ModerationAction.objects.exists()

    def test_action_endpoint_rejects_get(self, category):
        _author, _reporter, staff, _thread, _post, report = _action_setup(category)
        response = _client_for(staff).get(_action_url(report))
        assert response.status_code == 405
        assert not ModerationAction.objects.exists()

    def test_action_requires_csrf_token(self, category):
        _author, _reporter, staff, _thread, _post, report = _action_setup(category)
        client = _client_for(staff, enforce_csrf=True)

        denied = client.post(_action_url(report), {"action_type": "dismiss"})
        assert denied.status_code == 403
        report.refresh_from_db()
        assert report.status == Report.Status.OPEN
        assert not ModerationAction.objects.exists()

        detail = client.get(_detail_url(report))
        assert detail.status_code == 200
        token = client.cookies["csrftoken"].value
        allowed = client.post(
            _action_url(report),
            {"action_type": "dismiss", "csrfmiddlewaretoken": token},
        )
        assert allowed.status_code == 302
        report.refresh_from_db()
        assert report.status == Report.Status.DISMISSED
        assert ModerationAction.objects.filter(
            action_type=ModerationAction.ActionType.DISMISS_REPORT.value
        ).exists()

    def test_action_404_for_unknown_report(self, category):
        staff = _make_user("staff", is_staff=True)
        response = _client_for(staff).post(
            reverse("moderation_report_action", args=[999999]),
            {"action_type": "dismiss"},
        )
        assert response.status_code == 404
