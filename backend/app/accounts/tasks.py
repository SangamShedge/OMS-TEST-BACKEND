from celery import shared_task


@shared_task(name="app.accounts.tasks.apply_organization_status_task")
def apply_organization_status_task():
    """Batch 50: daily — approved company status requests whose effective date has come."""
    from .org_status import apply_due
    return {"applied": apply_due()}
