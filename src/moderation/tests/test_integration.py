"""End-to-end integration and security regression tests for ticket 010 moderation."""

from __future__ import annotations

import importlib
from unittest.mock import patch

import pytest
from dashboard.models import Notification
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client
from django.urls import resolve, reverse
from forum.models import ForumCategory, Post, Thread
from forum.search import search
from forum.tests.test_forum import FakeRedis
from moderation.models import ModerationAction, Report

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


def _detail_url(report: Report) -> str:
    return reverse("moderation_report_detail", args=[report.pk])


def _action_url(report: Report) -> str:
    return reverse("moderation_report_action", args=[report.pk])


@pytest.mark.django_db
class TestFullReportLifecycle:
    def test_report_hide_visibility_unhide_audit_and_notification(
        self, category, patched_redis
    ):
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        thread, _op = _make_thread(author, category, title="Reported thread title")
        target_post = Post.objects.create(
            thread=thread,
            author=author,
            content="<p>Hidden target secretphrase</p>",
        )
        reporter_client = _client_for(reporter)

        submit = reporter_client.post(
            reverse("report_content"),
            _post_payload(
                target_post,
                content_type="forum.post",
                reason_code="harassment",
                details="  bad behavior  ",
            ),
        )
        assert submit.status_code == 200
        submit_body = submit.content.decode()
        assert "report has been submitted for review" in submit_body
        assert 'data-report-outcome="created"' in submit_body

        report = Report.objects.get()
        assert report.reporter_id == reporter.pk
        assert report.content_type == ContentType.objects.get_for_model(Post)
        assert report.object_id == target_post.pk
        assert report.reason_code == Report.ReasonCode.HARASSMENT
        assert report.details == "bad behavior"
        assert report.status == Report.Status.OPEN
        assert report.resolved_at is None
        assert report.resolved_by is None

        staff_client = _client_for(staff)
        detail_url = _detail_url(report)
        action_url = _action_url(report)

        queue_response = staff_client.get(reverse("moderation_report_queue"))
        assert queue_response.status_code == 200
        queue_body = queue_response.content.decode()
        assert f"#{report.pk}" in queue_body
        assert "Reported thread title" in queue_body
        assert "Hidden target secretphrase" in queue_body

        detail_response = staff_client.get(detail_url)
        assert detail_response.status_code == 200
        detail_body = detail_response.content.decode()
        assert f"Report #{report.pk}" in detail_body
        assert "bad behavior" in detail_body
        assert "Hidden target secretphrase" in detail_body
        assert reporter.username in detail_body
        detail_context = detail_response.context["detail"]
        assert detail_context.target_kind == "post"
        assert detail_context.target_title == "Reported thread title"
        assert detail_context.target_is_hidden is False

        hide_response = staff_client.post(
            action_url,
            {"action_type": "hide", "notes": "Removing policy breach"},
            follow=True,
        )
        assert hide_response.status_code == 200
        assert hide_response.redirect_chain == [(detail_url, 302)]
        assert (
            f"Applied hide content to report #{report.pk}."
            in hide_response.content.decode()
        )

        report.refresh_from_db()
        target_post.refresh_from_db()
        assert report.status == Report.Status.ACTIONED
        assert report.resolved_at is not None
        assert report.resolved_by_id == staff.pk
        assert target_post.is_hidden is True
        assert target_post.hidden_at is not None
        assert target_post.hidden_by_id == staff.pk

        hide_action = ModerationAction.objects.get(
            report=report, action_type=ModerationAction.ActionType.HIDE.value
        )
        assert hide_action.actor_id == staff.pk
        assert hide_action.notes == "Removing policy breach"
        assert hide_action.reason_code == "harassment"
        assert hide_action.target_content_type == ContentType.objects.get_for_model(
            Post
        )
        assert hide_action.object_id == target_post.pk
        assert hide_action.target_user_id == author.pk
        assert hide_action.before_state["is_hidden"] is False
        assert hide_action.before_state["hidden_at"] is None
        assert hide_action.before_state["hidden_by_id"] is None
        assert hide_action.before_state["report_status"] == "open"
        assert hide_action.after_state["is_hidden"] is True
        assert hide_action.after_state["hidden_at"] is not None
        assert hide_action.after_state["hidden_by_id"] == staff.pk
        assert hide_action.after_state["report_status"] == "actioned"

        reporter_notifications = list(
            Notification.objects.filter(
                recipient=reporter,
                verb=Notification.Verb.MODERATION_ACTION,
            )
        )
        hide_notification = next(
            item
            for item in reporter_notifications
            if item.data["action_id"] == hide_action.pk
        )
        assert hide_notification.content_type_id is None
        assert hide_notification.object_id is None
        assert hide_notification.actor_id == staff.pk
        assert hide_notification.data == {
            "action_id": hide_action.pk,
            "action_type": "hide",
            "report_id": report.pk,
        }
        assert "Removing policy breach" not in str(hide_notification.data)

        author_notification = Notification.objects.get(
            recipient=author,
            verb=Notification.Verb.MODERATION_ACTION,
        )
        assert author_notification.actor_id is None
        assert author_notification.data == {
            "action_id": hide_action.pk,
            "action_type": "hide",
        }
        assert "Removing policy breach" not in str(author_notification.data)
        assert reporter.username not in str(author_notification.data)

        after_hide_detail = staff_client.get(detail_url)
        assert after_hide_detail.context["detail"].target_is_hidden is True
        assert (
            after_hide_detail.context["detail"].target_hidden_by_username
            == staff.username
        )

        thread_url = reverse("thread_detail", args=[category.slug, thread.pk])
        forum_url = reverse("forum_detail", args=[category.slug])
        forum_list_url = reverse("forums")

        member_thread = reporter_client.get(thread_url)
        assert member_thread.status_code == 200
        member_thread_body = member_thread.content.decode()
        assert "Hidden target secretphrase" not in member_thread_body
        assert "Original post body" in member_thread_body
        assert [post.pk for post in member_thread.context["replies"]] == []
        assert (
            "Hidden target secretphrase"
            not in reporter_client.get(forum_url).content.decode()
        )
        assert (
            "Hidden target secretphrase"
            not in reporter_client.get(forum_list_url).content.decode()
        )
        assert search(reporter, "secretphrase", "posts").total_count == 0

        staff_thread = staff_client.get(thread_url)
        assert staff_thread.status_code == 200
        assert "Hidden target secretphrase" in staff_thread.content.decode()
        assert [post.pk for post in staff_thread.context["replies"]] == [target_post.pk]
        assert search(staff, "secretphrase", "posts").total_count == 1

        unhide_response = staff_client.post(
            action_url,
            {"action_type": "unhide", "notes": ""},
            follow=True,
        )
        assert unhide_response.status_code == 200
        assert unhide_response.redirect_chain == [(detail_url, 302)]
        report.refresh_from_db()
        target_post.refresh_from_db()
        assert report.status == Report.Status.ACTIONED
        assert target_post.is_hidden is False
        assert target_post.hidden_at is None
        assert target_post.hidden_by_id is None

        unhide_action = ModerationAction.objects.get(
            report=report, action_type=ModerationAction.ActionType.UNHIDE.value
        )
        assert unhide_action.actor_id == staff.pk
        assert unhide_action.before_state["is_hidden"] is True
        assert unhide_action.before_state["report_status"] == "actioned"
        assert unhide_action.after_state["is_hidden"] is False
        assert unhide_action.after_state["report_status"] == "actioned"

        restored_thread = reporter_client.get(thread_url)
        assert restored_thread.status_code == 200
        assert "Hidden target secretphrase" in restored_thread.content.decode()
        assert [post.pk for post in restored_thread.context["replies"]] == [
            target_post.pk
        ]
        assert search(reporter, "secretphrase", "posts").total_count == 1

        reporter_notifications = list(
            Notification.objects.filter(
                recipient=reporter,
                verb=Notification.Verb.MODERATION_ACTION,
            )
        )
        assert {
            notification.data["action_id"] for notification in reporter_notifications
        } == {hide_action.pk, unhide_action.pk}

    def test_hidden_thread_removed_from_listing_for_members_only(
        self, category, patched_redis
    ):
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        thread, _ = _make_thread(author, category, title="Hidden thread secretphrase")
        reporter_client = _client_for(reporter)

        submit = reporter_client.post(
            reverse("report_content"),
            _post_payload(thread, content_type="forum.thread", reason_code="spam"),
        )
        assert submit.status_code == 200
        report = Report.objects.get()

        staff_client = _client_for(staff)
        hide_response = staff_client.post(
            _action_url(report),
            {"action_type": "hide", "notes": "Hidden thread policy breach"},
        )
        assert hide_response.status_code == 302
        thread.refresh_from_db()
        assert thread.is_hidden is True

        listing_url = reverse("forum_detail", args=[category.slug])
        member_listing = reporter_client.get(listing_url)
        assert member_listing.status_code == 200
        assert thread not in list(member_listing.context["threads"])
        assert "Hidden thread secretphrase" not in member_listing.content.decode()
        assert (
            "Hidden thread secretphrase"
            not in reporter_client.get(reverse("forums")).content.decode()
        )
        assert search(reporter, "secretphrase", "threads").total_count == 0

        staff_listing = staff_client.get(listing_url)
        assert staff_listing.status_code == 200
        assert thread in list(staff_listing.context["threads"])
        assert "Hidden thread secretphrase" in staff_listing.content.decode()
        assert search(staff, "secretphrase", "threads").total_count == 1


