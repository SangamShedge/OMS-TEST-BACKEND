"""
Arrears (batch 29). After a backdated salary change, compare each finalised
run since the change with what it would pay now; positive differences become
ArrearEntry rows, paid as an "Arrears" earning in the next generated run.
Arrears are not PF / ESI wages here (added after the statutory lines).
"""
from decimal import Decimal

from django.db import transaction

from ..models import ArrearEntry, PayrollRecord
from .common import ZERO, q2


class ArrearError(ValueError):
    pass


def _paid_gross(record):
    """Gross of the record without arrears it already carried."""
    extra = sum((li.amount for li in record.line_items.filter(component_code="ARREARS")), ZERO)
    return q2(record.gross_earnings - extra)


def calculate(organization, employee, from_date, user=None, dry_run=False, reason=""):
    from .computation import compute_payslip_data

    records = (PayrollRecord.objects.filter(organization=organization, employee=employee,
                                            generation_status="GENERATED", payroll_run__status="FINALIZED",
                                            payroll_run__period_end__gte=from_date)
               .select_related("payroll_run").order_by("payroll_run__period_start"))
    rows, created = [], []
    for rec in records:
        run = rec.payroll_run
        if ArrearEntry.objects.filter(employee=employee, source_run=run, status__in=("PENDING", "PAID")).exists():
            rows.append({"run_id": run.id, "period": f"{run.period_start} to {run.period_end}",
                         "skipped": "Arrears already calculated for this run."})
            continue
        try:
            data = compute_payslip_data(employee, organization, run.period_start, run.period_end,
                                        include_adjustments=False)
        except ValueError as exc:
            rows.append({"run_id": run.id, "period": f"{run.period_start} to {run.period_end}", "skipped": str(exc)})
            continue
        paid, revised = _paid_gross(rec), q2(data["gross_earnings"])
        diff = q2(revised - paid)
        row = {"run_id": run.id, "period": f"{run.period_start} to {run.period_end}", "paid_gross": str(paid),
               "revised_gross": str(revised), "difference": str(diff)}
        if diff <= ZERO:
            row["skipped"] = "No increase for this period." if diff == ZERO else \
                "Revised pay is lower; no recovery is made automatically."
        elif not dry_run:
            e = ArrearEntry.objects.create(organization=organization, employee=employee, source_run=run,
                                           period_start=run.period_start, period_end=run.period_end,
                                           paid_gross=paid, revised_gross=revised, amount=diff,
                                           reason=(reason or "")[:2000], created_by=user)
            row["arrear_id"] = e.id
            created.append(e)
        rows.append(row)
    total = q2(sum((Decimal(r["difference"]) for r in rows if "difference" in r and "skipped" not in r), ZERO))
    return {"rows": rows, "total": str(total), "created": len(created), "dry_run": dry_run}


def payroll_arrear_lines(employee):
    entries = list(ArrearEntry.objects.filter(employee=employee, status="PENDING").order_by("period_start"))
    if not entries:
        return []
    total = q2(sum((e.amount for e in entries), ZERO))
    return [{
        "component_code": "ARREARS",
        "component_name": "Arrears",
        "component_type": "EARNING",
        "amount": total,
        "calculation_details": {
            "arrear_ids": [e.id for e in entries],
            "periods": [f"{e.period_start:%b %Y}" for e in entries],
            "explanation": "Salary difference for " + ", ".join(f"{e.period_start:%b %Y} (₹{e.amount})"
                                                                 for e in entries),
        },
    }]


def on_run_finalized(run):
    from ..models import PayrollLineItem
    for li in PayrollLineItem.objects.filter(payroll_record__payroll_run=run, component_code="ARREARS",
                                             payroll_record__generation_status="GENERATED").select_related("payroll_record"):
        ids = (li.calculation_details or {}).get("arrear_ids") or []
        ArrearEntry.objects.filter(id__in=ids, status="PENDING").update(status="PAID", paid_in_record=li.payroll_record)


def on_run_reopened(run):
    ArrearEntry.objects.filter(paid_in_record__payroll_run=run, status="PAID").update(status="PENDING",
                                                                                     paid_in_record=None)


@transaction.atomic
def cancel(entry, user=None):
    if entry.status != "PENDING":
        raise ArrearError("Only pending arrears can be cancelled.")
    entry.status = "CANCELLED"
    entry.save(update_fields=["status", "updated_at"])
    return entry
