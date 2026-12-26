"""Tests for nexopia.logging_filters Celery task-arg redaction."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from nexopia.logging_filters import (
    SENSITIVE_CELERY_TASK_NAMES,
    RedactCeleryTaskArgsFilter,
    _redact_nested,
    _redacted_context,
    install_celery_log_redaction,
)

REDACTED = "<redacted>"
SENSITIVE = "identity.tasks.send_email_verification"
BENIGN = "forum.tasks.sync_likes_to_db"


def _record(args=None, data=None):
    record = logging.LogRecord(
        name="celery.app.trace",
        level=logging.INFO,
        pathname="trace.py",
        lineno=1,
        msg="Task %s",
        args=args,
        exc_info=None,
    )
    if data is not None:
        record.data = data
    return record


class _FakeHandler(logging.Handler):
    def emit(self, record):
        pass


@pytest.mark.parametrize(
    "context",
    [
        {"name": BENIGN, "args": (1, 2)},
        {"args": (1, 2)},
        {"name": 42, "args": (1,)},
        {},
    ],
)
def test_redacted_context_ignores_non_sensitive(context):
    assert _redacted_context(context) is None


def test_redacted_context_masks_args_and_kwargs():
    context = {"name": SENSITIVE, "args": ("user@x", "token"), "kwargs": {"token": "t"}}
    redacted = _redacted_context(context)
    assert redacted is not None
    assert redacted["args"] == REDACTED
    assert redacted["kwargs"] == REDACTED
    assert redacted["name"] == SENSITIVE
    assert context["args"] == ("user@x", "token")  # original untouched


@pytest.mark.parametrize("sensitive", sorted(SENSITIVE_CELERY_TASK_NAMES))
def test_all_sensitive_tasks_redacted(sensitive):
    redacted = _redacted_context({"name": sensitive, "args": ("secret",)})
    assert redacted == {"name": sensitive, "args": REDACTED}


def test_redacted_context_without_args_passes_through_copy():
    redacted = _redacted_context({"name": SENSITIVE, "id": "abc"})
    assert redacted == {"name": SENSITIVE, "id": "abc"}


@pytest.mark.parametrize(
    ("value", "expected", "changed"),
    [
        (
            {"name": SENSITIVE, "args": (1,)},
            {"name": SENSITIVE, "args": REDACTED},
            True,
        ),
        ({"name": BENIGN, "args": (1,)}, {"name": BENIGN, "args": (1,)}, False),
        (
            ("x", {"name": SENSITIVE, "args": (1,)}),
            ("x", {"name": SENSITIVE, "args": REDACTED}),
            True,
        ),
        (
            [{"name": SENSITIVE, "kwargs": {}}],
            [{"name": SENSITIVE, "kwargs": REDACTED}],
            True,
        ),
        ((1, 2, 3), (1, 2, 3), False),
        ("plain", "plain", False),
        (42, 42, False),
        (None, None, False),
    ],
)
def test_redact_nested(value, expected, changed):
    assert _redact_nested(value) == (expected, changed)


def test_filter_redacts_record_data_and_args():
    record = _record(
        args=({"name": SENSITIVE, "args": ("secret-token",)},),
        data={"name": SENSITIVE, "kwargs": {"email": "a@b.c"}},
    )
    assert RedactCeleryTaskArgsFilter().filter(record) is True
    # LogRecord unwraps a one-element args tuple into the bare mapping.
    assert record.args == {"name": SENSITIVE, "args": REDACTED}
    assert record.data == {"name": SENSITIVE, "kwargs": REDACTED}


def test_filter_leaves_benign_records_alone():
    record = _record(args=(BENIGN,), data={"name": BENIGN, "args": (1,)})
    assert RedactCeleryTaskArgsFilter().filter(record) is True
    assert record.args == (BENIGN,)
    assert record.data == {"name": BENIGN, "args": (1,)}


def test_filter_without_data_attribute():
    record = _record(args=(SENSITIVE,))
    assert RedactCeleryTaskArgsFilter().filter(record) is True
    assert record.args == (SENSITIVE,)
    assert not hasattr(record, "data")


def test_install_adds_filter_to_loggers_and_handlers():
    handler = _FakeHandler()
    loggers = {
        name: logging.getLogger(name)
        for name in (
            "",
            "celery",
            "celery.task",
            "celery.redirected",
            "celery.app.trace",
            "celery.worker.strategy",
            "celery.worker.request",
            "celery.worker.control",
        )
    }
    loggers["celery"].handlers.append(handler)
    try:
        install_celery_log_redaction()
        for logger in loggers.values():
            assert any(
                isinstance(f, RedactCeleryTaskArgsFilter) for f in logger.filters
            )
        assert any(isinstance(f, RedactCeleryTaskArgsFilter) for f in handler.filters)
    finally:
        loggers["celery"].handlers.remove(handler)
        for logger in loggers.values():
            logger.filters = [
                f
                for f in logger.filters
                if not isinstance(f, RedactCeleryTaskArgsFilter)
            ]
        handler.filters = [
            f for f in handler.filters if not isinstance(f, RedactCeleryTaskArgsFilter)
        ]


def test_install_is_idempotent():
    logger = logging.getLogger("celery.task")
    try:
        install_celery_log_redaction()
        install_celery_log_redaction()
        count = sum(isinstance(f, RedactCeleryTaskArgsFilter) for f in logger.filters)
        assert count == 1
    finally:
        logger.filters = [
            f for f in logger.filters if not isinstance(f, RedactCeleryTaskArgsFilter)
        ]


def test_install_ignores_targets_without_add_filter():
    targets = [SimpleNamespace(filters=[], handlers=[]) for _ in range(8)]

    def fake_get_logger(name: str = "") -> SimpleNamespace:
        return targets[0] if name == "" else targets[1]

    with patch(
        "nexopia.logging_filters.logging.getLogger", side_effect=fake_get_logger
    ):
        install_celery_log_redaction()

    assert all(target.filters == [] for target in targets)
