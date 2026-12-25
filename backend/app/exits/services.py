"""Exit lifecycle (batch 31). Settlement maths lives in fnf.py."""
from datetime import date, timedelta

from django.db import transaction
from django.utils import timezone

from .models import ExitChecklistItem, ExitRequest, ExitSettings

OPEN = ("PENDING", "APPROVED")


class ExitError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def get_settings(organization):
    obj, _ = ExitSettings.objects.get_or_create(organization=organization)
    return obj


def parse_date(value, field, required=False):
    if value in (None, ""):
        if required:
            raise ExitError("Validation failed.", {field: ["Required (YYYY-MM-DD)."]})
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ExitError("Validation failed.", {field: ["Use YYYY-MM-DD."]})


def notice_days_for(employee, st):
    on_probation = getattr(employee, "confirmation_status", "") == "ON_PROBATION"
    return st.probation_notice_days if on_probation else st.default_notice_days


def shortfall_days(ex):
    if not ex.last_working_day:
        return 0
    served = (ex.last_working_day - ex.submitted_on).days
    return max(0, ex.notice_days - served)


def open_exit(employee):
    return ExitRequest.objects.filter(employee=employee, status__in=OPEN).first()


def _choice(value, choices, field, errors, default=None):
    v = str(value or default or "").upper()
    if v not in dict(choices):
        errors[field] = [f"Use one of {', '.join(dict(choices))}."]
    return v


@transaction.atomic
def create_exit(organization, employee, data, user, *, by_admin=False):
    from app.employees.models import Employee
    Employee.objects.select_for_update().filter(pk=employee.pk).first()
    st = get_settings(organization)
    if not by_admin and not st.allow_employee_resignation:
        raise ExitError("Resignations are not taken in the app here; please speak to HR.")
    if open_exit(employee):
        raise ExitError("There is already an open exit for this employee.")
    if employee.employment_status in ("RESIGNED", "TERMINATED"):
        raise ExitError("This employee has already left.")
    errors = {}
    today = timezone.localdate()
    raw_type = data.get("exit_type")
    if str(raw_type or "").strip().upper() == "DEATH":            # batch 62: old name, now DECEASED
        raw_type = "DECEASED"
    exit_type = _choice(raw_type, ExitRequest.TYPE_CHOICES, "exit_type", errors,
                        "RESIGNATION") if by_admin else "RESIGNATION"
    reason_category = _choice(data.get("reason_category"), ExitRequest.REASON_CHOICES, "reason_category", errors,
                              "OTHER")
    submitted = parse_date(data.get("submitted_on"), "submitted_on") if by_admin else None
    submitted = submitted or today
    notice = data.get("notice_days") if by_admin and data.get("notice_days") not in (None, "") else None
    try:
        notice = int(notice) if notice is not None else notice_days_for(employee, st)
        if not 0 <= notice <= 365:
            raise ValueError
    except (TypeError, ValueError):
        errors["notice_days"] = ["Between 0 and 365."]
        notice = 0
    requested = parse_date(data.get("requested_last_day"), "requested_last_day")
    lwd = parse_date(data.get("last_working_day"), "last_working_day") if by_admin else None
    if requested and requested < submitted:
        errors["requested_last_day"] = ["Cannot be before the date of resignation."]
    if lwd and lwd < submitted - timedelta(days=60):
        errors["last_working_day"] = ["Too far in the past."]
    if not by_admin and not str(data.get("reason") or "").strip():
        errors["reason"] = ["Please give a reason."]
    if errors:
        raise ExitError("Validation failed.", errors)
    return ExitRequest.objects.create(
        organization=organization, employee=employee, exit_type=exit_type,
        initiated_by="ORGANIZATION" if by_admin and exit_type != "RESIGNATION" else "EMPLOYEE",
        reason_category=reason_category, reason=str(data.get("reason") or "").strip()[:4000],
        submitted_on=submitted, notice_days=notice, requested_last_day=requested,
        last_working_day=lwd or requested or (submitted + timedelta(days=notice)),
        is_fixed_term=bool(data.get("is_fixed_term")) if by_admin else False, created_by=user,
    )


