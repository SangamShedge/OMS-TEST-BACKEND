"""
Full & final settlement (batch 31).

calculate(exit) rebuilds the calculated lines (manual lines are kept):
  SALARY     unpaid payroll period(s) up to the last working day (payroll engine, days after the
             last working day unpaid) + its PF / ESI / PT / LWF deductions
  LEAVE_ENC  encashable leave balance x (basic + DA or gross) / divisor
  GRATUITY   15/26 x monthly basic + DA x completed years (6+ months = a year), from 5 years
             (1 for fixed-term), no minimum on death; capped
  NOTICE_PAY / NOTICE_RECOVERY   notice not served: paid when the organization ended it early,
             recovered when the employee left early (unless waived)
  REIMB      approved, unpaid reimbursements
  ARREARS    pending arrears
  OFF_DAY_PAY  approved, unpaid extra pay for work on weekly offs / paid holidays (batch 44)
  TDS        when payroll TDS mode is AUTO: the rest of the year's tax (no projection after exit)
"""
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from .models import FnFLine, FnFSettlement
from .services import ExitError, add_working_days, get_settings, shortfall_days

ZERO = Decimal("0")
STAT_CODES = {"PF": "Provident fund (employee)", "VPF": "Voluntary PF", "ESI": "ESI (employee)",
              "PT": "Professional tax", "LWF": "Labour welfare fund (employee)"}


def q2(v):
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _package(employee, organization, on):
    from app.tax.engine import monthly_package
    pkg = monthly_package(employee, organization, on)
    if pkg is None:
        return None
    from app.payroll.models import EmployeeSalaryAssignment
    from django.db.models import Q
    from app.payroll.services.computation import STATUTORY_COMPONENT_ROLES, _resolve_component_amounts
    a = (EmployeeSalaryAssignment.objects.filter(employee=employee, effective_from__lte=on)
         .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=on)).select_related("salary_structure")
         .order_by("-effective_from").first())
    amounts, entries = _resolve_component_amounts(a.salary_structure, monthly_gross=a.monthly_gross)
    gross = sum((amounts.get(e.salary_component.code, ZERO) for e in entries
                 if e.salary_component.component_type == "EARNING"
                 and e.salary_component.component_role not in STATUTORY_COMPONENT_ROLES), ZERO)
    return {"gross": q2(gross), "basic": pkg["basic"], "hra": pkg["hra"], "taxable": pkg["taxable"]}


def _paid_until(employee):
    from app.payroll.models import PayrollRecord
    r = (PayrollRecord.objects.filter(employee=employee, generation_status="GENERATED",
                                      payroll_run__status__in=("GENERATED", "FINALIZED"))
         .order_by("-payroll_run__period_end").select_related("payroll_run").first())
    return r.payroll_run.period_end if r else None


