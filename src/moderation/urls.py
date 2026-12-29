"""URL routes for the moderation app."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, cast

from django.http import HttpRequest, HttpResponse
from django.urls import path
from django.utils.module_loading import import_string
from moderation import staff_views


def _lazy_report_content(
    request: HttpRequest, *args: Any, **kwargs: Any
) -> HttpResponse:
    """Resolve the Stage 2A intake view on request so URL loading stays decoupled."""
    view = cast(
        Callable[..., HttpResponse],
        import_string("moderation.intake_views.report_content"),
    )
    return view(request, *args, **kwargs)


urlpatterns = [
    path("", staff_views.moderation_dashboard, name="moderation_dashboard"),
    path(
        "reports/",
        staff_views.moderation_report_queue,
        name="moderation_report_queue",
    ),
    path(
        "reports/<int:report_id>/",
        staff_views.moderation_report_detail,
        name="moderation_report_detail",
    ),
    path(
        "reports/<int:report_id>/action/",
        staff_views.moderation_report_action,
        name="moderation_report_action",
    ),
    path("report/", _lazy_report_content, name="report_content"),
]
