"""
Batch 57: "Request a demo / free trial" (signup_mode REQUEST). A visitor's request is only a lead: nothing is
created until the super admin approves it (company + owner login + chosen plan / trial; the owner gets a
set-password link) or links it to a company created by hand.
"""
import logging
import re
import secrets
from datetime import timedelta

from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.utils import timezone

from .models import DemoRequest, PlatformSubscriptionSettings
from .services import SubscriptionError, event

logger = logging.getLogger(__name__)
CODE_MINUTES = 10
MAX_TRIES = 5
MAX_RESENDS = 5
RESEND_GAP_SECONDS = 60
STATUSES = dict(DemoRequest.STATUS_CHOICES)


def _client(request):
    ip = (request.META.get("HTTP_X_FORWARDED_FOR") or request.META.get("REMOTE_ADDR") or "").split(",")[0].strip()
    return ip[:45], (request.META.get("HTTP_USER_AGENT") or "")[:300]


def _check_mode():
    if PlatformSubscriptionSettings.get().signup_mode != "REQUEST":
        raise SubscriptionError("Requests are not open. Please contact us directly.", http_status=403)


def _send(email, code):
    try:
        from app.accounts.services import send_otp_email
        send_otp_email(email, code, purpose="EMAIL_VERIFICATION", minutes=CODE_MINUTES)
    except Exception:
        logger.exception("Demo request code email failed for %s", email)


def submit(data, request):
    _check_mode()
    d = {k: str(data.get(k) or "").strip() for k in ("company_name", "contact_name", "email", "mobile",
                                                    "employee_count", "city", "preferred_time", "message", "source")}
    d["email"] = d["email"].lower()
    d["mobile"] = re.sub(r"\D", "", d["mobile"])
    if len(d["mobile"]) == 12 and d["mobile"].startswith("91"):
        d["mobile"] = d["mobile"][2:]
    errors = {}
    if len(d["company_name"]) < 2:
        errors["company_name"] = ["Required."]
    if not d["contact_name"]:
        errors["contact_name"] = ["Required."]
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", d["email"]):
        errors["email"] = ["Enter a valid email."]
    if len(d["mobile"]) != 10:
        errors["mobile"] = ["Enter a 10-digit mobile number."]
    if len(d["message"]) > 2000:
        errors["message"] = ["Up to 2000 characters."]
    for k, n in (("company_name", 200), ("contact_name", 150), ("employee_count", 20), ("city", 100),
                 ("preferred_time", 100), ("source", 100)):
        d[k] = d[k][:n]
    if errors:
        raise SubscriptionError("Validation failed.", errors)
    recent = DemoRequest.objects.filter(email__iexact=d["email"], status__in=("NEW", "CONTACTED", "DEMO_DONE"),
                                        created_at__gte=timezone.now() - timedelta(days=30)).exists()
    if recent:
        raise SubscriptionError("We already have your request. Our team will contact you soon.")
    code = f"{secrets.randbelow(1000000):06d}"
    ip, ua = _client(request)
    now = timezone.now()
    with transaction.atomic():
        DemoRequest.objects.filter(email__iexact=d["email"], status="UNVERIFIED").delete()
        lead = DemoRequest.objects.create(
            token=secrets.token_urlsafe(32), **d, otp_hash=make_password(code),
            otp_expires_at=now + timedelta(minutes=CODE_MINUTES), last_sent_at=now, ip=ip, user_agent=ua)
        transaction.on_commit(lambda: _send(d["email"], code))
    return lead


def _open(token):
    lead = DemoRequest.objects.select_for_update().filter(token=str(token or ""), status="UNVERIFIED").first()
    if lead is None or lead.created_at < timezone.now() - timedelta(hours=24):
        raise SubscriptionError("This request has expired. Please send it again.", http_status=410)
    return lead


@transaction.atomic
def resend(token):
    _check_mode()
    lead = _open(token)
    now = timezone.now()
    if lead.resends >= MAX_RESENDS:
        raise SubscriptionError("Too many codes sent. Please try again later.", http_status=429)
    if lead.last_sent_at and (now - lead.last_sent_at).total_seconds() < RESEND_GAP_SECONDS:
        raise SubscriptionError("Please wait a minute before asking for a new code.", http_status=429)
    code = f"{secrets.randbelow(1000000):06d}"
    lead.otp_hash, lead.otp_expires_at, lead.last_sent_at = make_password(code), now + timedelta(minutes=CODE_MINUTES), now
    lead.resends, lead.attempts = lead.resends + 1, 0
    lead.save(update_fields=["otp_hash", "otp_expires_at", "last_sent_at", "resends", "attempts"])
    email = lead.email
    transaction.on_commit(lambda: _send(email, code))
    return lead


