"""
Bonus (batch 40): accrual from payroll, statutory calculation, payouts through payroll one-time lines,
exit handling.

Payout path: approved payout -> one taxable payroll one-time earning per employee (PayrollAdjustment,
code BONUS, source BONUS) in the run of due_on -> finalising the run marks the line PAID (and, for an
accrual plan, writes the PAYOUT ledger entry). Reopening the run undoes both.
"""
from collections import defaultdict
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from app.payroll.models import PayrollAdjustment, PayrollRecord

from .models import BonusLedger, BonusPayout, BonusPayoutLine, BonusPlan, BonusPlanMember

ZERO = Decimal("0.00")
RESERVED = ("PENDING", "APPROVED")
STATUTORY_MIN, STATUTORY_MAX = Decimal("8.33"), Decimal("20")


class BonusError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors or {}
        self.http_status = http_status


def q2(v):
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _service_months(employee, on):
    j = employee.joining_date
    if not j:
        return 0
    m = (on.year - j.year) * 12 + (on.month - j.month) - (1 if on.day < j.day else 0)
    return max(m, 0)


# ---------------- balances (accrual plans)

def balance_rows(plan, employee_ids=None):
    """{employee_id: {accrued, paid, forfeited, adjusted, balance, reserved, available}}"""
    rows = defaultdict(lambda: {"accrued": ZERO, "paid": ZERO, "forfeited": ZERO, "adjusted": ZERO})
    qs = BonusLedger.objects.filter(plan=plan)
    if employee_ids is not None:
        qs = qs.filter(employee_id__in=employee_ids)
    key = {"ACCRUAL": "accrued", "PAYOUT": "paid", "FORFEIT": "forfeited", "ADJUST": "adjusted"}
    for r in qs.values("employee_id", "entry_type").annotate(s=Sum("amount")):
        rows[r["employee_id"]][key[r["entry_type"]]] += r["s"] or ZERO
    res = BonusPayoutLine.objects.filter(payout__plan=plan, status__in=RESERVED)
    if employee_ids is not None:
        res = res.filter(employee_id__in=employee_ids)
    reserved = {r["employee_id"]: r["s"] for r in res.values("employee_id").annotate(s=Sum("amount"))}
    out = {}
    for eid in set(rows) | set(reserved):
        r = rows[eid]
        bal = q2(r["accrued"] + r["paid"] + r["forfeited"] + r["adjusted"])
        rv = q2(reserved.get(eid) or ZERO)
        out[eid] = {"accrued": str(q2(r["accrued"])), "paid": str(q2(-r["paid"])), "forfeited": str(q2(-r["forfeited"])),
                    "adjusted": str(q2(r["adjusted"])), "balance": str(bal), "reserved": str(rv),
                    "available": str(max(q2(bal - rv), ZERO))}
    return out


def available(plan, employee):
    r = balance_rows(plan, [employee.id]).get(employee.id)
    return Decimal(r["available"]) if r else ZERO


# ---------------- accrual from payroll

def _basic_da(record, organization):
    """(earned basic + DA, full monthly basic + DA) from the record's breakdown."""
    from app.payroll.models import SalaryComponent
    b = record.breakdown or {}
    amounts = b.get("component_amounts") or {}
    ratio = Decimal(str(b.get("earned_ratio") or 1))
    codes = set(SalaryComponent.objects.filter(organization=organization, component_role__in=("BASIC", "DA"))
                .values_list("code", flat=True))
    full = sum((Decimal(str(v)) for k, v in amounts.items() if k in codes), ZERO)
    return q2(full * ratio), q2(full), ratio


