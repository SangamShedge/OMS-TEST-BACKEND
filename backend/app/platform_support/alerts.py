"""
Batch 59: alerts for the platform team (super admins).

platform_alert(event, ...)   in-app notification (+ push) to every active super admin (or the given users) and,
                             when the event is in settings.alert_email_events, an email to settings.alert_emails.
check_overdue()              every 15 minutes (beat "platform-ticket-overdue"): tickets past their first-response /
                             resolution due time -> one alert per ticket per stage.
run_daily()                  from the subscription daily job (06:17): lead follow-ups due today, companies at 90 %+
                             storage (company admins + super admins), the optional daily digest email.
Never raises: alerts must not break the action that caused them.
"""
import logging

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

EVENTS = {
    "TICKET_NEW": "New support ticket",
    "TICKET_URGENT": "New urgent support ticket",
    "TICKET_REPLY": "Customer replied on a ticket",
    "TICKET_OVERDUE": "Ticket overdue",
    "LEAD_NEW": "New demo / trial request",
    "LEAD_FOLLOW_UP": "Lead follow-up due today",
    "COMPANY_SIGNUP": "New company signed up",
    "PAYMENT_RECEIVED": "Payment received",
    "PAYMENT_FAILED": "Payment failed",
    "STORAGE_NEAR_QUOTA": "Company near its storage quota",
    "PLAN_CHANGE_REQUEST": "Plan change request",
    "DATA_DELETION_DUE": "Company data deletion due",
    "BACKUP_FAILED": "Automatic database backup failed",          # batch 60: always emailed
}
ALWAYS_EMAIL = {"BACKUP_FAILED"}
STORAGE_WARN_PERCENT = 90


def _settings():
    from .services import get_settings
    return get_settings()


def super_admins():
    from .services import super_admins as su
    return su()


def _email(event, title, body, lines=None):
    st = _settings()
    to = [e for e in (st.alert_emails or []) if e]
    if not to or (event not in (st.alert_email_events or []) and event not in ALWAYS_EMAIL):
        return False
    try:
        from common.emails import send_branded_email
        send_branded_email(to=to, subject=f"[My Office HRMS] {title}", template="platform_alert_email.html",
                           context={"title": title, "body": body, "lines": lines or []}, fail_silently=True)
        return True
    except Exception:                                          # noqa: BLE001
        logger.exception("Platform alert email failed (%s)", event)
        return False


def _send(event, title, body, users, reference_type, reference_id, priority, lines):
    from app.communications.notification_service import notify
    users = [u for u in (users if users is not None else super_admins()) if u]
    if users:
        try:
            notify(users=users, event_code=f"PLATFORM_{event}", title=title, body=body[:500],
                   reference_type=reference_type, reference_id=reference_id, priority=priority)
        except Exception:                                      # noqa: BLE001
            logger.exception("Platform alert notification failed (%s)", event)
    _email(event, title, body, lines)


def platform_alert(event, title, body, *, users=None, reference_type=None, reference_id=None, priority="NORMAL",
                   lines=None, on_commit=True):
    """Tell the platform team. users=None -> every active super admin."""
    args = (event, title, body, users, reference_type, reference_id, priority, lines)
    if on_commit:
        transaction.on_commit(lambda: _send(*args))
    else:
        _send(*args)


# ---------------------------------------------------------------- overdue tickets
def check_overdue(now=None):
    from .models import PlatformTicket
    from .services import OPEN_STATUSES, overdue_info
    now = now or timezone.now()
    sent = 0
    for t in PlatformTicket.objects.filter(status__in=OPEN_STATUSES).select_related("organization", "assigned_to"):
        late, stage = overdue_info(t, now)
        if not late or stage in (t.overdue_alerts or []):
            continue
        t.overdue_alerts = sorted(set(t.overdue_alerts or []) | {stage})
        PlatformTicket.objects.filter(id=t.id).update(overdue_alerts=t.overdue_alerts)
        what = "first reply" if stage == "FIRST_RESPONSE" else "resolution"
        due = t.first_response_due if stage == "FIRST_RESPONSE" else t.resolution_due
        platform_alert("TICKET_OVERDUE", f"Ticket {t.number} overdue ({what})",
                       f"{t.organization.organization_name}: [{t.get_priority_display()}] {t.subject}\n"
                       f"The {what} was due {timezone.localtime(due):%d %b %Y %H:%M}.",
                       users=[t.assigned_to] if t.assigned_to_id and t.assigned_to.is_active else None,
                       reference_type="platform_ticket", reference_id=t.id,
                       priority="HIGH", on_commit=False)
        sent += 1
    return {"overdue_alerts": sent}


