import logging

from celery import shared_task

from .dispatcher import process_disbursement, reconcile_due
from .services import S  # noqa: F401  (kept for imports elsewhere)

logger = logging.getLogger(__name__)


@shared_task
def submit_disbursement(attempt_id):
    """Celery path. Same code as the inline fallback and the sweep (dispatcher.process_disbursement)."""
    return process_disbursement(attempt_id)


@shared_task
def reconcile_disbursements():
    """Celery Beat path. Same sweep as the API self-healing and the management command."""
    return reconcile_due(limit=100)
