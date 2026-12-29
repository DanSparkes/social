"""Report intake, audit recording, and enforcement for moderation."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.db import models, transaction
from django.utils import timezone
from identity.throttling import check_rate_limit
from moderation.models import ModerationAction, Report, UserSafetyState

if TYPE_CHECKING:
    from identity.models import User

logger = logging.getLogger(__name__)

REPORT_DEDUPE_WINDOW = timedelta(hours=24)
DEFAULT_REPORT_RATE_LIMIT = 10
DEFAULT_REPORT_RATE_WINDOW = 3600

DESTRUCTIVE_ACTIONS: frozenset[str] = frozenset(
    {
        ModerationAction.ActionType.HIDE.value,
        ModerationAction.ActionType.LIMIT.value,
        ModerationAction.ActionType.BAN.value,
        ModerationAction.ActionType.WARN.value,
    }
)
CONTENT_ACTIONS: frozenset[str] = frozenset(
    {
        ModerationAction.ActionType.HIDE.value,
        ModerationAction.ActionType.UNHIDE.value,
    }
)
USER_ACTIONS: frozenset[str] = frozenset(
    {
        ModerationAction.ActionType.WARN.value,
        ModerationAction.ActionType.LIMIT.value,
        ModerationAction.ActionType.BAN.value,
        ModerationAction.ActionType.UNBAN.value,
    }
)
STAFF_ONLY_ACTIONS: frozenset[str] = frozenset(
    {
        ModerationAction.ActionType.BAN.value,
        ModerationAction.ActionType.UNBAN.value,
    }
)


class ReportRateLimitExceeded(ValueError):
    """Raised when a reporter exceeds the moderation report rate limit."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = max(1, int(retry_after))
        super().__init__("Too many reports submitted. Please try again later.")


def _validate_choice(
    value: object, choices: type[models.TextChoices], *, label: str
) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Invalid {label}.")
    try:
        return choices(value).value
    except ValueError as exc:
        raise ValueError(f"Invalid {label}.") from exc


def _require_saved_model(value: object, *, label: str) -> models.Model:
    if not isinstance(value, models.Model):
        raise ValueError(f"{label} must be a model instance.")
    pk = value.pk
    if isinstance(pk, bool) or not isinstance(pk, int) or pk <= 0:
        raise ValueError(f"{label} must be saved.")
    return value


def _require_user(value: object, *, label: str) -> Any:
    user_model = get_user_model()
    if not isinstance(value, user_model):
        raise ValueError(f"{label} must be a user.")
    pk = value.pk
    if isinstance(pk, bool) or not isinstance(pk, int) or pk <= 0:
        raise ValueError(f"{label} must be saved.")
    return value


def _optional_user(value: object, *, label: str) -> Any | None:
    if value is None:
        return None
    return _require_user(value, label=label)


def _normalize_notes(notes: object, *, action: str) -> str:
    if not isinstance(notes, str):
        raise ValueError("Moderation notes must be a string.")
    normalized = notes.strip()
    if action in DESTRUCTIVE_ACTIONS and not normalized:
        raise ValueError("A note is required for destructive moderation actions.")
    return normalized