def on_run_finalized(run):
    plans = list(BonusPlan.objects.filter(organization=run.organization, bonus_type="ACCRUAL", is_active=True))
    if not plans:
        return
    records = {r.employee_id: r for r in PayrollRecord.objects.filter(payroll_run=run, generation_status="GENERATED")}
    for plan in plans:
        members = (BonusPlanMember.objects.filter(plan=plan, is_active=True, joined_on__lte=run.period_end,
                                                  employee_id__in=records)
                   .filter(Q(left_on__isnull=True) | Q(left_on__gte=run.period_start)))
        for m in members:
            if BonusLedger.objects.filter(plan=plan, employee_id=m.employee_id, payroll_run=run, entry_type="ACCRUAL").exists():
                continue
            rec = records[m.employee_id]
            earned, _full, ratio = _basic_da(rec, run.organization)
            value = m.accrual_value if m.accrual_value is not None else plan.accrual_value
            if plan.accrual_mode == "PERCENT_BASIC":
                amount = q2(earned * value / 100)
                how = f"{value}% of earned basic + DA ₹{earned}"
            else:
                amount = q2(value * (min(ratio, Decimal(1)) if plan.prorate else 1))
                how = f"₹{value} a month" + (f" x {q2(ratio * 100)}% paid days" if plan.prorate and ratio < 1 else "")
            if amount <= 0:
                continue
            BonusLedger.objects.create(organization=run.organization, plan=plan, employee_id=m.employee_id,
                                       entry_type="ACCRUAL", amount=amount, entry_date=run.period_end,
                                       period_start=run.period_start, period_end=run.period_end, payroll_run=run,
                                       note=f"{run.period_start:%b %Y}: {how}"[:255])


def on_run_reopened(run):
    BonusLedger.objects.filter(payroll_run=run, entry_type="ACCRUAL").delete()


# ---------------- statutory bonus

def fy_bounds(year):
    return date(year, 4, 1), date(year + 1, 3, 31)


def statutory(plan, employee, year):
    """Payment of Bonus Act working for one employee and financial year (from finalised payroll)."""
    start, end = fy_bounds(year)
    recs = (PayrollRecord.objects.filter(employee=employee, generation_status="GENERATED",
                                         payroll_run__status="FINALIZED", payroll_run__period_start__gte=start,
                                         payroll_run__period_start__lte=end)
            .select_related("payroll_run").order_by("payroll_run__period_start"))
    months, days, base = [], ZERO, ZERO
    for r in recs:
        earned, full, ratio = _basic_da(r, plan.organization)
        eligible = full <= plan.wage_ceiling
        counted = min(earned, plan.calculation_ceiling) if eligible else ZERO
        paid_days = Decimal(str((r.breakdown or {}).get("payable_days") or 0))
        days += paid_days
        base += counted
        months.append({"month": f"{r.payroll_run.period_start:%b %Y}", "basic_da": str(full), "earned": str(earned),
                       "eligible": eligible, "counted": str(q2(counted)), "paid_days": str(paid_days)})
    reasons = []
    if not months:
        reasons.append("No finalised payroll in this financial year.")
    if days < plan.min_working_days:
        reasons.append(f"Worked {days} day(s); at least {plan.min_working_days} are needed.")
    if months and base == 0:
        reasons.append(f"Basic + DA above ₹{plan.wage_ceiling} in every month.")
    amount = q2(base * plan.rate_percent / 100) if not reasons else ZERO
    return {"eligible": not reasons and amount > 0, "amount": str(amount), "salary_counted": str(q2(base)),
            "paid_days": str(days), "rate_percent": str(plan.rate_percent), "months": months, "reasons": reasons}


# ---------------- payouts

def plan_employees(plan, on=None):
    from app.employees.models import Employee
    on = on or timezone.localdate()
    if plan.members.exists():
        ids = plan.members.filter(is_active=True).values_list("employee_id", flat=True)
        return Employee.objects.filter(id__in=ids, is_active=True)
    return Employee.objects.filter(organization=plan.organization, is_active=True, employment_status="ACTIVE")


def _parse_date(value, field):
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise BonusError("Validation failed.", {field: ["Use YYYY-MM-DD."]})


