from celery import shared_task


@shared_task(name="app.platform_support.tasks.auto_close_task")
def auto_close_task():
    """Daily: close tickets waiting on the customer / resolved with no activity for auto_close_days."""
    from .services import auto_close
    return auto_close()