@pytest.mark.django_db
class TestDismissLifecycle:
    def test_dismiss_marks_report_dismissed_without_hiding_content(
        self, category, patched_redis
    ):
        author = _make_user("author")
        reporter = _make_user("reporter")
        staff = _make_user("staff", is_staff=True)
        thread, post = _make_thread(author, category)
        reporter_client = _client_for(reporter)

        submit = reporter_client.post(
            reverse("report_content"),
            _post_payload(post, reason_code="other", details="not a problem"),
        )
        assert submit.status_code == 200
        report = Report.objects.get()
        assert report.status == Report.Status.OPEN

        staff_client = _client_for(staff)
        response = staff_client.post(
            _action_url(report),
            {"action_type": "dismiss", "notes": "No policy violation"},
            follow=True,
        )
        assert response.status_code == 200
        assert response.redirect_chain == [(_detail_url(report), 302)]
        assert (
            f"Applied dismiss report to report #{report.pk}."
            in response.content.decode()
        )

        report.refresh_from_db()
        post.refresh_from_db()
        assert report.status == Report.Status.DISMISSED
        assert report.resolved_at is not None
        assert report.resolved_by_id == staff.pk
        assert post.is_hidden is False
        assert post.hidden_at is None
        assert post.hidden_by_id is None

        action = ModerationAction.objects.get(report=report)
        assert action.action_type == ModerationAction.ActionType.DISMISS_REPORT.value
        assert action.actor_id == staff.pk
        assert action.notes == "No policy violation"
        assert action.before_state == {"report_status": "open"}
        assert action.after_state == {"report_status": "dismissed"}
        assert not ModerationAction.objects.filter(
            action_type__in=[
                ModerationAction.ActionType.HIDE.value,
                ModerationAction.ActionType.UNHIDE.value,
            ]
        ).exists()

        thread_response = reporter_client.get(
            reverse("thread_detail", args=[category.slug, thread.pk])
        )
        assert thread_response.status_code == 200
        assert "Original post body" in thread_response.content.decode()


