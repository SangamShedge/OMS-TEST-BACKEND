"""
Loans and salary advances (batch 39): rules, schedule, payroll recovery, prepayment, F&F.

Recovery: each pending installment is a payroll one-time deduction (PayrollAdjustment, source LOAN,
code LOAN_EMI / ADV_REC). The payroll run of that month deducts it; finalising the run marks the
installment recovered (sync_installments); reopening the run puts it back.
"""
import calendar
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from app.payroll.models import PayrollAdjustment

from .models import EmployeeLoan, LoanInstallment, LoanPolicy, LoanRepayment

ZERO = Decimal("0.00")
OPEN_STATUSES = ("PENDING", "APPROVED", "ACTIVE")
MODES = ("BANK_TRANSFER", "UPI", "CASH", "CHEQUE")


class LoanError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors or {}
        self.http_status = http_status


def q2(v):
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def label(loan_type):
    return "Salary advance" if loan_type == "ADVANCE" else "Loan"


# ---------------- dates

def month_start(d):
    return d.replace(day=1)


def add_months(d, n):
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def default_first_due(on=None):
    """First recovery month: the month after the payout."""
    return add_months(month_start(on or timezone.localdate()), 1)


def service_months(employee, on=None):
    on = on or timezone.localdate()
    if not employee.joining_date:
        return 0
    j = employee.joining_date
    months = (on.year - j.year) * 12 + (on.month - j.month)
    if on.day < j.day:
        months -= 1
    return max(months, 0)


def monthly_gross(employee, on=None):
    """Current monthly gross from the salary assignment (None when no salary is assigned)."""
    from app.payroll.models import EmployeeSalaryAssignment
    from app.payroll.services.computation import STATUTORY_COMPONENT_ROLES, _resolve_component_amounts
    on = on or timezone.localdate()
    a = (EmployeeSalaryAssignment.objects.filter(employee=employee, effective_from__lte=on)
         .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=on)).select_related("salary_structure")
         .order_by("-effective_from").first())
    if a is None:
        return None
    if a.monthly_gross:
        return q2(a.monthly_gross)
    amounts, entries = _resolve_component_amounts(a.salary_structure, monthly_gross=a.monthly_gross)
    return q2(sum((amounts.get(e.salary_component.code, ZERO) for e in entries
                   if e.salary_component.component_type == "EARNING"
                   and e.salary_component.component_role not in STATUTORY_COMPONENT_ROLES), ZERO))


# ---------------- schedule

def build_schedule(amount, installments, rate, first_due):
    """[{sequence, due_on, principal, interest, amount}] — equal EMIs on a reducing balance; the last
    installment takes the rounding difference. rate 0 = equal principal parts."""
    amount, n, rate = q2(amount), int(installments), Decimal(str(rate or 0))
    rows = []
    if n < 1:
        return rows
    if rate <= 0:
        part = q2(amount / n)
        for i in range(n):
            p = part if i < n - 1 else q2(amount - part * (n - 1))
            rows.append({"sequence": i + 1, "due_on": add_months(first_due, i), "principal": p, "interest": ZERO,
                         "amount": p})
        return rows
    r = rate / Decimal(1200)
    emi = q2(amount * r * (1 + r) ** n / ((1 + r) ** n - 1))
    balance = amount
    for i in range(n):
        interest = q2(balance * r)
        principal = q2(emi - interest) if i < n - 1 else balance
        rows.append({"sequence": i + 1, "due_on": add_months(first_due, i), "principal": principal,
                     "interest": interest, "amount": q2(principal + interest)})
        balance = q2(balance - principal)
    return rows


def preview(amount, installments, rate, first_due=None):
    rows = build_schedule(amount, installments, rate, first_due or default_first_due())
    total_interest = q2(sum((r["interest"] for r in rows), ZERO))
    return {"emi": str(rows[0]["amount"]) if rows else "0.00", "total_interest": str(total_interest),
            "total_payable": str(q2(Decimal(str(amount)) + total_interest)),
            "schedule": [{**r, "principal": str(r["principal"]), "interest": str(r["interest"]),
                          "amount": str(r["amount"])} for r in rows]}


# ---------------- request rules