def _salary_lines(ex, warnings):
    from app.payroll.models import PayrollSettings
    from app.payroll.services.common import compute_cycle_period
    from app.payroll.services.computation import compute_payslip_data
    from app.tax.engine import _components, _split_items

    emp, org, lwd = ex.employee, ex.organization, ex.last_working_day
    ps = PayrollSettings.objects.filter(organization=org).first()
    if ps is None:
        warnings.append("Payroll settings are not set up; salary for the last month is not included.")
        return [], None, []
    start = (_paid_until(emp) or (emp.joining_date - timedelta(days=1) if emp.joining_date else lwd - timedelta(days=1))) \
        + timedelta(days=1)
    lines, periods, facts = [], [], {"taxable": ZERO, "basic": ZERO, "hra": ZERO, "pf": ZERO, "pt": ZERO,
                                     "period_start": None}
    comps = _components(org)
    stat = {}
    guard = 0
    while start <= lwd and guard < 6:
        guard += 1
        p_start, p_end = compute_cycle_period(ps.cycle_start_day, start)
        try:
            data = compute_payslip_data(emp, org, p_start, p_end, include_adjustments=False)
        except ValueError as exc:
            warnings.append(f"Salary {p_start} to {p_end} not calculated: {exc}")
            start = p_end + timedelta(days=1)
            continue
        items = data["line_items"]
        earned = q2(sum((li["amount"] for li in items if li["component_type"] == "EARNING"), ZERO)
                    - sum((li["amount"] for li in items if li["component_type"] == "LOP"
                           or li["component_code"] == "LATE"), ZERO))
        t, b, h = _split_items([(li["component_code"], li["component_type"], li["amount"]) for li in items], comps,
                               data["breakdown"].get("earned_ratio"), data["breakdown"].get("component_amounts"))
        facts["taxable"] += t - (data["gross_earnings"] - earned if data["gross_earnings"] > earned else ZERO)
        facts["basic"] += b
        facts["hra"] += h
        facts["pf"] += data["pf_employee"] + data.get("vpf_employee", ZERO)
        facts["pt"] += data["pt"]
        facts["period_start"] = facts["period_start"] or p_start
        facts["per_day_rate"] = data.get("per_day_rate")        # batch 44: last period's rate (off-day pay)
        for li in items:
            if li["component_code"] in STAT_CODES and li["component_type"] == "DEDUCTION":
                stat[li["component_code"]] = stat.get(li["component_code"], ZERO) + li["amount"]
        periods.append({"period_start": str(p_start), "period_end": str(p_end),
                        "paid_days": data["breakdown"].get("payable_days"), "amount": str(earned)})
        if earned > 0:
            lines.append({"code": "SALARY", "name": f"Salary {p_start:%d %b} to {min(p_end, lwd):%d %b %Y}",
                          "line_type": "EARNING", "amount": earned,
                          "details": {"period_start": str(p_start), "period_end": str(p_end),
                                      "paid_days": data["breakdown"].get("payable_days"),
                                      "monthly_gross": str(data["monthly_salary"]),
                                      "explanation": f"{data['breakdown'].get('payable_days')} paid day(s) of the "
                                                     f"period; days after the last working day ({lwd}) are unpaid."}})
        start = p_end + timedelta(days=1)
    for code, amt in stat.items():
        if amt > 0:
            lines.append({"code": code, "name": STAT_CODES[code], "line_type": "DEDUCTION", "amount": q2(amt),
                          "details": {"explanation": "On the salary for the final period(s)."}})
    return lines, (facts if periods else None), periods


def _encashment_lines(ex, st, pkg):
    from app.leave.models import EmployeeLeaveBalance
    if not st.leave_encashment_enabled or not st.encashable_leave_type_ids or not pkg:
        return []
    base = pkg["basic"] if st.encashment_basis == "BASIC" else pkg["gross"]
    per_day = q2(base / Decimal(st.encashment_divisor))
    lines = []
    year = ex.last_working_day.year
    for bal in EmployeeLeaveBalance.objects.filter(employee=ex.employee, leave_year=year,
                                                   leave_type_id__in=st.encashable_leave_type_ids) \
            .select_related("leave_type"):
        days = bal.available
        if days <= 0:
            continue
        lines.append({"code": "LEAVE_ENC", "name": f"Leave encashment: {bal.leave_type.name} ({days} days)",
                      "line_type": "EARNING", "amount": q2(per_day * days),
                      "details": {"leave_balance_id": bal.id, "leave_type_id": bal.leave_type_id, "days": str(days),
                                  "per_day": str(per_day), "basis": st.encashment_basis,
                                  "divisor": st.encashment_divisor,
                                  "explanation": f"{days} day(s) x Rs. {per_day} "
                                                 f"({'basic + DA' if st.encashment_basis == 'BASIC' else 'gross'} / "
                                                 f"{st.encashment_divisor})"}})
    return lines


def _gratuity_line(ex, st, pkg, warnings):
    emp = ex.employee
    if not st.gratuity_enabled or not pkg or not emp.joining_date:
        return []
    days = (ex.last_working_day - emp.joining_date).days + 1
    years_exact = Decimal(days) / Decimal("365.25")
    full_years = int(years_exact)
    months_left = (years_exact - full_years) * 12
    years = full_years + (1 if months_left >= 6 else 0)
    minimum = st.gratuity_min_years_fixed_term if ex.is_fixed_term else st.gratuity_min_years
    if ex.exit_type != "DEATH" and years_exact < minimum:
        return []
    amount = q2(Decimal(15) / Decimal(26) * pkg["basic"] * years)
    capped = amount > st.gratuity_cap
    if capped:
        amount = q2(st.gratuity_cap)
    return [{"code": "GRATUITY", "name": f"Gratuity ({years} year(s))", "line_type": "EARNING", "amount": amount,
             "details": {"service_days": days, "years_counted": years, "monthly_basic_da": str(pkg["basic"]),
                         "cap": str(st.gratuity_cap), "capped": capped,
                         "explanation": f"15/26 x Rs. {pkg['basic']} x {years} year(s)"
                                        + (f", capped at Rs. {st.gratuity_cap}" if capped else "")}}]


