"""
Accounting export of a payroll run (batch 49): one journal voucher, debits = credits.

Per employee record:
  Dr  salary expense            earning lines (component_ledgers can send a code to its own ledger);
                                loss-of-pay lines reduce it
  Dr  salary adjustments        only if the lines do not add up to net + deductions (shown as a warning)
  Cr  salary payable            net pay
  Cr  PF payable                employee PF + VPF          Cr ESI / PT / TDS / LWF payable   employee shares
  Cr  other deductions          other deduction lines (loans, advances, late ...) — or their own ledger
  Dr  employer PF / ESI / LWF   employer shares (PF = employer PF + EPS + EDLI)  /  Cr the same payable
group_by department / branch puts a cost centre on the expense lines (payables stay company level).
Formats: json, xlsx, csv, tally (Tally XML journal voucher; cost centres are not sent to Tally).
"""
import csv
import io
from decimal import ROUND_HALF_UP, Decimal
from xml.sax.saxutils import escape

from ..models import PayrollAccountingSettings, PayrollRecord

ZERO = Decimal("0")

DEFAULT_LEDGERS = {
    "SALARY_EXPENSE": "Salaries and Wages",
    "PF_EXPENSE": "Employer Contribution to PF",
    "ESI_EXPENSE": "Employer Contribution to ESI",
    "LWF_EXPENSE": "Employer Contribution to LWF",
    "SALARY_ADJUSTMENT": "Salary Adjustments",
    "SALARY_PAYABLE": "Salary Payable",
    "PF_PAYABLE": "PF Payable",
    "ESI_PAYABLE": "ESI Payable",
    "PT_PAYABLE": "Professional Tax Payable",
    "TDS_PAYABLE": "TDS on Salary Payable",
    "LWF_PAYABLE": "LWF Payable",
    "OTHER_DEDUCTIONS": "Other Deductions from Salary",
}
HEAD_LABELS = {
    "SALARY_EXPENSE": "Salary expense (earnings)", "PF_EXPENSE": "Employer PF expense",
    "ESI_EXPENSE": "Employer ESI expense", "LWF_EXPENSE": "Employer LWF expense",
    "SALARY_ADJUSTMENT": "Balancing adjustment", "SALARY_PAYABLE": "Net salary payable",
    "PF_PAYABLE": "PF payable", "ESI_PAYABLE": "ESI payable", "PT_PAYABLE": "Professional tax payable",
    "TDS_PAYABLE": "TDS payable", "LWF_PAYABLE": "LWF payable", "OTHER_DEDUCTIONS": "Other deductions",
}
STATUTORY_CODES = {"PF", "VPF", "ESI", "PT", "LWF", "TDS"}
GROUP_BY = ("none", "department", "branch")


class AccountingError(ValueError):
    pass


