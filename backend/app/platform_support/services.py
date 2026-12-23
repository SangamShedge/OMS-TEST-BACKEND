"""Platform support (batch 34): ticket rules. Views stay thin."""
import os
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import PlatformSupportSettings, PlatformTicket, PlatformTicketAttachment, PlatformTicketMessage

OPEN_STATUSES = ("OPEN", "IN_PROGRESS", "WAITING_ON_CUSTOMER")
ALLOWED_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".heic", ".gif", ".txt", ".csv", ".log", ".xlsx", ".xls",
               ".docx", ".doc"}
MAX_FILE_MB = 5
MAX_FILES = 5


class SupportError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def get_settings():
    obj = PlatformSupportSettings.objects.order_by("id").first()
    return obj or PlatformSupportSettings.objects.create()


def super_admins():
    return list(get_user_model().objects.filter(is_superuser=True, is_active=True))


def _choice(value, choices, field, errors, default):
    v = str(value or default).upper()
    if v not in dict(choices):
        errors[field] = [f"Use one of {', '.join(dict(choices))}."]
    return v


def set_due_dates(t, st=None):
    st = st or get_settings()
    base = t.created_at or timezone.now()
    fr = (st.first_response_hours or {}).get(t.priority)
    rs = (st.resolution_hours or {}).get(t.priority)
    t.first_response_due = base + timedelta(hours=float(fr)) if fr else None
    t.resolution_due = base + timedelta(hours=float(rs)) if rs else None


def overdue_info(t, now=None):
    now = now or timezone.now()
    if t.first_responded_at is None and t.first_response_due and now > t.first_response_due \
            and t.status in OPEN_STATUSES:
        return True, "FIRST_RESPONSE"
    if t.status in OPEN_STATUSES and t.resolution_due and now > t.resolution_due:
        return True, "RESOLUTION"
    return False, None


def overdue_q(now=None):
    now = now or timezone.now()
    return (Q(status__in=OPEN_STATUSES) & (Q(first_responded_at__isnull=True, first_response_due__lt=now)
                                           | Q(resolution_due__lt=now)))


def check_files(files):
    files = [f for f in files if f]
    if len(files) > MAX_FILES:
        raise SupportError("Validation failed.", {"attachments": [f"At most {MAX_FILES} files."]})
    for f in files:
        ext = os.path.splitext(f.name or "")[1].lower()
        if ext not in ALLOWED_EXT:
            raise SupportError("Validation failed.", {"attachments": [f"{f.name}: file type not allowed."]})
        if f.size > MAX_FILE_MB * 1024 * 1024:
            raise SupportError("Validation failed.", {"attachments": [f"{f.name}: larger than {MAX_FILE_MB} MB."]})
    return files


def save_files(ticket, message, files, user):
    from common.s3_utils import upload_to_s3
    out = []
    for f in files:
        key = upload_to_s3(file=f, folder=f"platform_support/{ticket.organization_id}/{ticket.id}")
        out.append(PlatformTicketAttachment.objects.create(
            ticket=ticket, message=message, file_key=key, file_name=(f.name or "file")[:255],
            file_size=f.size or 0, content_type=(getattr(f, "content_type", "") or "")[:100], uploaded_by=user))
    return out


def _notify(users, event, title, body, t):
    from app.communications.notification_service import notify
    users = [u for u in users if u]
    if users:
        transaction.on_commit(lambda: notify(users=users, event_code=event, title=title, body=body,
                                             reference_type="platform_ticket", reference_id=t.id,
                                             priority="HIGH" if t.priority == "URGENT" else "NORMAL"))


def customer_users(t):
    users = {u.id: u for u in (t.raised_by, t.organization.owner) if u and u.is_active}
    return list(users.values())


def support_targets(t):
    return [t.assigned_to] if t.assigned_to_id else super_admins()


@transaction.atomic
def create_ticket(organization, user, data, files):
    errors = {}
    category = _choice(data.get("category"), PlatformTicket.CATEGORY_CHOICES, "category", errors, "OTHER")
    priority = _choice(data.get("priority"), PlatformTicket.PRIORITY_CHOICES, "priority", errors, "NORMAL")
    source = _choice(data.get("source"), PlatformTicket.SOURCE_CHOICES, "source", errors, "WEB")
    subject = str(data.get("subject") or "").strip()
    description = str(data.get("description") or "").strip()
    if not subject:
        errors["subject"] = ["Required."]
    elif len(subject) > 200:
        errors["subject"] = ["At most 200 characters."]
    if not description:
        errors["description"] = ["Describe the problem."]
    if errors:
        raise SupportError("Validation failed.", errors)
    files = check_files(files)
    t = PlatformTicket.objects.create(
        organization=organization, raised_by=user, category=category, priority=priority, subject=subject,
        description=description[:20000], source=source, module=str(data.get("module") or "")[:60],
        page_url=str(data.get("page_url") or "")[:300], app_version=str(data.get("app_version") or "")[:30])
    from common.numbering import document_number     # batch 51: PT260001 (platform-wide)
    t.number = document_number(None, "PT", PlatformTicket, "number")
    set_due_dates(t)
    t.save(update_fields=["number", "first_response_due", "resolution_due"])
    save_files(t, None, files, user)
    _notify(super_admins(), "PLATFORM_TICKET_NEW", f"New support ticket {t.number}",
            f"{organization.organization_name}: [{t.get_priority_display()}] {subject}", t)
    # Batch 59: also by email when the event is switched on (urgent tickets by default)
    try:
        from .alerts import _email
        ev = "TICKET_URGENT" if t.priority == "URGENT" else "TICKET_NEW"
        body = (f"{organization.organization_name}: [{t.get_priority_display()}] {subject}\n"
                f"Category: {t.get_category_display()}\n\n{description[:1500]}")
        transaction.on_commit(lambda: _email(ev, f"{'Urgent ticket' if ev == 'TICKET_URGENT' else 'New ticket'} "
                                                 f"{t.number}", body))
    except Exception:
        pass
    return t