def _notice_lines(ex, st, pkg):
    n = shortfall_days(ex)
    if n <= 0 or not pkg:
        return []
    per_day = q2(pkg["gross"] / Decimal(30))
    if ex.initiated_by == "EMPLOYEE" and st.recover_notice_shortfall and not ex.notice_recovery_waived:
        return [{"code": "NOTICE_RECOVERY", "name": f"Notice period not served ({n} days)", "line_type": "DEDUCTION",
                 "amount": q2(per_day * n), "details": {"days": n, "per_day": str(per_day),
                                                         "explanation": f"{n} day(s) x Rs. {per_day} (gross / 30)"}}]
    if ex.initiated_by == "ORGANIZATION" and ex.exit_type == "TERMINATION" and st.pay_notice_in_lieu:
        return [{"code": "NOTICE_PAY", "name": f"Pay in lieu of notice ({n} days)", "line_type": "EARNING",
                 "amount": q2(per_day * n), "details": {"days": n, "per_day": str(per_day),
                                                         "explanation": f"{n} day(s) x Rs. {per_day} (gross / 30)"}}]
    return []


def _reimbursement_line(ex):
    from app.expenses.models import EmployeeReimbursement
    rows = list(EmployeeReimbursement.objects.filter(employee=ex.employee, status="APPROVED"))
    total = q2(sum((r.amount for r in rows), ZERO))
    if total <= 0:
        return []
    return [{"code": "REIMB", "name": f"Approved reimbursements ({len(rows)})", "line_type": "EARNING", "amount": total,
             "details": {"reimbursement_ids": [r.id for r in rows],
                         "explanation": ", ".join(f"{r.reimbursement_number} Rs. {r.amount}" for r in rows)[:500]}}]


def _arrear_line(ex):
    from app.payroll.services.arrears import payroll_arrear_lines
    out = []
    for li in payroll_arrear_lines(ex.employee):
        out.append({"code": "ARREARS", "name": li["component_name"], "line_type": "EARNING", "amount": li["amount"],
                    "details": li["calculation_details"]})
    return out


def _off_day_line(ex, facts):
    """Batch 44: per-day rate of the last salary period worked out here, else of the last working day's month."""
    from app.payroll.services.off_day_pay import fnf_line
    rate = (facts or {}).get("per_day_rate")
    if rate is None and ex.last_working_day:
        try:
            from app.payroll.models import PayrollSettings
            from app.payroll.services.common import compute_cycle_period
            from app.payroll.services.computation import compute_payslip_data
            ps = PayrollSettings.objects.filter(organization=ex.organization).first()
            if ps:
                p_start, p_end = compute_cycle_period(ps.cycle_start_day, ex.last_working_day)
                rate = compute_payslip_data(ex.employee, ex.organization, p_start, p_end,
                                            include_adjustments=False)["per_day_rate"]
        except Exception:
            rate = None
    return fnf_line(ex.employee, ex.organization, ex.last_working_day or timezone.localdate(), rate)


def _adjustment_lines(ex):
    """Batch 39: pending one-time lines, and loans / advances still to recover."""
    from app.payroll.services.adjustments import fnf_lines
    out = list(fnf_lines(ex.employee))
    try:
        from app.loans.services import fnf_lines as loan_lines
        out += loan_lines(ex.employee)
    except ImportError:
        pass
    try:                                         # batch 40: accrued bonus balance (plans that pay on exit)
        from app.bonus.services import fnf_lines as bonus_lines
        out += bonus_lines(ex.employee)
    except ImportError:
        pass
    return out


