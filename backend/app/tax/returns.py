"""
Batch 58: quarterly salary TDS return + bulk tax statements.

Quarterly return (Form 138 from tax year 2026-27; Form 24Q up to 2025-26)
  challans            TdsChallan rows (BSR code, deposit date, challan serial, amounts) per salary month
  return_data()       deductor block + challans + Annexure I rows (each linked to its month's challan)
                      + Annexure II (Q4) + warnings + ready_to_file
  return_workbook()   one Excel file with the sheets Deductor / Challans / Annexure I / Annexure II / Warnings,
                      laid out like the return so the data can be keyed or imported into the government
                      Return Preparation Utility (RPU) and validated with the FVU. The FVU text file itself is
                      produced by the RPU, not here.

Bulk statements
  statements_zip()    one PDF salary tax computation statement per employee, in a ZIP (max 500 per call)
  email_statements()  the same PDF emailed to each employee (login email, else personal email)
"""
import re
import zipfile
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from io import BytesIO

from django.db.models.functions import Length
from django.utils import timezone

from .engine import TaxError, q2, year_bounds, year_label

ZERO = Decimal("0")
TAN_RE = re.compile(r"^[A-Z]{4}[0-9]{5}[A-Z]$")
PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
MAX_STATEMENTS = 500
AMOUNT_FIELDS = ("tax_amount", "surcharge", "cess", "interest", "fee", "other")
QUARTERS = {1: (4, 5, 6), 2: (7, 8, 9), 3: (10, 11, 12), 4: (1, 2, 3)}


def form_name(tax_year):
    return "Form 138" if tax_year >= 2026 else "Form 24Q"


def quarter_of(month_date):
    for q, months in QUARTERS.items():
        if month_date.month in months:
            return q
    return None


def tax_year_of(month_date):
    return month_date.year if month_date.month >= 4 else month_date.year - 1


# =========================================================
# CHALLANS
# =========================================================

def challan_row(c):
    return {"id": c.id, "tax_year": c.tax_year, "tax_year_label": year_label(c.tax_year),
            "quarter": quarter_of(c.month), "month": f"{c.month:%Y-%m}", "month_label": f"{c.month:%b %Y}",
            "bsr_code": c.bsr_code, "deposit_date": str(c.deposit_date), "challan_serial": c.challan_serial,
            **{f: str(getattr(c, f)) for f in AMOUNT_FIELDS}, "total": str(q2(c.total)),
            "minor_head": c.minor_head, "is_book_entry": c.is_book_entry, "note": c.note,
            "created_at": c.created_at, "updated_at": c.updated_at}


def _parse_month(value):
    v = str(value or "").strip()
    for fmt in ("%Y-%m", "%Y-%m-%d"):
        try:
            d = timezone.datetime.strptime(v, fmt).date()
            return d.replace(day=1)
        except ValueError:
            continue
    return None


