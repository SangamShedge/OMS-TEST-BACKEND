"""Batch 45: employee document expiry reminders."""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import EmployeeDocument


def send_expiry_reminders(days=30, dry_run=False, today=None):
    from app.approvals.engine import _users_with_code
    from app.communications.notification_service import notify
    today = today or timezone.localdate()
    qs = (EmployeeDocument.objects.filter(employee__is_active=True, expiry_date__isnull=False,
                                          employee__organization__is_active=True,     # batch 50
                                          expiry_date__lte=today + timedelta(days=max(days, 0)))
          .select_related("employee", "employee__user", "employee__organization"))
    count = 0
    hr_cache = {}
    for doc in qs.iterator(chunk_size=500):
        if doc.expiry_reminder_sent_for == doc.expiry_date:
            continue
        count += 1
        if dry_run:
            continue
        emp, org = doc.employee, doc.employee.organization
        left = (doc.expiry_date - today).days
        when = f"expired on {doc.expiry_date:%d %b %Y}" if left < 0 else (
            "expires today" if left == 0 else f"expires on {doc.expiry_date:%d %b %Y} ({left} day(s))")
        title = doc.title or "Document"
        if org.id not in hr_cache:
            hr_cache[org.id] = list(_users_with_code(org, "employee.update"))
        with transaction.atomic():
            if emp.user_id:
                notify(users=[emp.user], event_code="DOCUMENT_EXPIRING", title="Your document is expiring",
                       body=f"'{title}' {when}. Please give HR the renewed document.",
                       reference_type="employee_document", reference_id=doc.id)
            hr = [u for u in hr_cache[org.id] if u.id != emp.user_id]
            if hr:
                notify(users=hr, event_code="DOCUMENT_EXPIRING", title="Employee document expiring",
                       body=f"{emp.first_name} {emp.last_name or ''} ({emp.employee_code}): '{title}' {when}.",
                       reference_type="employee_document", reference_id=doc.id)
            EmployeeDocument.objects.filter(id=doc.id).update(expiry_reminder_sent_for=doc.expiry_date)
    return count
