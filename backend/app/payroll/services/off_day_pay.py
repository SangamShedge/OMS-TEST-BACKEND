"""
Batch 44b: extra pay for work on a weekly off / paid holiday — AUTOMATIC from attendance.

PayrollSettings.off_day_extra_pay_enabled on -> every day the employee worked on a weekly off or a paid
holiday in the period is paid (PRESENT = 1 day, HALF_DAY = 0.5). No request, no approval.
Unpaid holidays are normal working days (no extra pay).

Amount per day = days x per-day rate (same salary_basis as absence deductions) x multiplier
(off_day_weekly_off_multiplier / off_day_holiday_multiplier, default 1 = one extra day's pay on top of
the salary). One taxable earning line OFF_DAY_PAY; not added to the PF / ESI wage base (like overtime).
Part of the normal salary calculation, so it is in full & final salary for the last period too.

Comp-off is a separate leave feature (attendance comp_off_enabled) and does not depend on this switch. When
both are on, a day the employee took as comp-off is not paid here (one benefit per day). A day with a PENDING or APPROVED comp-off request is not paid; a PENDING one makes the
payroll record "needs review" (decide it before finalising). A REJECTED one is paid.
"""
from decimal import ROUND_HALF_UP, Decimal

ZERO = Decimal("0")
CODE = "OFF_DAY_PAY"
NAME = "Off-day work pay"


def q2(v):
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _days_from_attendance(attendance):
    """[{date, day_type, days}] — from the classifier, or from the source totals (no dates) as a fallback."""
    rows = (attendance or {}).get("off_day_work")
    if rows is not None:
        return rows, True
    src = (attendance or {}).get("sources") or {}
    out = []
    for key, day_type in (("worked_on_weekly_off_days", "WEEKLY_OFF"), ("worked_on_paid_holiday_days", "HOLIDAY")):
        v = Decimal(str(src.get(key, 0) or 0))
        if v > ZERO:
            out.append({"date": None, "day_type": day_type, "days": v})
    return out, False


def compute(settings, attendance, per_day_rate, employee=None):
    """(amount, details, warnings). Nothing when off or nothing worked."""
    if not getattr(settings, "off_day_extra_pay_enabled", False):
        return ZERO, None, []
    rate = Decimal(per_day_rate or 0)
    rows, dated = _days_from_attendance(attendance)
    if rate <= ZERO or not rows:
        return ZERO, None, []
    taken, pending = {}, []
    if dated and employee is not None:
        from app.leave.models import CompOffRequest
        dates = [r["date"] for r in rows]
        for c in CompOffRequest.objects.filter(employee=employee, work_date__in=dates,
                                               status__in=("PENDING", "APPROVED")):
            taken[c.work_date] = c.status
            if c.status == "PENDING":
                pending.append(c.work_date)
    wo_m = Decimal(getattr(settings, "off_day_weekly_off_multiplier", None) or 1)
    ho_m = Decimal(getattr(settings, "off_day_holiday_multiplier", None) or 1)
    items, total, skipped = [], ZERO, []
    for r in rows:
        if r["date"] in taken:
            skipped.append({"date": str(r["date"]), "comp_off": taken[r["date"]]})
            continue
        m = ho_m if r["day_type"] == "HOLIDAY" else wo_m
        amt = q2(Decimal(str(r["days"])) * rate * m)
        total += amt
        items.append({"date": str(r["date"]) if r["date"] else None, "day_type": r["day_type"],
                      "days": str(r["days"]), "multiplier": str(m), "amount": str(amt)})
    warnings = []
    if pending:
        warnings.append("Comp-off request(s) pending for off-day work on "
                        + ", ".join(str(d) for d in sorted(pending))
                        + ": approve or reject them, then generate again (approved = no extra pay).")
    total = q2(total)
    if total <= ZERO:
        return ZERO, None, warnings
    return total, {
        "per_day_rate": str(q2(rate)),
        "weekly_off_multiplier": str(wo_m),
        "holiday_multiplier": str(ho_m),
        "days": items,
        "skipped_for_comp_off": skipped,
        "explanation": "; ".join(f"{i['date'] or i['day_type'].lower()}: {i['days']} day x {i['multiplier']}"
                                 for i in items)[:480],
    }, warnings


def line(settings, attendance, per_day_rate, employee=None):
    """(line or None, warnings)"""
    amount, details, warnings = compute(settings, attendance, per_day_rate, employee)
    if amount <= ZERO:
        return None, warnings
    return {"component_code": CODE, "component_name": NAME, "component_type": "EARNING", "amount": amount,
            "calculation_details": details}, warnings