def default_due(plan, today=None):
    today = today or timezone.localdate()
    if plan.payout_month:
        y = today.year if plan.payout_month >= today.month else today.year + 1
        return date(y, plan.payout_month, 1)
    return (today.replace(day=28) + timedelta(days=4)).replace(day=1)


def _amount(value, field="amount"):
    try:
        v = q2(Decimal(str(value)))
    except Exception:
        raise BonusError("Validation failed.", {field: ["Enter an amount."]})
    if v <= 0:
        raise BonusError("Validation failed.", {field: ["Must be more than 0."]})
    return v


def work_out(plan, data):
    """[(employee, amount, details)] + skipped [{employee_id, reason}] for a payout of this plan."""
    from app.employees.models import Employee
    today = timezone.localdate()
    pool = plan_employees(plan)
    if data.get("employee_ids"):
        pool = pool.filter(id__in=data.get("employee_ids"))
    lines, skipped = [], []

    def ok_service(e):
        if plan.min_service_months and _service_months(e, today) < plan.min_service_months:
            skipped.append({"employee_id": e.id, "reason": f"Less than {plan.min_service_months} month(s) of service."})
            return False
        return True

    if plan.bonus_type == "ACCRUAL":
        try:
            pct = Decimal(str(data.get("percent") if data.get("percent") not in (None, "") else 100))
            if not 0 < pct <= 100:
                raise ValueError
        except Exception:
            raise BonusError("Validation failed.", {"percent": ["Use 1 to 100 (% of the available balance)."]})
        bal = balance_rows(plan, list(pool.values_list("id", flat=True)))
        for e in pool:
            avail = Decimal(bal.get(e.id, {}).get("available", "0"))
            amt = q2(avail * pct / 100)
            if amt <= 0:
                skipped.append({"employee_id": e.id, "reason": "No balance available."})
            elif ok_service(e):
                lines.append((e, amt, {"available": str(avail), "percent": str(pct)}))
    elif plan.bonus_type == "STATUTORY":
        try:
            year = int(data.get("financial_year"))
        except (TypeError, ValueError):
            raise BonusError("Validation failed.", {"financial_year": ["Required, e.g. 2025 for Apr 2025 - Mar 2026."]})
        for e in pool:
            w = statutory(plan, e, year)
            if not w["eligible"]:
                skipped.append({"employee_id": e.id, "reason": " ".join(w["reasons"]) or "Not eligible."})
            elif ok_service(e):
                lines.append((e, Decimal(w["amount"]), w))
    else:
        if data.get("lines"):
            emps = {e.id: e for e in Employee.objects.filter(organization=plan.organization, is_active=True,
                                                            id__in=[r.get("employee_id") for r in data["lines"]])}
            for r in data["lines"]:
                e = emps.get(r.get("employee_id"))
                if e is None:
                    raise BonusError("Validation failed.", {"lines": [f"Employee {r.get('employee_id')} not found."]})
                if ok_service(e):
                    lines.append((e, _amount(r.get("amount"), "lines"), {"note": str(r.get("note") or "")[:200]}))
        else:
            if not data.get("employee_ids"):
                raise BonusError("Validation failed.", {"employee_ids": ["Choose employees, or send lines with amounts."]})
            amt = _amount(data.get("amount"))
            for e in pool:
                if ok_service(e):
                    lines.append((e, amt, {}))
    return lines, skipped


