"""Outcome notifications for report-linked moderation actions.

Connected to ``ModerationAction`` post_save in ``ModerationConfig.ready()``.
Reporter and (when distinct) reported-author notifications use the generic
``moderation_action`` verb with no target, so render-time URL resolution falls
back safely to the notifications page. Payloads carry ids and the action type
only: staff notes and reporter identity are never sent to the reported author.
Dispatch is best-effort and must never roll back the moderation transaction.
"""

from __future__ import annotations

import logging
from typing import Any

from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from moderation.models import ModerationAction, Report

logger = logging.getLogger(__name__)

__all__ = [
    "handle_moderation_action_post_save",
    "notify_report_outcome",
]


def _saved_user_id(user: object) -> int | None:
    pk = getattr(user, "pk", None)
    if isinstance(pk, int) and not isinstance(pk, bool) and pk > 0:
        return pk
    return None


def _resolve_reporter(report: Report) -> Any | None:
    if report.reporter_id is None:
        return None
    try:
        reporter = report.reporter
    except ObjectDoesNotExist:
        return None
    return reporter if _saved_user_id(reporter) is not None else None


def _resolve_reported_author(action: ModerationAction, report: Report) -> Any | None:
    if action.target_user_id is not None:
        try:
            target_user = action.target_user
        except ObjectDoesNotExist:
            target_user = None
        if _saved_user_id(target_user) is not None:
            return target_user
    try:
        content_object = report.content_object
    except (AttributeError, ObjectDoesNotExist, TypeError, ValueError):
        return None
    if content_object is None:
        return None
    user_model = get_user_model()
    if isinstance(content_object, user_model):
        return content_object if _saved_user_id(content_object) is not None else None
    author = getattr(content_object, "author", None)
    if isinstance(author, user_model) and _saved_user_id(author) is not None:
        return author
    return None


def _resolve_actor(action: ModerationAction) -> Any | None:
    if action.actor_id is None:
        return None
    try:
        actor = action.actor
    except ObjectDoesNotExist:
        return None
    return actor if _saved_user_id(actor) is not None else None


def _already_notified(action_id: int, recipient_id: int) -> bool:
    from dashboard.models import Notification

    return Notification.objects.filter(
        recipient_id=recipient_id,
        verb=Notification.Verb.MODERATION_ACTION,
        content_type__isnull=True,
        object_id__isnull=True,
        data__action_id=action_id,
    ).exists()


def _notification_payload(
    action: ModerationAction,
    *,
    action_id: int,
    report_id: int,
    include_report: bool,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "action_id": action_id,
        "action_type": action.action_type,
    }
    if include_report:
        payload["report_id"] = report_id
    return payload


def _notify_recipient(
    action: ModerationAction,
    *,
    action_id: int,
    report_id: int,
    recipient: Any,
    role: str,
) -> bool:
    recipient_id = _saved_user_id(recipient)
    if recipient_id is None:
        logger.warning(
            "moderation.notification.recipient_missing",
            extra={
                "action_id": action_id,
                "report_id": report_id,
                "recipient_role": role,
            },
        )
        return False
    payload = _notification_payload(
        action,
        action_id=action_id,
        report_id=report_id,
        include_report=role == "reporter",
    )
    try:
        with transaction.atomic():
            if _already_notified(action_id, recipient_id):
                logger.info(
                    "moderation.notification.skipped_duplicate",
                    extra={
                        "action_id": action_id,
                        "report_id": report_id,
                        "recipient_id": recipient_id,
                        "recipient_role": role,
                    },
                )
                return False
            from dashboard.models import Notification
            from dashboard.notifications import notify

            # Never expose the actor (possibly the reporter) to the author.
            actor = _resolve_actor(action) if role == "reporter" else None
            notification = notify(
                recipient,
                Notification.Verb.MODERATION_ACTION,
                actor=actor,
                target=None,
                data=payload,
            )
    except Exception as exc:
        logger.warning(
            "moderation.notification.failed",
            extra={
                "action_id": action_id,
                "report_id": report_id,
                "recipient_id": recipient_id,
                "recipient_role": role,
                "error_type": type(exc).__name__,
            },
        )
        return False
    if notification is None:
        logger.info(
            "moderation.notification.not_created",
            extra={
                "action_id": action_id,
                "report_id": report_id,
                "recipient_id": recipient_id,
                "recipient_role": role,
            },
        )
        return False
    logger.info(
        "moderation.notification.dispatched",
        extra={
            "notification_id": notification.pk,
            "action_id": action_id,
            "report_id": report_id,
            "recipient_id": recipient_id,
            "recipient_role": role,
        },
    )
    return True


def notify_report_outcome(action: ModerationAction) -> int:
    """Notify recipients about a report-linked moderation action.

    Returns the number of notifications created. Failures are caught and
    logged with numeric ids so the surrounding moderation action still commits.
    """
    action_id = action.pk
    report_id = action.report_id
    if action_id is None or report_id is None:
        return 0
    try:
        with transaction.atomic():
            report = (
                Report.objects.select_related("reporter").filter(pk=report_id).first()
            )
            if report is None:
                logger.warning(
                    "moderation.notification.report_missing",
                    extra={"action_id": action_id, "report_id": report_id},
                )
                return 0
            reporter = _resolve_reporter(report)
            reporter_id = _saved_user_id(reporter)
            if reporter is None or reporter_id is None:
                logger.warning(
                    "moderation.notification.reporter_missing",
                    extra={"action_id": action_id, "report_id": report_id},
                )
            author = _resolve_reported_author(action, report)
            author_id = _saved_user_id(author)
            recipients: list[tuple[str, Any]] = []
            if reporter is not None and reporter_id is not None:
                recipients.append(("reporter", reporter))
            if (
                author is not None
                and author_id is not None
                and author_id != reporter_id
            ):
                recipients.append(("author", author))
            created = 0
            for role, recipient in recipients:
                if _notify_recipient(
                    action,
                    action_id=action_id,
                    report_id=report_id,
                    recipient=recipient,
                    role=role,
                ):
                    created += 1
            return created
    except Exception as exc:
        logger.warning(
            "moderation.notification.dispatch_failed",
            extra={
                "action_id": action_id,
                "report_id": report_id,
                "error_type": type(exc).__name__,
            },
        )
        return 0


def handle_moderation_action_post_save(
    sender: object,
    instance: ModerationAction,
    created: bool,
    raw: bool,
    **kwargs: object,
) -> None:
    """Post-save receiver that notifies report outcomes for new actions."""
    del sender, kwargs
    if raw or not created:
        return
    notify_report_outcome(instance)