@pytest.mark.django_db
class TestDedupAndRateLimit:
    def test_duplicate_submission_and_rate_limit_with_retry_after(
        self, category, settings
    ):
        author = _make_user("author")
        reporter = _make_user("reporter")
        thread, first_post = _make_thread(author, category)
        second_post = Post.objects.create(
            thread=thread, author=author, content="<p>Second target</p>"
        )
        settings.MODERATION_REPORT_RATE_LIMIT = 1
        settings.MODERATION_REPORT_RATE_WINDOW = 60
        client = _client_for(reporter)
        url = reverse("report_content")

        first = client.post(url, _post_payload(first_post, reason_code="spam"))
        assert first.status_code == 200
        assert 'data-report-outcome="created"' in first.content.decode()
        assert Report.objects.count() == 1
        report_id = Report.objects.get().pk

        duplicate = client.post(
            url, _post_payload(first_post, reason_code="harassment")
        )
        assert duplicate.status_code == 200
        duplicate_body = duplicate.content.decode()
        assert 'data-report-outcome="duplicate"' in duplicate_body
        assert "already reported this content recently" in duplicate_body
        assert "no new report was created" in duplicate_body
        assert duplicate_body != first.content.decode()
        assert list(Report.objects.values_list("pk", flat=True)) == [report_id]

        limited = client.post(url, _post_payload(second_post))
        assert limited.status_code == 429
        retry_after = int(limited["Retry-After"])
        assert 1 <= retry_after <= 60
        assert "Too many reports submitted" in limited.content.decode()
        assert set(Report.objects.values_list("pk", flat=True)) == {report_id}