def _normalize_state(value: dict[str, Any] | None, *, label: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object.")
    return dict(value)


def _normalize_target_content(
    content_type: object, object_id: object
) -> tuple[ContentType | None, int | None]:
    if content_type is None and object_id is None:
        return None, None
    if not isinstance(content_type, ContentType) or content_type.pk is None:
        raise ValueError("target_content_type and object_id must be provided together.")
    if isinstance(object_id, bool) or not isinstance(object_id, int):
        raise ValueError("target_content_type and object_id must be provided together.")
    if object_id <= 0:
        raise ValueError("target_content_type and object_id must be provided together.")
    return content_type, object_id


def _is_staff_actor(actor: object) -> bool:
    return bool(
        getattr(actor, "is_staff", False) or getattr(actor, "is_superuser", False)
    )


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _snapshot_content(target: models.Model) -> dict[str, Any]:
    return {
        "pk": target.pk,
        "is_hidden": bool(getattr(target, "is_hidden", False)),
        "hidden_at": _iso(getattr(target, "hidden_at", None)),
        "hidden_by_id": getattr(target, "hidden_by_id", None),
    }


def _snapshot_safety_state(state: UserSafetyState) -> dict[str, Any]:
    return {
        "user_id": state.user_id,
        "is_limited": state.is_limited,
        "limited_until": _iso(state.limited_until),
        "warning_count": state.warning_count,
        "last_flagged_at": _iso(state.last_flagged_at),
        "is_banned": state.is_banned,
    }


def _resolve_author(content_object: models.Model | None) -> Any | None:
    if content_object is None:
        return None
    user_model = get_user_model()
    if isinstance(content_object, user_model):
        return content_object
    author = getattr(content_object, "author", None)
    if isinstance(author, user_model):
        pk = author.pk
        if isinstance(pk, int) and not isinstance(pk, bool) and pk > 0:
            return author
    return None


def create_report(
    *,
    reporter: User,
    content_object: models.Model,
    reason_code: str,
    details: str = "",
) -> tuple[Report, bool]:
    """Create a report, deduping repeat open reports from the same reporter.

    Returns ``(report, created)``. A rapid duplicate on the same target returns
    the existing open report with ``created=False`` without consuming the
    reporter's rate limit quota.
    """
    reporter_user = _require_user(reporter, label="Reporter")
    target = _require_saved_model(content_object, label="Reported content")
    reason = _validate_choice(reason_code, Report.ReasonCode, label="reason_code")
    if not isinstance(details, str):
        raise ValueError("Report details must be a string.")
    normalized_details = details.strip()
    content_type = ContentType.objects.get_for_model(target)
    object_id = int(target.pk)
    now = timezone.now()

    with transaction.atomic():
        existing = (
            Report.objects.filter(
                reporter=reporter_user,
                content_type=content_type,
                object_id=object_id,
                status=Report.Status.OPEN,
                created_at__gte=now - REPORT_DEDUPE_WINDOW,
            )
            .order_by("-created_at", "-pk")
            .first()
        )
        if existing is not None:
            logger.info(
                "moderation.report.deduplicated",
                extra={
                    "report_id": existing.pk,
                    "reporter_id": reporter_user.pk,
                    "content_type_id": content_type.pk,
                    "object_id": object_id,
                },
            )
            return existing, False

        limit = max(
            1,
            int(
                getattr(
                    settings,
                    "MODERATION_REPORT_RATE_LIMIT",
                    DEFAULT_REPORT_RATE_LIMIT,
                )
            ),
        )
        window = max(
            1,
            int(
                getattr(
                    settings,
                    "MODERATION_REPORT_RATE_WINDOW",
                    DEFAULT_REPORT_RATE_WINDOW,
                )
            ),
        )
        try:
            allowed, retry_after = check_rate_limit(
                f"moderation:report:{reporter_user.pk}",
                limit=limit,
                window=window,
            )
        except Exception:
            logger.error(
                "moderation.report.rate_limit_failed",
                extra={"reporter_id": reporter_user.pk},
                exc_info=True,
            )
            raise
        if not allowed:
            logger.warning(
                "moderation.report.rate_limited",
                extra={
                    "reporter_id": reporter_user.pk,
                    "retry_after": retry_after,
                },
            )
            raise ReportRateLimitExceeded(retry_after)

        report = Report.objects.create(
            reporter=reporter_user,
            content_type=content_type,
            object_id=object_id,
            reason_code=reason,
            details=normalized_details,
        )

    logger.info(
        "moderation.report.created",
        extra={
            "report_id": report.pk,
            "reporter_id": reporter_user.pk,
            "content_type_id": content_type.pk,
            "object_id": object_id,
            "reason_code": reason,
        },
    )
    return report, True


def record_action(
    *,
    report: Report | None,
    actor: User | None,
    action_type: str,
    notes: str,
    target_content_type: ContentType | None = None,
    object_id: int | None = None,
    target_user: User | None = None,
    source: str = "admin",
    reason_code: str = "",
    before_state: dict[str, Any] | None = None,
    after_state: dict[str, Any] | None = None,
) -> ModerationAction:
    """Record an auditable moderation action without applying enforcement."""
    action = _validate_choice(
        action_type, ModerationAction.ActionType, label="action_type"
    )
    source_value = _validate_choice(source, ModerationAction.Source, label="source")
    normalized_notes = _normalize_notes(notes, action=action)
    actor_user = _optional_user(actor, label="Actor")
    if actor_user is None and source_value == ModerationAction.Source.ADMIN.value:
        raise ValueError("An actor is required for admin moderation actions.")
    if report is not None and not isinstance(report, Report):
        raise ValueError("report must be a Report instance or None.")
    if report is not None and report.pk is None:
        raise ValueError("report must be saved.")
    content_type, content_object_id = _normalize_target_content(
        target_content_type, object_id
    )
    target_user_obj = _optional_user(target_user, label="Target user")
    if not isinstance(reason_code, str):
        raise ValueError("reason_code must be a string.")
    normalized_reason = reason_code.strip()
    if len(normalized_reason) > 32:
        raise ValueError("reason_code is too long.")
    before = _normalize_state(before_state, label="before_state")
    after = _normalize_state(after_state, label="after_state")

    with transaction.atomic():
        record = ModerationAction.objects.create(
            report=report,
            target_content_type=content_type,
            object_id=content_object_id,
            target_user=target_user_obj,
            action_type=action,
            source=source_value,
            actor=actor_user,
            reason_code=normalized_reason,
            notes=normalized_notes,
            before_state=before,
            after_state=after,
        )

    logger.info(
        "moderation.action.recorded",
        extra={
            "action_id": record.pk,
            "report_id": report.pk if report is not None else None,
            "actor_id": actor_user.pk if actor_user is not None else None,
            "target_user_id": (
                target_user_obj.pk if target_user_obj is not None else None
            ),
            "action_type": action,
            "source": source_value,
            "has_target_content": content_type is not None,
        },
    )
    return record


def apply_moderation_action(
    *,
    report: Report | None,
    actor: User | None,
    action_type: str,
    notes: str,
    target_content_type: ContentType | None = None,
    object_id: int | None = None,
    target_user: User | None = None,
    source: str = "admin",
    reason_code: str = "",
    limited_until: datetime | None = None,
) -> ModerationAction:
    """Apply a moderation action atomically and record its audit trail.

    Content actions toggle ``is_hidden``/``hidden_at``/``hidden_by`` on hideable
    targets, user actions update ``UserSafetyState``, and ``dismiss_report``
    closes a report. ``ban``/``unban`` are policy-gated to staff actors.
    """
    action = _validate_choice(
        action_type, ModerationAction.ActionType, label="action_type"
    )
    source_value = _validate_choice(source, ModerationAction.Source, label="source")
    normalized_notes = _normalize_notes(notes, action=action)
    actor_user = _optional_user(actor, label="Actor")
    target_user_arg = _optional_user(target_user, label="Target user")
    explicit_ct, explicit_oid = _normalize_target_content(
        target_content_type, object_id
    )
    if limited_until is not None and (
        not isinstance(limited_until, datetime) or timezone.is_naive(limited_until)
    ):
        raise ValueError("limited_until must be a timezone-aware datetime.")

    if action in STAFF_ONLY_ACTIONS and not _is_staff_actor(actor_user):
        logger.warning(
            "moderation.action.forbidden",
            extra={
                "actor_id": actor_user.pk if actor_user is not None else None,
                "action_type": action,
            },
        )
        raise PermissionDenied("Only staff may ban or unban users.")

    if report is not None:
        if not isinstance(report, Report):
            raise ValueError("report must be a Report instance or None.")
        if report.pk is None:
            raise ValueError("report must be saved.")
    if action == ModerationAction.ActionType.DISMISS_REPORT.value and report is None:
        raise ValueError("dismiss_report requires a report.")

    requested_report = report
    now = timezone.now()

    with transaction.atomic():
        locked_report: Report | None = None
        if requested_report is not None:
            locked_report = (
                Report.objects.select_for_update()
                .filter(pk=requested_report.pk)
                .first()
            )
            if locked_report is None:
                raise ValueError("Report does not exist.")
        report_status_before = (
            locked_report.status if locked_report is not None else None
        )

        action_ct: ContentType | None = explicit_ct
        action_oid: int | None = explicit_oid
        if action_ct is None and locked_report is not None:
            action_ct = cast(ContentType, locked_report.content_type)
            action_oid = locked_report.object_id
        action_target_user: Any | None = target_user_arg
        before_state: dict[str, Any] = {}
        after_state: dict[str, Any] = {}

        if action in CONTENT_ACTIONS:
            content_type, content_id = explicit_ct, explicit_oid
            if content_type is None and locked_report is not None:
                content_type = cast(ContentType, locked_report.content_type)
                content_id = locked_report.object_id
            if content_type is None or content_id is None:
                raise ValueError("A target content object is required.")
            model_class = content_type.model_class()
            if model_class is None:
                raise ValueError("Unknown target content type.")
            if not hasattr(model_class, "is_hidden"):
                raise ValueError("Target content does not support hiding.")
            target = (
                model_class._base_manager.select_for_update()
                .filter(pk=content_id)
                .first()
            )
            if target is None:
                raise ValueError("Target content does not exist.")
            target_obj = cast(Any, target)
            before_state = _snapshot_content(target_obj)
            if action == ModerationAction.ActionType.HIDE.value:
                target_obj.is_hidden = True
                target_obj.hidden_at = now
                target_obj.hidden_by = actor_user
            else:
                target_obj.is_hidden = False
                target_obj.hidden_at = None
                target_obj.hidden_by = None
            target_obj.save(update_fields=["is_hidden", "hidden_at", "hidden_by"])
            after_state = _snapshot_content(target_obj)
            action_ct = content_type
            action_oid = content_id
            if action_target_user is None:
                action_target_user = _resolve_author(target_obj)

        elif action in USER_ACTIONS:
            subject = target_user_arg
            if subject is None and locked_report is not None:
                reported_object = None
                if (
                    locked_report.content_type_id is not None
                    and locked_report.object_id is not None
                ):
                    try:
                        reported_object = locked_report.content_object
                    except (AttributeError, TypeError, ValueError):
                        reported_object = None
                subject = _resolve_author(reported_object)
            if subject is None:
                raise ValueError("A target user is required for this action.")
            subject = _require_user(subject, label="Target user")
            action_target_user = subject
            state, _created = UserSafetyState.objects.get_or_create(user=subject)
            state = UserSafetyState.objects.select_for_update().get(pk=state.pk)
            before_state = _snapshot_safety_state(state)
            if action == ModerationAction.ActionType.WARN.value:
                state.warning_count += 1
                state.last_flagged_at = now
            elif action == ModerationAction.ActionType.LIMIT.value:
                state.is_limited = True
                state.limited_until = limited_until
                state.last_flagged_at = now
            elif action == ModerationAction.ActionType.BAN.value:
                state.is_banned = True
                state.last_flagged_at = now
            else:
                state.is_banned = False
            state.save(
                update_fields=[
                    "is_limited",
                    "limited_until",
                    "warning_count",
                    "last_flagged_at",
                    "is_banned",
                ]
            )
            after_state = _snapshot_safety_state(state)

        elif (
            action == ModerationAction.ActionType.DISMISS_REPORT.value
            and locked_report is not None
        ):
            before_state = {"report_status": report_status_before}

        if locked_report is not None:
            new_status = (
                Report.Status.DISMISSED
                if action == ModerationAction.ActionType.DISMISS_REPORT.value
                else Report.Status.ACTIONED
            )
            locked_report.status = new_status
            locked_report.resolved_at = now
            locked_report.resolved_by = actor_user
            locked_report.save(
                update_fields=[
                    "status",
                    "resolved_at",
                    "resolved_by",
                    "updated_at",
                ]
            )
            before_state["report_status"] = report_status_before
            after_state["report_status"] = new_status

        record = record_action(
            report=locked_report,
            actor=actor_user,
            action_type=action,
            notes=normalized_notes,
            target_content_type=action_ct,
            object_id=action_oid,
            target_user=action_target_user,
            source=source_value,
            reason_code=reason_code,
            before_state=before_state,
            after_state=after_state,
        )

        if locked_report is not None and requested_report is not None:
            requested_report.status = locked_report.status
            requested_report.resolved_at = locked_report.resolved_at
            requested_report.resolved_by_id = locked_report.resolved_by_id

    if locked_report is not None:
        logger.info(
            "moderation.report.resolved",
            extra={
                "report_id": locked_report.pk,
                "status": locked_report.status,
                "actor_id": actor_user.pk if actor_user is not None else None,
                "action_type": action,
            },
        )
    return record
