from celery import shared_task


@shared_task(name="app.subscriptions.tasks.subscription_daily_task")
def subscription_daily_task():
    from .daily import run_daily
    return run_daily()


@shared_task(name="app.subscriptions.tasks.data_export_task")
def data_export_task(export_id):
    from .dataprivacy import build_export
    from .models import DataExport
    e = DataExport.objects.filter(id=export_id, status="QUEUED").first()
    return build_export(e).status if e else "skipped"


@shared_task(name="app.subscriptions.tasks.organization_purge_task")
def organization_purge_task(purge_id):
    from .dataprivacy import run_purge
    from .models import OrganizationPurge
    p = OrganizationPurge.objects.filter(id=purge_id, status="QUEUED").first()
    return run_purge(p).status if p else "skipped"