def save_challan(organization, data, user=None, challan=None):
    from .models import TdsChallan
    errors = {}
    obj = challan or TdsChallan(organization=organization, created_by=user)

    def given(k):
        return k in data and data.get(k) is not None

    if challan is None or given("month"):
        m = _parse_month(data.get("month"))
        if m is None:
            errors["month"] = ["Use YYYY-MM (the salary month the tax was deducted in)."]
        else:
            obj.month, obj.tax_year = m, tax_year_of(m)
    if challan is None or given("bsr_code"):
        v = re.sub(r"\s", "", str(data.get("bsr_code") or ""))
        if not re.fullmatch(r"\d{7}", v):
            errors["bsr_code"] = ["BSR code is 7 digits."]
        obj.bsr_code = v
    if challan is None or given("challan_serial"):
        v = re.sub(r"\s", "", str(data.get("challan_serial") or ""))
        if not re.fullmatch(r"\d{1,5}", v):
            errors["challan_serial"] = ["Challan serial number is up to 5 digits."]
        obj.challan_serial = v.zfill(5) if v.isdigit() else v
    if challan is None or given("deposit_date"):
        try:
            obj.deposit_date = date.fromisoformat(str(data.get("deposit_date") or ""))
        except ValueError:
            errors["deposit_date"] = ["Use YYYY-MM-DD."]
    for f in AMOUNT_FIELDS:
        if given(f) or (challan is None and f == "tax_amount"):
            try:
                v = q2(Decimal(str(data.get(f) if data.get(f) not in ("", None) else "0")))
                if v < 0:
                    raise InvalidOperation
                setattr(obj, f, v)
            except (InvalidOperation, ValueError):
                errors[f] = ["Enter an amount of 0 or more."]
    if given("minor_head"):
        v = str(data.get("minor_head")).strip()
        if v not in ("200", "400"):
            errors["minor_head"] = ["200 (TDS payable by taxpayer) or 400 (regular assessment)."]
        obj.minor_head = v
    if given("is_book_entry"):
        obj.is_book_entry = str(data.get("is_book_entry")).lower() in ("1", "true", "yes")
    if given("note"):
        obj.note = str(data.get("note"))[:255]
    if not errors and obj.month and obj.deposit_date and obj.deposit_date < obj.month:
        errors["deposit_date"] = ["The deposit date cannot be before the salary month."]
    if not errors and obj.tax_amount + obj.surcharge + obj.cess <= 0:
        errors["tax_amount"] = ["Enter the tax deposited."]
    if not errors:
        dup = TdsChallan.objects.filter(organization=organization, bsr_code=obj.bsr_code,
                                        deposit_date=obj.deposit_date, challan_serial=obj.challan_serial)
        if obj.pk:
            dup = dup.exclude(pk=obj.pk)
        if dup.exists():
            errors["challan_serial"] = ["This challan (BSR code + date + serial) is already recorded."]
    if errors:
        raise TaxError("Validation failed.", errors)
    obj.save()
    return obj


# =========================================================
# QUARTERLY RETURN
# =========================================================

def _deductor(organization, st):
    owner = organization.owner
    address = ", ".join(x for x in (organization.address_line_1, organization.address_line_2, organization.city,
                                     organization.state, organization.pincode) if x)
    return {
        "tan": (st.tan_number if st else None) or "",
        "name": (st.tds_deductor_name if st else None) or organization.legal_name or organization.organization_name,
        "pan": organization.pan_number or "",
        "address": (st.tds_deductor_address if st else None) or address,
        "state": organization.state or "", "pincode": organization.pincode or "",
        "email": organization.email or getattr(owner, "email", "") or "",
        "phone": organization.phone_number or getattr(owner, "mobile", "") or "",
        "responsible_person": (f"{owner.first_name} {owner.last_name}".strip() if owner else ""),
        "responsible_email": getattr(owner, "email", "") or "",
        "responsible_mobile": getattr(owner, "mobile", "") or "",
        "category": "Company / other (choose in the utility)",
    }


