"""
Monthly statutory returns from one payroll run (batch 31).

  pf_ecr   EPFO ECR (UAN based, 11 fields joined by #~#): UAN, name, gross wages, EPF wages,
           EPS wages, EDLI wages, EE share, EPS contribution, ER share (EPF - EPS), NCP days, refunds.
           Whole rupees. EPS wages 0 for members 58 and over.
  esi      ESIC monthly contribution sheet: IP number, IP name, days paid, total wages, reason code
           for zero days, last working day.
  pt       professional tax by state: gross, PT.
  lwf      labour welfare fund: wages, employee and employer contribution.
Every report also comes back as JSON / Excel; ECR also as the text file to upload.
"""
from django.db.models.functions import Length  # batch 51: QS999 before QS1000
from decimal import ROUND_HALF_UP, Decimal

from ..models import PayrollRecord

ZERO = Decimal("0")
EPS_CEILING = Decimal("15000")


def r0(v):
    return int(Decimal(v or 0).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _records(run):
    return list(PayrollRecord.objects.filter(payroll_run=run, generation_status="GENERATED")
                .select_related("employee", "employee__work_state").prefetch_related("line_items")
                .order_by(Length("employee__employee_code"), "employee__employee_code"))


def _line(rec, code):
    return next((li for li in rec.line_items.all() if li.component_code == code), None)


def _name(e):
    return " ".join(p for p in (e.first_name, e.middle_name, e.last_name) if p).strip()


def _earned(rec):
    """Gross wages actually earned: earnings less loss of pay / late deductions."""
    cut = sum((li.amount for li in rec.line_items.all() if li.component_type == "LOP" or li.component_code == "LATE"),
              ZERO)
    return (rec.gross_earnings or ZERO) - cut


def _age(e, on):
    if not e.date_of_birth:
        return None
    d = e.date_of_birth
    return on.year - d.year - ((on.month, on.day) < (d.month, d.day))


def pf_ecr(run):
    rows, warnings = [], []
    for rec in _records(run):
        pf = _line(rec, "PF")
        if pf is None and not rec.pf_employee:
            continue
        e = rec.employee
        det = (pf.calculation_details if pf else {}) or {}
        base = Decimal(str(det.get("pf_eligible_earned") or det.get("wage_base") or 0))
        ceiling = det.get("ceiling")
        epf_wages = min(base, Decimal(str(ceiling))) if ceiling not in (None, "") else base
        if epf_wages <= 0 and rec.pf_employee:
            epf_wages = (rec.pf_employee * 100 / Decimal("12"))
        age = _age(e, run.period_end)
        eps_wages = ZERO if (age is not None and age >= 58) else min(epf_wages, EPS_CEILING)
        edli_wages = min(epf_wages, EPS_CEILING)
        bd = rec.breakdown or {}
        ncp = r0(Decimal(rec.absent_days or 0) + Decimal(rec.unpaid_leave_days or 0)
                 + Decimal(str(bd.get("not_employed_days") or 0)))
        ee = r0((rec.pf_employee or ZERO) + (rec.vpf_employee or ZERO))
        eps = r0(rec.eps) if eps_wages > 0 else 0
        er = max(r0(rec.pf_employer) - eps, 0)
        uan = (e.pf_uan or "").strip()
        if not uan:
            warnings.append(f"{e.employee_code}: no UAN; left out of the ECR file.")
        rows.append({"employee_code": e.employee_code, "uan": uan, "name": _name(e).upper(),
                     "gross_wages": r0(_earned(rec)), "epf_wages": r0(epf_wages), "eps_wages": r0(eps_wages),
                     "edli_wages": r0(edli_wages), "ee_share": ee, "eps_contribution": eps, "er_share": er,
                     "ncp_days": ncp, "refunds": 0})
    lines = ["#~#".join(str(v) for v in (r["uan"], r["name"], r["gross_wages"], r["epf_wages"], r["eps_wages"],
                                         r["edli_wages"], r["ee_share"], r["eps_contribution"], r["er_share"],
                                         r["ncp_days"], r["refunds"])) for r in rows if r["uan"]]
    columns = [("employee_code", "Employee code", "text"), ("uan", "UAN", "text"), ("name", "Member name", "text"),
               ("gross_wages", "Gross wages", "money"), ("epf_wages", "EPF wages", "money"),
               ("eps_wages", "EPS wages", "money"), ("edli_wages", "EDLI wages", "money"),
               ("ee_share", "EE share", "money"), ("eps_contribution", "EPS contribution", "money"),
               ("er_share", "ER share (EPF - EPS)", "money"), ("ncp_days", "NCP days", "text"),
               ("refunds", "Refund of advances", "money")]
    totals = {k: sum(r[k] for r in rows) for k in ("gross_wages", "epf_wages", "eps_wages", "edli_wages", "ee_share",
                                                     "eps_contribution", "er_share")}
    return _report("PF_ECR", "PF ECR", run, columns, rows, totals, warnings) | {"text": "\n".join(lines)}


def esi(run):
    rows, warnings = [], []
    for rec in _records(run):
        line = _line(rec, "ESI")
        e = rec.employee
        if line is None and not e.esi_ip_number:
            continue
        det = (line.calculation_details if line else {}) or {}
        wages = Decimal(str(det.get("esi_eligible_earned") or 0)) if line else ZERO
        days = Decimal(str((rec.breakdown or {}).get("payable_days") or 0))
        lwd = e.resignation_date if (e.resignation_date and run.period_start <= e.resignation_date <= run.period_end) \
            else None
        reason = ""
        if r0(days) == 0:
            reason = "2" if lwd else "1"      # 2 = left service, 1 = without wages
        if line is None:
            reason = reason or "4"            # 4 = out of coverage (wages above the ceiling)
        if not e.esi_ip_number:
            warnings.append(f"{e.employee_code}: ESI deducted but no IP number.")
        rows.append({"employee_code": e.employee_code, "ip_number": e.esi_ip_number or "", "ip_name": _name(e),
                     "days": r0(days), "wages": r0(wages), "reason_code": reason,
                     "last_working_day": lwd.strftime("%d/%m/%Y") if lwd else "",
                     "employee_contribution": str(rec.esi_employee), "employer_contribution": str(rec.esi_employer)})
    columns = [("ip_number", "IP Number", "text"), ("ip_name", "IP Name", "text"),
               ("days", "No of Days for which wages paid/payable during the month", "text"),
               ("wages", "Total Monthly Wages", "money"), ("reason_code", "Reason Code for Zero working days", "text"),
               ("last_working_day", "Last Working Day", "text"), ("employee_code", "Employee code", "text"),
               ("employee_contribution", "Employee contribution", "money"),
               ("employer_contribution", "Employer contribution", "money")]
    totals = {"wages": sum(r["wages"] for r in rows)}
    return _report("ESI", "ESI monthly contribution", run, columns, rows, totals, warnings)


def pt(run):
    rows = []
    for rec in _records(run):
        if not rec.pt:
            continue
        line = _line(rec, "PT")
        det = (line.calculation_details if line else {}) or {}
        e = rec.employee
        rows.append({"employee_code": e.employee_code, "name": _name(e), "state": det.get("pt_state") or
                     (e.work_state.state_name if e.work_state_id else ""), "gross": r0(_earned(rec)),
                     "pt": str(rec.pt), "slab": det.get("slab") or ""})
    from common.numbering import code_sort_key
    rows.sort(key=lambda r: (r["state"], code_sort_key(r["employee_code"])))
    columns = [("state", "State", "text"), ("employee_code", "Employee code", "text"), ("name", "Name", "text"),
               ("gross", "Gross wages", "money"), ("slab", "Slab", "text"), ("pt", "Professional tax", "money")]
    by_state = {}
    for r in rows:
        by_state[r["state"]] = by_state.get(r["state"], ZERO) + Decimal(r["pt"])
    rep = _report("PT", "Professional tax", run, columns, rows,
                  {"pt": str(sum((Decimal(r["pt"]) for r in rows), ZERO))}, [])
    rep["by_state"] = [{"state": k, "employees": sum(1 for r in rows if r["state"] == k), "pt": str(v)}
                       for k, v in sorted(by_state.items())]
    return rep


def lwf(run):
    rows = []
    for rec in _records(run):
        if not (rec.lwf_employee or rec.lwf_employer):
            continue
        e = rec.employee
        rows.append({"employee_code": e.employee_code, "name": _name(e), "gross": r0(_earned(rec)),
                     "employee_contribution": str(rec.lwf_employee), "employer_contribution": str(rec.lwf_employer)})
    columns = [("employee_code", "Employee code", "text"), ("name", "Name", "text"), ("gross", "Gross wages", "money"),
               ("employee_contribution", "Employee contribution", "money"),
               ("employer_contribution", "Employer contribution", "money")]
    totals = {"employee_contribution": str(sum((Decimal(r["employee_contribution"]) for r in rows), ZERO)),
              "employer_contribution": str(sum((Decimal(r["employer_contribution"]) for r in rows), ZERO))}
    return _report("LWF", "Labour welfare fund", run, columns, rows, totals, [])


def _report(key, title, run, columns, rows, totals, warnings):
    return {"report": key, "title": f"{title} {run.period_start:%b %Y}",
            "filters": {"run_id": run.id, "period": f"{run.period_start} to {run.period_end}", "status": run.status},
            "columns": [{"key": k, "label": l, "type": t} for k, l, t in columns], "rows": rows, "totals": totals,
            "warnings": warnings}


REPORTS = {"pf-ecr": pf_ecr, "esi": esi, "pt": pt, "lwf": lwf}