def q2(v):
    return Decimal(v or 0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_settings(organization):
    st, _ = PayrollAccountingSettings.objects.get_or_create(organization=organization)
    return st


def ledgers_for(st):
    out = dict(DEFAULT_LEDGERS)
    out.update({k: v for k, v in (st.ledgers or {}).items() if k in DEFAULT_LEDGERS and v})
    return out


def settings_row(st, organization):
    from ..models import SalaryComponent
    codes = sorted(set(SalaryComponent.objects.filter(organization=organization).values_list("code", flat=True))
                   | {"OT", "LOP", "LATE", "BONUS", "OFF_DAY_PAY", "LOAN", "REFERRAL"})
    led = ledgers_for(st)
    return {"voucher_prefix": st.voucher_prefix,
            "ledgers": [{"head": k, "label": HEAD_LABELS[k], "ledger": led[k], "default": DEFAULT_LEDGERS[k]}
                        for k in DEFAULT_LEDGERS],
            "component_ledgers": st.component_ledgers or {}, "known_component_codes": codes,
            "updated_at": st.updated_at}


def save_settings(st, data, user):
    errors = {}
    if "voucher_prefix" in data:
        v = str(data.get("voucher_prefix") or "").strip()
        if not 1 <= len(v) <= 20:
            errors["voucher_prefix"] = ["1-20 characters."]
        else:
            st.voucher_prefix = v
    if "ledgers" in data:
        led = data.get("ledgers")
        if not isinstance(led, dict) or not set(led) <= set(DEFAULT_LEDGERS) or \
                any(len(str(v or "")) > 100 for v in led.values()):
            errors["ledgers"] = [f"{{head: ledger name}}; heads: {', '.join(DEFAULT_LEDGERS)}; up to 100 characters."]
        else:
            cur = dict(st.ledgers or {})
            for k, v in led.items():
                v = str(v or "").strip()
                if v:
                    cur[k] = v
                else:
                    cur.pop(k, None)
            st.ledgers = cur
    if "component_ledgers" in data:
        cl = data.get("component_ledgers")
        if not isinstance(cl, dict) or any(len(str(k)) > 20 or len(str(v or "")) > 100 for k, v in cl.items()):
            errors["component_ledgers"] = ['{"OT": "Overtime Wages", "LOAN": "Staff Loans"}; empty name = remove.']
        else:
            cur = dict(st.component_ledgers or {})
            for k, v in cl.items():
                k, v = str(k).strip().upper(), str(v or "").strip()
                if v:
                    cur[k] = v
                else:
                    cur.pop(k, None)
            st.component_ledgers = cur
    if errors:
        raise AccountingError(errors)
    st.updated_by = user
    st.save()
    return st


def _cc(e, group_by):
    if group_by == "department":
        ref = getattr(e, "department_ref", None)
        return ref.name if ref else (getattr(e, "department", None) or "No department")
    if group_by == "branch":
        ref = getattr(e, "branch", None)
        return ref.name if ref else "No branch"
    return None


def journal(run, group_by="none"):
    if group_by not in GROUP_BY:
        raise AccountingError({"group_by": [" | ".join(GROUP_BY)]})
    st = get_settings(run.organization)
    led, comp = ledgers_for(st), {k.upper(): v for k, v in (st.component_ledgers or {}).items()}
    post = {}             # (ledger, cost_centre, order) -> signed amount (debit +, credit -)
    warnings, adjusted = [], 0
    order = {k: i for i, k in enumerate(DEFAULT_LEDGERS)}

    def add(head_or_ledger, amount, cc=None, is_head=True, rank=None):
        if not amount:
            return
        name = led[head_or_ledger] if is_head else head_or_ledger
        r = order.get(head_or_ledger, 0) if is_head else (rank if rank is not None else 0)
        key = (name, cc)
        post[key] = (post.get(key, (ZERO, r))[0] + amount, min(r, post.get(key, (ZERO, r))[1]))

    records = list(PayrollRecord.objects.filter(payroll_run=run, generation_status="GENERATED")
                   .select_related("employee", "employee__department_ref", "employee__branch")
                   .prefetch_related("line_items"))
    if not records:
        raise AccountingError({"run_id": ["This run has no generated payslips."]})
    for r in records:
        cc = _cc(r.employee, group_by)
        lines = list(r.line_items.all())
        # Batch 53: LOP is inside total_deductions but already reduces salary expense below,
        # so leave it out here (it was booked again as an adjustment + other deduction).
        lop_total = sum((li.amount for li in lines if li.component_type == "LOP"), ZERO)
        ded_lines = sum((li.amount for li in lines if li.component_type == "DEDUCTION"), ZERO)
        if r.total_deductions - ded_lines < lop_total:
            lop_total = ZERO          # an older / hand-made record whose total leaves LOP out
        target = r.net + r.total_deductions - lop_total
        earned = ZERO
        for li in lines:
            if li.component_type == "EARNING" and li.component_code != "GROSS":
                own = comp.get(li.component_code)
                add(own or "SALARY_EXPENSE", li.amount, cc, is_head=not own, rank=0)
                earned += li.amount
            elif li.component_type == "LOP":
                own = comp.get(li.component_code)
                add(own or "SALARY_EXPENSE", -li.amount, cc, is_head=not own, rank=0)
                earned -= li.amount
        if not any(li.component_type == "EARNING" and li.component_code != "GROSS" for li in lines):
            gross_line = sum((li.amount for li in lines if li.component_code == "GROSS"), ZERO)
            add("SALARY_EXPENSE", gross_line, cc)
            earned += gross_line
        if q2(earned) != q2(target):
            add("SALARY_ADJUSTMENT", target - earned, cc)
            adjusted += 1
        add("SALARY_PAYABLE", -r.net)
        stat = {"PF_PAYABLE": r.pf_employee + r.vpf_employee, "ESI_PAYABLE": r.esi_employee, "PT_PAYABLE": r.pt,
                "TDS_PAYABLE": r.tds, "LWF_PAYABLE": r.lwf_employee}
        for head, amt in stat.items():
            add(head, -amt)
        rest = r.total_deductions - lop_total - sum(stat.values(), ZERO)
        for li in lines:
            if li.component_type == "DEDUCTION" and li.component_code not in STATUTORY_CODES and rest > 0:
                amt = min(li.amount, rest)
                own = comp.get(li.component_code)
                add(own or "OTHER_DEDUCTIONS", -amt, is_head=not own, rank=order["OTHER_DEDUCTIONS"])
                rest -= amt
        if rest:
            add("OTHER_DEDUCTIONS", -rest)
        er = {"PF": r.pf_employer + r.eps + r.edli, "ESI": r.esi_employer, "LWF": r.lwf_employer}
        for k, amt in er.items():
            add(f"{k}_EXPENSE", amt, cc)
            add(f"{k}_PAYABLE", -amt)
    if adjusted:
        warnings.append(f"{adjusted} payslip(s) did not add up from their lines; the difference is in "
                        f"'{led['SALARY_ADJUSTMENT']}'.")
    if run.status != "FINALIZED":
        warnings.append("This run is not finalised yet; amounts can still change.")
    entries = []
    for (name, cc), (amt, rank) in post.items():
        amt = q2(amt)
        if amt == 0:
            continue
        entries.append({"ledger": name, "cost_centre": cc, "debit": float(amt) if amt > 0 else 0.0,
                        "credit": float(-amt) if amt < 0 else 0.0, "_rank": rank})
    entries.sort(key=lambda e: (0 if e["debit"] else 1, e["_rank"], e["ledger"], e["cost_centre"] or ""))
    for e in entries:
        e.pop("_rank")
    dr = round(sum(e["debit"] for e in entries), 2)
    cr = round(sum(e["credit"] for e in entries), 2)
    month = run.period_end.strftime("%b %Y")
    return {
        "report": "payroll_journal", "title": "Payroll journal",
        "run": {"id": run.id, "period_start": run.period_start, "period_end": run.period_end, "status": run.status},
        "voucher_no": f"{st.voucher_prefix}/{run.period_end:%Y-%m}/{run.id}", "voucher_date": run.period_end,
        "narration": f"Salary for {month} ({run.period_start:%d %b} - {run.period_end:%d %b %Y}), "
                     f"{len(records)} employee(s)",
        "group_by": group_by, "employees": len(records), "entries": entries,
        "total_debit": dr, "total_credit": cr, "balanced": abs(dr - cr) < 0.005, "warnings": warnings,
        "filters": {"period_start": str(run.period_start), "period_end": str(run.period_end), "group_by": group_by},
    }


def as_report(j):
    """Shape for common.exports.xlsx_response."""
    rows = [{"date": str(j["voucher_date"]), "voucher_no": j["voucher_no"], "ledger": e["ledger"],
             "cost_centre": e["cost_centre"] or "", "debit": e["debit"] or None, "credit": e["credit"] or None,
             "narration": j["narration"]} for e in j["entries"]]
    cols = [("date", "Date", "text"), ("voucher_no", "Voucher no", "text"), ("ledger", "Ledger", "text"),
            ("cost_centre", "Cost centre", "text"), ("debit", "Debit", "money"), ("credit", "Credit", "money"),
            ("narration", "Narration", "text")]
    return {"report": j["report"], "title": j["title"], "filters": j["filters"],
            "columns": [{"key": k, "label": l, "type": t} for k, l, t in cols], "rows": rows,
            "totals": {"debit": j["total_debit"], "credit": j["total_credit"]}}


def as_csv(j):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "Voucher No", "Ledger", "Cost Centre", "Debit", "Credit", "Narration"])
    for e in j["entries"]:
        w.writerow([j["voucher_date"].strftime("%d-%m-%Y"), j["voucher_no"], e["ledger"], e["cost_centre"] or "",
                    f"{e['debit']:.2f}" if e["debit"] else "", f"{e['credit']:.2f}" if e["credit"] else "",
                    j["narration"]])
    w.writerow(["", "", "Total", "", f"{j['total_debit']:.2f}", f"{j['total_credit']:.2f}", ""])
    return buf.getvalue()