def return_data(organization, tax_year, quarter):
    from app.payroll.models import CompanyStatutorySettings, PayrollRun
    from . import services as svc
    from .models import TdsChallan
    base = svc.form138_report(organization, tax_year, quarter)
    st = CompanyStatutorySettings.objects.filter(organization=organization).first()
    deductor = _deductor(organization, st)
    months = QUARTERS[quarter]
    start, end = year_bounds(tax_year)
    challans = list(TdsChallan.objects.filter(organization=organization, tax_year=tax_year,
                                              month__month__in=months).order_by("month", "deposit_date", "id"))
    by_month = defaultdict(list)
    for c in challans:
        by_month[c.month.month].append(c)

    warnings = []

    def warn(level, code, message, **extra):
        warnings.append({"level": level, "code": code, "message": message, **extra})

    if not deductor["tan"]:
        warn("error", "TAN_MISSING", "TAN is not set in company statutory settings.")
    elif not TAN_RE.match(deductor["tan"].upper()):
        warn("error", "TAN_INVALID", f"TAN {deductor['tan']} is not in the format ABCD12345E.")
    if not deductor["pan"]:
        warn("warning", "DEDUCTOR_PAN_MISSING", "Company PAN is not set (company profile).")

    open_runs = PayrollRun.objects.filter(organization=organization, period_end__gte=start, period_end__lte=end,
                                          period_end__month__in=months).exclude(status="FINALIZED")
    for r in open_runs:
        warn("warning", "PAYROLL_NOT_FINALIZED",
             f"Payroll {r.period_start} to {r.period_end} is not finalized; it is not in the return yet.")

    rows, month_tds = [], defaultdict(lambda: ZERO)
    for r in base["rows"]:
        paid_on = date.fromisoformat(r["paid_on"])
        linked = by_month.get(paid_on.month) or []
        c = linked[0] if linked else None
        pan = r["pan"]
        if pan != "PANNOTAVBL" and not PAN_RE.match(pan.upper()):
            warn("error", "PAN_INVALID", f"{r['employee_code']} {r['name']}: PAN {pan} is not valid.",
                 employee_code=r["employee_code"])
        elif pan == "PANNOTAVBL" and r["tds"] > 0:
            warn("warning", "PAN_MISSING", f"{r['employee_code']} {r['name']}: no PAN (higher rate may apply).",
                 employee_code=r["employee_code"])
        month_tds[paid_on.month] += r["tds"]
        rows.append({**r, "deduction_date": r["paid_on"],
                     "challan_bsr_code": c.bsr_code if c else "", "challan_date": str(c.deposit_date) if c else "",
                     "challan_serial": c.challan_serial if c else "",
                     "challan_id": c.id if c else None})
    for m in months:
        deposited = q2(sum(((c.tax_amount + c.surcharge + c.cess) for c in by_month.get(m, [])), ZERO))
        due = q2(month_tds.get(m, ZERO))
        label = date(tax_year if m >= 4 else tax_year + 1, m, 1).strftime("%b %Y")
        if due > 0 and not by_month.get(m):
            warn("error", "CHALLAN_MISSING", f"{label}: TDS {due} deducted but no challan recorded.", month=label)
        elif deposited != due and (due > 0 or deposited > 0):
            warn("error" if deposited < due else "warning", "CHALLAN_MISMATCH",
                 f"{label}: TDS deducted {due}, challan tax deposited {deposited}.", month=label)
        if len(by_month.get(m, [])) > 1:
            warn("info", "SEVERAL_CHALLANS", f"{label}: more than one challan; rows are linked to the first one. "
                 "Split them in the utility if needed.", month=label)
    ready = not any(w["level"] == "error" for w in warnings)
    return {
        "form": form_name(tax_year), "tax_year": tax_year, "tax_year_label": year_label(tax_year),
        "quarter": quarter, "deductor": deductor,
        "challans": [challan_row(c) for c in challans],
        "annexure_1": rows, "annexure_2": base["annual_salary_details"],
        "totals": {"amount_paid": q2(base["totals"]["amount_paid"]), "tds": q2(base["totals"]["tds"]),
                   "challan_tax": q2(sum(((c.tax_amount + c.surcharge + c.cess) for c in challans), ZERO)),
                   "challan_total": q2(sum((c.total for c in challans), ZERO))},
        "warnings": warnings, "ready_to_file": ready,
        "due_date": {1: f"31 Jul {tax_year}", 2: f"31 Oct {tax_year}", 3: f"31 Jan {tax_year + 1}",
                     4: f"31 May {tax_year + 1}"}[quarter],
    }


def jsonable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [jsonable(v) for v in value]
    return value


