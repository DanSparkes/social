"""Query helpers, filtering, and computed metrics for staff moderation pages.

Business logic for the moderation queue, report detail history, and dashboard
metrics lives here so the staff views stay thin: parse request data, authorize,
delegate, and render.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import Count, Max, Min, Q, QuerySet
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.html import strip_tags
from forum.models import Post, Thread
from identity.models import User
from moderation.models import (
    ContentSafetyAssessment,
    ModerationAction,
    Report,
    UserSafetyState,
)
from moderation.services import DESTRUCTIVE_ACTIONS

SNIPPET_LENGTH = 140
QUEUE_LIMIT = 200
STALE_PREVIEW_LIMIT = 10
THREAD_POST_LIMIT = 20
ASSESSMENT_HISTORY_LIMIT = 10
PRIOR_REPORT_LIMIT = 20
PRIOR_ACTION_LIMIT = 20

STALE_AGE_FILTER_KEY = "48h"
AGE_FILTERS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "48h": timedelta(hours=48),
    "7d": timedelta(days=7),
}
STALE_AFTER = AGE_FILTERS[STALE_AGE_FILTER_KEY]

QUEUE_AGE_CHOICES: tuple[tuple[str, str], ...] = (
    ("24h", "Older than 24 hours"),
    ("48h", "Older than 48 hours"),
    ("7d", "Older than 7 days"),
)
QUEUE_CONTENT_TYPE_CHOICES: tuple[tuple[str, str], ...] = (
    ("forum.post", "Forum post"),
    ("forum.thread", "Forum thread"),
    ("identity.user", "User profile"),
)
_CONTENT_TYPE_LABELS: dict[str, str] = {
    "post": "Post",
    "thread": "Thread",
    "user": "Profile",
}

_STATUS_VALUES = frozenset(str(choice.value) for choice in Report.Status)
_REASON_VALUES = frozenset(str(choice.value) for choice in Report.ReasonCode)
_SEVERITY_VALUES = frozenset(str(choice.value) for choice in Report.Severity)
_AGE_VALUES = frozenset(AGE_FILTERS)
_CONTENT_TYPE_VALUES = frozenset(key for key, _ in QUEUE_CONTENT_TYPE_CHOICES)

ACTION_ALIASES: dict[str, str] = {
    "dismiss": ModerationAction.ActionType.DISMISS_REPORT.value,
}
ACTION_LABELS: dict[str, str] = {
    "dismiss": "dismiss report",
    "dismiss_report": "dismiss report",
    "hide": "hide content",
    "unhide": "unhide content",
    "warn": "warn user",
    "limit": "limit user",
    "ban": "ban user",
    "unban": "unban user",
}
ACTION_FORM_CHOICES: tuple[tuple[str, str], ...] = (
    ("dismiss", "Dismiss report"),
    ("hide", "Hide content"),
    ("unhide", "Unhide content"),
    ("warn", "Warn user"),
    ("limit", "Limit user"),
    ("ban", "Ban user"),
    ("unban", "Unban user"),
)


@dataclass(frozen=True)
class QueueFilters:
    status: str = ""
    reason: str = ""
    severity: str = ""
    age: str = ""
    content_type: str = ""

    @property
    def is_empty(self) -> bool:
        return not (
            self.status or self.reason or self.severity or self.age or self.content_type
        )


@dataclass(frozen=True)
class SafetySummary:
    decision: str
    provider: str
    toxicity_score: float | None
    spam_score: float | None
    sentiment_label: str
    labels: dict[str, Any]
    created_at: datetime

    @property
    def is_flagged(self) -> bool:
        return self.decision != ContentSafetyAssessment.Decision.ALLOW.value

    @property
    def flags(self) -> list[str]:
        return [key for key, value in self.labels.items() if value]


@dataclass(frozen=True)
class TargetSummary:
    kind: str
    kind_label: str
    content_type_label: str
    object_id: int
    exists: bool
    author_id: int | None
    author_username: str
    title: str
    snippet: str
    is_hidden: bool
    created_at: datetime | None


@dataclass(frozen=True)
class ReportRow:
    report: Report
    target: TargetSummary
    target_report_count: int
    target_reporter_count: int
    latest_assessment: SafetySummary | None
    age: timedelta
    last_activity: datetime


@dataclass(frozen=True)
class ReportDetailContext:
    content_type_label: str
    target_exists: bool
    target_kind: str
    target_title: str
    target_body: str
    target_author_id: int | None
    target_author_username: str
    target_created_at: datetime | None
    target_is_hidden: bool | None
    target_hidden_at: datetime | None
    target_hidden_by_username: str
    thread_posts: list[Post]
    latest_assessment: SafetySummary | None
    assessments: list[ContentSafetyAssessment]
    prior_target_reports: list[Report]
    prior_author_reports: list[Report]
    prior_actions: list[ModerationAction]
    user_safety_state: UserSafetyState | None


@dataclass(frozen=True)
class DashboardStats:
    queue_size: int
    status_counts: dict[str, int]
    stale_count: int
    stale_reports: list[ReportRow]
    time_to_triage: timedelta | None
    time_to_resolution: timedelta | None
    actions_by_type: dict[str, int]

    @property
    def total_actions(self) -> int:
        return sum(self.actions_by_type.values())

    @property
    def time_to_triage_hours(self) -> float | None:
        return _timedelta_hours(self.time_to_triage)

    @property
    def time_to_resolution_hours(self) -> float | None:
        return _timedelta_hours(self.time_to_resolution)

    @property
    def status_rows(self) -> list[tuple[str, str, int]]:
        return status_breakdown(self.status_counts)

    @property
    def action_rows(self) -> list[tuple[str, str, int]]:
        return [
            (str(value), str(label), self.actions_by_type.get(str(value), 0))
            for value, label in ModerationAction.ActionType.choices
        ]


@dataclass(frozen=True)
class ActionRequest:
    action_type: str
    display_label: str
    notes: str
    limited_until: datetime | None


def _timedelta_hours(delta: timedelta | None) -> float | None:
    if delta is None:
        return None
    return round(delta.total_seconds() / 3600, 1)


def _clean_filter(value: str, allowed: frozenset[str]) -> str:
    candidate = value.strip()
    return candidate if candidate in allowed else ""


def parse_queue_filters(params: Mapping[str, str]) -> QueueFilters:
    """Parse queue query parameters, dropping unknown values safely."""
    return QueueFilters(
        status=_clean_filter(str(params.get("status", "")), _STATUS_VALUES),
        reason=_clean_filter(str(params.get("reason", "")), _REASON_VALUES),
        severity=_clean_filter(str(params.get("severity", "")), _SEVERITY_VALUES),
        age=_clean_filter(str(params.get("age", "")), _AGE_VALUES),
        content_type=_clean_filter(
            str(params.get("content_type", "")), _CONTENT_TYPE_VALUES
        ),
    )


def parse_action_request(params: Mapping[str, str]) -> ActionRequest:
    """Validate and normalize a staff moderation action submission."""
    raw_action = str(params.get("action_type", "")).strip()
    if raw_action not in ACTION_LABELS:
        raise ValueError("Invalid action type.")
    action_type = ACTION_ALIASES.get(raw_action, raw_action)
    notes = str(params.get("notes", "")).strip()
    if action_type in DESTRUCTIVE_ACTIONS and not notes:
        raise ValueError("A note is required for destructive moderation actions.")
    raw_limited_until = str(params.get("limited_until", "")).strip()
    limited_until: datetime | None = None
    if raw_limited_until:
        parsed = parse_datetime(raw_limited_until)
        if parsed is None:
            raise ValueError("Invalid limited_until timestamp.")
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
        limited_until = parsed
    return ActionRequest(
        action_type=action_type,
        display_label=ACTION_LABELS[raw_action],
        notes=notes,
        limited_until=limited_until,
    )


def filter_report_queue(
    queryset: QuerySet[Report],
    filters: QueueFilters,
    *,
    now: datetime | None = None,
) -> QuerySet[Report]:
    """Apply validated queue filters to a Report queryset."""
    if filters.status:
        queryset = queryset.filter(status=filters.status)
    if filters.reason:
        queryset = queryset.filter(reason_code=filters.reason)
    if filters.severity:
        queryset = queryset.filter(severity=filters.severity)
    if filters.age:
        current_time = now or timezone.now()
        queryset = queryset.filter(
            created_at__lte=current_time - AGE_FILTERS[filters.age]
        )
    if filters.content_type:
        app_label, _separator, model_name = filters.content_type.partition(".")
        queryset = queryset.filter(
            content_type__app_label=app_label,
            content_type__model=model_name,
        )
    return queryset


def queue_status_counts() -> dict[str, int]:
    counts = {str(choice.value): 0 for choice in Report.Status}
    for row in Report.objects.values("status").annotate(count=Count("pk")):
        counts[str(row["status"])] = int(row["count"])
    return counts


def status_breakdown(counts: Mapping[str, int]) -> list[tuple[str, str, int]]:
    return [
        (str(value), str(label), int(counts.get(str(value), 0)))
        for value, label in Report.Status.choices
    ]


def _snippet(text: str, *, limit: int = SNIPPET_LENGTH) -> str:
    normalized = " ".join(text.split())
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 1].rstrip() + "…"


def _safety_summary(assessment: ContentSafetyAssessment) -> SafetySummary:
    labels_raw = assessment.labels if isinstance(assessment.labels, dict) else {}
    labels = {str(key): value for key, value in labels_raw.items()}
    return SafetySummary(
        decision=str(assessment.decision),
        provider=assessment.provider,
        toxicity_score=assessment.toxicity_score,
        spam_score=assessment.spam_score,
        sentiment_label=assessment.sentiment_label,
        labels=labels,
        created_at=assessment.created_at,
    )


def _group_target_keys(reports: Iterable[Report]) -> dict[int, set[int]]:
    grouped: dict[int, set[int]] = {}
    for report in reports:
        grouped.setdefault(int(report.content_type_id), set()).add(
            int(report.object_id)
        )
    return grouped


def _targets_q(
    grouped: Mapping[int, set[int]],
    *,
    content_type_field: str = "content_type_id",
    object_id_field: str = "object_id",
) -> Q:
    query = Q(pk__in=[])
    for content_type_id, object_ids in grouped.items():
        query |= Q(
            **{
                content_type_field: content_type_id,
                f"{object_id_field}__in": object_ids,
            }
        )
    return query


def _load_targets(
    reports: Sequence[Report],
) -> dict[tuple[int, int], models.Model | None]:
    grouped = _group_target_keys(reports)
    content_types = {
        int(content_type.pk): content_type
        for content_type in ContentType.objects.filter(pk__in=list(grouped))
    }
    result: dict[tuple[int, int], models.Model | None] = {}
    for content_type_id, object_ids in grouped.items():
        content_type = content_types.get(content_type_id)
        model_class = content_type.model_class() if content_type is not None else None
        loaded: dict[int, models.Model] = {}
        if model_class is Post:
            for post in Post.objects.filter(pk__in=object_ids).select_related(
                "author", "thread"
            ):
                loaded[int(post.pk)] = post
        elif model_class is Thread:
            for thread in Thread.objects.filter(pk__in=object_ids).select_related(
                "author"
            ):
                loaded[int(thread.pk)] = thread
        elif model_class is User:
            for user in User.objects.filter(pk__in=object_ids):
                loaded[int(user.pk)] = user
        elif model_class is not None:
            for obj in model_class._default_manager.filter(pk__in=object_ids):
                loaded[int(obj.pk)] = obj
        for object_id in object_ids:
            result[(content_type_id, object_id)] = loaded.get(object_id)
    return result


def _author_id_for_target(target: models.Model | None) -> int | None:
    if target is None:
        return None
    if isinstance(target, User):
        return int(target.pk)
    author_id = getattr(target, "author_id", None)
    if isinstance(author_id, int) and not isinstance(author_id, bool):
        return author_id
    return None


def _created_at_for(target: models.Model) -> datetime | None:
    created_at = getattr(target, "created_at", None)
    if isinstance(created_at, datetime):
        return created_at
    return None


def _report_content_type(report: Report) -> ContentType:
    return cast(ContentType, report.content_type)


def _build_target_summary(report: Report, target: models.Model | None) -> TargetSummary:
    content_type = _report_content_type(report)
    kind = str(content_type.model)
    label = f"{content_type.app_label}.{content_type.model}"
    kind_label = _CONTENT_TYPE_LABELS.get(kind, kind.title())
    if target is None:
        return TargetSummary(
            kind=kind,
            kind_label=kind_label,
            content_type_label=label,
            object_id=int(report.object_id),
            exists=False,
            author_id=None,
            author_username="",
            title="Deleted content",
            snippet="The reported content no longer exists.",
            is_hidden=False,
            created_at=None,
        )
    if isinstance(target, Post):
        author = getattr(target, "author", None)
        author_username = author.username if isinstance(author, User) else ""
        thread_title = getattr(getattr(target, "thread", None), "title", "")
        return TargetSummary(
            kind=kind,
            kind_label=kind_label,
            content_type_label=label,
            object_id=int(target.pk),
            exists=True,
            author_id=_author_id_for_target(target),
            author_username=author_username,
            title=str(thread_title),
            snippet=_snippet(strip_tags(target.content)),
            is_hidden=bool(target.is_hidden),
            created_at=_created_at_for(target),
        )
    if isinstance(target, Thread):
        author = getattr(target, "author", None)
        author_username = author.username if isinstance(author, User) else ""
        return TargetSummary(
            kind=kind,
            kind_label=kind_label,
            content_type_label=label,
            object_id=int(target.pk),
            exists=True,
            author_id=_author_id_for_target(target),
            author_username=author_username,
            title=target.title,
            snippet=_snippet(target.title),
            is_hidden=bool(target.is_hidden),
            created_at=_created_at_for(target),
        )
    if isinstance(target, User):
        return TargetSummary(
            kind=kind,
            kind_label=kind_label,
            content_type_label=label,
            object_id=int(target.pk),
            exists=True,
            author_id=int(target.pk),
            author_username=target.username,
            title=target.username,
            snippet=_snippet(target.bio or f"Profile: {target.username}"),
            is_hidden=False,
            created_at=_created_at_for(target),
        )
    author = getattr(target, "author", None)
    author_username = author.username if isinstance(author, User) else ""
    fallback = f"{kind_label} #{target.pk}"
    return TargetSummary(
        kind=kind,
        kind_label=kind_label,
        content_type_label=label,
        object_id=int(target.pk),
        exists=True,
        author_id=_author_id_for_target(target),
        author_username=author_username,
        title=fallback,
        snippet=fallback,
        is_hidden=bool(getattr(target, "is_hidden", False)),
        created_at=_created_at_for(target),
    )


def build_report_queue(
    filters: QueueFilters,
    *,
    now: datetime | None = None,
    limit: int = QUEUE_LIMIT,
) -> list[ReportRow]:
    """Return queue rows with target summaries, counts, and safety scores."""
    current_time = now or timezone.now()
    queryset = filter_report_queue(
        Report.objects.select_related("content_type", "reporter", "resolved_by"),
        filters,
        now=current_time,
    ).order_by("-created_at", "-pk")
    reports = list(queryset[:limit])
    if not reports:
        return []

    grouped = _group_target_keys(reports)
    count_map: dict[tuple[int, int], tuple[int, int]] = {}
    for row in (
        Report.objects.filter(_targets_q(grouped))
        .values("content_type_id", "object_id")
        .annotate(
            total=Count("pk"),
            reporter_count=Count("reporter_id", distinct=True),
        )
    ):
        key = (int(row["content_type_id"]), int(row["object_id"]))
        count_map[key] = (int(row["total"]), int(row["reporter_count"]))

    targets = _load_targets(reports)
    summaries = {
        (int(report.content_type_id), int(report.object_id)): _build_target_summary(
            report, targets.get((int(report.content_type_id), int(report.object_id)))
        )
        for report in reports
    }

    latest_assessments: dict[tuple[int, int], SafetySummary] = {}
    for safety_assessment in (
        ContentSafetyAssessment.objects.filter(_targets_q(grouped))
        .exclude(content_type_id__isnull=True)
        .exclude(object_id__isnull=True)
        .order_by("content_type_id", "object_id", "-created_at", "-pk")
    ):
        content_type_id = safety_assessment.content_type_id
        object_id = safety_assessment.object_id
        if content_type_id is None or object_id is None:
            continue
        key = (int(content_type_id), int(object_id))
        if key not in latest_assessments:
            latest_assessments[key] = _safety_summary(safety_assessment)

    action_by_report: dict[int, datetime] = {}
    for row in (
        ModerationAction.objects.filter(report_id__in=[report.pk for report in reports])
        .values("report_id")
        .annotate(latest=Max("created_at"))
    ):
        if row["report_id"] is not None and row["latest"] is not None:
            action_by_report[int(row["report_id"])] = row["latest"]

    action_by_target: dict[tuple[int, int], datetime] = {}
    for row in (
        ModerationAction.objects.filter(
            _targets_q(
                grouped,
                content_type_field="target_content_type_id",
                object_id_field="object_id",
            )
        )
        .exclude(target_content_type_id__isnull=True)
        .exclude(object_id__isnull=True)
        .values("target_content_type_id", "object_id")
        .annotate(latest=Max("created_at"))
    ):
        if row["latest"] is not None:
            key = (
                int(row["target_content_type_id"]),
                int(row["object_id"]),
            )
            action_by_target[key] = row["latest"]

    rows: list[ReportRow] = []
    for report in reports:
        key = (int(report.content_type_id), int(report.object_id))
        total, reporter_count = count_map.get(key, (1, 1))
        latest_assessment = latest_assessments.get(key)
        activity: list[datetime] = [report.updated_at]
        if latest_assessment is not None:
            activity.append(latest_assessment.created_at)
        report_action_time = action_by_report.get(int(report.pk))
        if report_action_time is not None:
            activity.append(report_action_time)
        target_action_time = action_by_target.get(key)
        if target_action_time is not None:
            activity.append(target_action_time)
        rows.append(
            ReportRow(
                report=report,
                target=summaries[key],
                target_report_count=total,
                target_reporter_count=reporter_count,
                latest_assessment=latest_assessment,
                age=current_time - report.created_at,
                last_activity=max(activity),
            )
        )
    return rows


def _load_report_target(report: Report) -> models.Model | None:
    content_type = _report_content_type(report)
    model_class = content_type.model_class()
    if model_class is None:
        return None
    if model_class is Post:
        return (
            Post.objects.filter(pk=report.object_id)
            .select_related("author", "hidden_by", "thread")
            .first()
        )
    if model_class is Thread:
        return (
            Thread.objects.filter(pk=report.object_id)
            .select_related("author", "hidden_by")
            .first()
        )
    if model_class is User:
        return User.objects.filter(pk=report.object_id).first()
    return model_class._default_manager.filter(pk=report.object_id).first()


def _author_target_q(author_id: int) -> Q:
    post_ct = ContentType.objects.get_for_model(Post)
    thread_ct = ContentType.objects.get_for_model(Thread)
    user_ct = ContentType.objects.get_for_model(User)
    return (
        Q(
            content_type=post_ct,
            object_id__in=Post.objects.filter(author_id=author_id).values("pk"),
        )
        | Q(
            content_type=thread_ct,
            object_id__in=Thread.objects.filter(author_id=author_id).values("pk"),
        )
        | Q(content_type=user_ct, object_id=author_id)
    )


def build_report_detail(report: Report) -> ReportDetailContext:
    """Build full moderation detail context for a report."""
    target = _load_report_target(report)
    content_type = _report_content_type(report)
    label = f"{content_type.app_label}.{content_type.model}"
    summary = _build_target_summary(report, target)

    target_body = ""
    target_is_hidden: bool | None = None
    target_hidden_at: datetime | None = None
    target_hidden_by_username = ""
    thread_posts: list[Post] = []

    if isinstance(target, Post):
        target_body = target.content
        target_is_hidden = bool(target.is_hidden)
        target_hidden_at = target.hidden_at
        if target.hidden_by_id and target.hidden_by is not None:
            target_hidden_by_username = target.hidden_by.username
    elif isinstance(target, Thread):
        target_is_hidden = bool(target.is_hidden)
        target_hidden_at = target.hidden_at
        if target.hidden_by_id and target.hidden_by is not None:
            target_hidden_by_username = target.hidden_by.username
        thread_posts = list(
            Post.objects.filter(thread=target)
            .select_related("author")
            .order_by("created_at", "pk")[:THREAD_POST_LIMIT]
        )
    elif isinstance(target, User):
        target_body = target.bio

    assessments = list(
        ContentSafetyAssessment.objects.filter(
            content_type=content_type,
            object_id=report.object_id,
        ).order_by("-created_at", "-pk")[:ASSESSMENT_HISTORY_LIMIT]
    )
    latest_assessment = _safety_summary(assessments[0]) if assessments else None

    prior_target_reports = list(
        Report.objects.filter(
            content_type=content_type,
            object_id=report.object_id,
        )
        .exclude(pk=report.pk)
        .select_related("reporter", "resolved_by", "content_type")
        .order_by("-created_at", "-pk")[:PRIOR_REPORT_LIMIT]
    )

    author_id = summary.author_id
    prior_author_reports: list[Report] = []
    prior_actions: list[ModerationAction] = []
    safety_state: UserSafetyState | None = None
    if author_id is not None:
        prior_author_reports = list(
            Report.objects.filter(_author_target_q(author_id))
            .exclude(pk=report.pk)
            .select_related("reporter", "resolved_by", "content_type")
            .order_by("-created_at", "-pk")[:PRIOR_REPORT_LIMIT]
        )
        safety_state = UserSafetyState.objects.filter(user_id=author_id).first()

    related_report_ids = {int(report.pk)}
    related_report_ids.update(int(item.pk) for item in prior_target_reports)
    related_report_ids.update(int(item.pk) for item in prior_author_reports)
    prior_actions_q = Q(report_id__in=related_report_ids) | Q(
        target_content_type=content_type,
        object_id=report.object_id,
    )
    if author_id is not None:
        prior_actions_q |= Q(target_user_id=author_id)
    prior_actions = list(
        ModerationAction.objects.filter(prior_actions_q)
        .select_related("actor", "target_content_type", "target_user", "report")
        .order_by("-created_at", "-pk")[:PRIOR_ACTION_LIMIT]
    )

    return ReportDetailContext(
        content_type_label=label,
        target_exists=target is not None,
        target_kind=summary.kind,
        target_title=summary.title,
        target_body=target_body,
        target_author_id=author_id,
        target_author_username=summary.author_username,
        target_created_at=summary.created_at,
        target_is_hidden=target_is_hidden,
        target_hidden_at=target_hidden_at,
        target_hidden_by_username=target_hidden_by_username,
        thread_posts=thread_posts,
        latest_assessment=latest_assessment,
        assessments=assessments,
        prior_target_reports=prior_target_reports,
        prior_author_reports=prior_author_reports,
        prior_actions=prior_actions,
        user_safety_state=safety_state,
    )


def _average_duration(
    pairs: Iterable[tuple[datetime, datetime | None]],
) -> timedelta | None:
    deltas: list[timedelta] = []
    for start, end in pairs:
        if end is None or end < start:
            continue
        deltas.append(end - start)
    if not deltas:
        return None
    return sum(deltas, timedelta()) / len(deltas)


def dashboard_stats(*, now: datetime | None = None) -> DashboardStats:
    """Compute queue counts, stale reports, and moderation timing metrics."""
    current_time = now or timezone.now()
    status_counts = queue_status_counts()
    stale_cutoff = current_time - STALE_AFTER
    stale_count = Report.objects.filter(
        status=Report.Status.OPEN,
        created_at__lte=stale_cutoff,
    ).count()
    stale_reports = build_report_queue(
        QueueFilters(
            status=Report.Status.OPEN.value,
            age=STALE_AGE_FILTER_KEY,
        ),
        now=current_time,
        limit=STALE_PREVIEW_LIMIT,
    )

    triage_pairs = list(
        Report.objects.annotate(first_action_at=Min("actions__created_at"))
        .filter(first_action_at__isnull=False)
        .values_list("created_at", "first_action_at")
    )
    resolution_pairs = list(
        Report.objects.filter(resolved_at__isnull=False).values_list(
            "created_at", "resolved_at"
        )
    )

    actions_by_type = {str(choice.value): 0 for choice in ModerationAction.ActionType}
    for row in ModerationAction.objects.values("action_type").annotate(
        count=Count("pk")
    ):
        actions_by_type[str(row["action_type"])] = int(row["count"])

    return DashboardStats(
        queue_size=status_counts.get(Report.Status.OPEN.value, 0),
        status_counts=status_counts,
        stale_count=stale_count,
        stale_reports=stale_reports,
        time_to_triage=_average_duration(triage_pairs),
        time_to_resolution=_average_duration(resolution_pairs),
        actions_by_type=actions_by_type,
    )
