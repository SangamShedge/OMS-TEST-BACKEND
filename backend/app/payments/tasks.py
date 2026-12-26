"""Batch 64: nightly project payments — Overdue status, then automatic client reminders."""
import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task
def payment_daily_task():
    from django.utils import timezone

    from app.accounts.models import Organization
    from .models import PaymentReminderSettings
    from .plans import mark_overdue, run_reminders

    today = timezone.localdate()
    overdue = mark_overdue(today)
    totals = {"overdue_marked": overdue, "sent": 0, "failed": 0, "skipped": 0}
    org_ids = PaymentReminderSettings.objects.filter(auto_reminders=True).values_list("organization_id", flat=True)
    for org in Organization.objects.filter(id__in=list(org_ids)):
        try:
            r = run_reminders(org, today)
            for k in ("sent", "failed", "skipped"):
                totals[k] += r[k]
        except Exception:
            logger.exception("Payment reminders failed for organization %s", org.pk)
    return totals