# ---------------------------------------------------------------- daily
def lead_follow_ups(today=None):
    from app.subscriptions.models import DemoRequest
    today = today or timezone.localdate()
    leads = list(DemoRequest.objects.filter(follow_up_on=today).exclude(status__in=("APPROVED", "REJECTED", "UNVERIFIED")))
    if leads:
        platform_alert("LEAD_FOLLOW_UP", f"{len(leads)} lead follow-up(s) due today",
                       "Follow up today:", lines=[f"{l.company_name} — {l.contact_name} ({l.mobile}), {l.status}"
                                                  for l in leads[:50]],
                       reference_type="demo_request", reference_id=leads[0].id if len(leads) == 1 else None,
                       on_commit=False)
    return len(leads)


def storage_warnings():
    """Companies at STORAGE_WARN_PERCENT %+ of their quota (latest scan): company admins + super admins."""
    from app.accounts.models import Organization
    from app.subscriptions import services as sub
    rows = []
    for org in Organization.objects.filter(is_active=True):
        try:
            st = sub.storage_for(org)
            quota = (st.get("quota_mb") or 0) * 1048576
            used = st.get("bytes") or 0
        except Exception:                                      # noqa: BLE001
            continue
        if not quota:
            continue
        pct = round(used * 100 / quota, 1)
        if pct < STORAGE_WARN_PERCENT:
            continue
        rows.append((org, pct, used, quota))
        try:
            from app.communications.notification_service import notify
            from app.subscriptions.daily import _people
            notify(users=_people(org), event_code="STORAGE_NEAR_QUOTA",
                   title="Storage almost full" if pct < 100 else "Storage quota reached",
                   body=f"Your company uses {pct}% of its {round(quota / 1073741824, 1)} GB storage. Clean up old "
                        f"files (Storage -> Request clean-up) or upgrade the plan.",
                   reference_type="storage", reference_id=org.id, priority="HIGH" if pct >= 100 else "NORMAL")
        except Exception:                                      # noqa: BLE001
            logger.exception("Storage warning to %s failed", org.id)
    if rows:
        platform_alert("STORAGE_NEAR_QUOTA", f"{len(rows)} compan{'y' if len(rows) == 1 else 'ies'} near the storage quota",
                       "Storage at 90 % or more:",
                       lines=[f"{o.organization_name}: {p}% ({round(u / 1048576)} MB of {round(q / 1048576)} MB)"
                              for o, p, u, q in rows[:50]], on_commit=False)
    return len(rows)


def digest(today=None):
    st = _settings()
    to = [e for e in (st.alert_emails or []) if e]
    if not st.daily_digest or not to:
        return False
    from datetime import timedelta

    from app.subscriptions.models import DemoRequest, Payment
    from .models import PlatformTicket
    from .services import OPEN_STATUSES, overdue_info
    today = today or timezone.localdate()
    since = timezone.now() - timedelta(days=1)
    open_t = list(PlatformTicket.objects.filter(status__in=OPEN_STATUSES).select_related("organization"))
    overdue = [t for t in open_t if overdue_info(t)[0]]
    urgent = [t for t in open_t if t.priority == "URGENT"]
    leads = DemoRequest.objects.filter(created_at__gte=since).exclude(status="UNVERIFIED").count()
    pays = Payment.objects.filter(created_at__gte=since)
    paid = sum(1 for p in pays if p.status == "CAPTURED")
    failed = sum(1 for p in pays if p.status == "FAILED")
    lines = [f"Open tickets: {len(open_t)} (overdue {len(overdue)}, urgent {len(urgent)})",
             f"New leads (24 h): {leads}", f"Payments (24 h): {paid} received, {failed} failed"]
    lines += [f"Overdue: {t.number} {t.organization.organization_name} — {t.subject}" for t in overdue[:20]]
    try:
        from common.emails import send_branded_email
        send_branded_email(to=to, subject=f"[My Office HRMS] Daily summary {today:%d %b %Y}",
                           template="platform_alert_email.html",
                           context={"title": f"Daily summary {today:%d %b %Y}", "body": "", "lines": lines},
                           fail_silently=True)
        return True
    except Exception:                                          # noqa: BLE001
        logger.exception("Daily digest failed")
        return False


def run_daily():
    out = {}
    for name, fn in (("lead_follow_ups", lead_follow_ups), ("storage_warnings", storage_warnings),
                     ("digest", digest)):
        try:
            out[name] = fn()
        except Exception:                                      # noqa: BLE001
            logger.exception("Platform daily step %s failed", name)
            out[name] = "error"
    return out
