"""
Comp-off (batch 29). Rules and state changes; views stay thin.

request:  employee worked on a WEEKLY_OFF / HOLIDAY (record PRESENT = 1 day,
          HALF_DAY = 0.5), within comp_off_request_window_days, comp-off enabled,
          one request per date.
approve:  approval engine module COMP_OFF (1 or 2 levels); days added to the
          "Comp Off" leave balance of the credit year (COMP_OFF_CREDIT transaction).
expiry:   expires_on = credited_on + comp_off_expiry_days. Unused days expire
          oldest credit first (COMP_OFF_EXPIRY transaction), lazily on the lists
          and with `python manage.py expire_comp_offs`.

Batch 44b — with payroll extra pay (PayrollSettings.off_day_extra_pay_enabled):
  extra pay only  -> no request: payroll pays off-day work automatically (comp-off requests refused).
  both on         -> payroll pays by default; the employee may ask a comp-off for a day instead (then that
                     day is not paid). Only until the payroll covering that day is finalised.
  Requests are always comp-off (credit_type LEAVE); credit_type PAY rows are no longer created.
"""
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .models import CompOffRequest, EmployeeLeaveBalance, LeaveType

ZERO = Decimal("0")
COMP_OFF_CODE = "COMP_OFF"


class CompOffError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def comp_off_leave_type(organization):
    lt = LeaveType.objects.filter(organization=organization, code=COMP_OFF_CODE).first()
    if lt is None:
        fields = {f.name for f in LeaveType._meta.get_fields()}
        values = {"organization": organization, "name": "Comp Off", "code": COMP_OFF_CODE,
                  "annual_allocation": 0, "is_paid": True, "carry_forward_enabled": True,
                  "prorate_for_joiners": False, "is_active": True}
        lt = LeaveType.objects.create(**{k: v for k, v in values.items() if k in fields})
    return lt


def _settings(organization):
    from app.attendance.services import get_attendance_settings
    return get_attendance_settings(organization)


def request_comp_off(organization, employee, work_date, reason):
    from app.attendance.models import AttendanceRecord
    from app.attendance.services import get_employee_shift
    from app.calendar_app.services import get_calendar_day

    st = _settings(organization)
    mode = off_day_mode(organization, st)
    if mode is None:
        raise CompOffError("Comp-off is not enabled in your organization.")
    if mode == "EXTRA_PAY":
        raise CompOffError("Work on an off day is paid with your salary automatically; no request is needed.")
    today = timezone.localdate()
    if work_date >= today:
        raise CompOffError("Validation failed.", {"work_date": ["Request comp-off after the day is over."]})
    if work_date < today - timedelta(days=st.comp_off_request_window_days):
        raise CompOffError("Validation failed.", {"work_date": [
            f"Comp-off can be requested within {st.comp_off_request_window_days} days of the work."]})
    shift = get_employee_shift(employee, organization, work_date)
    day = get_calendar_day(organization=organization, target_date=work_date, shift=shift, employee=employee)
    if day["day_type"] not in ("WEEKLY_OFF", "HOLIDAY"):
        raise CompOffError("Validation failed.", {"work_date": ["That day was not a weekly off or holiday for you."]})
    if mode == "BOTH":
        from .services import payroll_closed_period
        if payroll_closed_period(employee, work_date, work_date):
            raise CompOffError("Validation failed.", {"work_date": [
                "That day was already paid as extra pay in a finalised payroll; comp-off is no longer possible."]})
    rec = AttendanceRecord.objects.filter(organization=organization, employee=employee, work_date=work_date).first()
    if rec is None or rec.status not in ("PRESENT", "HALF_DAY"):
        raise CompOffError("Validation failed.", {"work_date": ["No present / half-day attendance on that day."]})
    if CompOffRequest.objects.filter(organization=organization, employee=employee, work_date=work_date,
                                     status__in=("PENDING", "APPROVED")).exists():
        raise CompOffError("Validation failed.", {"work_date": ["You already requested comp-off for that day."]})
    return CompOffRequest.objects.create(
        organization=organization, employee=employee, work_date=work_date, day_type=day["day_type"],
        days=Decimal("1") if rec.status == "PRESENT" else Decimal("0.5"), reason=(reason or "").strip(),
        credit_type="LEAVE",
    )


