"""
Batch 46: employment type, job history (promotion / transfer / role / manager / type change), end-date
reminders for interns and contract staff, internship / experience certificate PDF.
"""
from datetime import date, timedelta

from django.db import transaction
from django.utils import timezone

from .models import Employee, EmploymentEvent

TRACKED = ("designation_ref", "department_ref", "branch", "reports_to", "employment_type", "employment_end_date")
LABELS = {"designation_ref": "Designation", "department_ref": "Department", "branch": "Branch",
          "reports_to": "Reporting manager", "employment_type": "Employment type",
          "employment_end_date": "End date"}
FIXED_TERM = ("INTERN", "CONTRACT", "CONSULTANT")


class LifecycleError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def _label(emp, field):
    v = getattr(emp, field)
    if v is None:
        return None
    if field == "reports_to":
        return f"{v.first_name} {v.last_name or ''} ({v.employee_code})".strip()
    if field in ("designation_ref", "department_ref", "branch"):
        return getattr(v, "name", str(v))
    if field == "employment_type":
        return dict(Employee.EMPLOYMENT_TYPE_CHOICES).get(v, v)
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


def snapshot(emp):
    return {f: _label(emp, f) for f in TRACKED}


def diff(before, after):
    return {f: {"old": before.get(f), "new": after.get(f)} for f in TRACKED if before.get(f) != after.get(f)}


def guess_event(changes, old_type=None, new_type=None):
    if "employment_type" in changes:
        if old_type in FIXED_TERM and new_type in ("FULL_TIME", "PART_TIME"):
            return "CONVERSION"
        return "TYPE_CHANGE"
    if "branch" in changes:
        return "TRANSFER"
    if "designation_ref" in changes or "department_ref" in changes:
        return "ROLE_CHANGE"
    if "reports_to" in changes:
        return "MANAGER_CHANGE"
    return "OTHER"


def record_event(employee, event_type, effective_date, changes, note="", user=None, letter=None):
    return EmploymentEvent.objects.create(
        organization=employee.organization, employee=employee, event_type=event_type,
        effective_date=effective_date or timezone.localdate(), changes=changes or {}, note=(note or "")[:2000],
        letter=letter, created_by=user)


def record_update(employee_before_snapshot, employee, user, note=""):
    """Called by employees/update/: one history row when a tracked field changed."""
    after = snapshot(employee)
    changes = diff(employee_before_snapshot, after)
    if not changes:
        return None
    rev = {v: k for k, v in Employee.EMPLOYMENT_TYPE_CHOICES}
    old_t = rev.get((changes.get("employment_type") or {}).get("old"))
    new_t = rev.get((changes.get("employment_type") or {}).get("new"))
    return record_event(employee, guess_event(changes, old_t, new_t), timezone.localdate(), changes,
                        note or "Changed in the employee record.", user)


def validate_type_and_end(employment_type, end_date, joining_date=None):
    errors = {}
    codes = {c for c, _l in Employee.EMPLOYMENT_TYPE_CHOICES}
    if employment_type not in codes:
        errors["employment_type"] = ["Use " + ", ".join(sorted(codes)) + "."]
    if end_date and joining_date and end_date < joining_date:
        errors["employment_end_date"] = ["Cannot be before the joining date."]
    return errors


