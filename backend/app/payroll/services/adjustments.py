"""
One-time payroll lines (batch 39): PayrollAdjustment rows become payslip lines in the first run whose
period ends on / after their due date.

Order inside the payslip (computation.compute_payslip_data):
  taxable earnings      -> before TDS (TDS sees them)
  non-taxable earnings  -> after TDS
  deductions            -> after TDS, each only if it still fits in net pay (else it waits a run)
Finalise marks them APPLIED (and tells the source, e.g. the loan); reopening puts them back to PENDING.
"""
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from ..models import PayrollAdjustment, PayrollLineItem
from .common import ZERO, q2


class AdjustmentError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors or {}
        self.http_status = http_status


def pending_for(employee, period_end):
    return list(PayrollAdjustment.objects.filter(employee=employee, status="PENDING", due_on__lte=period_end)
                .order_by("due_on", "id"))


def _line(a):
    return {
        "component_code": a.code[:20],
        "component_name": a.name[:100],
        "component_type": a.adjustment_type,
        "amount": q2(a.amount),
        "calculation_details": {
            "adjustment_id": a.id, "source_type": a.source_type, "source_id": a.source_id,
            "due_on": str(a.due_on), "is_taxable": a.is_taxable,
            "explanation": a.note or f"One-time {a.get_adjustment_type_display().lower()} due {a.due_on:%d %b %Y}",
        },
    }


def payroll_lines(employee, period_end):
    """(taxable earnings, non-taxable earnings, deductions) as line dicts."""
    taxable, other, deductions = [], [], []
    for a in pending_for(employee, period_end):
        if a.adjustment_type == "EARNING":
            (taxable if a.is_taxable else other).append(_line(a))
        else:
            deductions.append(_line(a))
    return taxable, other, deductions


def fit_deductions(line_items, deductions, notes):
    """Add deductions while net pay stays >= 0; the rest wait for the next run."""
    room = q2(sum(li["amount"] for li in line_items if li["component_type"] == "EARNING")
              - sum(li["amount"] for li in line_items if li["component_type"] in {"DEDUCTION", "LOP"}))
    for d in deductions:
        if d["amount"] <= room:
            line_items.append(d)
            room -= d["amount"]
        else:
            notes.append(f"{d['component_name']} (₹{d['amount']}) not deducted: net pay is only ₹{max(room, ZERO)}. "
                            f"It stays pending for the next run.")


def _ids_in_run(run):
    out = {}
    for li in PayrollLineItem.objects.filter(payroll_record__payroll_run=run,
                                             payroll_record__generation_status="GENERATED").select_related("payroll_record"):
        aid = (li.calculation_details or {}).get("adjustment_id")
        if aid:
            out[int(aid)] = li.payroll_record
    return out


def check_run(run):
    """Before finalising: a line whose adjustment was settled elsewhere meanwhile must be regenerated."""
    ids = _ids_in_run(run)
    if not ids:
        return
    stale = list(PayrollAdjustment.objects.filter(id__in=ids).exclude(status="PENDING")
                 .select_related("employee").values_list("employee__employee_code", "name"))
    if stale:
        raise ValueError("Cannot finalize: one-time lines were settled or cancelled after this run was generated "
                         "(" + ", ".join(f"{c}: {n}" for c, n in stale[:10]) + "). Recompute those records first.")


def _tell_sources(adjustments):
    loans = [a for a in adjustments if a.source_type == "LOAN"]
    if loans:
        try:
            from app.loans.services import sync_installments
            sync_installments(loans)
        except ImportError:
            pass
    bonus = [a for a in adjustments if a.source_type == "BONUS"]
    if bonus:
        try:
            from app.bonus.services import sync_lines
            sync_lines(bonus)
        except ImportError:
            pass
    referral = [a for a in adjustments if a.source_type == "REFERRAL"]       # batch 46
    if referral:
        from app.recruitment.referrals import sync_from_adjustments
        sync_from_adjustments(referral)


def _run_hook(run, event):
    """Batch 40: bonus accrual is written when a run is finalised and removed when it is reopened."""
    try:
        from app.bonus import services as bonus
    except ImportError:
        return
    (bonus.on_run_finalized if event == "finalized" else bonus.on_run_reopened)(run)


def on_run_finalized(run):
    _run_hook(run, "finalized")
    ids = _ids_in_run(run)
    if not ids:
        return
    now = timezone.now()
    changed = []
    for a in PayrollAdjustment.objects.select_for_update().filter(id__in=ids, status="PENDING"):
        a.status, a.applied_in_record, a.applied_via, a.applied_at = "APPLIED", ids[a.id], "PAYROLL", now
        a.save(update_fields=["status", "applied_in_record", "applied_via", "applied_at", "updated_at"])
        changed.append(a)
    _tell_sources(changed)


