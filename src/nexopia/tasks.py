import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task(name="nexopia.tasks.ping")
def ping():
    """
    Lightweight smoke-test task.

    Usage from a Django shell:
        >>> from nexopia.tasks import ping
        >>> result = ping.delay()
        >>> result.get(timeout=5)
        'pong'
    """
    logger.info("ping task executed successfully")
    return "pong"
