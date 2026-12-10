from celery import shared_task


@shared_task
def expire_comp_offs_task():
    """Batch 29: daily comp-off expiry."""
    from .comp_off import expire_comp_offs
    return str(expire_comp_offs())
