from celery import shared_task


@shared_task(name="app.subscriptions.tasks.subscription_daily_task")
def subscription_daily_task():
    from .daily import run_daily
    return run_daily()
