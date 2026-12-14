"""
Batch 44: extra pay for approved work on a weekly off / paid holiday.

Source: approved off-day work claims (leave.CompOffRequest with credit_type PAY), not yet paid,
work_date on or before the period end (claims approved late are paid in the next run).
Amount per claim = days (1 or 0.5) x the run's per-day rate (same salary_basis as absence deductions)
x multiplier (PayrollSettings.off_day_weekly_off_multiplier / off_day_holiday_multiplier).
One taxable earning line OFF_DAY_PAY; it is not part of the PF / ESI wage base (like overtime).

Paid: run finalised -> claims marked paid (paid_record, paid_amount, paid_on); reopened -> back to unpaid.
Full & final: same claims as an F&F line; settled when the settlement is marked paid, undone on unmark.
Approved claims are paid even if the setting is turned off later (they were approved).
"""
from decimal import ROUND_HALF_UP, Decimal

from django.utils import timezone

ZERO = Decimal("0")
CODE = "OFF_DAY_PAY"
NAME = "Off-day work pay"


def q2(v):
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _claims(employee, until):
    from app.leave.models import CompOffRequest
    return list(CompOffRequest.objects.filter(employee=employee, credit_type="PAY", status="APPROVED",
                                              paid_on__isnull=True, work_date__lte=until)
                .order_by("work_date", "id"))


def _multiplier(settings, day_type):
    if day_type == "HOLIDAY":
        return Decimal(getattr(settings, "off_day_holiday_multiplier", None) or 1)
    return Decimal(getattr(settings, "off_day_weekly_off_multiplier", None) or 1)


def build(employee, settings, per_day_rate, until):
    """(amount, details) for the unpaid approved claims up to `until`; (0, None) when none."""
    rows = _claims(employee, until)
    if not rows or per_day_rate is None or Decimal(per_day_rate) <= ZERO:
        return ZERO, None
    rate = Decimal(per_day_rate)
    items, total = [], ZERO
    for c in rows:
        m = _multiplier(settings, c.day_type)
        amt = q2(c.days * rate * m)
        total += amt
        items.append({"claim_id": c.id, "work_date": str(c.work_date), "day_type": c.day_type,
                      "days": str(c.days), "multiplier": str(m), "amount": str(amt)})
    total = q2(total)
    return total, {
        "claim_ids": [c.id for c in rows],
        "per_day_rate": str(q2(rate)),
        "claims": items,
        "is_taxable": True,
        "explanation": "Work on " + ", ".join(
            f"{i['work_date']} ({'holiday' if i['day_type'] == 'HOLIDAY' else 'weekly off'}, {i['days']} day "
            f"x {i['multiplier']})" for i in items)[:480],
    }


def payroll_lines(employee, settings, per_day_rate, period_end):
    amount, details = build(employee, settings, per_day_rate, period_end)
    if amount <= ZERO:
        return []
    return [{"component_code": CODE, "component_name": NAME, "component_type": "EARNING", "amount": amount,
             "calculation_details": details}]


def _mark(details, **fields):
    from app.leave.models import CompOffRequest
    by_id = {int(i["claim_id"]): i for i in (details or {}).get("claims", [])}
    for c in CompOffRequest.objects.filter(id__in=list(by_id), credit_type="PAY", status="APPROVED",
                                           paid_on__isnull=True):
        i = by_id[c.id]
        c.paid_amount, c.paid_multiplier = Decimal(i["amount"]), Decimal(i["multiplier"])
        for k, v in fields.items():
            setattr(c, k, v)
        c.save(update_fields=["paid_amount", "paid_multiplier", *fields, "updated_at"])


def on_run_finalized(run):
    from ..models import PayrollLineItem
    today = timezone.localdate()
    for li in PayrollLineItem.objects.filter(payroll_record__payroll_run=run, component_code=CODE,
                                             payroll_record__generation_status="GENERATED") \
            .select_related("payroll_record"):
        _mark(li.calculation_details, paid_on=today, paid_via="PAYROLL", paid_record=li.payroll_record)


def on_run_reopened(run):
    from app.leave.models import CompOffRequest
    CompOffRequest.objects.filter(paid_record__payroll_run=run, credit_type="PAY").update(
        paid_on=None, paid_via="", paid_record=None, paid_amount=None, paid_multiplier=None)


# ---------------------------------------------------------------- full & final
def fnf_line(employee, organization, until, per_day_rate):
    from ..models import PayrollSettings
    settings = PayrollSettings.objects.filter(organization=organization).first()
    if settings is None:
        return []
    amount, details = build(employee, settings, per_day_rate, until)
    if amount <= ZERO:
        return []
    return [{"code": CODE, "name": NAME, "line_type": "EARNING", "amount": amount, "details": details}]


def settle_fnf(details, paid_on):
    _mark(details, paid_on=paid_on or timezone.localdate(), paid_via="FNF")


def unsettle_fnf(details):
    from app.leave.models import CompOffRequest
    ids = [int(i) for i in (details or {}).get("claim_ids", [])]
    CompOffRequest.objects.filter(id__in=ids, credit_type="PAY", paid_via="FNF").update(
        paid_on=None, paid_via="", paid_amount=None, paid_multiplier=None)
