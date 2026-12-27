"""Batch 65: annual salary statement for an Indian financial year (April - March).

financial_year 2026 = April 2026 - March 2027. Only finalized, generated payslips count. Months without a payslip
are "-". JSON (month by month + component totals), one-page landscape PDF, or ZIP (statement + monthly payslips).
"""
import io
import zipfile
from datetime import date
from decimal import Decimal

from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.text import slugify
from xhtml2pdf import pisa

from ..models import PayrollRecord, PayrollSettings
from .payslip_view import BRAND, dec, mask, money, num

ZERO = Decimal("0")
MONTHS = ["Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec", "Jan", "Feb", "Mar"]


class StatementError(ValueError):
    pass


def current_fy(today=None):
    today = today or timezone.localdate()
    return today.year if today.month >= 4 else today.year - 1


def parse_fy(value):
    if value in (None, ""):
        return current_fy()
    s = str(value).strip()
    if "-" in s:                       # "2026-27"
        s = s.split("-")[0]
    if not s.isdigit() or not 2000 <= int(s) <= 2100:
        raise StatementError("financial_year must be the starting year, e.g. 2026 for April 2026 - March 2027.")
    return int(s)


def fy_range(fy):
    return date(fy, 4, 1), date(fy + 1, 3, 31)


def fy_label(fy):
    return f"{fy}-{str(fy + 1)[-2:]}"


def records_for(organization, employee, fy):
    start, end = fy_range(fy)
    return list(PayrollRecord.objects.filter(
        organization=organization, employee=employee, payroll_run__status="FINALIZED",
        generation_status="GENERATED", payroll_run__period_start__range=(start, end),
    ).select_related("payroll_run", "employee", "organization").prefetch_related("line_items", "payments")
        .order_by("payroll_run__period_start"))


def _slot(record):
    m = record.payroll_run.period_start.month
    return (m - 4) % 12


def build(organization, employee, fy):
    recs = records_for(organization, employee, fy)
    st = PayrollSettings.objects.filter(organization=organization).first()
    mode = st.payslip_mode if st else "FULL"
    months = [None] * 12
    comps = {}                          # (type, name) -> [12 amounts]
    totals = {"gross": ZERO, "deductions": ZERO, "net": ZERO, "paid": ZERO, "lop_days": ZERO,
              "pf_employer": ZERO, "esi_employer": ZERO}
    order = []
    for r in recs:
        i = _slot(r)
        bd = r.breakdown or {}
        lop = dec(r.absent_days) + dec(r.half_days) * Decimal("0.5") + dec(r.unpaid_leave_days) \
            + dec(bd.get("not_employed_days"))
        months[i] = {"month": MONTHS[i], "period_start": str(r.payroll_run.period_start),
                     "period_end": str(r.payroll_run.period_end), "payroll_record_id": r.id,
                     "gross": str(r.gross_earnings), "deductions": str(r.total_deductions), "net": str(r.net),
                     "paid": str(r.paid_amount), "lop_days": str(lop.quantize(Decimal("0.01"))),
                     "payment_status": r.payment_status}
        totals["gross"] += dec(r.gross_earnings)
        totals["deductions"] += dec(r.total_deductions)
        totals["net"] += dec(r.net)
        totals["paid"] += dec(r.paid_amount)
        totals["lop_days"] += lop
        totals["pf_employer"] += dec(r.pf_employer)
        totals["esi_employer"] += dec(r.esi_employer)
        for li in r.line_items.all().order_by("id"):
            if dec(li.amount) == 0:
                continue
            kind = "EARNING" if li.component_type == "EARNING" else "DEDUCTION"
            key = (kind, li.component_name)
            if key not in comps:
                comps[key] = [ZERO] * 12
                order.append(key)
            comps[key][i] += dec(li.amount)
    components = [{"type": k[0], "name": k[1], "months": [str(v) if v else None for v in comps[k]],
                   "total": str(sum(comps[k], ZERO))} for k in order]
    components.sort(key=lambda c: 0 if c["type"] == "EARNING" else 1)
    start, end = fy_range(fy)
    return {
        "financial_year": fy, "label": fy_label(fy), "from": str(start), "to": str(end),
        "employee_id": employee.id, "employee_code": employee.employee_code,
        "employee_name": " ".join(p for p in (employee.first_name, employee.middle_name, employee.last_name) if p),
        "payslip_mode": mode, "payslips": len(recs),
        "months": [m or {"month": MONTHS[i], "payroll_record_id": None} for i, m in enumerate(months)],
        "components": components,
        "totals": {k: str(v.quantize(Decimal("0.01"))) for k, v in totals.items()},
        "_records": recs,
    }


