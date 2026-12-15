"""
Company status (batch 50).

  ACTIVE     normal.
  SUSPENDED  temporary stop (owner's DEACTIVATE request, or the super admin, e.g. non-payment).
  CLOSED     the company left. Data is kept (payroll / tax / PF records must be kept for years); the super
             admin can still reactivate it.

The owner never switches the company off directly: he sends a request (reason required, optional document,
optional effective date). The super admin approves (applied now, or on the effective date by the daily task)
or rejects it, and can also suspend / close / reactivate directly with a reason. Every change is logged.

While not ACTIVE: nobody can use company endpoints; the owner can still sign in, see the status and ask for
reactivation; other people get "Your company account is deactivated..." at sign-in; scheduled jobs skip it.
"""
import os
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Organization, OrganizationMembership, OrganizationStatusLog, OrganizationStatusRequest

DOC_EXT = {".pdf", ".jpg", ".jpeg", ".png"}
DOC_MAX = 10 * 1024 * 1024
MAX_AHEAD_DAYS = 90
TARGET = {"DEACTIVATE": "SUSPENDED", "CLOSE": "CLOSED", "REACTIVATE": "ACTIVE"}
LABEL = {"ACTIVE": "active", "SUSPENDED": "suspended", "CLOSED": "closed"}


class StatusError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def effective_status(org):
    """Older rows: is_active False with the default status -> SUSPENDED."""
    if org.status == "ACTIVE" and not org.is_active:
        return "SUSPENDED"
    if org.status != "ACTIVE" and org.is_active:
        return "ACTIVE"
    return org.status


def blocked_message(status):
    word = "closed" if status == "CLOSED" else "deactivated"
    return f"Your company account is {word}. Contact your administrator."


def inactive_membership_org(user):
    """The not-active company this user belongs to when he has no active one (else None)."""
    if user is None or not user.is_authenticated or user.is_superuser:
        return None
    if OrganizationMembership.objects.filter(user=user, is_active=True, organization__is_active=True).exists():
        return None
    if Organization.objects.filter(owner=user, is_active=True).exists():
        return None
    m = (OrganizationMembership.objects.filter(user=user, is_active=True, organization__is_active=False)
         .select_related("organization").order_by("-organization__status_changed_at").first())
    if m:
        return m.organization
    return Organization.objects.filter(owner=user, is_active=False).order_by("-status_changed_at").first()


def sign_in_block(user):
    """None = may sign in. Else (message, organization) for people of a stopped company who are not its owner."""
    org = inactive_membership_org(user)
    if org is None or org.owner_id == user.id:
        return None
    return blocked_message(effective_status(org)), org


def status_brief(org, user=None):
    st = effective_status(org)
    pending = org.status_requests.filter(status__in=("PENDING", "APPROVED"), applied_at__isnull=True).first()
    return {"id": org.id, "name": org.organization_name, "status": st,
            "reason": org.status_reason or None, "changed_at": org.status_changed_at,
            "is_owner": bool(user and org.owner_id == user.id),
            "message": None if st == "ACTIVE" else blocked_message(st),
            "open_request": request_row(pending) if pending else None}


def request_row(r, with_org=False):
    doc = None
    if r.document:
        try:
            from common.s3_utils import get_s3_file_url
            doc = get_s3_file_url(r.document)
        except Exception:
            doc = None
    row = {"id": r.id, "request_type": r.request_type, "request_type_label": r.get_request_type_display(),
           "reason": r.reason, "document": doc, "effective_date": r.effective_date, "status": r.status,
           "requested_by_name": _name(r.requested_by), "review_note": r.review_note or None,
           "reviewed_by_name": _name(r.reviewed_by), "reviewed_at": r.reviewed_at, "applied_at": r.applied_at,
           "created_at": r.created_at}
    if with_org:
        o = r.organization
        row["organization"] = {"id": o.id, "name": o.organization_name, "status": effective_status(o),
                               "owner_name": _name(o.owner), "owner_email": o.owner.email if o.owner else None}
    return row


def log_row(l):
    return {"id": l.id, "from_status": l.from_status, "to_status": l.to_status, "reason": l.reason or None,
            "request_id": l.request_id, "changed_by_name": _name(l.changed_by), "created_at": l.created_at}


def _name(u):
    return (u.get_full_name() or u.username) if u else None


def impact(org):
    from app.employees.models import Employee
    return {"active_employees": Employee.objects.filter(organization=org, is_active=True).count(),
            "people_with_login": OrganizationMembership.objects.filter(organization=org, is_active=True).count()}


def owned_org(user, organization_id=None):
    qs = Organization.objects.filter(owner=user)
    if organization_id:
        return qs.filter(id=organization_id).first()
    active = qs.filter(is_active=True)
    if active.count() == 1:
        return active.first()
    if not active.exists() and qs.count() == 1:
        return qs.first()
    return None