def verify(token, code):
    """Right code -> the lead becomes NEW (visible to the super admin, who is notified)."""
    _check_mode()
    with transaction.atomic():
        lead = _open(token)
        if lead.attempts >= MAX_TRIES:
            raise SubscriptionError("Too many wrong codes. Ask for a new code.", http_status=429)
        if lead.otp_expires_at and timezone.now() > lead.otp_expires_at:
            raise SubscriptionError("The code has expired. Ask for a new code.")
        if not check_password(str(code or "").strip(), lead.otp_hash):
            lead.attempts += 1
            lead.save(update_fields=["attempts"])
            left = MAX_TRIES - lead.attempts
            raise SubscriptionError(f"Wrong code. {left} tries left." if left else "Wrong code. Ask for a new code.")
        lead.status, lead.verified_at, lead.otp_hash = "NEW", timezone.now(), ""
        lead.save(update_fields=["status", "verified_at", "otp_hash"])
        transaction.on_commit(lambda: _tell_admins(lead))
    return lead


def _tell_admins(lead):
    from app.accounts.models import User
    from app.communications.notification_service import notify
    admins = list(User.objects.filter(is_superuser=True, is_active=True))
    body = (f"{lead.company_name} — {lead.contact_name} ({lead.email}, {lead.mobile})"
            + (f", {lead.employee_count} employees" if lead.employee_count else ""))
    if admins:
        try:
            notify(users=admins, event_code="DEMO_REQUEST", title="New demo / trial request", body=body,
                   reference_type="demo_request", reference_id=lead.id)
        except Exception:
            logger.exception("Lead notice failed")
    # Batch 59: email to the platform alert addresses
    try:
        from app.platform_support.alerts import _email
        _email("LEAD_NEW", f"New demo / trial request: {lead.company_name}", body,
               lines=[x for x in (f"City: {lead.city}" if lead.city else "",
                                  f"Preferred time: {lead.preferred_time}" if getattr(lead, "preferred_time", "") else "",
                                  f"Message: {lead.message}" if getattr(lead, "message", "") else "") if x])
    except Exception:
        logger.exception("Lead email failed")


# ---------------------------------------------------------------- super admin
def lead_row(lead, full=False):
    row = {"id": lead.id, "company_name": lead.company_name, "contact_name": lead.contact_name, "email": lead.email,
           "mobile": lead.mobile, "employee_count": lead.employee_count or None, "city": lead.city or None,
           "status": lead.status, "status_label": STATUSES.get(lead.status), "follow_up_on": lead.follow_up_on,
           "follow_up_due": bool(lead.follow_up_on and lead.follow_up_on <= timezone.localdate()),
           "organization_id": lead.organization_id, "created_at": lead.created_at, "verified_at": lead.verified_at,
           "updated_at": lead.updated_at}
    if full:
        row.update({"preferred_time": lead.preferred_time or None, "message": lead.message or None,
                    "source": lead.source or None, "notes": lead.notes, "reject_reason": lead.reject_reason or None,
                    "ip": lead.ip or None})
    return row


def update(lead, user, status=None, follow_up_on=None, note=None, clear_follow_up=False):
    if lead.status in ("APPROVED", "REJECTED", "UNVERIFIED") and status:
        raise SubscriptionError(f"This request is {STATUSES[lead.status].lower()}.")
    if status and status not in ("NEW", "CONTACTED", "DEMO_DONE"):
        raise SubscriptionError("Validation failed.", {"status": ["NEW, CONTACTED or DEMO_DONE (use approve / "
                                                                  "reject for the others)."]})
    fields = ["updated_by", "updated_at"]
    if status:
        lead.status = status
        fields.append("status")
    if follow_up_on is not None or clear_follow_up:
        lead.follow_up_on = None if clear_follow_up else follow_up_on
        fields.append("follow_up_on")
    if note:
        lead.notes = list(lead.notes or []) + [{"text": str(note)[:2000], "by": (user.get_full_name() or user.username),
                                                "at": timezone.now().isoformat()}]
        fields.append("notes")
    lead.updated_by = user
    lead.save(update_fields=fields)
    return lead