def off_day_mode(organization, st=None):
    """Batch 44b: COMP_OFF, EXTRA_PAY, BOTH or None."""
    st = st or _settings(organization)
    from app.payroll.models import PayrollSettings
    ps = PayrollSettings.objects.filter(organization=organization).first()
    pay = bool(ps and getattr(ps, "off_day_extra_pay_enabled", False))
    if st.comp_off_enabled:
        return "BOTH" if pay else "COMP_OFF"
    return "EXTRA_PAY" if pay else None


@transaction.atomic
def finalize_review(organization, req, approve, note, user):
    """Called after the approval engine said this decision is final."""
    from .services import create_leave_transaction, get_or_create_leave_balance

    req = CompOffRequest.objects.select_for_update().get(pk=req.pk)
    if req.status != "PENDING":
        raise CompOffError(f"This request is already {req.status.lower()}.")
    now = timezone.now()
    req.reviewed_by, req.reviewed_at, req.review_note = user, now, (note or "").strip()
    if not approve:
        req.status = "REJECTED"
        req.save()
        return req
    if req.credit_type == "PAY":                 # batch 44: paid by the next payroll run / F&F, nothing credited
        req.status, req.credited_on = "APPROVED", timezone.localdate()
        req.save()
        return req
    st = _settings(organization)
    today = timezone.localdate()
    lt = comp_off_leave_type(organization)
    balance, _created = get_or_create_leave_balance(req.employee, lt, today.year, created_by=user)
    balance = EmployeeLeaveBalance.objects.select_for_update().get(pk=balance.pk)
    balance.allocated_days += req.days
    balance.save(update_fields=["allocated_days", "updated_at"])
    create_leave_transaction(balance, "COMP_OFF_CREDIT", req.days, created_by=user,
                             remarks=f"Comp-off for work on {req.work_date} ({req.day_type.lower()}).")
    req.status, req.leave_balance, req.credited_on = "APPROVED", balance, today
    req.expires_on = today + timedelta(days=st.comp_off_expiry_days)
    req.save()
    return req


@transaction.atomic
def expire_comp_offs(organization=None, today=None):
    """Expire unused comp-off days, oldest credit first. Returns days expired."""
    from .services import create_leave_transaction

    today = today or timezone.localdate()
    qs = CompOffRequest.objects.filter(status="APPROVED", expiry_processed=False, expires_on__lt=today,
                                       leave_balance__isnull=False)
    if organization is not None:
        qs = qs.filter(organization=organization)
    total = ZERO
    for balance_id in set(qs.values_list("leave_balance_id", flat=True)):
        balance = EmployeeLeaveBalance.objects.select_for_update().get(pk=balance_id)
        alive = CompOffRequest.objects.filter(leave_balance=balance, status="APPROVED",
                                              expires_on__gte=today).aggregate(s=Sum("days"))["s"] or ZERO
        expirable = max(balance.available - alive, ZERO)
        for credit in qs.filter(leave_balance=balance).order_by("credited_on", "id"):
            exp = min(credit.days, expirable)
            expirable -= exp
            credit.expired_days, credit.expiry_processed = exp, True
            credit.save(update_fields=["expired_days", "expiry_processed", "updated_at"])
            if exp > ZERO:
                take = min(exp, balance.allocated_days)
                balance.allocated_days -= take
                balance.save(update_fields=["allocated_days", "updated_at"])
                create_leave_transaction(balance, "COMP_OFF_EXPIRY", -exp,
                                         remarks=f"Comp-off for {credit.work_date} expired on {credit.expires_on}.")
                total += exp
    return total


def summary(organization, employee):
    today = timezone.localdate()
    lt = LeaveType.objects.filter(organization=organization, code=COMP_OFF_CODE).first()
    available = ZERO
    if lt is not None:
        for b in EmployeeLeaveBalance.objects.filter(employee=employee, leave_type=lt):
            available += b.available
    soon = CompOffRequest.objects.filter(organization=organization, employee=employee, status="APPROVED",
                                         expiry_processed=False, expires_on__gte=today,
                                         expires_on__lte=today + timedelta(days=15)).order_by("expires_on")
    mode = off_day_mode(organization)
    return {
        # batch 44b: enabled = comp-off can be requested; mode COMP_OFF / EXTRA_PAY / BOTH / null
        "enabled": mode in ("COMP_OFF", "BOTH"),
        "mode": mode,
        "leave_type_id": lt.id if lt else None,
        "available_days": str(available),
        "expiring_soon": [{"request_id": r.id, "days": str(r.days), "expires_on": r.expires_on} for r in soon],
    }