def _tds_line(ex, facts, extra_taxable, warnings):
    from app.payroll.models import CompanyStatutorySettings, PayrollSettings
    from app.tax.engine import TaxError, annual_worksheet, tax_year_for
    ps = PayrollSettings.objects.filter(organization=ex.organization).first()
    st = CompanyStatutorySettings.objects.filter(organization=ex.organization).first()
    if not ps or ps.tds_mode != "AUTO" or not st or not st.is_tds_applicable:
        return []
    lwd = ex.last_working_day
    f = facts or {"taxable": ZERO, "basic": ZERO, "hra": ZERO, "pf": ZERO, "pt": ZERO, "period_start": lwd}
    current = {"period_start": f["period_start"] or lwd, "period_end": lwd, "taxable": f["taxable"] + extra_taxable,
               "basic": f["basic"], "hra": f["hra"], "pf": f["pf"], "pt": f["pt"],
               "full_taxable": ZERO, "full_basic": ZERO, "full_hra": ZERO}
    try:
        ws = annual_worksheet(ex.employee, ex.organization, tax_year_for(lwd), current=current)
    except TaxError as exc:
        warnings.append(f"TDS not calculated: {exc}")
        return []
    amount = Decimal(ws["tds"]["this_month"] or 0)
    if amount <= 0:
        return []
    return [{"code": "TDS", "name": "TDS (income tax)", "line_type": "DEDUCTION", "amount": q2(amount),
             "details": {"regime": ws["regime"], "taxable_income": ws["taxable_income"],
                         "annual_tax": ws["tax"]["total_tax"], "deducted_so_far": ws["tds"]["deducted_so_far"],
                         "explanation": f"{ws['regime'].title()} regime {ws['tax_year']}: yearly tax Rs. "
                                        f"{ws['tax']['total_tax']} on Rs. {ws['taxable_income']}, less Rs. "
                                        f"{ws['tds']['deducted_so_far']} already deducted. Gratuity and leave "
                                        f"encashment treated as exempt."}}]


def _totals(s):
    earn = q2(sum((l.amount for l in s.lines.all() if l.line_type == "EARNING"), ZERO))
    ded = q2(sum((l.amount for l in s.lines.all() if l.line_type == "DEDUCTION"), ZERO))
    s.total_earnings, s.total_deductions, s.net_payable = earn, ded, q2(earn - ded)


@transaction.atomic
def calculate(ex, user):
    if ex.status != "APPROVED":
        raise ExitError("The settlement is worked out once the exit is approved.")
    s, _ = FnFSettlement.objects.get_or_create(exit=ex, defaults={"organization": ex.organization,
                                                                  "employee": ex.employee})
    s = FnFSettlement.objects.select_for_update().get(pk=s.pk)
    if s.status != "DRAFT":
        raise ExitError("The settlement is approved; reopen it to recalculate.")
    st = get_settings(ex.organization)
    warnings = []
    pkg = _package(ex.employee, ex.organization, ex.last_working_day)
    if pkg is None:
        warnings.append("No salary assignment on the last working day; salary-based lines are missing.")
    salary, facts, periods = _salary_lines(ex, warnings) if ex.last_working_day else ([], None, [])
    lines = salary
    lines += _encashment_lines(ex, st, pkg)
    lines += _gratuity_line(ex, st, pkg, warnings)
    notice = _notice_lines(ex, st, pkg)
    lines += notice
    lines += _reimbursement_line(ex)
    arrears = _arrear_line(ex)
    lines += arrears
    off_day = _off_day_line(ex, facts)          # batch 44
    lines += off_day
    adjustments = _adjustment_lines(ex)          # batch 39
    lines += adjustments
    extra_taxable = q2(sum((l["amount"] for l in notice if l["line_type"] == "EARNING"), ZERO)
                       - sum((l["amount"] for l in notice if l["line_type"] == "DEDUCTION"), ZERO)
                       + sum((l["amount"] for l in arrears), ZERO)
                       + sum((l["amount"] for l in off_day), ZERO)
                       + sum((l["amount"] for l in adjustments
                              if l["line_type"] == "EARNING" and (l.get("details") or {}).get("is_taxable")), ZERO))
    lines += _tds_line(ex, facts, extra_taxable, warnings)
    try:
        from app.assets.models import AssetAssignment
        out = AssetAssignment.objects.filter(employee=ex.employee, returned_on__isnull=True).count()
        if out:
            warnings.append(f"{out} asset(s) not returned yet; add a recovery line if needed.")
    except Exception:
        pass
    s.lines.filter(is_manual=False).delete()
    for n, l in enumerate(lines, start=1):
        FnFLine.objects.create(settlement=s, code=l["code"], name=l["name"][:150], line_type=l["line_type"],
                               amount=q2(l["amount"]), details=l.get("details", {}), sort=n)
    s.refresh_from_db()
    _totals(s)
    s.due_date = add_working_days(ex.organization, ex.employee, ex.last_working_day, st.fnf_due_working_days)
    s.warnings = warnings
    s.calculated_at, s.calculated_by = timezone.now(), user
    s.save()
    return s


