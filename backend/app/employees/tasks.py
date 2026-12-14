from celery import shared_task


@shared_task
def probation_reminder_task():
    """Batch 29: daily probation review reminders."""
    from .probation import send_probation_reminders
    return send_probation_reminders()


@shared_task
def document_expiry_reminder_task():
    """Batch 45: daily reminders for employee documents expiring within 30 days."""
    from .documents import send_expiry_reminders
    return send_expiry_reminders()


@shared_task
def employment_end_reminder_task():
    """Batch 46: daily reminders for internships / contracts ending within 30 days."""
    from .lifecycle import send_end_reminders
    return send_end_reminders()