@pytest.mark.django_db
class TestAccessControl:
    def _make_secret_report(self, category):
        author = _make_user("author")
        reporter = _make_user("secret-reporter")
        member = _make_user("member")
        staff = _make_user("staff", is_staff=True)
        _thread, post = _make_thread(author, category)
        report = Report.objects.create(
            reporter=reporter,
            content_type=ContentType.objects.get_for_model(Post),
            object_id=post.pk,
            reason_code=Report.ReasonCode.SPAM,
            details="secret report detail",
        )
        return reporter, member, staff, post, report

    @pytest.mark.parametrize(
        "endpoint",
        [
            "moderation_dashboard",
            "moderation_report_queue",
            "moderation_report_detail",
            "moderation_report_action",
            "admin_report",
        ],
    )
    @pytest.mark.parametrize("actor", ["anonymous", "non_staff"])
    def test_protected_views_reject_unprivileged_actors(
        self, category, endpoint, actor
    ):
        _reporter, member, _staff, post, report = self._make_secret_report(category)
        urls = {
            "moderation_dashboard": (reverse("moderation_dashboard"), "get"),
            "moderation_report_queue": (reverse("moderation_report_queue"), "get"),
            "moderation_report_detail": (_detail_url(report), "get"),
            "moderation_report_action": (_action_url(report), "post"),
            "admin_report": (reverse("admin:moderation_report_changelist"), "get"),
        }
        url, method = urls[endpoint]
        if endpoint == "admin_report":
            assert url == "/admin/moderation/report/"
        client = Client() if actor == "anonymous" else _client_for(member)
        response = getattr(client, method)(url)

        assert response.status_code in {302, 403}
        if response.status_code == 302:
            assert "/login" in response["Location"]
        body = response.content.decode()
        assert "secret-reporter" not in body
        assert "secret report detail" not in body

        report.refresh_from_db()
        post.refresh_from_db()
        assert report.status == Report.Status.OPEN
        assert report.resolved_at is None
        assert post.is_hidden is False
        assert not ModerationAction.objects.exists()

    def test_staff_can_access_moderation_pages_and_readonly_admin(self, category):
        _reporter, _member, staff, _post, report = self._make_secret_report(category)
        staff_client = _client_for(staff)

        assert staff_client.get(reverse("moderation_dashboard")).status_code == 200
        assert staff_client.get(reverse("moderation_report_queue")).status_code == 200
        assert staff_client.get(_detail_url(report)).status_code == 200
        admin_response = staff_client.get(reverse("admin:moderation_report_changelist"))
        assert admin_response.status_code == 200
        assert "secret-reporter" in admin_response.content.decode()

    def test_staff_action_requires_post_and_csrf(self, category):
        _reporter, _member, staff, _post, report = self._make_secret_report(category)
        action_url = _action_url(report)
        detail_url = _detail_url(report)
        staff_client = _client_for(staff)

        get_response = staff_client.get(action_url)
        assert get_response.status_code == 405
        assert not ModerationAction.objects.exists()

        csrf_client = _client_for(staff, enforce_csrf=True)
        no_csrf = csrf_client.post(action_url, {"action_type": "dismiss"})
        assert no_csrf.status_code == 403
        report.refresh_from_db()
        assert report.status == Report.Status.OPEN
        assert not ModerationAction.objects.exists()

        detail = csrf_client.get(detail_url)
        assert detail.status_code == 200
        token = csrf_client.cookies["csrftoken"].value
        allowed = csrf_client.post(
            action_url,
            {"action_type": "dismiss", "csrfmiddlewaretoken": token},
        )
        assert allowed.status_code == 302
        report.refresh_from_db()
        assert report.status == Report.Status.DISMISSED
        assert ModerationAction.objects.filter(
            action_type=ModerationAction.ActionType.DISMISS_REPORT.value
        ).exists()


