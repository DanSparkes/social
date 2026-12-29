"""Django admin registration and read-only staff behavior for moderation."""

from __future__ import annotations

import pytest
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.test import Client, RequestFactory
from django.urls import reverse
from forum.models import ForumCategory, Post, Thread
from moderation.admin import (
    ContentSafetyAssessmentAdmin,
    ModerationActionAdmin,
    ReportAdmin,
    UserSafetyStateAdmin,
)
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


def _client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


@pytest.fixture
def category(db) -> ForumCategory:
    return ForumCategory.objects.create(
        name="Technology", slug="technology", description="Tech talk"
    )


@pytest.fixture
def post(db, category) -> Post:
    author = _make_user("author")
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
def staff(db) -> User:
    return _make_user("moderator", is_staff=True)


@pytest.fixture
def reporter(db) -> User:
    return _make_user("reporter")


@pytest.fixture
def report(reporter, post) -> Report:
    return Report.objects.create(
        reporter=reporter,
        content_type=ContentType.objects.get_for_model(Post),
        object_id=post.pk,
        reason_code=Report.ReasonCode.SPAM,
        severity=Report.Severity.LOW,
        details="spam details",
    )


@pytest.fixture
def action(report, post, staff) -> ModerationAction:
    return ModerationAction.objects.create(
        report=report,
        target_content_type=ContentType.objects.get_for_model(Post),
        object_id=post.pk,
        target_user=post.author,
        action_type=ModerationAction.ActionType.HIDE,
        source=ModerationAction.Source.ADMIN,
        actor=staff,
        reason_code="spam",
        notes="staff note",
    )


@pytest.fixture
def assessment(post) -> ContentSafetyAssessment:
    return ContentSafetyAssessment.objects.create(
        content_type=ContentType.objects.get_for_model(Post),
        object_id=post.pk,
        provider="test-provider",
        decision=ContentSafetyAssessment.Decision.FLAG,
        toxicity_score=0.8,
    )


@pytest.fixture
def safety_state(post) -> UserSafetyState:
    return UserSafetyState.objects.create(user=post.author, warning_count=1)


@pytest.mark.django_db
class TestModerationAdminConfiguration:
    def test_models_registered_with_read_only_staff_admins(self) -> None:
        assert isinstance(admin.site._registry[Report], ReportAdmin)
        assert isinstance(admin.site._registry[ModerationAction], ModerationActionAdmin)
        assert isinstance(
            admin.site._registry[ContentSafetyAssessment],
            ContentSafetyAssessmentAdmin,
        )
        assert isinstance(admin.site._registry[UserSafetyState], UserSafetyStateAdmin)
        for model in (
            Report,
            ModerationAction,
            ContentSafetyAssessment,
            UserSafetyState,
        ):
            model_admin = admin.site._registry[model]
            assert model_admin.list_display
            assert model_admin.list_filter
            assert model_admin.search_fields
            assert model_admin.readonly_fields
            assert model_admin.ordering


