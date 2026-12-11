from celery import shared_task


@shared_task(name="app.audit.tasks.purge_audit_logs_task")
def purge_audit_logs_task():
    """Batch 41: daily clean-up of audit entries older than settings.AUDIT_RETENTION_DAYS (365)."""
    from app.audit.services import purge_old_entries
    n, days = purge_old_entries()
    return f"deleted {n} audit entries older than {days} days"
