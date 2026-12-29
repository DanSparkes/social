"""Staff-only moderation dashboard, queue, detail, and action views."""

from __future__ import annotations

import logging
from collections.abc import Callable
from functools import wraps
from typing import Any, cast

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST
from identity.models import User
from moderation import queries
from moderation.models import Report
from moderation.services import apply_moderation_action

logger = logging.getLogger(__name__)

DASHBOARD_TEMPLATE = "moderation/dashboard.html"
QUEUE_TEMPLATE = "moderation/report_queue.html"
DETAIL_TEMPLATE = "moderation/report_detail.html"


def _is_staff_user(user: Any) -> bool:
    return bool(
        getattr(user, "is_active", False)
        and (getattr(user, "is_staff", False) or getattr(user, "is_superuser", False))
    )


def _staff_required(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    @login_required
    @wraps(view)
    def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if not _is_staff_user(request.user):
            actor_id = (
                getattr(request.user, "pk", None)
                if getattr(request.user, "is_authenticated", False)
                else None
            )
            logger.warning(
                "moderation.access.denied",
                extra={
                    "actor_id": actor_id,
                    "view": getattr(view, "__name__", ""),
                },
            )
            raise PermissionDenied("Staff access required.")
        return view(request, *args, **kwargs)

    return wrapped


def _detail_context(
    report: Report,
    detail: queries.ReportDetailContext,
    action_error: str = "",
) -> dict[str, Any]:
    return {
        "report": report,
        "detail": detail,
        "action_choices": queries.ACTION_FORM_CHOICES,
        "action_error": action_error,
    }


def _render_detail(
    request: HttpRequest,
    report: Report,
    detail: queries.ReportDetailContext,
    *,
    action_error: str = "",
    status: int = 200,
) -> HttpResponse:
    return render(
        request,
        DETAIL_TEMPLATE,
        _detail_context(report, detail, action_error),
        status=status,
    )


@_staff_required
def moderation_dashboard(request: HttpRequest) -> HttpResponse:
    """Show queue size, status counts, stale reports, and timing metrics."""
    actor = cast(User, request.user)
    stats = queries.dashboard_stats()
    logger.info(
        "moderation.dashboard.viewed",
        extra={
            "actor_id": actor.pk,
            "queue_size": stats.queue_size,
            "stale_count": stats.stale_count,
            "status_counts": stats.status_counts,
            "actions_by_type": stats.actions_by_type,
            "time_to_triage_hours": stats.time_to_triage_hours,
            "time_to_resolution_hours": stats.time_to_resolution_hours,
        },
    )
    return render(
        request,
        DASHBOARD_TEMPLATE,
        {"stats": stats},
    )


@_staff_required
def moderation_report_queue(request: HttpRequest) -> HttpResponse:
    """List reports with filters, target summaries, counts, and safety scores."""
    actor = cast(User, request.user)
    filters = queries.parse_queue_filters(request.GET)
    rows = queries.build_report_queue(filters)
    status_counts = queries.queue_status_counts()
    logger.info(
        "moderation.queue.viewed",
        extra={
            "actor_id": actor.pk,
            "result_count": len(rows),
            "filtered": not filters.is_empty,
        },
    )
    return render(
        request,
        QUEUE_TEMPLATE,
        {
            "rows": rows,
            "filters": filters,
            "status_rows": queries.status_breakdown(status_counts),
            "status_choices": Report.Status.choices,
            "reason_choices": Report.ReasonCode.choices,
            "severity_choices": Report.Severity.choices,
            "age_choices": queries.QUEUE_AGE_CHOICES,
            "content_type_choices": queries.QUEUE_CONTENT_TYPE_CHOICES,
        },
    )


@_staff_required
def moderation_report_detail(request: HttpRequest, report_id: int) -> HttpResponse:
    """Show a single report with content context and moderation history."""
    report = get_object_or_404(
        Report.objects.select_related("content_type", "reporter", "resolved_by"),
        pk=report_id,
    )
    detail = queries.build_report_detail(report)
    actor = cast(User, request.user)
    logger.info(
        "moderation.report.viewed",
        extra={
            "actor_id": actor.pk,
            "report_id": report.pk,
            "content_type_id": report.content_type_id,
            "object_id": report.object_id,
            "target_user_id": detail.target_author_id,
        },
    )
    return _render_detail(request, report, detail)


@_staff_required
@require_POST
@csrf_protect
def moderation_report_action(request: HttpRequest, report_id: int) -> HttpResponse:
    """Validate an action submission, apply it via services, and redirect back."""
    report = get_object_or_404(
        Report.objects.select_related("content_type", "reporter", "resolved_by"),
        pk=report_id,
    )
    actor = cast(User, request.user)
    try:
        action_request = queries.parse_action_request(request.POST)
    except ValueError as exc:
        logger.warning(
            "moderation.action.rejected",
            extra={
                "actor_id": actor.pk,
                "report_id": report.pk,
                "reason": str(exc),
            },
        )
        detail = queries.build_report_detail(report)
        return _render_detail(
            request,
            report,
            detail,
            action_error=str(exc),
            status=400,
        )

    try:
        applied = apply_moderation_action(
            report=report,
            actor=actor,
            action_type=action_request.action_type,
            notes=action_request.notes,
            limited_until=action_request.limited_until,
            reason_code=report.reason_code,
        )
    except ValueError as exc:
        logger.warning(
            "moderation.action.rejected",
            extra={
                "actor_id": actor.pk,
                "report_id": report.pk,
                "action_type": action_request.action_type,
                "reason": str(exc),
            },
        )
        detail = queries.build_report_detail(report)
        return _render_detail(
            request,
            report,
            detail,
            action_error=str(exc),
            status=400,
        )
    except PermissionDenied:
        logger.warning(
            "moderation.action.forbidden",
            extra={
                "actor_id": actor.pk,
                "report_id": report.pk,
                "action_type": action_request.action_type,
            },
        )
        raise

    messages.success(
        request,
        f"Applied {action_request.display_label} to report #{report.pk}.",
    )
    logger.info(
        "moderation.report.action.applied",
        extra={
            "actor_id": actor.pk,
            "report_id": report.pk,
            "action_id": applied.pk,
            "action_type": applied.action_type,
            "report_status": report.status,
        },
    )
    return redirect("moderation_report_detail", report_id=report.pk)
