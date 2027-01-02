"""Batch 65: what the payslip PDF shows. One page, every line explains itself in a few words, empty things left out.

build_context(record) -> dict for templates/payslip.html. The amounts are the saved payroll figures; nothing is
calculated again here except day counts and short notes.
"""
from decimal import Decimal, InvalidOperation

from common.branding import get_organization_branding, load_organization_logo

from ..models import PayrollSettings

ZERO = Decimal("0")
BRAND = "#1F3A5F"
STATUTORY = {"PF", "VPF", "ESI", "PT", "LWF"}


def dec(v):
    try:
        return Decimal(str(v if v not in (None, "") else 0))
    except (InvalidOperation, ValueError):
        return ZERO


def money(v):
    return f"{dec(v):,.2f}"


def num(v):
    """2.50 -> "2.5", 3.00 -> "3"."""
    s = f"{dec(v).quantize(Decimal('0.01')):f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def hm(minutes):
    from .payslip import format_minutes
    return format_minutes(int(minutes or 0))


def mask(acc):
    acc = "".join(ch for ch in str(acc or "") if ch.isalnum())
    return ("••••" + acc[-4:]) if len(acc) >= 4 else ""


def _plural(n, word):
    return f"{num(n)} {word}" + ("" if dec(n) == 1 else "s")