def public(data):
    return {k: v for k, v in data.items() if not k.startswith("_")}


def pdf(organization, employee, data):
    from . import payslip_view as pv
    from .payslip import amount_to_words
    branding = pv.get_organization_branding(organization)
    b64, _f, mime = pv.load_organization_logo(organization, as_base64=True)
    full = data["payslip_mode"] == "FULL"

    def cells(values):
        return [money(v) if v not in (None, "", "0", "0.00") else "–" for v in values]

    def month_vals(key):
        return [m.get(key) if m.get("payroll_record_id") else None for m in data["months"]]

    rows = []
    earn = [c for c in data["components"] if c["type"] == "EARNING"]
    ded = [c for c in data["components"] if c["type"] == "DEDUCTION"]
    if full:
        rows.append({"kind": "head", "label": "Earnings"})
        rows += [{"kind": "line", "label": c["name"], "cells": cells(c["months"]), "total": money(c["total"])} for c in earn]
    rows.append({"kind": "sum", "label": "Gross earnings", "cells": cells(month_vals("gross")),
                 "total": money(data["totals"]["gross"])})
    if full:
        rows.append({"kind": "head", "label": "Deductions"})
        rows += [{"kind": "line", "label": c["name"], "cells": cells(c["months"]), "total": money(c["total"])} for c in ded]
    rows.append({"kind": "sum", "label": "Total deductions", "cells": cells(month_vals("deductions")),
                 "total": money(data["totals"]["deductions"])})
    rows.append({"kind": "net", "label": "Net pay", "cells": cells(month_vals("net")), "total": money(data["totals"]["net"])})
    rows.append({"kind": "line", "label": "Paid", "cells": cells(month_vals("paid")), "total": money(data["totals"]["paid"])})
    lop = [num(m.get("lop_days")) if m.get("payroll_record_id") and dec(m.get("lop_days")) else "–" for m in data["months"]]
    rows.append({"kind": "line", "label": "LOP days", "cells": lop, "total": num(data["totals"]["lop_days"])})
    company = []
    if full and dec(data["totals"]["pf_employer"]):
        company.append(("PF employer", money(data["totals"]["pf_employer"])))
    if full and dec(data["totals"]["esi_employer"]):
        company.append(("ESI employer", money(data["totals"]["esi_employer"])))

    info = [("Employee", data["employee_name"]), ("Code", employee.employee_code),
            ("Designation", getattr(employee.designation_ref, "name", None) or employee.designation),
            ("PAN", employee.pan_number or None),
            ("UAN", employee.pf_uan if full and employee.pf_uan else None),
            ("Bank", " ".join(x for x in (employee.bank_name, mask(employee.bank_account_number)) if x) or None)]
    ctx = {
        "brand": BRAND, "company_name": branding.get("company_name") or organization.organization_name,
        "company_line": " · ".join(x for x in (branding.get("company_address"),
                                               f"GSTIN {branding['company_gst']}" if branding.get("company_gst") else None) if x),
        "logo_data_uri": f"data:{mime};base64,{b64}" if b64 and mime else None,
        "label": data["label"], "months": MONTHS, "rows": rows,
        "info": [i for i in info if i[1]], "company_paid": company,
        "net_words": amount_to_words(dec(data["totals"]["net"])),
        "payslips": data["payslips"], "currency": _currency(organization),
    }
    out = io.BytesIO()
    res = pisa.CreatePDF(render_to_string("salary_statement.html", ctx), dest=out, encoding="utf-8")
    if res.err:
        raise RuntimeError("Unable to generate the salary statement PDF.")
    return out.getvalue()


def _currency(organization):
    st = PayrollSettings.objects.filter(organization=organization).first()
    return (st.currency if st and st.currency else "INR")


def filename(data, ext):
    return f"{slugify(data['employee_name']) or 'employee'}_salary_statement_{data['label']}.{ext}"


def zip_bytes(organization, employee, data):
    from .payslip import generate_payslip_pdf
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(filename(data, "pdf"), pdf(organization, employee, data))
        for r in data["_records"]:
            z.writestr(f"payslip_{r.payroll_run.period_start:%Y_%m}.pdf", generate_payslip_pdf(r))
    return buf.getvalue()


def bulk_zip(organization, employees, fy):
    """One statement PDF per employee who has a finalized payslip in the year. (bytes, count)."""
    buf, n = io.BytesIO(), 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for e in employees:
            data = build(organization, e, fy)
            if not data["payslips"]:
                continue
            z.writestr(f"{e.employee_code}_{filename(data, 'pdf')}", pdf(organization, e, data))
            n += 1
    return buf.getvalue(), n