def _amount(value, field="amount"):
    try:
        v = q2(Decimal(str(value)))
    except Exception:
        raise LoanError("Validation failed.", {field: ["Enter an amount."]})
    if v <= 0:
        raise LoanError("Validation failed.", {field: ["Must be more than 0."]})
    return v


def _int(value, field, default=None):
    if value in (None, "") and default is not None:
        return default
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise LoanError("Validation failed.", {field: ["Enter a whole number."]})
    if v < 1:
        raise LoanError("Validation failed.", {field: ["Must be at least 1."]})
    return v


def limits(policy, employee):
    gross = monthly_gross(employee)
    caps = [c for c in (policy.max_amount,
                        q2(gross * policy.max_salary_multiple) if (gross and policy.max_salary_multiple) else None)
            if c is not None]
    return {"max_amount": str(min(caps)) if caps else None, "monthly_gross": str(gross) if gross is not None else None,
            "max_installments": policy.max_installments, "interest_rate": str(policy.interest_rate),
            "min_service_months": policy.min_service_months, "service_months": service_months(employee)}


def check_rules(policy, employee, amount, installments, exclude_id=None):
    """Field errors for this request (empty dict when fine)."""
    errors = {}
    if not policy.is_active:
        errors["policy_id"] = ["This policy is not active."]
    lim = limits(policy, employee)
    if lim["max_amount"] is not None and amount > Decimal(lim["max_amount"]):
        errors["amount"] = [f"The most you can ask for under {policy.name} is ₹{lim['max_amount']}."]
    if policy.max_salary_multiple and lim["monthly_gross"] is None:
        errors["amount"] = ["No salary is assigned, so the salary-based limit cannot be checked."]
    if installments > policy.max_installments:
        errors["installments"] = [f"At most {policy.max_installments} installment(s) under {policy.name}."]
    if lim["service_months"] < policy.min_service_months:
        errors["policy_id"] = [f"Needs {policy.min_service_months} month(s) of service; you have {lim['service_months']}."]
    open_qs = EmployeeLoan.objects.filter(employee=employee, policy=policy, status__in=OPEN_STATUSES)
    if exclude_id:
        open_qs = open_qs.exclude(id=exclude_id)
    if open_qs.count() >= policy.max_active:
        errors.setdefault("policy_id", []).append(
            f"You already have {open_qs.count()} open request(s) / loan(s) under {policy.name} (limit {policy.max_active}).")
    try:
        from app.exits.models import ExitRequest
        if ExitRequest.objects.filter(employee=employee, status__in=("PENDING", "APPROVED")).exists():
            errors["employee"] = ["An exit is in progress for this employee."]
    except Exception:
        pass
    return errors


@transaction.atomic
def create_request(organization, employee, data, user, by_admin=False):
    policy = LoanPolicy.objects.filter(id=data.get("policy_id") or 0, organization=organization).first()
    if policy is None:
        raise LoanError("Validation failed.", {"policy_id": ["Choose a loan / advance policy."]})
    if not by_admin and not policy.allow_employee_request:
        raise LoanError("Validation failed.", {"policy_id": ["Employees cannot apply for this policy; ask HR."]})
    errors = {}
    try:
        amount = _amount(data.get("amount"))
    except LoanError as exc:
        errors.update(exc.errors)
        amount = None
    try:
        installments = _int(data.get("installments"), "installments", default=1)
    except LoanError as exc:
        errors.update(exc.errors)
        installments = None
    if not errors:
        errors = check_rules(policy, employee, amount, installments)
    if errors:
        raise LoanError("Validation failed.", errors)
    loan = EmployeeLoan.objects.create(
        organization=organization, employee=employee, policy=policy, loan_type=policy.loan_type,
        amount_requested=amount, installments_requested=installments, amount=amount, installments=installments,
        interest_rate=policy.interest_rate, reason=str(data.get("reason") or "")[:2000], requested_by=user)
    from common.numbering import document_number     # batch 51: LN260001 / ADV260001
    loan.number = document_number(organization, "ADV" if policy.loan_type == "ADVANCE" else "LN", EmployeeLoan, "number")
    loan.emi = q2(Decimal(preview(amount, installments, policy.interest_rate)["emi"]))
    loan.save(update_fields=["number", "emi"])
    return loan