def _short(text, limit=60):
    text = " ".join(str(text or "").replace("₹", "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def lop_note(details, breakdown, before_word="not employed"):
    absent, half = dec(details.get("absent_days")), dec(details.get("half_days"))
    unpaid, before = dec(details.get("unpaid_leave_days")), dec(details.get("not_employed_days"))
    rule = (breakdown or {}).get("late_rule") or {}
    pen = len(rule.get("penalty_days") or [])
    if pen:                                   # late-rule days are inside absent / half-day counts
        if rule.get("penalty") == "FULL_DAY":
            absent = max(absent - pen, ZERO)
        else:
            half = max(half - pen, ZERO)
    late_days = dec(pen) * (Decimal("1") if rule.get("penalty") == "FULL_DAY" else Decimal("0.5"))
    total = absent + half * Decimal("0.5") + unpaid + before + late_days
    parts = []
    if absent:
        parts.append(f"{num(absent)} absent")
    if half:
        parts.append(_plural(half, "half day"))
    if unpaid:
        parts.append(f"{num(unpaid)} unpaid leave")
    if pen:
        parts.append(_plural(pen, "late day"))
    if before:
        parts.append(f"{num(before)} {before_word}")
    if total <= 0:
        return ""
    return f"{_plural(total, 'day')}" + (f" ({', '.join(parts)})" if parts else "")


def line_note(item, breakdown, mode, before_word="not employed"):
    d = item.calculation_details or {}
    code = (item.component_code or "").upper()
    adjusted = int(dec(d.get("late_overtime_adjusted_minutes")))
    if code == "OT":
        t = hm(dec(d.get("hours")) * 60)
        t += ", after offsetting late" if adjusted else ""
        return t + (", pay period maximum" if d.get("overtime_period_cap_minutes") else "")      # batch 67
    if code == "LATE":
        t = hm(d.get("late_minutes"))
        note = t + (", after offsetting overtime" if adjusted else "")
        if d.get("capped_to_zero_net"):
            note += ", limited to available pay"
        return note
    if code == "LOP":
        return lop_note(d, breakdown, before_word)
    if code == "OFF_DAY_PAY":
        n = sum((dec(x.get("days")) for x in (d.get("days") or [])), ZERO)
        return _plural(n, "day") if n else ""
    if code in STATUTORY:
        # "12% of ₹15,000.00 (PF wage ceiling; ...)" -> "12% of 15,000.00"
        return _short(str(d.get("explanation") or "").split(" (")[0], 40) if mode == "FULL" else ""
    if d.get("explanation"):
        return _short(d.get("explanation"))
    return ""


def _name(employee):
    return " ".join(p for p in (employee.first_name, getattr(employee, "middle_name", None), employee.last_name) if p)


def build_context(record):
    employee, org, run = record.employee, record.organization, record.payroll_run
    st = PayrollSettings.objects.filter(organization=org).first()
    mode = (record.breakdown or {}).get("payslip_mode") or (st.payslip_mode if st else "FULL")
    bd = record.breakdown or {}
    branding = get_organization_branding(org)
    logo_b64, _fn, logo_mime = load_organization_logo(org, as_base64=True)

    j, x = employee.joining_date, getattr(employee, "resignation_date", None)
    if j and run.period_start < j <= run.period_end:
        before_word = "before joining"
    elif x and run.period_start <= x < run.period_end:
        before_word = "after leaving"
    else:
        before_word = "not employed"
    earnings, deductions, codes = [], [], set()
    for item in record.line_items.all().order_by("id"):
        if dec(item.amount) == 0:
            continue
        codes.add((item.component_code or "").upper())
        row = {"name": item.component_name, "note": line_note(item, bd, mode, before_word), "amount": money(item.amount)}
        (earnings if item.component_type == "EARNING" else deductions).append(row)

    # employee block: two columns, empty values left out
    dept = getattr(employee.department_ref, "name", None) or employee.department
    branch = getattr(employee.branch, "name", None) if getattr(employee, "branch_id", None) else None
    left = [("Employee", _name(employee)), ("Code", employee.employee_code),
            ("Designation", getattr(employee.designation_ref, "name", None) or employee.designation),
            ("Department", " · ".join(x for x in (dept, branch) if x)),
            ("Joined", employee.joining_date.strftime("%d %b %Y") if employee.joining_date else None)]
    right = [("PAN", employee.pan_number or None),
             ("UAN", employee.pf_uan if {"PF", "VPF"} & codes else None),
             ("ESI no.", employee.esi_ip_number if "ESI" in codes else None),
             ("Bank", " ".join(x for x in (employee.bank_name, mask(employee.bank_account_number)) if x) or None),
             ("Pay period", f"{run.period_start:%d %b} – {run.period_end:%d %b %Y}")]
    left = [r for r in left if r[1]]
    right = [r for r in right if r[1]]
    rows = max(len(left), len(right))
    emp_rows = [(left[i] if i < len(left) else ("", ""), right[i] if i < len(right) else ("", "")) for i in range(rows)]

    # days row: always working / paid / present, others only above zero
    base = dec(bd.get("base_days"))
    days = []
    if base:                     # what the month's salary is divided by
        days.append(("Month days" if bd.get("salary_basis") == "CALENDAR_DAYS" else "Working days", num(base)))
    if bd.get("payable_days") not in (None, ""):
        days.append(("Paid days", num(bd.get("payable_days"))))
    days.append(("Present", num(record.present_days)))
    for label, v in (("Half day", record.half_days), ("Absent", record.absent_days),
                     ("Leave", record.paid_leave_days), ("Unpaid leave", record.unpaid_leave_days),
                     ("Holiday", record.holiday_days), ("Week off", record.weekly_off_days)):
        if dec(v) > 0:
            days.append((label, num(v)))
    if record.late_minutes:
        days.append(("Late", hm(record.late_minutes)))
    if dec(record.overtime_hours) > 0:
        days.append(("Overtime", hm(dec(record.overtime_hours) * 60)))
    joined_note = None
    if employee.joining_date and run.period_start < employee.joining_date <= run.period_end:
        days.append(("Joined", employee.joining_date.strftime("%d %b")))
        joined_note = f"Joined {employee.joining_date:%d %b %Y}"
    day_rows = [days[i:i + 7] for i in range(0, len(days), 7)]

    company = []
    if mode == "FULL":
        for label, v in (("PF employer", record.pf_employer), ("EPS", record.eps), ("EDLI", record.edli),
                         ("ESI employer", record.esi_employer), ("LWF employer", record.lwf_employer)):
            if dec(v) > 0:
                company.append({"name": label, "amount": money(v)})

    payments = [{"text": " · ".join(x for x in (f"Paid {p.payment_date:%d %b %Y}" if p.payment_date else "Paid",
                                                  p.get_payment_mode_display(), p.transaction_reference or "") if x),
                 "amount": money(p.amount)} for p in record.payments.all().order_by("payment_date", "id")]
    remaining = dec(record.net) - dec(record.paid_amount)

    from .payslip import amount_to_words
    extra = [x for x in (branding.get("company_address"),
                         f"GSTIN {branding['company_gst']}" if branding.get("company_gst") else None,
                         f"CIN {org.cin_number}" if getattr(org, "cin_number", None) else None) if x]
    return {
        "brand": BRAND,
        "company_name": branding.get("company_name") or org.organization_name,
        "company_line": " · ".join(extra),
        "logo_data_uri": f"data:{logo_mime};base64,{logo_b64}" if logo_b64 and logo_mime else None,
        "month": run.period_start.strftime("%B %Y"),
        "emp_rows": emp_rows,
        "earnings": earnings, "deductions": deductions,
        "gross": money(record.gross_earnings), "total_deductions": money(record.total_deductions),
        "net": money(record.net), "net_words": amount_to_words(record.net),
        "day_rows": day_rows, "joined_note": joined_note,
        "company_paid": company, "payments": payments,
        "payment_status": "Not paid yet" if record.payment_status == "UNPAID" else record.get_payment_status_display(),
        "remaining": money(remaining) if remaining > 0 and payments else None,
        "mode": mode,
        "currency": (getattr(st, "currency", None) or "INR") if st else "INR",
    }