@transaction.atomic
def prepare(plan, data, user, dry_run=False):
    if not plan.is_active:
        raise BonusError("This plan is not active.")
    title = " ".join(str(data.get("title") or "").split()) or f"{plan.name} {timezone.localdate():%Y}"
    due_on = _parse_date(data["due_on"], "due_on") if data.get("due_on") else default_due(plan)
    lines, skipped = work_out(plan, data)
    total = q2(sum((a for _, a, _ in lines), ZERO))
    preview = {"title": title, "due_on": due_on, "total": str(total), "count": len(lines),
               "lines": [{"employee_id": e.id, "employee_code": e.employee_code,
                          "name": f"{e.first_name} {e.last_name or ''}".strip(), "amount": str(a), "details": d}
                         for e, a, d in lines], "skipped": skipped}
    if dry_run:
        return None, preview
    if not lines:
        raise BonusError("Nobody gets a bonus from this payout.", {"skipped": skipped})
    p = BonusPayout.objects.create(organization=plan.organization, plan=plan, title=title[:150], due_on=due_on,
                                   financial_year=int(data["financial_year"]) if plan.bonus_type == "STATUTORY" else None,
                                   basis={"percent": str(data.get("percent") or 100)} if plan.bonus_type == "ACCRUAL" else {},
                                   total=total, note=str(data.get("note") or "")[:2000], created_by=user)
    from common.numbering import document_number     # batch 51: BON260001
    p.number = document_number(plan.organization, "BON", BonusPayout, "number")
    p.save(update_fields=["number"])
    for e, a, d in lines:
        BonusPayoutLine.objects.create(payout=p, employee=e, amount=a, details=d)
    return p, preview


@transaction.atomic
def decide(payout, user, approve, note=""):
    p = BonusPayout.objects.select_for_update().get(pk=payout.pk)
    if p.status != "PENDING":
        raise BonusError(f"This payout is {p.get_status_display().lower()}.")
    p.reviewed_by, p.reviewed_at, p.review_note = user, timezone.now(), (note or "")[:2000]
    if not approve:
        p.status = "REJECTED"
        p.lines.update(status="CANCELLED")
        p.save()
        return p
    if p.plan.bonus_type == "ACCRUAL":
        short = []
        for line in p.lines.select_related("employee"):
            bal = balance_rows(p.plan, [line.employee_id]).get(line.employee_id)
            if bal is None or Decimal(bal["balance"]) < Decimal(bal["reserved"]):
                short.append(line.employee.employee_code)
        if short:
            raise BonusError("The balance no longer covers this payout for: " + ", ".join(short[:10]))
    for line in p.lines.select_related("employee"):
        line.adjustment = PayrollAdjustment.objects.create(
            organization=p.organization, employee=line.employee, adjustment_type="EARNING", code="BONUS",
            name=p.title[:100], amount=line.amount, due_on=p.due_on, is_taxable=True, source_type="BONUS",
            source_id=line.id, note=f"{p.number} ({p.plan.name})", created_by=user)
        line.status = "APPROVED"
        line.save(update_fields=["adjustment", "status"])
    p.status = "APPROVED"
    p.save()
    return p


@transaction.atomic
def cancel(payout, user, note=""):
    p = BonusPayout.objects.select_for_update().get(pk=payout.pk)
    if p.status not in ("PENDING", "APPROVED"):
        raise BonusError(f"This payout is {p.get_status_display().lower()}.")
    if p.lines.filter(status="PAID").exists():
        raise BonusError("Some lines are already paid; this payout cannot be cancelled.")
    for line in p.lines.all():
        if line.adjustment_id:
            PayrollAdjustment.objects.filter(id=line.adjustment_id, status="PENDING").update(status="CANCELLED",
                                                                                            cancelled_by=user)
    p.lines.update(status="CANCELLED")
    p.status = "CANCELLED"
    p.review_note = (p.review_note + "\n" if p.review_note else "") + (note or "Cancelled.")
    p.save()
    return p


def _refresh_status(p):
    st = set(p.lines.exclude(status="CANCELLED").values_list("status", flat=True))
    new = "PAID" if st == {"PAID"} else ("APPROVED" if p.status in ("APPROVED", "PAID") else p.status)
    if new != p.status:
        p.status = new
        p.save(update_fields=["status", "updated_at"])


