import logging
import os

from celery import Celery, signals
from nexopia.logging_filters import install_celery_log_redaction

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "nexopia.settings")

app = Celery("nexopia")

app.config_from_object("django.conf:settings", namespace="CELERY")

app.autodiscover_tasks()

install_celery_log_redaction()
signals.after_setup_logger.connect(
    install_celery_log_redaction,
    weak=False,
    dispatch_uid="nexopia.logging_filters.after_setup_logger",
)
signals.after_setup_task_logger.connect(
    install_celery_log_redaction,
    weak=False,
    dispatch_uid="nexopia.logging_filters.after_setup_task_logger",
)


@app.task(bind=True, ignore_result=True)
def debug_task(self):
    """Sanity-check task that prints its own request info."""
    logging.debug(f"Request: {self.request!r}")
