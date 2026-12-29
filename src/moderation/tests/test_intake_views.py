"""Tests for the user-facing moderation report intake endpoint."""

from __future__ import annotations

import logging

import pytest
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from forum.models import ForumCategory, Post, Thread
from identity.models import UserPrivacySettings
from moderation.models import Report

User = get_user_model()


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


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


def _report_url() -> str:
    return reverse("report_content")


def _post_payload(
    target: object,
    *,
    content_type: str | None = None,
    reason_code: str = "harassment",
    details: str = "",
) -> dict[str, object]:
    if content_type is None:
        content_type = f"{target._meta.app_label}.{target._meta.model_name}"  # type: ignore[attr-defined]
    return {
        "content_type": content_type,
        "object_id": target.pk,  # type: ignore[attr-defined]
        "reason_code": reason_code,
        "details": details,
    }


@pytest.mark.django_db
class TestReportSubmission:
    @pytest.mark.parametrize("target_kind", ["post", "thread", "user"])
    def test_valid_report_creates_report_and_confirms(
        self, category, target_kind, caplog
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread, post = _make_thread(author, category)
        targets = {
            "post": post,
            "thread": thread,
            "user": _make_user("target-user"),
        }
        target = targets[target_kind]
        content_type = f"{target._meta.app_label}.{target._meta.model_name}"  # type: ignore[attr-defined]

        with caplog.at_level(logging.INFO, logger="moderation.intake_views"):
            response = _client_for(viewer).post(
                _report_url(),
                _post_payload(target, reason_code="harassment", details="  rude  "),
                HTTP_HX_REQUEST="true",
            )

        assert response.status_code == 200
        body = response.content.decode()
        assert "report has been submitted for review" in body
        assert 'data-report-outcome="created"' in body
        report = Report.objects.get()
        assert report.reporter_id == viewer.pk
        assert report.content_type == ContentType.objects.get_for_model(target)
        assert report.object_id == target.pk
        assert report.reason_code == "harassment"
        assert report.details == "rude"
        assert report.status == Report.Status.OPEN
        record = next(
            item
            for item in caplog.records
            if item.getMessage() == "moderation.report.submitted"
        )
        assert record.reporter_id == viewer.pk
        assert record.report_id == report.pk
        assert record.content_type == content_type
        assert record.content_type_id == report.content_type_id
        assert record.object_id == target.pk
        assert record.deduplicated is False

    def test_dedup_returns_duplicate_confirmation_without_new_row(
        self, category, caplog
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _, post = _make_thread(author, category)
        client = _client_for(viewer)

        first = client.post(
            _report_url(),
            _post_payload(post, reason_code="spam"),
            HTTP_HX_REQUEST="true",
        )
        assert first.status_code == 200
        assert 'data-report-outcome="created"' in first.content.decode()
        assert Report.objects.count() == 1

        with caplog.at_level(logging.INFO, logger="moderation.intake_views"):
            second = client.post(
                _report_url(),
                _post_payload(post, reason_code="spam"),
                HTTP_HX_REQUEST="true",
            )

        assert second.status_code == 200
        body = second.content.decode()
        assert "already reported this content recently" in body
        assert "no new report was created" in body
        assert 'data-report-outcome="duplicate"' in body
        assert body != first.content.decode()
        assert Report.objects.count() == 1
        records = [
            item
            for item in caplog.records
            if item.getMessage() == "moderation.report.submitted"
        ]
        assert records[-1].deduplicated is True

    def test_rate_limit_returns_429_with_retry_after(self, category, settings):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread, _first_post = _make_thread(author, category)
        first_target = Post.objects.create(
            thread=thread, author=author, content="<p>First</p>"
        )
        second_target = Post.objects.create(
            thread=thread, author=author, content="<p>Second</p>"
        )
        settings.MODERATION_REPORT_RATE_LIMIT = 1
        settings.MODERATION_REPORT_RATE_WINDOW = 60
        client = _client_for(viewer)

        first = client.post(_report_url(), _post_payload(first_target))
        assert first.status_code == 200
        assert Report.objects.count() == 1

        limited = client.post(_report_url(), _post_payload(second_target))

        assert limited.status_code == 429
        assert int(limited["Retry-After"]) >= 1
        assert "Too many reports submitted" in limited.content.decode()
        assert Report.objects.count() == 1

    @pytest.mark.parametrize(
        "override",
        [
            {"content_type": "auth.user"},
            {"content_type": "forum.category"},
            {"content_type": "not-a-content-type"},
            {"object_id": 0},
            {"object_id": -5},
            {"object_id": "abc"},
            {"object_id": ""},
            {"reason_code": "not-a-reason"},
            {"reason_code": ""},
            {"details": "x" * 2001},
        ],
    )
    def test_invalid_input_rejected_with_400(self, category, override):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _, post = _make_thread(author, category)
        payload = _post_payload(post)
        payload.update(override)

        response = _client_for(viewer).post(_report_url(), payload)

        assert response.status_code == 400
        assert not Report.objects.exists()

    def test_missing_target_returns_404(self, category):
        viewer = _make_user("viewer")
        payload = {
            "content_type": "forum.post",
            "object_id": 999999,
            "reason_code": "spam",
            "details": "",
        }

        response = _client_for(viewer).post(_report_url(), payload)

        assert response.status_code == 404
        assert not Report.objects.exists()

    def test_self_report_denied_with_403(self, category):
        author = _make_user("author")
        _, post = _make_thread(author, category)

        response = _client_for(author).post(_report_url(), _post_payload(post))

        assert response.status_code == 403
        assert "cannot report this content" in response.content.decode()
        assert not Report.objects.exists()

    def test_staff_self_report_is_also_denied(self, category):
        staff = _make_user("staff", is_staff=True)
        _, post = _make_thread(staff, category)

        response = _client_for(staff).post(_report_url(), _post_payload(post))

        assert response.status_code == 403
        assert not Report.objects.exists()

    def test_anonymous_redirected_to_login(self, category):
        author = _make_user("author")
        _, post = _make_thread(author, category)

        response = Client().post(_report_url(), _post_payload(post))

        assert response.status_code == 302
        assert "/login" in response["Location"]
        assert not Report.objects.exists()

    def test_get_rejected_for_authenticated_user(self, category):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _, post = _make_thread(author, category)

        response = _client_for(viewer).get(_report_url())

        assert response.status_code == 405
        assert not Report.objects.exists()

    def test_rejects_authenticated_blocked_viewer(self, category):
        from graph.models import Block

        author = _make_user("author")
        viewer = _make_user("viewer")
        _, post = _make_thread(author, category)
        Block.objects.create(blocker=author, blocked=viewer)

        response = _client_for(viewer).post(_report_url(), _post_payload(post))

        assert response.status_code == 403
        assert not Report.objects.exists()


@pytest.mark.django_db
class TestReportCsrf:
    def test_csrf_enforced(self, category):
        author = _make_user("author")
        viewer = _make_user("viewer")
        _, post = _make_thread(author, category)
        client = _client_for(viewer, enforce_csrf=True)
        payload = _post_payload(post)

        denied = client.post(_report_url(), payload)

        assert denied.status_code == 403
        assert not Report.objects.exists()

        client.get(reverse("forums"))
        token = client.cookies["csrftoken"].value
        allowed = client.post(_report_url(), {**payload, "csrfmiddlewaretoken": token})

        assert allowed.status_code == 200
        assert Report.objects.count() == 1


@pytest.mark.django_db
class TestHiddenTargets:
    def test_hidden_post_not_reportable_by_member_but_reportable_by_staff(
        self, category
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        _, post = _make_thread(author, category)
        Post.objects.filter(pk=post.pk).update(is_hidden=True)

        denied = _client_for(viewer).post(_report_url(), _post_payload(post))

        assert denied.status_code == 404
        assert not Report.objects.exists()

        allowed = _client_for(staff).post(_report_url(), _post_payload(post))
        assert allowed.status_code == 200
        assert Report.objects.count() == 1

    def test_post_in_hidden_thread_not_reportable_by_member(self, category):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread, post = _make_thread(author, category)
        Thread.objects.filter(pk=thread.pk).update(is_hidden=True)

        response = _client_for(viewer).post(_report_url(), _post_payload(post))

        assert response.status_code == 404
        assert not Report.objects.exists()

    def test_hidden_thread_not_reportable_by_member_but_reportable_by_staff(
        self, category
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        thread, _ = _make_thread(author, category)
        Thread.objects.filter(pk=thread.pk).update(is_hidden=True)

        denied = _client_for(viewer).post(_report_url(), _post_payload(thread))

        assert denied.status_code == 404
        assert not Report.objects.exists()

        allowed = _client_for(staff).post(_report_url(), _post_payload(thread))
        assert allowed.status_code == 200
        assert Report.objects.count() == 1

    def test_private_profile_not_reportable_by_member_but_reportable_by_staff(
        self, category
    ):
        target = _make_user("private-target")
        viewer = _make_user("viewer")
        staff = _make_user("staff", is_staff=True)
        privacy, _ = UserPrivacySettings.objects.get_or_create(user=target)
        privacy.profile_visibility = UserPrivacySettings.Visibility.PRIVATE
        privacy.save(update_fields=["profile_visibility"])

        denied = _client_for(viewer).post(
            _report_url(), _post_payload(target, content_type="identity.user")
        )

        assert denied.status_code == 404
        assert not Report.objects.exists()

        allowed = _client_for(staff).post(
            _report_url(), _post_payload(target, content_type="identity.user")
        )
        assert allowed.status_code == 200
        assert Report.objects.count() == 1


@pytest.mark.django_db
class TestReportConfirmationPrivacy:
    def test_response_and_logs_do_not_leak_other_reporters_or_details(
        self, category, caplog
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        secret_reporter = _make_user("secret-reporter-xyz")
        staff = _make_user("staff-secret-xyz", is_staff=True)
        _, post = _make_thread(author, category)
        secret_report = Report.objects.create(
            reporter=secret_reporter,
            content_type=ContentType.objects.get_for_model(Post),
            object_id=post.pk,
            reason_code="spam",
            details="secret-report-note-xyz",
        )

        with caplog.at_level(logging.INFO, logger="moderation.intake_views"):
            response = _client_for(viewer).post(
                _report_url(), _post_payload(post, details="viewer note")
            )

        assert response.status_code == 200
        body = response.content.decode()
        assert secret_reporter.username not in body
        assert "secret-report-note-xyz" not in body
        assert staff.username not in body
        assert f"Report #{secret_report.pk}" not in body
        assert "moderation.report.submitted" in [r.getMessage() for r in caplog.records]
        for record in caplog.records:
            assert "secret-report-note-xyz" not in record.getMessage()
            assert "viewer note" not in record.getMessage()
            extra_values = [
                str(value)
                for key, value in record.__dict__.items()
                if key.startswith("content_type") or key in {"reporter_id", "report_id"}
            ]
            assert secret_reporter.username not in extra_values
            assert staff.username not in extra_values
        assert Report.objects.count() == 2