@transaction.atomic
def decide(loan, user, approve, note="", data=None):
    """Final approve / reject. On approval HR may lower the amount / change installments within the policy."""
    data = data or {}
    loan = EmployeeLoan.objects.select_for_update().get(pk=loan.pk)
    if loan.status != "PENDING":
        raise LoanError(f"This request is {loan.get_status_display().lower()}.")
    if approve:
        amount = _amount(data["amount"]) if data.get("amount") not in (None, "") else loan.amount
        installments = _int(data.get("installments"), "installments", default=loan.installments)
        errors = check_rules(loan.policy, loan.employee, amount, installments, exclude_id=loan.id)
        if errors:
            raise LoanError("Validation failed.", errors)
        loan.amount, loan.installments = amount, installments
        loan.emi = q2(Decimal(preview(amount, installments, loan.interest_rate)["emi"]))
        loan.status = "APPROVED"
    else:
        loan.status = "REJECTED"
    loan.reviewed_by, loan.reviewed_at, loan.review_note = user, timezone.now(), (note or "")[:2000]
    loan.save()
    return loan


@transaction.atomic
def cancel(loan, user, note=""):
    loan = EmployeeLoan.objects.select_for_update().get(pk=loan.pk)
    if loan.status not in ("PENDING", "APPROVED"):
        raise LoanError("Only a pending or approved (not paid out) request can be cancelled.")
    loan.status = "CANCELLED"
    loan.review_note = (loan.review_note + "\n" if loan.review_note else "") + (note or "Cancelled.")
    loan.save()
    return loan


# ---------------- payout and schedule

def _adjustment_for(loan, inst):
    """The payroll deduction for one installment, named 'Loan EMI LN-2026-00001 (3/12)'."""
    code = "ADV_REC" if loan.loan_type == "ADVANCE" else "LOAN_EMI"
    what = "Advance recovery" if loan.loan_type == "ADVANCE" else "Loan EMI"
    live = list(loan.schedule.filter(status__in=("PENDING", "PAID")).order_by("sequence").values_list("id", flat=True))
    pos = live.index(inst.id) + 1 if inst.id in live else inst.sequence
    return PayrollAdjustment.objects.create(
        organization=loan.organization, employee=loan.employee, adjustment_type="DEDUCTION", code=code,
        name=f"{what} {loan.number} ({pos}/{len(live) or loan.installments})"[:100], amount=inst.amount, due_on=inst.due_on,
        is_taxable=False, source_type="LOAN", source_id=loan.id,
        note=f"Principal ₹{inst.principal}" + (f" + interest ₹{inst.interest}" if inst.interest else ""))


def _create_installments(loan, rows, user=None):
    made = [LoanInstallment.objects.create(loan=loan, sequence=r["sequence"], due_on=r["due_on"],
                                           principal=r["principal"], interest=r["interest"], amount=r["amount"])
            for r in rows]
    for inst in made:
        inst.adjustment = _adjustment_for(loan, inst)
        inst.save(update_fields=["adjustment"])


def _cancel_installment(inst, status="CANCELLED", note=""):
    if inst.adjustment_id:
        PayrollAdjustment.objects.filter(id=inst.adjustment_id, status="PENDING").update(status="CANCELLED")
    inst.status, inst.note = status, note[:255]
    inst.save(update_fields=["status", "note"])


@transaction.atomic
def disburse(loan, user, paid_on=None, mode="BANK_TRANSFER", reference="", first_due_on=None):
    """APPROVED -> ACTIVE: payout recorded, schedule and payroll deductions created."""
    loan = EmployeeLoan.objects.select_for_update().get(pk=loan.pk)
    if loan.status != "APPROVED":
        raise LoanError("Only an approved request can be paid out.")
    paid_on = paid_on or timezone.localdate()
    first = month_start(first_due_on) if first_due_on else default_first_due(paid_on)
    if first < month_start(paid_on):
        raise LoanError("Validation failed.", {"first_due_on": ["Recovery cannot start before the payout month."]})
    loan.status, loan.disbursed_on, loan.disbursed_by = "ACTIVE", paid_on, user
    loan.disbursement_mode, loan.disbursement_reference = (mode or "")[:20], (reference or "")[:100]
    loan.first_due_on, loan.outstanding = first, loan.amount
    loan.save()
    loan.schedule.all().delete()
    _create_installments(loan, build_schedule(loan.amount, loan.installments, loan.interest_rate, first), user)
    loan.emi = loan.schedule.order_by("sequence").first().amount
    loan.save(update_fields=["emi"])
    return loan