@transaction.atomic
def job_change(employee, data, user, letter=None):
    """
    #A employees/job-change/: apply designation / department / branch / manager / employment type / end date
    together and record one history row. data holds ids (designation_id ...) and event_type, effective_date, note.
    """
    from app.accounts.models import Branch
    from .models import Department, Designation
    org = employee.organization
    errors = {}
    ev = str(data.get("event_type") or "").upper()
    valid_events = {c for c, _l in EmploymentEvent.EVENT_CHOICES} - {"JOINED"}
    if ev and ev not in valid_events:
        errors["event_type"] = ["Use " + ", ".join(sorted(valid_events)) + "."]
    try:
        eff = date.fromisoformat(str(data.get("effective_date"))) if data.get("effective_date") \
            else timezone.localdate()
    except ValueError:
        errors["effective_date"] = ["Use YYYY-MM-DD."]
        eff = None
    before = snapshot(employee)
    old_type = employee.employment_type

    def pick(key, model, field, extra=None):
        if key not in data:
            return
        pk = data.get(key)
        if pk in (None, ""):
            if field in ("reports_to", "branch"):
                setattr(employee, field, None)
                return
            errors[key] = ["Required."]
            return
        qs = model.objects.filter(id=pk, organization=org)
        if extra:
            qs = qs.filter(**extra)
        obj = qs.first()
        if obj is None:
            errors[key] = ["Not found."]
            return
        setattr(employee, field, obj)

    pick("designation_id", Designation, "designation_ref", {"is_active": True})
    pick("department_id", Department, "department_ref", {"is_active": True})
    pick("branch_id", Branch, "branch")
    if "reports_to_id" in data:
        rid = data.get("reports_to_id")
        if rid in (None, ""):
            employee.reports_to = None
        else:
            mgr = Employee.objects.filter(id=rid, organization=org, is_active=True).first()
            if mgr is None or mgr.id == employee.id:
                errors["reports_to_id"] = ["Pick another active employee."]
            else:
                employee.reports_to = mgr
    if "employment_type" in data:
        employee.employment_type = str(data.get("employment_type") or "").upper()
    if "employment_end_date" in data:
        v = data.get("employment_end_date")
        if v in (None, ""):
            employee.employment_end_date = None
        else:
            try:
                employee.employment_end_date = date.fromisoformat(str(v))
            except ValueError:
                errors["employment_end_date"] = ["Use YYYY-MM-DD."]
    if employee.employment_type in ("FULL_TIME", "PART_TIME") and old_type in FIXED_TERM \
            and "employment_end_date" not in data:
        employee.employment_end_date = None          # converted: no end date any more
    errors.update(validate_type_and_end(employee.employment_type, employee.employment_end_date
                                        if not isinstance(employee.employment_end_date, str) else None,
                                        employee.joining_date))
    if errors:
        raise LifecycleError("Validation failed.", errors)
    after = snapshot(employee)
    changes = diff(before, after)
    if not changes:
        raise LifecycleError("Nothing changes.", {"detail": ["Send at least one new value."]})
    # Keep the plain-text copies used by older screens in step.
    if employee.designation_ref_id:
        employee.designation = employee.designation_ref.name
    if employee.department_ref_id:
        employee.department = employee.department_ref.name
    employee.updated_by = user
    employee.save()
    event = record_event(employee, ev or guess_event(changes, old_type, employee.employment_type), eff, changes,
                         data.get("note") or "", user, letter)
    return employee, event


def event_row(e):
    return {
        "id": e.id, "event_type": e.event_type, "event_label": e.get_event_type_display(),
        "effective_date": e.effective_date,
        "changes": [{"field": f, "label": LABELS.get(f, f), "old": c.get("old"), "new": c.get("new")}
                    for f, c in (e.changes or {}).items()],
        "note": e.note, "letter": e.letter.name if e.letter else None,
        "created_by_name": (e.created_by.get_full_name() or e.created_by.username) if e.created_by else None,
        "created_at": e.created_at,
    }


def history(employee):
    rows = [event_row(e) for e in employee.employment_events.select_related("created_by")]
    if employee.joining_date and not any(r["event_type"] == "JOINED" for r in rows):
        rows.append({"id": None, "event_type": "JOINED", "event_label": "Joined",
                     "effective_date": employee.joining_date, "changes": [], "note": "", "letter": None,
                     "created_by_name": None, "created_at": None})
    return rows


