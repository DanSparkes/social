"""Logging filters that keep credentials out of framework log records."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

SENSITIVE_CELERY_TASK_NAMES: frozenset[str] = frozenset(
    {
        "identity.tasks.send_email_verification",
        "identity.tasks.send_password_reset_email",
    }
)
SENSITIVE_CELERY_LOGGER_NAMES: tuple[str, ...] = (
    "celery.app.trace",
    "celery.worker.strategy",
    "celery.worker.request",
    "celery.worker.control",
)
_REDACTED = "<redacted>"


def _redacted_context(context: Mapping[str, Any]) -> dict[str, Any] | None:
    name = context.get("name")
    if not isinstance(name, str) or name not in SENSITIVE_CELERY_TASK_NAMES:
        return None
    redacted = dict(context)
    for key in ("args", "kwargs"):
        if key in redacted:
            redacted[key] = _REDACTED
    return redacted


def _redact_nested(value: Any) -> tuple[Any, bool]:
    if isinstance(value, Mapping):
        redacted = _redacted_context(value)
        return (redacted, True) if redacted is not None else (value, False)
    if isinstance(value, (tuple, list)):
        changed = False
        items = []
        for item in value:
            new_item, item_changed = _redact_nested(item)
            items.append(new_item)
            changed = changed or item_changed
        if not changed:
            return value, False
        return type(value)(items), True
    return value, False


class RedactCeleryTaskArgsFilter(logging.Filter):
    """Redact auth token task args from Celery log records.

    Celery logs task ``args``/``kwargs`` reprs from the task trace and worker
    receive paths in the LogRecord ``data`` extra and in ``record.args`` (a
    context mapping or a tuple containing one). Keep tokens and reset links
    out of logs while preserving message formatting and task id/name.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        new_data, data_changed = _redact_nested(getattr(record, "data", None))
        new_args, args_changed = _redact_nested(record.args)
        if data_changed:
            record.data = new_data
        if args_changed:
            record.args = new_args
        return True


def _has_redaction_filter(target: Any) -> bool:
    return any(
        isinstance(existing, RedactCeleryTaskArgsFilter)
        for existing in getattr(target, "filters", ())
    )


def _add_redaction_filter(target: Any) -> None:
    add_filter = getattr(target, "addFilter", None)
    if callable(add_filter) and not _has_redaction_filter(target):
        add_filter(RedactCeleryTaskArgsFilter())


def install_celery_log_redaction(*args: Any, **kwargs: Any) -> None:
    """Install redaction on Celery loggers and handlers."""
    targets: list[Any] = [
        logging.getLogger(),
        logging.getLogger("celery"),
        logging.getLogger("celery.task"),
        logging.getLogger("celery.redirected"),
    ]
    targets.extend(logging.getLogger(name) for name in SENSITIVE_CELERY_LOGGER_NAMES)
    seen: set[int] = set()
    for target in targets:
        for candidate in (target, *getattr(target, "handlers", ())):
            if id(candidate) in seen:
                continue
            seen.add(id(candidate))
            _add_redaction_filter(candidate)
