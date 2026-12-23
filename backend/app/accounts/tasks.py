from celery import shared_task


@shared_task(name="app.accounts.tasks.apply_organization_status_task")
def apply_organization_status_task():
    """Batch 50: daily — approved company status requests whose effective date has come."""
    from .org_status import apply_due
    return {"applied": apply_due()}


@shared_task(name="app.accounts.tasks.temp_password_reminder_task")
def temp_password_reminder_task():
    """Batch 51: daily — one reminder to people still on the emailed temporary password after 7 days."""
    from .password_setup import send_reminders
    return {"reminded": send_reminders()}


@shared_task(name="app.accounts.tasks.database_auto_backup_task")
def database_auto_backup_task():
    """Batch 60, daily ~01:15: automatic database backup when switched on in backup settings."""
    from .backup_services import run_auto_backup
    return run_auto_backup()