# ---------------------------------------------------------------- end date reminders
def send_end_reminders(days=30, dry_run=False, today=None):
    """Interns / contract staff whose employment_end_date is within `days` (once per end date)."""
    from app.approvals.engine import _users_with_code
    from app.communications.notification_service import notify
    today = today or timezone.localdate()
    qs = (Employee.objects.filter(is_active=True, employment_status="ACTIVE", employment_end_date__isnull=False,
                                  organization__is_active=True,                       # batch 50
                                  employment_end_date__lte=today + timedelta(days=max(days, 0)))
          .select_related("organization", "user"))
    count, hr_cache = 0, {}
    for emp in qs.iterator(chunk_size=500):
        if emp.end_reminder_sent_for == emp.employment_end_date:
            continue
        count += 1
        if dry_run:
            continue
        left = (emp.employment_end_date - today).days
        when = (f"ended on {emp.employment_end_date:%d %b %Y}" if left < 0 else
                "ends today" if left == 0 else f"ends on {emp.employment_end_date:%d %b %Y} ({left} day(s))")
        kind = emp.get_employment_type_display().lower()
        org = emp.organization
        if org.id not in hr_cache:
            hr_cache[org.id] = list(_users_with_code(org, "employee.update"))
        with transaction.atomic():
            hr = [u for u in hr_cache[org.id] if u.id != emp.user_id]
            if hr:
                notify(users=hr, event_code="EMPLOYMENT_ENDING", title=f"{kind.title()} period ending",
                       body=f"{emp.first_name} {emp.last_name or ''} ({emp.employee_code}): {kind} period {when}. "
                            f"Extend, convert or start the exit.",
                       reference_type="employee", reference_id=emp.id)
            if emp.user_id:
                notify(users=[emp.user], event_code="EMPLOYMENT_ENDING", title=f"Your {kind} period",
                       body=f"Your {kind} period {when}. HR will contact you.",
                       reference_type="employee", reference_id=emp.id)
            Employee.objects.filter(id=emp.id).update(end_reminder_sent_for=emp.employment_end_date)
    return count


# ---------------------------------------------------------------- certificate PDF
CERT_KINDS = ("INTERNSHIP", "EXPERIENCE")


def was_intern(employee):
    if employee.employment_type == "INTERN":
        return True
    for e in employee.employment_events.all():
        if (e.changes or {}).get("employment_type", {}).get("old") == "Intern":
            return True
    return False


def certificate_context(employee, kind, from_date=None, to_date=None, issue_date=None):
    from common.branding import get_organization_branding, load_organization_logo
    org = employee.organization
    branding = get_organization_branding(org)
    logo, _n, mime = load_organization_logo(org, as_base64=True)
    if kind == "INTERNSHIP":
        default_to = employee.employment_end_date
        for e in employee.employment_events.all():
            if e.event_type == "CONVERSION":
                default_to = e.effective_date - timedelta(days=1)
                break
    else:
        default_to = employee.resignation_date or employee.employment_end_date
    start = from_date or employee.joining_date
    end = to_date or default_to or timezone.localdate()
    he = {"MALE": ("He", "his"), "FEMALE": ("She", "her")}.get(employee.gender or "", ("They", "their"))
    return {
        **branding, "logo_data": logo, "logo_mime": mime or "image/png", "kind": kind,
        "title": "Internship Certificate" if kind == "INTERNSHIP" else "Experience Certificate",
        "name": " ".join(p for p in (employee.first_name, employee.middle_name, employee.last_name) if p),
        "employee_code": employee.employee_code,
        "designation": employee.designation_ref.name if employee.designation_ref_id else (employee.designation or ""),
        "department": employee.department_ref.name if employee.department_ref_id else (employee.department or ""),
        "from_date": start, "to_date": end, "issue_date": issue_date or timezone.localdate(),
        "pronoun": he[0], "possessive": he[1], "still_working": end >= timezone.localdate() and kind == "EXPERIENCE",
        "reference": f"{employee.employee_code}/{'INT' if kind == 'INTERNSHIP' else 'EXP'}/"
                     f"{(issue_date or timezone.localdate()):%Y%m%d}",
    }


def render_certificate(context):
    from django.template.loader import render_to_string
    from weasyprint import HTML
    return HTML(string=render_to_string("employee_certificate.html", context)).write_pdf()


def certificate_filename(employee, kind):
    return f"{'Internship' if kind == 'INTERNSHIP' else 'Experience'}_Certificate_{employee.employee_code}.pdf"