@transaction.atomic
def sync_lines(adjustments):
    """Payroll / F&F hook: bonus lines were paid (adjustment APPLIED) or put back (PENDING)."""
    payouts = set()
    for a in adjustments:
        line = BonusPayoutLine.objects.select_related("payout__plan").filter(adjustment_id=a.id).first()
        if line is None:
            continue
        if a.status == "APPLIED" and line.status != "PAID":
            paid_on = a.applied_in_record.payroll_run.period_end if a.applied_in_record_id else timezone.localdate()
            line.status, line.paid_via, line.paid_on = "PAID", a.applied_via or "PAYROLL", paid_on
            line.save(update_fields=["status", "paid_via", "paid_on"])
            if line.payout.plan.bonus_type == "ACCRUAL":
                BonusLedger.objects.create(organization=line.payout.organization, plan=line.payout.plan,
                                           employee_id=line.employee_id, entry_type="PAYOUT", amount=-line.amount,
                                           entry_date=paid_on, payout_line=line, note=f"{line.payout.number} paid")
        elif a.status == "PENDING" and line.status == "PAID":
            line.status, line.paid_via, line.paid_on = "APPROVED", "", None
            line.save(update_fields=["status", "paid_via", "paid_on"])
            BonusLedger.objects.filter(payout_line=line, entry_type="PAYOUT").delete()
        payouts.add(line.payout_id)
    for p in BonusPayout.objects.filter(id__in=payouts):
        _refresh_status(p)


@transaction.atomic
def adjust(plan, employee, amount, note, user):
    if plan.bonus_type != "ACCRUAL":
        raise BonusError("Balances exist only for accrual plans.")
    try:
        amount = q2(Decimal(str(amount)))
        if amount == 0:
            raise ValueError
    except Exception:
        raise BonusError("Validation failed.", {"amount": ["Enter a non-zero amount (negative to reduce)."]})
    if not (note or "").strip():
        raise BonusError("Validation failed.", {"note": ["Say why (e.g. opening balance)."]})
    bal = balance_rows(plan, [employee.id]).get(employee.id)
    after = (Decimal(bal["available"]) if bal else ZERO) + amount
    if after < 0:
        raise BonusError("Validation failed.", {"amount": [f"Only ₹{bal['available'] if bal else '0.00'} is available."]})
    return BonusLedger.objects.create(organization=plan.organization, plan=plan, employee=employee, entry_type="ADJUST",
                                      amount=amount, entry_date=timezone.localdate(), note=note.strip()[:255],
                                      created_by=user)


# ---------------- exit (full & final)

def fnf_lines(employee):
    out = []
    for plan in BonusPlan.objects.filter(organization=employee.organization, bonus_type="ACCRUAL", on_exit="PAY"):
        amt = available(plan, employee)
        if amt > 0:
            out.append({"code": "BONUS_ACC", "name": f"{plan.name} (accrued balance)", "line_type": "EARNING",
                        "amount": amt, "details": {"bonus_plan_id": plan.id, "is_taxable": True,
                                                   "explanation": f"Accrued and not yet paid under {plan.name}"}})
    return out


@transaction.atomic
def settle_exit(settlement, user):
    """F&F paid: balances it carried are paid; balances of FORFEIT plans are forfeited."""
    employee = settlement.employee
    paid_plans = {}
    for line in settlement.lines.filter(code="BONUS_ACC"):
        pid = (line.details or {}).get("bonus_plan_id")
        if pid:
            paid_plans[pid] = line.amount
    for plan in BonusPlan.objects.filter(organization=settlement.organization, bonus_type="ACCRUAL"):
        if plan.id in paid_plans:
            amt, kind, note = paid_plans[plan.id], "PAYOUT", "Paid in the final settlement"
        elif plan.on_exit == "FORFEIT":
            amt, kind, note = available(plan, employee), "FORFEIT", "Forfeited on exit"
        else:
            continue
        if amt > 0:
            BonusLedger.objects.create(organization=settlement.organization, plan=plan, employee=employee,
                                       entry_type=kind, amount=-amt, entry_date=settlement.paid_on or timezone.localdate(),
                                       fnf_settlement_id=settlement.id, note=note, created_by=user)


def unsettle_exit(settlement):
    BonusLedger.objects.filter(fnf_settlement_id=settlement.id).delete()