@transaction.atomic
def undo_disburse(loan, user, reason=""):
    """A direct payout failed / was reversed: ACTIVE -> APPROVED while nothing has been recovered yet."""
    loan = EmployeeLoan.objects.select_for_update().get(pk=loan.pk)
    if loan.status != "ACTIVE":
        return False
    if loan.schedule.filter(status="PAID").exists() or loan.repayments.filter(is_reversed=False).exists():
        raise LoanError("Recovery has started on this loan; it cannot be un-paid automatically.")
    for inst in loan.schedule.all():
        _cancel_installment(inst)
    loan.schedule.all().delete()
    loan.status, loan.disbursed_on, loan.disbursed_by = "APPROVED", None, None
    loan.disbursement_mode, loan.disbursement_reference, loan.outstanding = "", "", ZERO
    loan.review_note = (loan.review_note + "\n" if loan.review_note else "") + f"Payout failed / reversed: {reason}".strip()
    loan.save()
    return True


def recompute(loan):
    """outstanding = principal - recovered principal - repayments; close / reopen accordingly."""
    paid = loan.schedule.filter(status="PAID").aggregate(s=Sum("principal"))["s"] or ZERO
    repaid = loan.repayments.filter(is_reversed=False).aggregate(s=Sum("amount"))["s"] or ZERO
    loan.outstanding = max(q2(loan.amount - paid - repaid), ZERO)
    pending = loan.schedule.filter(status="PENDING").exists()
    if loan.status == "ACTIVE" and not pending and loan.outstanding <= 0:
        loan.status, loan.closed_on = "CLOSED", timezone.localdate()
        loan.closed_reason = loan.closed_reason or "REPAID"
    elif loan.status == "CLOSED" and loan.closed_reason == "REPAID" and pending:
        loan.status, loan.closed_on, loan.closed_reason = "ACTIVE", None, ""
    loan.save(update_fields=["outstanding", "status", "closed_on", "closed_reason", "updated_at"])
    return loan


@transaction.atomic
def sync_installments(adjustments):
    """Payroll hook: adjustments were applied (run finalised) or put back (run reopened)."""
    loans = set()
    for a in adjustments:
        inst = LoanInstallment.objects.select_related("loan").filter(adjustment_id=a.id).first()
        if inst is None:
            continue
        if a.status == "APPLIED" and inst.status == "PENDING":
            period_end = a.applied_in_record.payroll_run.period_end if a.applied_in_record_id else timezone.localdate()
            inst.status, inst.paid_via, inst.paid_on = "PAID", "PAYROLL", period_end
            inst.save(update_fields=["status", "paid_via", "paid_on"])
        elif a.status == "PENDING" and inst.status == "PAID" and inst.paid_via == "PAYROLL":
            inst.status, inst.paid_via, inst.paid_on = "PENDING", "", None
            inst.save(update_fields=["status", "paid_via", "paid_on"])
        loans.add(inst.loan_id)
    for loan in EmployeeLoan.objects.filter(id__in=loans):
        recompute(loan)


def _active(loan):
    loan = EmployeeLoan.objects.select_for_update().get(pk=loan.pk)
    if loan.status != "ACTIVE":
        raise LoanError("Only an active (paid out) loan can be changed.")
    return loan


@transaction.atomic
def skip_installment(loan, installment_id, user, note=""):
    """Skip one month: that deduction is dropped and one more installment is added at the end."""
    loan = _active(loan)
    inst = loan.schedule.filter(id=installment_id or 0).first()
    if inst is None:
        raise LoanError("Installment not found.", http_status=404)
    if inst.status != "PENDING":
        raise LoanError("Only a pending installment can be skipped.")
    _cancel_installment(inst, "SKIPPED", note or "Skipped")
    last = loan.schedule.order_by("-sequence").first()
    new = LoanInstallment.objects.create(loan=loan, sequence=last.sequence + 1, due_on=add_months(last.due_on, 1),
                                         principal=inst.principal, interest=inst.interest, amount=inst.amount,
                                         note=f"Moved from {inst.due_on:%b %Y}")
    new.adjustment = _adjustment_for(loan, new)
    new.save(update_fields=["adjustment"])
    return loan