def as_tally_xml(j, company_name=""):
    """Tally import: one Journal voucher. Debit = ISDEEMEDPOSITIVE Yes with a negative amount."""
    merged = {}
    for e in j["entries"]:
        merged[e["ledger"]] = merged.get(e["ledger"], 0.0) + e["debit"] - e["credit"]
    lines = []
    for ledger, amt in merged.items():
        amt = round(amt, 2)
        if not amt:
            continue
        deemed = "Yes" if amt > 0 else "No"
        lines.append(
            "          <ALLLEDGERENTRIES.LIST>\n"
            f"            <LEDGERNAME>{escape(ledger)}</LEDGERNAME>\n"
            f"            <ISDEEMEDPOSITIVE>{deemed}</ISDEEMEDPOSITIVE>\n"
            f"            <AMOUNT>{-amt:.2f}</AMOUNT>\n"
            "          </ALLLEDGERENTRIES.LIST>")
    company = f"\n        <STATICVARIABLES><SVCURRENTCOMPANY>{escape(company_name)}</SVCURRENTCOMPANY>" \
              f"</STATICVARIABLES>" if company_name else ""
    d = j["voucher_date"].strftime("%Y%m%d")
    return (
        "<ENVELOPE>\n"
        "  <HEADER><TALLYREQUEST>Import Data</TALLYREQUEST></HEADER>\n"
        "  <BODY>\n"
        "    <IMPORTDATA>\n"
        f"      <REQUESTDESC><REPORTNAME>Vouchers</REPORTNAME>{company}</REQUESTDESC>\n"
        "      <REQUESTDATA>\n"
        '        <TALLYMESSAGE xmlns:UDF="TallyUDF">\n'
        '          <VOUCHER VCHTYPE="Journal" ACTION="Create">\n'
        f"          <DATE>{d}</DATE>\n"
        "          <VOUCHERTYPENAME>Journal</VOUCHERTYPENAME>\n"
        f"          <VOUCHERNUMBER>{escape(j['voucher_no'])}</VOUCHERNUMBER>\n"
        f"          <NARRATION>{escape(j['narration'])}</NARRATION>\n"
        + "\n".join(lines) + "\n"
        "          </VOUCHER>\n"
        "        </TALLYMESSAGE>\n"
        "      </REQUESTDATA>\n"
        "    </IMPORTDATA>\n"
        "  </BODY>\n"
        "</ENVELOPE>\n")