def on_run_reopened(run):
    _run_hook(run, "reopened")
    changed = []
    for a in PayrollAdjustment.objects.select_for_update().filter(applied_in_record__payroll_run=run, status="APPLIED"):
        a.status, a.applied_in_record, a.applied_via, a.applied_at = "PENDING", None, "", None
        a.save(update_fields=["status", "applied_in_record", "applied_via", "applied_at", "updated_at"])
        changed.append(a)
    _tell_sources(changed)


# ---------------- F&F (exits)

def fnf_lines(employee):
    """Pending manual / bonus lines of an exiting employee (loans are recovered as their outstanding)."""
    out = []
    for a in PayrollAdjustment.objects.filter(employee=employee, status="PENDING").exclude(source_type="LOAN") \
            .order_by("due_on", "id"):
        out.append({"code": a.code[:30], "name": a.name, "line_type": a.adjustment_type, "amount": q2(a.amount),
                    "details": {"adjustment_ids": [a.id], "is_taxable": a.is_taxable,
                                "explanation": a.note or f"One-time line due {a.due_on:%d %b %Y}"}})
    return out


def settle_via_fnf(ids, undo=False):
    changed = []
    for a in PayrollAdjustment.objects.select_for_update().filter(id__in=ids):
        if undo and a.status == "APPLIED" and a.applied_via == "FNF":
            a.status, a.applied_via, a.applied_at = "PENDING", "", None
        elif not undo and a.status == "PENDING":
            a.status, a.applied_via, a.applied_at = "APPLIED", "FNF", timezone.now()
        else:
            continue
        a.save(update_fields=["status", "applied_via", "applied_at", "updated_at"])
        changed.append(a)
    _tell_sources(changed)          # batch 40: bonus lines paid in the settlement


# ---------------- manual lines (API)

def parse_amount(value, field="amount"):
    try:
        amount = q2(Decimal(str(value)))
    except Exception:
        raise AdjustmentError("Validation failed.", {field: ["Enter an amount."]})
    if amount <= 0:
        raise AdjustmentError("Validation failed.", {field: ["Must be more than 0."]})
    return amount


@transaction.atomic
def create_manual(organization, employee, data, user):
    from datetime import date
    errors = {}
    t = str(data.get("adjustment_type") or "").upper()
    if t not in ("EARNING", "DEDUCTION"):
        errors["adjustment_type"] = ["Use EARNING or DEDUCTION."]
    name = " ".join(str(data.get("name") or "").split())
    if not name:
        errors["name"] = ["Required, e.g. Performance incentive, Canteen recovery."]
    try:
        amount = parse_amount(data.get("amount"))
    except AdjustmentError as exc:
        errors.update(exc.errors)
        amount = None
    try:
        due_on = date.fromisoformat(str(data.get("due_on"))) if data.get("due_on") else timezone.localdate()
    except ValueError:
        errors["due_on"] = ["Use YYYY-MM-DD."]
        due_on = None
    taxable = data.get("is_taxable", True)
    if not isinstance(taxable, bool):
        errors["is_taxable"] = ["Send true or false."]
    if errors:
        raise AdjustmentError("Validation failed.", errors)
    code = str(data.get("code") or ("ADJ_EARN" if t == "EARNING" else "ADJ_DED")).upper().replace(" ", "_")[:20]
    if code in {"GROSS", "BASIC", "HRA", "PF", "ESI", "PT", "LWF", "TDS", "LOP", "OT", "ARREARS", "LOAN_EMI", "ADV_REC",
                "BONUS", "BONUS_ACC", "REFERRAL", "OFF_DAY_PAY"}:
        raise AdjustmentError("Validation failed.", {"code": ["This code is used by payroll; choose another."]})
    return PayrollAdjustment.objects.create(
        organization=organization, employee=employee, adjustment_type=t, code=code, name=name[:100],
        amount=amount, due_on=due_on, is_taxable=taxable if t == "EARNING" else False, source_type="MANUAL",
        note=str(data.get("note") or "")[:255], created_by=user)


@transaction.atomic
def cancel(adjustment, user):
    a = PayrollAdjustment.objects.select_for_update().get(pk=adjustment.pk)
    if a.status != "PENDING":
        raise AdjustmentError("Only pending lines can be cancelled.")
    if a.source_type != "MANUAL":
        raise AdjustmentError(f"This line belongs to a {a.get_source_type_display().lower()}; change it there.")
    a.status, a.cancelled_by = "CANCELLED", user
    a.save(update_fields=["status", "cancelled_by", "updated_at"])
    return a