def return_workbook(organization, data):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    fill = PatternFill("solid", fgColor="1F3A5F")

    def sheet(ws, title, headers, rows):
        ws.title = title
        ws.cell(row=1, column=1, value=f"{organization.organization_name} - {data['form']} "
                                       f"{data['tax_year_label']} Q{data['quarter']} - {title}").font = Font(bold=True)
        for i, h in enumerate(headers, start=1):
            c = ws.cell(row=3, column=i, value=h[1])
            c.font, c.fill = Font(bold=True, color="FFFFFF"), fill
        for r_i, row in enumerate(rows, start=4):
            for i, h in enumerate(headers, start=1):
                v = row.get(h[0])
                if isinstance(v, Decimal):
                    v = float(v)
                elif isinstance(v, str) and h[0] in MONEY_KEYS:
                    try:
                        v = float(v)
                    except ValueError:
                        pass
                cell = ws.cell(row=r_i, column=i, value=v)
                if h[0] in MONEY_KEYS:
                    cell.number_format = "#,##0.00"
        for i, h in enumerate(headers, start=1):
            longest = max([len(h[1])] + [len(str(r.get(h[0]) or "")) for r in rows[:300]])
            ws.column_dimensions[get_column_letter(i)].width = min(max(longest + 2, 10), 50)
        ws.freeze_panes = "A4"

    d = data["deductor"]
    sheet(wb.active, "Deductor", [("k", "Field"), ("v", "Value")],
          [{"k": "Form", "v": data["form"]}, {"k": "Tax year", "v": data["tax_year_label"]},
           {"k": "Quarter", "v": f"Q{data['quarter']}"}, {"k": "Due date", "v": data["due_date"]},
           {"k": "TAN", "v": d["tan"]}, {"k": "Deductor name", "v": d["name"]}, {"k": "PAN", "v": d["pan"]},
           {"k": "Address", "v": d["address"]}, {"k": "State", "v": d["state"]}, {"k": "Pincode", "v": d["pincode"]},
           {"k": "Email", "v": d["email"]}, {"k": "Phone", "v": d["phone"]},
           {"k": "Responsible person", "v": d["responsible_person"]},
           {"k": "Responsible person email", "v": d["responsible_email"]},
           {"k": "Responsible person mobile", "v": d["responsible_mobile"]},
           {"k": "Ready to file", "v": "Yes" if data["ready_to_file"] else "No - see Warnings"}])
    sheet(wb.create_sheet(), "Challans",
          [("month_label", "Salary month"), ("bsr_code", "BSR code"), ("deposit_date", "Date of deposit"),
           ("challan_serial", "Challan serial no."), ("tax_amount", "Tax"), ("surcharge", "Surcharge"),
           ("cess", "Cess"), ("interest", "Interest"), ("fee", "Fee"), ("other", "Others"), ("total", "Total"),
           ("minor_head", "Minor head"), ("is_book_entry", "Book entry"), ("note", "Note")],
          data["challans"])
    sheet(wb.create_sheet(), "Annexure I",
          [("employee_code", "Employee code"), ("pan", "PAN"), ("name", "Name"), ("regime", "Regime"),
           ("paid_on", "Date of payment / credit"), ("deduction_date", "Date of deduction"),
           ("amount_paid", "Amount paid / credited"), ("tds", "Tax deducted"),
           ("challan_bsr_code", "Challan BSR code"), ("challan_date", "Challan date"),
           ("challan_serial", "Challan serial"), ("note", "Note")],
          data["annexure_1"])
    if data["quarter"] == 4:
        sheet(wb.create_sheet(), "Annexure II",
              [("employee_code", "Employee code"), ("pan", "PAN"), ("name", "Name"), ("regime", "Regime"),
               ("gross_salary", "Gross salary"), ("hra_exempt", "HRA exempt"),
               ("standard_deduction", "Standard deduction"), ("professional_tax", "Professional tax"),
               ("chapter_deductions", "Chapter deductions"), ("home_loan_interest", "Home loan interest"),
               ("taxable_income", "Taxable income"), ("tax", "Tax on income"),
               ("tds_this_employer", "TDS this employer"), ("tds_previous_employer", "TDS previous employer"),
               ("shortfall", "Shortfall"), ("excess", "Excess"), ("error", "Error")],
              data["annexure_2"])
    sheet(wb.create_sheet(), "Warnings", [("level", "Level"), ("code", "Code"), ("message", "Message")],
          data["warnings"] or [{"level": "ok", "code": "", "message": "No problems found."}])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