@transaction.atomic
def prepay(loan, user, amount, paid_on=None, mode="", reference="", note=""):
    """Part or full repayment outside payroll. The rest is spread over the remaining installments."""
    loan = _active(loan)
    amount = _amount(amount)
    if amount > loan.outstanding:
        raise LoanError("Validation failed.", {"amount": [f"Outstanding is only ₹{loan.outstanding}."]})
    LoanRepayment.objects.create(loan=loan, kind="PREPAYMENT", amount=amount, paid_on=paid_on or timezone.localdate(),
                                 mode=(mode or "")[:20], reference=(reference or "")[:100], note=(note or "")[:255],
                                 created_by=user)
    pending = list(loan.schedule.filter(status="PENDING").order_by("sequence"))
    for inst in pending:
        _cancel_installment(inst, note="Replaced after prepayment")
    remaining = q2(loan.outstanding - amount)
    if remaining > 0 and pending:
        start = pending[0].due_on
        seq = loan.schedule.order_by("-sequence").first().sequence
        rows = build_schedule(remaining, len(pending), loan.interest_rate, start)
        for r in rows:
            r["sequence"] += seq
        _create_installments(loan, rows, user)
        loan.emi = rows[0]["amount"]
        loan.save(update_fields=["emi"])
    if remaining <= 0:
        loan.closed_reason = "PREPAID"
        loan.save(update_fields=["closed_reason"])
    return recompute(loan)


@transaction.atomic
def waive(loan, user, note=""):
    loan = _active(loan)
    for inst in loan.schedule.filter(status="PENDING"):
        _cancel_installment(inst, note="Waived")
    loan.status, loan.closed_on, loan.closed_reason, loan.outstanding = "CLOSED", timezone.localdate(), "WAIVED", ZERO
    loan.review_note = (loan.review_note + "\n" if loan.review_note else "") + f"Waived: {note}".strip()
    loan.save()
    return loan


# ---------------- full & final settlement

def fnf_lines(employee):
    out = []
    for loan in EmployeeLoan.objects.filter(employee=employee, status="ACTIVE", outstanding__gt=0).order_by("id"):
        out.append({"code": "LOAN_REC", "name": f"{label(loan.loan_type)} recovery {loan.number}",
                    "line_type": "DEDUCTION", "amount": loan.outstanding,
                    "details": {"loan_ids": [loan.id],
                                "explanation": f"Outstanding principal of {loan.number} (₹{loan.amount} paid out "
                                               f"{loan.disbursed_on:%d %b %Y})"}})
    return out


@transaction.atomic
def settle_fnf(loan_ids, user, paid_on=None):
    for loan in EmployeeLoan.objects.select_for_update().filter(id__in=loan_ids, status="ACTIVE"):
        if loan.outstanding > 0:
            LoanRepayment.objects.create(loan=loan, kind="FNF", amount=loan.outstanding,
                                         paid_on=paid_on or timezone.localdate(), note="Full & final settlement",
                                         created_by=user)
        for inst in loan.schedule.filter(status="PENDING"):
            _cancel_installment(inst, note="Recovered in final settlement")
        loan.status, loan.closed_on, loan.closed_reason, loan.outstanding = "CLOSED", paid_on or timezone.localdate(), "FNF", ZERO
        loan.save()


@transaction.atomic
def unsettle_fnf(loan_ids, user):
    """The settlement payout failed / was reversed: loans recovered in it are open again."""
    for loan in EmployeeLoan.objects.select_for_update().filter(id__in=loan_ids, status="CLOSED", closed_reason="FNF"):
        loan.repayments.filter(kind="FNF", is_reversed=False).update(is_reversed=True)
        for inst in loan.schedule.filter(status="CANCELLED", note="Recovered in final settlement"):
            inst.status, inst.note = "PENDING", ""
            inst.save(update_fields=["status", "note"])
            inst.adjustment = _adjustment_for(loan, inst)
            inst.save(update_fields=["adjustment"])
        loan.status, loan.closed_on, loan.closed_reason = "ACTIVE", None, ""
        loan.save()
        recompute(loan)