@pytest.mark.django_db
class TestReportConfirmationPrivacy:
    def test_created_and_duplicate_confirmations_are_distinct(self, category):
        author = _make_user("author")
        reporter = _make_user("reporter")
        _thread, post = _make_thread(author, category)
        client = _client_for(reporter)
        url = reverse("report_content")

        created = client.post(url, _post_payload(post, reason_code="spam"))
        created_body = created.content.decode()
        assert created.status_code == 200
        assert "report has been submitted for review" in created_body
        assert 'data-report-outcome="created"' in created_body

        duplicate = client.post(url, _post_payload(post, reason_code="spam"))
        duplicate_body = duplicate.content.decode()
        assert duplicate.status_code == 200
        assert "already reported this content recently" in duplicate_body
        assert "no new report was created" in duplicate_body
        assert 'data-report-outcome="duplicate"' in duplicate_body
        assert "has been submitted for review" not in duplicate_body
        assert Report.objects.count() == 1

    def test_report_responses_do_not_leak_staff_notes_or_audit_data(self, category):
        author = _make_user("author")
        first_reporter = _make_user("first-reporter")
        other_reporter = _make_user("other-reporter")
        staff = _make_user("staff-person", is_staff=True)
        _thread, post = _make_thread(author, category)
        _thread_two, second_target = _make_thread(
            author, category, title="Second thread"
        )

        first_report = Report.objects.create(
            reporter=first_reporter,
            content_type=ContentType.objects.get_for_model(Post),
            object_id=post.pk,
            reason_code=Report.ReasonCode.HARASSMENT,
            details="secret first reporter detail",
        )
        ModerationAction.objects.create(
            report=first_report,
            actor=staff,
            action_type=ModerationAction.ActionType.HIDE.value,
            notes="SECRET-STAFF-NOTE-XYZ",
            target_content_type=ContentType.objects.get_for_model(Post),
            object_id=post.pk,
            target_user=author,
        )

        staff_detail = _client_for(staff).get(_detail_url(first_report))
        assert "SECRET-STAFF-NOTE-XYZ" in staff_detail.content.decode()

        client = _client_for(other_reporter)
        url = reverse("report_content")
        confirmed = client.post(url, _post_payload(second_target, reason_code="spam"))
        assert confirmed.status_code == 200
        confirmed_body = confirmed.content.decode()

        invalid = client.post(
            url,
            {
                "content_type": "forum.post",
                "object_id": second_target.pk,
                "reason_code": "",
                "details": "",
            },
        )
        assert invalid.status_code == 400
        invalid_body = invalid.content.decode()
        assert 'name="reason_code"' in invalid_body

        leaked_values = (
            "SECRET-STAFF-NOTE-XYZ",
            "secret first reporter detail",
            first_reporter.username,
            staff.username,
            f"Report #{first_report.pk}",
            "Applied hide content",
        )
        for needle in leaked_values:
            assert needle not in confirmed_body
            assert needle not in invalid_body