@transaction.atomic
def add_line(s, data, user):
    if s.status != "DRAFT":
        raise ExitError("Only a draft settlement can be changed.")
    errors = {}
    t = str(data.get("line_type") or "").upper()
    if t not in ("EARNING", "DEDUCTION"):
        errors["line_type"] = ["Use EARNING or DEDUCTION."]
    name = str(data.get("name") or "").strip()
    if not name:
        errors["name"] = ["Required, e.g. Asset recovery, Bonus."]
    try:
        amount = q2(Decimal(str(data.get("amount"))))
        if amount <= 0:
            raise ValueError
    except Exception:
        errors["amount"] = ["Must be a positive amount."]
    if errors:
        raise ExitError("Validation failed.", errors)
    code = str(data.get("code") or "MANUAL").upper()[:30]
    FnFLine.objects.create(settlement=s, code=code, name=name[:150], line_type=t, amount=amount, is_manual=True,
                           details={"note": str(data.get("note") or "")[:500]}, sort=900 + s.lines.count())
    _totals(s)
    s.save()
    return s


@transaction.atomic
def remove_line(s, line_id):
    if s.status != "DRAFT":
        raise ExitError("Only a draft settlement can be changed.")
    deleted, _ = s.lines.filter(id=line_id or 0).delete()
    if not deleted:
        raise ExitError("Line not found.", http_status=404)
    _totals(s)
    s.save()
    return s


@transaction.atomic
def approve(s, user):
    if s.status != "DRAFT":
        raise ExitError("Only a draft settlement can be approved.")
    if s.calculated_at is None:
        raise ExitError("Calculate the settlement first.")
    s.status, s.approved_at, s.approved_by = "APPROVED", timezone.now(), user
    s.save()
    return s


@transaction.atomic
def reopen(s, user):
    if s.status != "APPROVED":
        raise ExitError("Only an approved (unpaid) settlement can be reopened.")
    s.status, s.approved_at, s.approved_by = "DRAFT", None, None
    s.save()
    return s


@transaction.atomic
def mark_paid(s, user, paid_on, mode, reference):
    """Paid: settle the reimbursements, arrears and encashed leave it carried."""
    from app.expenses.models import EmployeeReimbursement
    from app.leave.models import EmployeeLeaveBalance
    from app.leave.services import create_leave_transaction
    from app.payroll.models import ArrearEntry
    if s.status != "APPROVED":
        raise ExitError("Approve the settlement before marking it paid.")
    s.status, s.paid_on, s.paid_by = "PAID", paid_on or timezone.localdate(), user
    s.payment_mode, s.payment_reference = (mode or "")[:30], (reference or "")[:100]
    s.save()
    method = {"BANK": "bank_transfer", "BANK_TRANSFER": "bank_transfer", "UPI": "upi", "CASH": "cash"}.get(
        str(mode or "").upper(), "bank_transfer")
    for line in s.lines.all():
        d = line.details or {}
        if line.code == "REIMB" and d.get("reimbursement_ids"):
            for r in EmployeeReimbursement.objects.filter(id__in=d["reimbursement_ids"], status="APPROVED"):
                r.status, r.payment_date, r.payment_method = "PAID", s.paid_on, method
                r.payment_reference = (f"F&F {reference or ''}").strip()[:100]
                if hasattr(r, "paid_by"):
                    r.paid_by = user
                r.save()
        elif line.code == "ARREARS" and d.get("arrear_ids"):
            ArrearEntry.objects.filter(id__in=d["arrear_ids"], status="PENDING").update(status="PAID")
        elif line.code == "OFF_DAY_PAY" and d.get("claim_ids"):            # batch 44
            from app.payroll.services.off_day_pay import settle_fnf
            settle_fnf(d, s.paid_on)
        elif d.get("adjustment_ids"):            # batch 39: one-time lines
            from app.payroll.services.adjustments import settle_via_fnf
            settle_via_fnf(d["adjustment_ids"])
        elif line.code == "LOAN_REC" and d.get("loan_ids"):
            from app.loans.services import settle_fnf
            settle_fnf(d["loan_ids"], user, s.paid_on)
        elif line.code == "LEAVE_ENC" and d.get("leave_balance_id"):
            bal = EmployeeLeaveBalance.objects.select_for_update().filter(id=d["leave_balance_id"]).first()
            days = Decimal(str(d.get("days") or 0))
            if bal and days > 0:
                take = min(days, bal.available)
                if take > 0:
                    bal.allocated_days -= take
                    bal.save(update_fields=["allocated_days", "updated_at"])
                    create_leave_transaction(bal, "ADJUSTMENT", -take, created_by=user,
                                             remarks="Encashed in full & final settlement.")
                    line.details = {**d, "encashed_taken": str(take)}       # batch 33: for unmark_paid
                    line.save(update_fields=["details"])
    try:                                         # batch 40: bonus balances paid / forfeited
        from app.bonus.services import settle_exit
        settle_exit(s, user)
    except ImportError:
        pass
    return s


