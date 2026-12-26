"""Batch 64: asset documents (upload / list / delete) and the expiry reminder."""
import os
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import AssetDocument

ALLOWED_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".heic", ".doc", ".docx", ".xls", ".xlsx", ".txt"}
MAX_MB = 10
REMIND_DAYS = 30
TYPES = [c for c, _ in AssetDocument.TYPE_CHOICES]


def file_error(f):
    if f is None:
        return "Choose a file."
    ext = os.path.splitext(f.name or "")[1].lower()
    if ext not in ALLOWED_EXT:
        return "This file type is not allowed. Use " + ", ".join(sorted(ALLOWED_EXT)) + "."
    if (f.size or 0) > MAX_MB * 1024 * 1024:
        return f"The file is too big. Max {MAX_MB} MB."
    return None


def expiry_state(doc, today=None):
    if not doc.expiry_date:
        return None, None
    today = today or timezone.localdate()
    left = (doc.expiry_date - today).days
    if left < 0:
        return "EXPIRED", left
    return ("EXPIRING_SOON" if left <= REMIND_DAYS else "VALID"), left


def doc_data(doc, today=None):
    from common.s3_utils import get_s3_file_url
    state, left = expiry_state(doc, today)
    return {"id": doc.id, "asset_id": doc.asset_id, "title": doc.title, "doc_type": doc.doc_type,
            "doc_type_label": doc.get_doc_type_display(), "file": get_s3_file_url(doc.file.name) if doc.file else None,
            "expiry_date": str(doc.expiry_date) if doc.expiry_date else None, "expiry_status": state,
            "days_left": left, "notes": doc.notes,
            "uploaded_by": (doc.uploaded_by.get_full_name() or doc.uploaded_by.username) if doc.uploaded_by_id else None,
            "created_at": doc.created_at}


def send_expiry_reminders(days=REMIND_DAYS, today=None):
    """Asset managers (asset.manage) are told once per expiry date. Returns how many documents were reminded."""
    from app.approvals.engine import _users_with_code
    from app.communications.notification_service import notify
    today = today or timezone.localdate()
    qs = (AssetDocument.objects.filter(asset__is_active=True, expiry_date__isnull=False,
                                       organization__is_active=True,
                                       expiry_date__lte=today + timedelta(days=max(days, 0)))
          .select_related("asset", "organization"))
    count, cache = 0, {}
    for doc in qs.iterator(chunk_size=500):
        if doc.expiry_reminder_sent_for == doc.expiry_date:
            continue
        org = doc.organization
        if org.id not in cache:
            cache[org.id] = list(_users_with_code(org, "asset.manage"))
        left = (doc.expiry_date - today).days
        when = f"expired on {doc.expiry_date:%d %b %Y}" if left < 0 else (
            "expires today" if left == 0 else f"expires on {doc.expiry_date:%d %b %Y} ({left} day(s))")
        with transaction.atomic():
            if cache[org.id]:
                notify(users=cache[org.id], event_code="ASSET_DOCUMENT_EXPIRING", title="Asset document expiring",
                       body=f"{doc.asset.asset_code} {doc.asset.name}: {doc.get_doc_type_display().lower()} "
                            f"'{doc.title}' {when}.",
                       reference_type="asset", reference_id=doc.asset_id)
            AssetDocument.objects.filter(id=doc.id).update(expiry_reminder_sent_for=doc.expiry_date)
        count += 1
    return count
