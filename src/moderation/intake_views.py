"""User-facing moderation report intake endpoint and HTMX partial responses."""

from __future__ import annotations

import logging
from typing import Any, cast

from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST
from forum.models import Post, Thread
from graph.permissions import can_report, can_view_profile
from identity.models import User
from moderation.forms import REPORT_DETAILS_MAX_LENGTH, ReportForm
from moderation.models import Report
from moderation.services import ReportRateLimitExceeded, create_report

logger = logging.getLogger(__name__)

REPORT_FORM_TEMPLATE = "moderation/report_form.html"

ReportTarget = Post | Thread | User


def _is_staff_override(viewer: Any) -> bool:
    return bool(
        getattr(viewer, "is_staff", False) or getattr(viewer, "is_superuser", False)
    )


def _resolve_target(content_type_key: str, object_id: int) -> ReportTarget:
    """Resolve an allowlisted ``app_label.model`` target or raise ValueError."""
    app_label, _separator, model_name = content_type_key.partition(".")
    try:
        content_type = ContentType.objects.get_by_natural_key(app_label, model_name)
    except ContentType.DoesNotExist as exc:
        raise ValueError("Unsupported content type.") from exc
    model_class = content_type.model_class()
    if model_class is Post:
        return cast(
            ReportTarget,
            get_object_or_404(
                Post.objects.select_related("thread", "author"), pk=object_id
            ),
        )
    if model_class is Thread:
        return cast(
            ReportTarget,
            get_object_or_404(Thread.objects.select_related("author"), pk=object_id),
        )
    if model_class is User:
        return get_object_or_404(User, pk=object_id)
    raise ValueError("Unsupported content type.")


def _is_target_visible(viewer: Any, target: object) -> bool:
    """Mirror content visibility so hidden content is not reportable by members."""
    if isinstance(target, Post):
        return not target.is_hidden and not target.thread.is_hidden
    if isinstance(target, Thread):
        return not target.is_hidden
    if isinstance(target, User):
        return can_view_profile(viewer, target, audit=False)
    return False


def _render_report_form(
    request: HttpRequest,
    *,
    status: int = 200,
    form: ReportForm | None = None,
    content_type: str = "",
    object_id: int | None = None,
    confirmation: str = "",
    deduplicated: bool = False,
    error: str = "",
) -> HttpResponse:
    if object_id is None and form is not None:
        cleaned = getattr(form, "cleaned_data", None) or {}
        candidate = cleaned.get("object_id")
        if isinstance(candidate, int):
            object_id = candidate
    return render(
        request,
        REPORT_FORM_TEMPLATE,
        {
            "form": form,
            "content_type": content_type,
            "object_id": object_id,
            "report_confirmation": confirmation,
            "report_deduplicated": deduplicated,
            "report_error": error,
            "reason_choices": Report.ReasonCode.choices,
            "details_max_length": REPORT_DETAILS_MAX_LENGTH,
        },
        status=status,
    )


@login_required
@require_POST
@csrf_protect
def report_content(request: HttpRequest) -> HttpResponse:
    """Validate and submit a report for allowlisted forum/profile content."""
    reporter = cast(User, request.user)
    form = ReportForm(request.POST)
    if not form.is_valid():
        logger.info(
            "moderation.report.rejected",
            extra={
                "reporter_id": reporter.pk,
                "fields": sorted(form.errors.keys()),
            },
        )
        return _render_report_form(
            request,
            status=400,
            form=form,
            error=(
                "We couldn't submit your report. "
                "Please check the form and try again."
            ),
        )

    content_type_key = str(form.cleaned_data["content_type"])
    object_id = int(form.cleaned_data["object_id"])
    try:
        target = _resolve_target(content_type_key, object_id)
    except ValueError:
        logger.warning(
            "moderation.report.invalid_target",
            extra={
                "reporter_id": reporter.pk,
                "content_type": content_type_key,
                "object_id": object_id,
            },
        )
        return _render_report_form(
            request,
            status=400,
            form=form,
            content_type=content_type_key,
            object_id=object_id,
            error="We couldn't find that content to report.",
        )

    if not _is_staff_override(reporter) and not _is_target_visible(reporter, target):
        logger.info(
            "moderation.report.hidden_target",
            extra={
                "reporter_id": reporter.pk,
                "content_type": content_type_key,
                "object_id": object_id,
            },
        )
        raise Http404("Report target not found.")

    if not can_report(reporter, target):
        logger.info(
            "moderation.report.denied",
            extra={
                "reporter_id": reporter.pk,
                "content_type": content_type_key,
                "object_id": object_id,
            },
        )
        return _render_report_form(
            request,
            status=403,
            form=form,
            content_type=content_type_key,
            object_id=object_id,
            error="You cannot report this content.",
        )

    try:
        report, created = create_report(
            reporter=reporter,
            content_object=target,
            reason_code=str(form.cleaned_data["reason_code"]),
            details=str(form.cleaned_data["details"]),
        )
    except ReportRateLimitExceeded as exc:
        logger.warning(
            "moderation.report.rate_limited",
            extra={
                "reporter_id": reporter.pk,
                "content_type": content_type_key,
                "object_id": object_id,
                "retry_after": exc.retry_after,
            },
        )
        response = _render_report_form(
            request,
            status=429,
            form=form,
            content_type=content_type_key,
            object_id=object_id,
            error=(
                "Too many reports submitted. "
                f"Please try again in {exc.retry_after} seconds."
            ),
        )
        response["Retry-After"] = str(exc.retry_after)
        return response
    except ValueError:
        logger.warning(
            "moderation.report.invalid",
            extra={
                "reporter_id": reporter.pk,
                "content_type": content_type_key,
                "object_id": object_id,
            },
        )
        return _render_report_form(
            request,
            status=400,
            form=form,
            content_type=content_type_key,
            object_id=object_id,
            error=(
                "We couldn't submit your report. "
                "Please check the form and try again."
            ),
        )

    logger.info(
        "moderation.report.submitted",
        extra={
            "reporter_id": reporter.pk,
            "report_id": report.pk,
            "content_type": content_type_key,
            "content_type_id": report.content_type_id,
            "object_id": object_id,
            "deduplicated": not created,
        },
    )
    if created:
        confirmation = "Thanks — your report has been submitted for review."
    else:
        confirmation = (
            "You already reported this content recently. "
            "Your existing report is still under review, so no new report was created."
        )
    return _render_report_form(
        request,
        form=None,
        content_type=content_type_key,
        object_id=object_id,
        confirmation=confirmation,
        deduplicated=not created,
    )