@transaction.atomic
def unmark_paid(s, user, reason=""):
    """
    Batch 33: a direct payout of this settlement finally failed / was reversed: back to APPROVED
    and undo what mark_paid settled (reimbursements, arrears, encashed leave). True if changed.
    """
    from app.expenses.models import EmployeeReimbursement
    from app.leave.models import EmployeeLeaveBalance
    from app.leave.services import create_leave_transaction
    from app.payroll.models import ArrearEntry
    s = FnFSettlement.objects.select_for_update().get(pk=s.pk)
    if s.status != "PAID":
        return False
    for line in s.lines.all():
        d = line.details or {}
        if line.code == "REIMB" and d.get("reimbursement_ids"):
            for r in EmployeeReimbursement.objects.filter(id__in=d["reimbursement_ids"], status="PAID",
                                                          payment_reference__startswith="F&F"):
                r.status, r.payment_date, r.payment_method, r.payment_reference = "APPROVED", None, None, None
                if hasattr(r, "paid_by"):
                    r.paid_by = None
                r.save()
        elif line.code == "ARREARS" and d.get("arrear_ids"):
            ArrearEntry.objects.filter(id__in=d["arrear_ids"], status="PAID").update(status="PENDING")
        elif line.code == "OFF_DAY_PAY" and d.get("claim_ids"):            # batch 44
            from app.payroll.services.off_day_pay import unsettle_fnf
            unsettle_fnf(d)
        elif d.get("adjustment_ids"):            # batch 39
            from app.payroll.services.adjustments import settle_via_fnf
            settle_via_fnf(d["adjustment_ids"], undo=True)
        elif line.code == "LOAN_REC" and d.get("loan_ids"):
            from app.loans.services import unsettle_fnf
            unsettle_fnf(d["loan_ids"], user)
        elif line.code == "LEAVE_ENC" and d.get("leave_balance_id") and d.get("encashed_taken"):
            bal = EmployeeLeaveBalance.objects.select_for_update().filter(id=d["leave_balance_id"]).first()
            took = Decimal(str(d["encashed_taken"]))
            if bal and took > 0:
                bal.allocated_days += took
                bal.save(update_fields=["allocated_days", "updated_at"])
                create_leave_transaction(bal, "ADJUSTMENT", took, created_by=user,
                                         remarks="Settlement payout failed; encashed days restored.")
            line.details = {k: v for k, v in d.items() if k != "encashed_taken"}
            line.save(update_fields=["details"])
    try:                                         # batch 40
        from app.bonus.services import unsettle_exit
        unsettle_exit(s)
    except ImportError:
        pass
    s.status, s.paid_on, s.paid_by = "APPROVED", None, None
    s.payment_mode, s.payment_reference = "", ""
    s.notes = (s.notes + "\n" if s.notes else "") + f"Payout failed / reversed: {reason}".strip()
    s.save()
    return True


def covers_period(employee, period_start, period_end):
    """Payroll hook: the period's salary was paid in an approved / paid settlement."""
    for s in FnFSettlement.objects.filter(employee=employee, status__in=("APPROVED", "PAID")).prefetch_related("lines"):
        for line in s.lines.all():
            if line.code == "SALARY" and (line.details or {}).get("period_start") == str(period_start):
                return f"Salary for this period was paid in the full & final settlement (exit #{s.exit_id})."
    return None