def approve(lead, user, plan, trial_days=0, period_end=None, organization_name=None, base_url=""):
    """Create the company + owner from the lead; plan: trial N days | ACTIVE until period_end (paid offline) |
    waiting for the first payment. The owner is emailed a temporary password + set-password link."""
    from .services import assign_plan, start_unpaid
    from .signup import create_company
    if lead.status not in ("NEW", "CONTACTED", "DEMO_DONE"):
        raise SubscriptionError(f"This request is {STATUSES[lead.status].lower()}.")
    if not plan.is_active:
        raise SubscriptionError("Validation failed.", {"plan_id": ["This plan is switched off."]})
    name = (organization_name or lead.company_name).strip()
    parts = lead.contact_name.split(" ", 1)
    with transaction.atomic():
        owner, org = create_company(name, parts[0], parts[1] if len(parts) > 1 else "", lead.email, lead.mobile,
                                    None, actor=user, start_trial=False)
        if trial_days:
            assign_plan(org, plan, user, status="TRIAL", trial_days=int(trial_days), reason=f"Demo request {lead.id}")
        elif period_end:
            assign_plan(org, plan, user, status="ACTIVE", period_end=period_end, reason=f"Demo request {lead.id}")
        else:
            start_unpaid(org, plan, user, reason=f"Demo request {lead.id}")
        lead.status, lead.organization, lead.updated_by = "APPROVED", org, user
        lead.save(update_fields=["status", "organization", "updated_by", "updated_at"])
        event(org, "LEAD_CONVERTED", f"Company created from the demo request of {lead.contact_name}.", user,
              {"lead_id": lead.id}, visible=False)
        _welcome(owner, org, base_url)
    return org


def _welcome(user, org, base_url):
    """Temporary password + set-password link by email (same email as the owner sign-in help)."""
    from django.conf import settings

    from app.accounts.password_setup import issue, mark_temporary
    from app.employees.services import _temporary_password
    password = _temporary_password()
    user.set_password(password)
    user.save(update_fields=["password"])
    mark_temporary(user)
    link = issue(user, base_url)

    def send(uid=user.pk, pwd=password, url=link, oid=org.pk):
        from app.accounts.models import Organization, User
        from common.emails import send_branded_email
        u, o = User.objects.get(pk=uid), Organization.objects.get(pk=oid)
        frontend = (getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
        try:
            send_branded_email(to=u.email, subject=f"Your {o.organization_name} account is ready",
                               template="employee_account_created.html", organization=o,
                               context={"first_name": u.first_name, "last_name": u.last_name, "username": u.username,
                                        "email": u.email, "password": pwd, "employee_code": u.username,
                                        "organization_name": o.organization_name,
                                        "login_url": f"{frontend}/login" if frontend else "",
                                        "set_password_url": url, "link_hours": 72})
        except Exception:
            logger.exception("Welcome email failed for user %s", uid)
    transaction.on_commit(send)


def reject(lead, user, reason, send_email=False):
    if lead.status in ("APPROVED", "REJECTED"):
        raise SubscriptionError(f"This request is {STATUSES[lead.status].lower()}.")
    if not (reason or "").strip():
        raise SubscriptionError("Validation failed.", {"reason": ["Say why (kept in the record)."]})
    lead.status, lead.reject_reason, lead.updated_by = "REJECTED", reason.strip(), user
    lead.save(update_fields=["status", "reject_reason", "updated_by", "updated_at"])
    if send_email:
        email, name = lead.email, lead.contact_name

        def send():
            try:
                from django.conf import settings
                from django.core.mail import send_mail
                send_mail("About your demo request", f"Hello {name},\n\nThank you for your interest. We are not able "
                          f"to go ahead with your request at this time.\n\nRegards", settings.DEFAULT_FROM_EMAIL,
                          [email], fail_silently=True)
            except Exception:
                logger.exception("Reject email failed")
        transaction.on_commit(send)
    return lead


def link(lead, org, user):
    if lead.status in ("APPROVED", "REJECTED", "UNVERIFIED"):
        raise SubscriptionError(f"This request is {STATUSES[lead.status].lower()}.")
    lead.status, lead.organization, lead.updated_by = "APPROVED", org, user
    lead.save(update_fields=["status", "organization", "updated_by", "updated_at"])
    event(org, "LEAD_CONVERTED", f"Linked to the demo request of {lead.contact_name}.", user, {"lead_id": lead.id},
          visible=False)
    return lead