@pytest.mark.django_db
class TestReportValidationAndHiddenTargets:
    @pytest.mark.parametrize("target_kind", ["post", "thread"])
    def test_hidden_content_not_reportable_by_member_but_staff_can_report(
        self, category, target_kind
    ):
        author = _make_user("author")
        member = _make_user("member")
        staff = _make_user("staff", is_staff=True)
        thread, post = _make_thread(author, category)
        if target_kind == "post":
            target: object = post
            Post.objects.filter(pk=post.pk).update(is_hidden=True)
        else:
            target = thread
            Thread.objects.filter(pk=thread.pk).update(is_hidden=True)
        payload = _post_payload(target, content_type=f"forum.{target_kind}")

        denied = _client_for(member).post(reverse("report_content"), payload)
        assert denied.status_code == 404
        assert not Report.objects.exists()

        allowed = _client_for(staff).post(reverse("report_content"), payload)
        assert allowed.status_code == 200
        report = Report.objects.get()
        assert report.reporter_id == staff.pk
        assert report.content_type == ContentType.objects.get_for_model(target)
        assert report.object_id == target.pk  # type: ignore[attr-defined]

    def test_post_in_hidden_thread_not_reportable_by_member(self, category):
        author = _make_user("author")
        member = _make_user("member")
        thread, post = _make_thread(author, category)
        Thread.objects.filter(pk=thread.pk).update(is_hidden=True)

        response = _client_for(member).post(
            reverse("report_content"), _post_payload(post)
        )
        assert response.status_code == 404
        assert not Report.objects.exists()

    def test_self_report_denied(self, category):
        author = _make_user("author")
        _thread, post = _make_thread(author, category)

        response = _client_for(author).post(
            reverse("report_content"), _post_payload(post)
        )
        assert response.status_code == 403
        assert "cannot report this content" in response.content.decode()
        assert not Report.objects.exists()

    @pytest.mark.parametrize(
        "override",
        [
            {"content_type": "auth.user"},
            {"content_type": "forum.category"},
            {"content_type": "bogus.thing"},
            {"object_id": 0},
            {"object_id": -3},
            {"object_id": "abc"},
            {"object_id": ""},
            {"reason_code": "not-a-reason"},
            {"reason_code": ""},
        ],
    )
    def test_invalid_report_payload_rejected(self, category, override):
        author = _make_user("author")
        member = _make_user("member")
        _thread, post = _make_thread(author, category)
        payload = _post_payload(post)
        payload.update(override)

        response = _client_for(member).post(reverse("report_content"), payload)
        assert response.status_code == 400
        assert not Report.objects.exists()

    def test_missing_target_returns_404_without_creating_report(self, category):
        author = _make_user("author")
        member = _make_user("member")
        _make_thread(author, category)
        payload = {
            "content_type": "forum.post",
            "object_id": 987654,
            "reason_code": "spam",
            "details": "",
        }

        response = _client_for(member).post(reverse("report_content"), payload)
        assert response.status_code == 404
        assert not Report.objects.exists()


@pytest.mark.django_db
class TestReportFormIntegration:
    def test_forum_post_card_renders_report_form_only_for_reportable_content(
        self, category, patched_redis
    ):
        author = _make_user("author")
        viewer = _make_user("viewer")
        thread, post = _make_thread(author, category)
        url = reverse("thread_detail", args=[category.slug, thread.pk])

        viewer_response = _client_for(viewer).get(url)
        assert viewer_response.status_code == 200
        viewer_body = viewer_response.content.decode()
        assert 'hx-post="/moderation/report/"' in viewer_body
        assert f"report-form-{post.pk}" in viewer_body
        assert 'name="content_type" value="forum.post"' in viewer_body
        assert f'name="object_id" value="{post.pk}"' in viewer_body

        author_response = _client_for(author).get(url)
        assert author_response.status_code == 200
        author_body = author_response.content.decode()
        assert 'hx-post="/moderation/report/"' not in author_body
        assert f"report-form-{post.pk}" not in author_body


@pytest.mark.django_db
class TestModerationUrlLoading:
    def test_moderation_urls_reverse_and_resolve(self):
        expected = {
            "report_content": ("/moderation/report/", {}),
            "moderation_dashboard": ("/moderation/", {}),
            "moderation_report_queue": ("/moderation/reports/", {}),
            "moderation_report_detail": ("/moderation/reports/7/", {"args": [7]}),
            "moderation_report_action": (
                "/moderation/reports/7/action/",
                {"args": [7]},
            ),
        }
        for name, (path, kwargs) in expected.items():
            assert reverse(name, **kwargs) == path
            assert resolve(path).url_name == name
        assert (
            reverse("admin:moderation_report_changelist") == "/admin/moderation/report/"
        )

    def test_moderation_modules_import_without_circular_imports(self):
        module_names = [
            "moderation.models",
            "moderation.services",
            "moderation.intake_views",
            "moderation.forms",
            "moderation.staff_views",
            "moderation.queries",
            "moderation.admin",
            "moderation.notifications",
            "moderation.urls",
        ]
        for module_name in module_names:
            assert importlib.import_module(module_name) is not None

    def test_lazy_report_content_route_loads_intake_view(self, category):
        anonymous_response = Client().get(reverse("report_content"))
        assert anonymous_response.status_code == 302
        assert "/login" in anonymous_response["Location"]

        member = _make_user("member")
        member_response = _client_for(member).get(reverse("report_content"))
        assert member_response.status_code == 405