MONEY_KEYS = {"tax_amount", "surcharge", "cess", "interest", "fee", "other", "total", "amount_paid", "tds",
              "gross_salary", "hra_exempt", "standard_deduction", "professional_tax", "chapter_deductions",
              "home_loan_interest", "taxable_income", "tax", "tds_this_employer", "tds_previous_employer",
              "shortfall", "excess"}


# =========================================================
# BULK STATEMENTS
# =========================================================

def statement_employees(organization, tax_year, employee_ids=None):
    from app.employees.models import Employee
    from app.payroll.models import PayrollRecord
    start, end = year_bounds(tax_year)
    if employee_ids:
        qs = Employee.objects.filter(organization=organization, id__in=employee_ids)
    else:
        ids = set(PayrollRecord.objects.filter(organization=organization, generation_status="GENERATED",
                                               payroll_run__status="FINALIZED", payroll_run__period_end__gte=start,
                                               payroll_run__period_end__lte=end).values_list("employee_id", flat=True))
        qs = Employee.objects.filter(organization=organization, id__in=ids)
    return list(qs.select_related("user").order_by(Length("employee_code"), "employee_code"))


def _pdf_name(employee, tax_year):
    return f"tax_statement_{employee.employee_code}_{year_label(tax_year)}.pdf"


def statements_zip(organization, tax_year, employee_ids=None):
    from .services import annual_statement_pdf
    employees = statement_employees(organization, tax_year, employee_ids)
    if not employees:
        raise TaxError("No employees with finalized payroll in this tax year.", http_status=404)
    if len(employees) > MAX_STATEMENTS:
        raise TaxError(f"{len(employees)} employees: send up to {MAX_STATEMENTS} employee_ids per call.",
                       {"employee_ids": [f"Up to {MAX_STATEMENTS}."]})
    buf, errors, done = BytesIO(), [], 0
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for e in employees:
            try:
                z.writestr(_pdf_name(e, tax_year), annual_statement_pdf(organization, e, tax_year))
                done += 1
            except Exception as exc:
                errors.append(f"{e.employee_code} {e.first_name} {e.last_name or ''}: {exc}")
        if errors:
            z.writestr("errors.txt", "\n".join(errors))
    return buf.getvalue(), done, errors


def employee_email(employee):
    user = getattr(employee, "user", None)
    return (getattr(user, "email", None) or employee.personal_email or "").strip()


def email_statements(organization, tax_year, employee_ids=None, message=""):
    from common.emails import send_branded_email
    from .services import annual_statement_pdf
    employees = statement_employees(organization, tax_year, employee_ids)
    if not employees:
        raise TaxError("No employees with finalized payroll in this tax year.", http_status=404)
    if len(employees) > MAX_STATEMENTS:
        raise TaxError(f"{len(employees)} employees: send up to {MAX_STATEMENTS} employee_ids per call.",
                       {"employee_ids": [f"Up to {MAX_STATEMENTS}."]})
    sent, skipped, failed = [], [], []
    for e in employees:
        to = employee_email(e)
        if not to:
            skipped.append({"employee_id": e.id, "employee_code": e.employee_code, "reason": "No email"})
            continue
        try:
            pdf = annual_statement_pdf(organization, e, tax_year)
            send_branded_email(
                to=to, subject=f"Your salary tax statement {year_label(tax_year)}",
                template="tax_statement_email.html", organization=organization,
                context={"employee": e, "tax_year_label": year_label(tax_year), "message": message,
                         "company_name": organization.organization_name},
                attachments=[(_pdf_name(e, tax_year), pdf, "application/pdf")])
            sent.append({"employee_id": e.id, "employee_code": e.employee_code, "email": to})
        except Exception as exc:
            failed.append({"employee_id": e.id, "employee_code": e.employee_code, "reason": str(exc)[:200]})
    return {"sent": sent, "skipped": skipped, "failed": failed,
            "counts": {"sent": len(sent), "skipped": len(skipped), "failed": len(failed)}}
