"""
Batch 58: statutory amounts that are not a plain monthly figure.

PT  half-yearly / yearly (StatutorySlab.frequency HALF_YEARLY / ANNUAL):
    deducted only in the deduction months (deduct_in_months; default "9,3" half-yearly, "3" yearly). The income
    band is matched on the income of the 6 / 12 months ending with that month: gross of the earlier payslips of
    the period (this company, by payroll period end month) + this month's earned gross. Other months: 0.
    Monthly PT slabs work exactly as before.

LWF fixed amounts (StatutorySlab slab_type LWF for the state):
    employee = fixed_amount, employer = employer_amount, only in the deduction months (Maharashtra "6,12").
    The band (income_from / income_to) is matched on this month's earned gross. A state without LWF slabs keeps
    the old % of wages (StatutoryRateConfig LWF_EMPLOYEE / LWF_EMPLOYER). LWF switched off = nothing, as before.
"""
from decimal import Decimal

from django.db.models import Q, Sum

from .common import ZERO, q2

DEFAULT_MONTHS = {"MONTHLY": list(range(1, 13)), "HALF_YEARLY": [9, 3], "ANNUAL": [3]}
PERIOD_MONTHS = {"MONTHLY": 1, "HALF_YEARLY": 6, "ANNUAL": 12}


def parse_months(value):
    """'6, 12' -> [6, 12]. Raises ValueError."""
    if isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        parts = [p for p in str(value or "").replace(";", ",").split(",") if p.strip()]
    months = []
    for p in parts:
        try:
            m = int(str(p).strip())
        except (TypeError, ValueError):
            raise ValueError("Use month numbers 1-12 separated by commas, e.g. 6,12.")
        if not 1 <= m <= 12:
            raise ValueError("Use month numbers 1-12 separated by commas, e.g. 6,12.")
        if m not in months:
            months.append(m)
    return months


def slab_months(slab):
    try:
        months = parse_months(slab.deduct_in_months or "")
    except ValueError:
        months = []
    return months or DEFAULT_MONTHS.get(slab.frequency or "MONTHLY", DEFAULT_MONTHS["MONTHLY"])


def _active(qs, as_of_date):
    return qs.filter(effective_from__lte=as_of_date).filter(
        Q(effective_to__isnull=True) | Q(effective_to__gte=as_of_date))


def _month_index(d):
    return d.year * 12 + d.month - 1