def make_checklist(ex):
    st = get_settings(ex.organization)
    if ex.checklist.exists():
        return
    n = 0
    for row in (st.checklist_template or []):
        title = str((row or {}).get("title") or "").strip()
        if title:
            n += 1
            ExitChecklistItem.objects.create(exit=ex, title=title[:200], owner=str(row.get("owner") or "")[:60], sort=n)
    try:
        from app.assets.models import AssetAssignment
        for a in AssetAssignment.objects.filter(employee=ex.employee, returned_on__isnull=True).select_related("asset"):
            n += 1
            ExitChecklistItem.objects.create(exit=ex, title=f"Return asset {a.asset.asset_code} ({a.asset.name})"[:200],
                                             owner="Assets", asset_assignment=a, sort=n)
    except Exception:
        pass


@transaction.atomic
def approve_exit(ex, user, note, last_working_day=None):
    """Final approval: fix the last working day, set employee.resignation_date, make the checklist."""
    from app.employees.models import Employee
    if last_working_day:
        ex.last_working_day = last_working_day
    if not ex.last_working_day:
        raise ExitError("Validation failed.", {"last_working_day": ["Set the last working day."]})
    emp = Employee.objects.select_for_update().get(pk=ex.employee_id)
    ex.previous_resignation_date = emp.resignation_date
    emp.resignation_date = ex.last_working_day
    emp.save(update_fields=["resignation_date"])
    ex.status, ex.reviewed_by, ex.reviewed_at, ex.review_note = "APPROVED", user, timezone.now(), (note or "").strip()
    ex.save()
    make_checklist(ex)
    return ex


@transaction.atomic
def withdraw_exit(ex, user, note=""):
    from app.employees.models import Employee
    if ex.status not in OPEN:
        raise ExitError("Only a pending or approved exit can be withdrawn.")
    settlement = getattr(ex, "settlement", None) if hasattr(ex, "settlement") else None
    if settlement is not None and settlement.status != "DRAFT":
        raise ExitError("The settlement is already approved; reopen it first.")
    if ex.status == "APPROVED":
        if ex.last_working_day and ex.last_working_day < timezone.localdate():
            raise ExitError("The last working day has passed; the exit cannot be withdrawn.")
        emp = Employee.objects.select_for_update().get(pk=ex.employee_id)
        emp.resignation_date = ex.previous_resignation_date
        emp.save(update_fields=["resignation_date"])
        if settlement is not None:
            settlement.delete()
    ex.status, ex.review_note = "WITHDRAWN", (note or ex.review_note or "").strip()
    ex.save()
    return ex


@transaction.atomic
def complete_exit(ex, user):
    from app.employees.models import Employee
    if ex.status != "APPROVED":
        raise ExitError("Only an approved exit can be completed.")
    today = timezone.localdate()
    errors = []
    if ex.last_working_day and ex.last_working_day > today:
        errors.append(f"The last working day ({ex.last_working_day}) has not passed yet.")
    pending = ex.checklist.filter(status="PENDING").count()
    if pending:
        errors.append(f"{pending} checklist item(s) are still pending.")
    s = FnF.get(ex)
    if s is None or s.status != "PAID":
        errors.append("The full & final settlement is not paid yet.")
    if errors:
        raise ExitError("The exit cannot be completed yet.", {"blocking": errors})
    emp = Employee.objects.select_for_update().get(pk=ex.employee_id)
    emp.employment_status = "TERMINATED" if ex.exit_type in ("TERMINATION", "ABSCONDING") else "RESIGNED"
    emp.save(update_fields=["employment_status"])
    ex.status, ex.completed_on, ex.completed_by = "COMPLETED", today, user
    ex.save()
    return ex


class FnF:
    @staticmethod
    def get(ex):
        from .models import FnFSettlement
        return FnFSettlement.objects.filter(exit=ex).first()


def add_working_days(organization, employee, start, n):
    """The n-th working day after start, by the organization calendar (weekly offs / holidays)."""
    from app.attendance.services import get_employee_shift
    from app.calendar_app.services import get_calendar_day
    d, found = start, 0
    for _ in range(60):
        if found >= n:
            break
        d += timedelta(days=1)
        try:
            shift = get_employee_shift(employee, organization, d)
            kind = get_calendar_day(organization=organization, target_date=d, shift=shift, employee=employee)["day_type"]
        except Exception:
            kind = "NO_SHIFT_ASSIGNED"
        if kind == "WORKING_DAY" or (kind == "NO_SHIFT_ASSIGNED" and d.weekday() != 6):
            found += 1
    return d