def create_request(org, user, data, document=None):
    rtype = str(data.get("request_type") or "").upper()
    st = effective_status(org)
    errors = {}
    if rtype not in TARGET:
        errors["request_type"] = ["DEACTIVATE, CLOSE or REACTIVATE."]
    elif rtype == "REACTIVATE" and st == "ACTIVE":
        errors["request_type"] = ["The company is already active."]
    elif rtype != "REACTIVATE" and st != "ACTIVE":
        errors["request_type"] = [f"The company is already {LABEL[st]}."]
    elif rtype == "DEACTIVATE" and st == "SUSPENDED":
        errors["request_type"] = ["The company is already suspended."]
    reason = str(data.get("reason") or "").strip()
    if not 10 <= len(reason) <= 2000:
        errors["reason"] = ["Explain the reason (10-2000 characters)."]
    eff = None
    if data.get("effective_date") not in (None, ""):
        from datetime import date
        try:
            eff = date.fromisoformat(str(data.get("effective_date"))[:10])
        except ValueError:
            errors["effective_date"] = ["YYYY-MM-DD."]
        else:
            today = timezone.localdate()
            if rtype == "REACTIVATE":
                errors["effective_date"] = ["Reactivation applies when approved."]
            elif not today <= eff <= today + timedelta(days=MAX_AHEAD_DAYS):
                errors["effective_date"] = [f"From today to {MAX_AHEAD_DAYS} days ahead."]
    if document is not None:
        ext = os.path.splitext(document.name or "")[1].lower()
        if ext not in DOC_EXT or (document.size or 0) > DOC_MAX:
            errors["document"] = ["PDF, JPG or PNG up to 10 MB."]
    if errors:
        raise StatusError("Validation failed.", errors)
    if org.status_requests.filter(status="PENDING").exists() or \
            org.status_requests.filter(status="APPROVED", applied_at__isnull=True).exists():
        raise StatusError("A request is already open for this company. Cancel it first.")
    key = None
    if document is not None:
        from common.s3_utils import upload_to_s3
        key = upload_to_s3(file=document, folder="organizations/status_requests")
    return OrganizationStatusRequest.objects.create(organization=org, request_type=rtype, reason=reason,
                                                    document=key, effective_date=eff, requested_by=user)


def apply(org, to_status, reason, user=None, request_obj=None):
    """Change the status now; log; tell the right people. Returns the log row."""
    from app.communications.notification_service import notify

    with transaction.atomic():
        org = Organization.objects.select_for_update().get(pk=org.pk)
        frm = effective_status(org)
        if frm == to_status:
            raise StatusError(f"The company is already {LABEL[to_status]}.")
        org.status, org.is_active = to_status, to_status == "ACTIVE"
        org.status_reason = "" if to_status == "ACTIVE" else reason
        org.status_changed_at, org.status_changed_by = timezone.now(), user
        org.save(update_fields=["status", "is_active", "status_reason", "status_changed_at", "status_changed_by",
                                "updated_at"])
        log = OrganizationStatusLog.objects.create(organization=org, from_status=frm, to_status=to_status,
                                                   reason=reason, request=request_obj, changed_by=user)
        if request_obj is not None:
            request_obj.applied_at = timezone.now()
            request_obj.save(update_fields=["applied_at"])
        owner = org.owner
        if to_status == "ACTIVE":
            users = list({m.user for m in OrganizationMembership.objects.filter(
                organization=org, is_active=True, user__is_active=True).select_related("user")})
            if users:
                transaction.on_commit(lambda: notify(
                    users=users, event_code="ORGANIZATION_REACTIVATED", title=f"{org.organization_name} is active again",
                    body="Your company account is active again. You can use the app as before.",
                    reference_type="organization", reference_id=org.id))
        elif owner:
            transaction.on_commit(lambda: notify(
                users=owner, event_code="ORGANIZATION_STATUS_CHANGED",
                title=f"{org.organization_name} is {LABEL[to_status]}",
                body=(f"Reason: {reason}" if reason else "") + " Data is kept. You can ask for reactivation.",
                reference_type="organization", reference_id=org.id))
    return log


def review(req, user, approve, note):
    if req.status != "PENDING":
        raise StatusError("This request was already handled.")
    note = (note or "").strip()
    if not approve and len(note) < 3:
        raise StatusError("Validation failed.", {"review_note": ["Tell the owner why it is rejected."]})
    from app.communications.notification_service import notify
    req.status = "APPROVED" if approve else "REJECTED"
    req.reviewed_by, req.reviewed_at, req.review_note = user, timezone.now(), note
    req.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_note"])
    org = req.organization
    applied = False
    if approve and (req.effective_date is None or req.effective_date <= timezone.localdate()):
        apply(org, TARGET[req.request_type], req.reason, user, req)
        applied = True
    if org.owner and not (approve and applied and req.request_type == "REACTIVATE"):
        what = req.get_request_type_display().lower()
        body = (f"Approved; it applies on {req.effective_date:%d %b %Y}." if approve and not applied else
                "Approved and applied." if approve else f"Rejected: {note}")
        transaction.on_commit(lambda: notify(
            users=org.owner, event_code="ORGANIZATION_REQUEST_REVIEWED", title=f"Your {what} request",
            body=body, reference_type="organization_status_request", reference_id=req.id))
    return req, applied


def apply_due(today=None):
    """Daily: approved requests whose effective date has come."""
    today = today or timezone.localdate()
    done = 0
    for req in (OrganizationStatusRequest.objects.filter(status="APPROVED", applied_at__isnull=True,
                                                         effective_date__lte=today)
                .select_related("organization")):
        try:
            apply(req.organization, TARGET[req.request_type], req.reason, req.reviewed_by, req)
            done += 1
        except StatusError:
            req.applied_at = timezone.now()            # already in that state: close the request
            req.save(update_fields=["applied_at"])
    return done


def notify_super_admins(req):
    from django.contrib.auth import get_user_model

    from app.communications.notification_service import notify
    users = list(get_user_model().objects.filter(is_superuser=True, is_active=True))
    if users:
        o = req.organization
        transaction.on_commit(lambda: notify(
            users=users, event_code="ORGANIZATION_STATUS_REQUESTED",
            title=f"{o.organization_name}: {req.get_request_type_display().lower()} request",
            body=req.reason[:200], reference_type="organization_status_request", reference_id=req.id))


def org_filter(qs, status=None, q=None):
    if status:
        qs = qs.filter(status=status) if status != "ACTIVE" else qs.filter(is_active=True)
    if q:
        qs = qs.filter(Q(organization_name__icontains=q) | Q(organization_code__codecontains=q))
    return qs