def _first_of(index):
    from datetime import date
    return date(index // 12, index % 12 + 1, 1)


# =========================================================
# PT
# =========================================================

def pt_frequency(state, as_of_date, gender_key=""):
    from ..models import StatutorySlab
    slab = (_active(StatutorySlab.objects.filter(slab_type="PT", state=state, gender=gender_key,
                                                 is_february_override=False), as_of_date)
            .order_by("-effective_from").first())
    return (slab.frequency if slab else "MONTHLY") or "MONTHLY", slab


def period_income(employee, organization, as_of_date, months_back, this_month_gross):
    """Earlier payslips of the period (payroll period end in the months before this one) + this month."""
    from ..models import PayrollRecord
    this_index = _month_index(as_of_date)
    start = _first_of(this_index - (months_back - 1))
    end = _first_of(this_index)
    earlier = (PayrollRecord.objects.filter(employee=employee, generation_status="GENERATED",
                                            payroll_run__organization=organization,
                                            payroll_run__period_end__gte=start, payroll_run__period_end__lt=end)
               .aggregate(t=Sum("gross_earnings"))["t"]) or ZERO
    return q2(earlier + (this_month_gross or ZERO)), q2(earlier), start


def pt_periodic(state, employee, organization, this_month_gross, as_of_date, gender_key=""):
    """
    None when the state's PT is monthly (use the old monthly logic).
    Else {"amount", "details"} for half-yearly / yearly PT.
    """
    from ..models import StatutorySlab
    frequency, sample = pt_frequency(state, as_of_date, gender_key)
    if frequency == "MONTHLY" or sample is None:
        return None
    months = slab_months(sample)
    n = PERIOD_MONTHS.get(frequency, 1)
    state_name = getattr(state, "state_name", str(state))
    label = "half-yearly" if frequency == "HALF_YEARLY" else "yearly"
    if as_of_date.month not in months:
        return {"amount": ZERO, "details": {
            "frequency": frequency, "deduct_in_months": months,
            "explanation": f"{state_name} PT is {label}; deducted only in month(s) {', '.join(map(str, months))}."}}
    income, earlier, start = period_income(employee, organization, as_of_date, n, this_month_gross)
    slab = (_active(StatutorySlab.objects.filter(slab_type="PT", state=state, gender=gender_key,
                                                 is_february_override=False, frequency=frequency,
                                                 income_from__lte=income), as_of_date)
            .filter(Q(income_to__isnull=True) | Q(income_to__gte=income))
            .order_by("-effective_from").first())
    amount = q2(slab.fixed_amount or ZERO) if slab else ZERO
    band = ""
    if slab:
        band = (f"{slab.income_from} - {slab.income_to}" if slab.income_to is not None
                else f"{slab.income_from} and above")
    return {"amount": amount, "details": {
        "frequency": frequency, "deduct_in_months": months, "period_from": str(start),
        "period_income": str(income), "earlier_payslips_income": str(earlier),
        "this_month_income": str(q2(this_month_gross or ZERO)), "slab": band,
        "source": f"platform PT slab #{slab.id} ({state_name})" if slab else None,
        "explanation": (f"{state_name} PT ({label}): income {income} for the {n} months from {start:%b %Y} "
                        f"falls in {band or 'no slab'} -> {amount}")}}


# =========================================================
# LWF
# =========================================================

def lwf_state(statutory_settings, employee=None):
    if employee is not None and getattr(employee, "work_state_id", None):
        return employee.work_state
    return getattr(statutory_settings, "lwf_state", None)


def lwf_slabs(state, as_of_date):
    from ..models import StatutorySlab
    if state is None:
        return []
    return list(_active(StatutorySlab.objects.filter(slab_type="LWF", state=state), as_of_date)
                .order_by("-effective_from", "income_from"))


def _band(slabs, gross):
    newest = slabs[0].effective_from
    for s in slabs:
        if s.effective_from != newest:
            continue
        if s.income_from <= gross and (s.income_to is None or gross <= s.income_to):
            return s
    return None


def lwf_fixed(statutory_settings, employee, gross, as_of_date, average=False):
    """
    None when the state has no LWF slabs (old % logic applies).
    Else {"lwf_employee", "lwf_employer", "details"}. average=True gives the monthly average (CTC breakup).
    """
    state = lwf_state(statutory_settings, employee)
    slabs = lwf_slabs(state, as_of_date)
    if not slabs:
        return None
    slab = _band(slabs, gross or ZERO)
    state_name = getattr(state, "state_name", str(state))
    if slab is None:
        return {"lwf_employee": ZERO, "lwf_employer": ZERO,
                "details": {"explanation": f"{state_name} LWF: no band for gross {q2(gross or ZERO)}."}}
    months = slab_months(slab)
    emp_amt, er_amt = q2(slab.fixed_amount or ZERO), q2(slab.employer_amount or ZERO)
    if average:
        factor = Decimal(len(months)) / Decimal(12)
        return {"lwf_employee": q2(emp_amt * factor), "lwf_employer": q2(er_amt * factor),
                "details": {"explanation": f"{state_name} LWF average per month ({len(months)} deductions a year)"}}
    if as_of_date.month not in months:
        return {"lwf_employee": ZERO, "lwf_employer": ZERO, "details": {
            "deduct_in_months": months,
            "explanation": f"{state_name} LWF is deducted only in month(s) {', '.join(map(str, months))}."}}
    return {"lwf_employee": emp_amt, "lwf_employer": er_amt, "details": {
        "deduct_in_months": months, "employee_amount": str(emp_amt), "employer_amount": str(er_amt),
        "effective_from": str(slab.effective_from), "source": f"platform LWF slab #{slab.id} ({state_name})",
        "explanation": f"{state_name} LWF fixed amount: employee {emp_amt}, employer {er_amt}"}}
