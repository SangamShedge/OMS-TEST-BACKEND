"""Batch 64: daily asset document expiry reminders."""
from celery import shared_task


@shared_task
def asset_document_expiry_task():
    from .documents import send_expiry_reminders
    return send_expiry_reminders()