@transaction.atomic
def customer_reply(t, user, body, files):
    t = PlatformTicket.objects.select_for_update().get(pk=t.pk)
    body = str(body or "").strip()
    if t.status == "CLOSED":
        raise SupportError("This ticket is closed; raise a new one.")
    if not body:
        raise SupportError("Validation failed.", {"body": ["Write a message."]})
    files = check_files(files)
    msg = PlatformTicketMessage.objects.create(ticket=t, author=user, body=body[:20000])
    save_files(t, msg, files, user)
    if t.status in ("WAITING_ON_CUSTOMER", "RESOLVED"):
        t.status = "IN_PROGRESS" if t.assigned_to_id else "OPEN"
        t.resolved_at = None
    t.waiting_since = None
    t.last_activity_at = timezone.now()
    t.save()
    _notify(support_targets(t), "PLATFORM_TICKET_REPLY", f"Customer replied on {t.number}", body[:140], t)
    return msg


@transaction.atomic
def support_reply(t, user, body, internal, files, set_status=None):
    t = PlatformTicket.objects.select_for_update().get(pk=t.pk)
    body = str(body or "").strip()
    if not body:
        raise SupportError("Validation failed.", {"body": ["Write a message."]})
    files = check_files(files)
    msg = PlatformTicketMessage.objects.create(ticket=t, author=user, body=body[:20000], from_support=True,
                                               is_internal=bool(internal))
    save_files(t, msg, files, user)
    now = timezone.now()
    if not internal:
        if t.first_responded_at is None:
            t.first_responded_at = now
        if t.status in ("OPEN", "CLOSED"):
            t.status, t.closed_at, t.closed_reason = "IN_PROGRESS", None, ""
        if not t.assigned_to_id:
            t.assigned_to = user
    t.last_activity_at = now
    t.save()
    if set_status:
        change_status(t, user, set_status)
        t.refresh_from_db()
    if not internal:
        _notify(customer_users(t), "PLATFORM_TICKET_REPLY", f"Reply from support on {t.number}", body[:140], t)
    return msg


def change_status(t, user, new, by_support=True, reason=""):
    if new not in dict(PlatformTicket.STATUS_CHOICES):
        raise SupportError("Validation failed.", {"status": [f"Use one of {', '.join(dict(PlatformTicket.STATUS_CHOICES))}."]})
    if new == t.status:
        return t
    now = timezone.now()
    t.status = new
    if new == "WAITING_ON_CUSTOMER":
        t.waiting_since = now
    else:
        t.waiting_since = None
    if new == "RESOLVED":
        t.resolved_at = now
    elif new in ("OPEN", "IN_PROGRESS"):
        t.resolved_at, t.closed_at, t.closed_reason = None, None, ""
    if new == "CLOSED":
        t.closed_at, t.closed_reason = now, reason or ("SUPPORT" if by_support else "CUSTOMER")
    t.last_activity_at = now
    t.save()
    if by_support:
        _notify(customer_users(t), "PLATFORM_TICKET_STATUS", f"{t.number}: {t.get_status_display()}",
                t.subject[:140], t)
    else:
        _notify(support_targets(t), "PLATFORM_TICKET_STATUS", f"{t.number}: {t.get_status_display()} by customer",
                t.subject[:140], t)
    return t


def auto_close(now=None):
    """Waiting on customer / resolved with no activity for auto_close_days -> CLOSED (AUTO)."""
    now = now or timezone.now()
    st = get_settings()
    cut = now - timedelta(days=st.auto_close_days)
    n = 0
    for t in PlatformTicket.objects.filter(Q(status="WAITING_ON_CUSTOMER", waiting_since__lt=cut)
                                           | Q(status="RESOLVED", resolved_at__lt=cut)):
        with transaction.atomic():
            change_status(t, None, "CLOSED", by_support=True, reason="AUTO")
        n += 1
    return n