@pytest.mark.django_db
class TestModerationAdminAccess:
    def test_staff_can_view_lists_and_details(
        self,
        staff,
        report,
        action,
        assessment,
        safety_state,
    ) -> None:
        client = _client_for(staff)
        response = client.get(reverse("admin:moderation_report_changelist"))
        assert response.status_code == 200
        assert "reporter" in response.content.decode()
        assert "Spam" in response.content.decode()
        response = client.get(
            reverse("admin:moderation_report_change", args=[report.pk])
        )
        assert response.status_code == 200
        assert "spam details" in response.content.decode()

        response = client.get(reverse("admin:moderation_moderationaction_changelist"))
        assert response.status_code == 200
        assert "moderator" in response.content.decode()
        assert "Hide" in response.content.decode()
        response = client.get(
            reverse("admin:moderation_moderationaction_change", args=[action.pk])
        )
        assert response.status_code == 200
        assert "staff note" in response.content.decode()

        response = client.get(
            reverse("admin:moderation_contentsafetyassessment_changelist")
        )
        assert response.status_code == 200
        response = client.get(
            reverse(
                "admin:moderation_contentsafetyassessment_change",
                args=[assessment.pk],
            )
        )
        assert response.status_code == 200

        response = client.get(reverse("admin:moderation_usersafetystate_changelist"))
        assert response.status_code == 200
        response = client.get(
            reverse("admin:moderation_usersafetystate_change", args=[safety_state.pk])
        )
        assert response.status_code == 200

    def test_non_staff_cannot_view_moderation_admin(
        self,
        reporter,
        report,
        action,
    ) -> None:
        client = _client_for(reporter)
        for url in (
            reverse("admin:moderation_report_changelist"),
            reverse("admin:moderation_report_change", args=[report.pk]),
            reverse("admin:moderation_moderationaction_changelist"),
            reverse("admin:moderation_moderationaction_change", args=[action.pk]),
        ):
            response = client.get(url)
            assert response.status_code in (302, 403)

        request = RequestFactory().get("/admin/")
        request.user = reporter
        model_admin = admin.site._registry[ModerationAction]
        assert model_admin.has_view_permission(request) is False
        assert model_admin.has_view_permission(request, action) is False

    def test_staff_can_view_but_not_add_or_delete_audit_rows(
        self,
        staff,
        action,
    ) -> None:
        client = _client_for(staff)
        for url_name in (
            "admin:moderation_report_add",
            "admin:moderation_moderationaction_add",
            "admin:moderation_contentsafetyassessment_add",
            "admin:moderation_usersafetystate_add",
        ):
            response = client.get(reverse(url_name))
            assert response.status_code == 403

        delete_url = reverse(
            "admin:moderation_moderationaction_delete",
            args=[action.pk],
        )
        assert client.get(delete_url).status_code == 403
        assert client.post(delete_url, {"post": "yes"}).status_code == 403
        assert ModerationAction.objects.filter(pk=action.pk).exists()

        request = RequestFactory().post("/admin/")
        request.user = staff
        model_admin = admin.site._registry[ModerationAction]
        assert model_admin.has_add_permission(request) is False
        assert model_admin.has_change_permission(request, action) is False
        assert model_admin.has_delete_permission(request, action) is False
        assert "delete_selected" not in model_admin.get_actions(request)

    def test_staff_cannot_edit_audit_rows_or_bulk_delete(
        self,
        staff,
        report,
        action,
    ) -> None:
        client = _client_for(staff)
        change_url = reverse(
            "admin:moderation_moderationaction_change",
            args=[action.pk],
        )
        response = client.post(
            change_url,
            {
                "report": str(report.pk),
                "action_type": ModerationAction.ActionType.UNHIDE,
                "source": ModerationAction.Source.ADMIN,
                "notes": "tampered",
                "before_state": "{}",
                "after_state": "{}",
            },
        )
        assert response.status_code == 403
        action.refresh_from_db()
        assert action.notes == "staff note"
        assert action.action_type == ModerationAction.ActionType.HIDE

        response = client.post(
            reverse("admin:moderation_moderationaction_changelist"),
            {
                "action": "delete_selected",
                "_selected_action": [str(action.pk)],
            },
        )
        assert response.status_code in (200, 302)
        assert ModerationAction.objects.filter(pk=action.pk).exists()

    def test_staff_search_and_filter_reports_and_actions(
        self,
        staff,
        reporter,
        post,
        report,
        action,
    ) -> None:
        other_reporter = _make_user("otherreporter")
        other_report = Report.objects.create(
            reporter=other_reporter,
            content_type=ContentType.objects.get_for_model(Post),
            object_id=post.pk,
            reason_code=Report.ReasonCode.HATE,
            severity=Report.Severity.HIGH,
            status=Report.Status.DISMISSED,
            details="hateful content",
        )
        other_action = ModerationAction.objects.create(
            report=other_report,
            action_type=ModerationAction.ActionType.UNHIDE,
            source=ModerationAction.Source.SYSTEM,
            notes="system restore",
        )

        client = _client_for(staff)
        changelist_url = reverse("admin:moderation_report_changelist")

        response = client.get(changelist_url, {"q": "otherreporter"})
        assert response.status_code == 200
        result_pks = {obj.pk for obj in response.context["cl"].result_list}
        assert result_pks == {other_report.pk}

        response = client.get(changelist_url, {"status__exact": "open"})
        result_pks = {obj.pk for obj in response.context["cl"].result_list}
        assert result_pks == {report.pk}

        response = client.get(changelist_url, {"severity__exact": "high"})
        result_pks = {obj.pk for obj in response.context["cl"].result_list}
        assert result_pks == {other_report.pk}

        action_changelist_url = reverse("admin:moderation_moderationaction_changelist")
        response = client.get(action_changelist_url, {"action_type__exact": "hide"})
        result_pks = {obj.pk for obj in response.context["cl"].result_list}
        assert result_pks == {action.pk}

        response = client.get(action_changelist_url, {"source__exact": "system"})
        result_pks = {obj.pk for obj in response.context["cl"].result_list}
        assert result_pks == {other_action.pk}

        response = client.get(action_changelist_url, {"q": "unhide"})
        result_pks = {obj.pk for obj in response.context["cl"].result_list}
        assert result_pks == {other_action.pk}
