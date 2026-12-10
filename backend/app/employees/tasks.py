from celery import shared_task


@shared_task
def probation_reminder_task():
    """Batch 29: daily probation review reminders."""
    from .probation import send_probation_reminders
    return send_probation_reminders()
