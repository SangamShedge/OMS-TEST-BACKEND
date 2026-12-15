"""Declarations, proofs, regime choice and exports (batch 30). Views stay thin."""
from django.db.models.functions import Length  # batch 51: QS999 before QS1000
import os
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from .engine import TaxError, default_regime, get_settings, q2, tax_year_for, year_bounds, year_label
from .models import TaxDeclaration, TaxDeclarationItem

ZERO = Decimal("0")
SECTIONS = dict(TaxDeclarationItem.SECTION_CHOICES)
ALLOWED_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".heic"}
MAX_PROOF_MB = 5
DECL_FIELDS = ("metro_city", "landlord_name", "landlord_pan", "prev_employer_name", "prev_taxable_salary", "prev_tds",
               "prev_professional_tax", "prev_pf")


def parse_year(value, today=None):
    if value in (None, ""):
        return tax_year_for(today or timezone.localdate())
    try:
        s = str(value)
        y = int(s[:4])
        if not 2020 <= y <= 2100:
            raise ValueError
        return y
    except (TypeError, ValueError):
        raise TaxError("Validation failed.", {"tax_year": ["Use the starting year, e.g. 2026 for 2026-27."]})


def _money(value, field, errors):
    try:
        v = q2(Decimal(str(value)))
        if v < 0:
            raise InvalidOperation
        return v
    except (InvalidOperation, TypeError, ValueError):
        errors[field] = ["Must be a positive amount."]
        return None


def window_state(start, end, today=None):
    today = today or timezone.localdate()
    if start and today < start:
        return "NOT_OPEN"
    if end and today > end:
        return "CLOSED"
    return "OPEN"


def get_or_create_declaration(organization, employee, tax_year):
    decl = TaxDeclaration.objects.filter(employee=employee, tax_year=tax_year).first()
    if decl is None:
        decl = TaxDeclaration.objects.create(organization=organization, employee=employee, tax_year=tax_year,
                                             regime=default_regime(employee))
    return decl


def declaration_for_view(employee, tax_year):
    return (TaxDeclaration.objects.filter(employee=employee, tax_year=tax_year)
            .prefetch_related("items", "items__reviewed_by").first())


def regime_locked(decl, st, today=None):
    if decl is not None and decl.regime_locked is not None:
        return decl.regime_locked
    return window_state(st.regime_window_start, st.regime_window_end, today) != "OPEN"


def windows(st, today=None):
    return {
        "regime": {"start": st.regime_window_start, "end": st.regime_window_end,
                   "state": window_state(st.regime_window_start, st.regime_window_end, today)},
        "declaration": {"start": st.declaration_window_start, "end": st.declaration_window_end,
                        "state": window_state(st.declaration_window_start, st.declaration_window_end, today)},
        "proof": {"start": st.proof_window_start, "end": st.proof_window_end,
                  "state": window_state(st.proof_window_start, st.proof_window_end, today)},
    }


@transaction.atomic
def set_regime(organization, employee, tax_year, regime, *, by_admin=False, locked=None):
    regime = str(regime or "").upper()
    if regime not in ("OLD", "NEW"):
        raise TaxError("Validation failed.", {"regime": ["Use OLD or NEW."]})
    st = get_settings(organization)
    decl = get_or_create_declaration(organization, employee, tax_year)
    decl = TaxDeclaration.objects.select_for_update().get(pk=decl.pk)
    if not by_admin and regime_locked(decl, st) and regime != decl.regime:
        raise TaxError("The regime choice is closed for this year; ask HR / payroll to change it.")
    decl.regime, decl.regime_chosen_at = regime, timezone.now()
    if by_admin and locked is not None:
        decl.regime_locked = bool(locked)
    decl.save()
    if tax_year == tax_year_for(timezone.localdate()) and getattr(employee, "tax_regime", None) != regime:
        type(employee).objects.filter(pk=employee.pk).update(tax_regime=regime)
    return decl


@transaction.atomic
def save_declaration(organization, employee, tax_year, data, *, by_admin=False):
    st = get_settings(organization)
    if not by_admin and window_state(st.declaration_window_start, st.declaration_window_end) != "OPEN":
        raise TaxError("The declaration window is closed.")
    decl = get_or_create_declaration(organization, employee, tax_year)
    decl = TaxDeclaration.objects.select_for_update().get(pk=decl.pk)
    errors = {}
    for f in DECL_FIELDS:
        if f not in data:
            continue
        v = data.get(f)
        if f == "metro_city":
            decl.metro_city = v in (True, "true", "True", "1", 1)
        elif f.startswith("prev_") and f != "prev_employer_name":
            m = _money(v or 0, f, errors)
            if m is not None:
                setattr(decl, f, m)
        elif f == "landlord_pan":
            pan = str(v or "").strip().upper()
            if pan and (len(pan) != 10 or not pan[:5].isalpha() or not pan[5:9].isdigit() or not pan[9].isalpha()):
                errors[f] = ["PAN looks wrong (format AAAAA9999A)."]
            decl.landlord_pan = pan
        else:
            setattr(decl, f, str(v or "").strip()[:200])

    rows = data.get("items")
    if rows is not None and not isinstance(rows, list):
        errors["items"] = ["Must be a list."]
        rows = None
    delete_ids = data.get("delete_item_ids") or []
    if delete_ids:
        bad = decl.items.filter(id__in=delete_ids).exclude(proof_status="NOT_SUBMITTED")
        if bad.exists() and not by_admin:
            errors["delete_item_ids"] = ["Items with a proof under review or reviewed cannot be removed."]
    item_errors = {}
    plans = []
    for n, row in enumerate(rows or []):
        row = row or {}
        e = {}
        section = str(row.get("section") or "").upper()
        if section not in SECTIONS:
            e["section"] = [f"Use one of {', '.join(SECTIONS)}."]
        amount = _money(row.get("declared_amount"), "declared_amount", e)
        item = None
        if row.get("id"):
            item = decl.items.filter(id=row.get("id")).first()
            if item is None:
                e["id"] = ["Not one of your items."]
            elif item.proof_status in ("PENDING", "APPROVED") and not by_admin:
                e["id"] = ["This item's proof is under review or approved; it cannot be changed."]
        if e:
            item_errors[str(n)] = e
            continue
        plans.append((item, section, amount, str(row.get("description") or "").strip()[:200],
                      bool(row.get("is_senior_citizen"))))
    if item_errors:
        errors["items"] = item_errors
    if errors:
        raise TaxError("Validation failed.", errors)
    decl.save()
    if delete_ids:
        decl.items.filter(id__in=delete_ids).delete()
    for item, section, amount, desc, senior in plans:
        if item is None:
            TaxDeclarationItem.objects.create(declaration=decl, section=section, declared_amount=amount,
                                              description=desc, is_senior_citizen=senior)
        else:
            item.section, item.declared_amount, item.description, item.is_senior_citizen = section, amount, desc, senior
            if item.proof_status == "REJECTED":
                item.proof_status = "NOT_SUBMITTED"
            item.save()
    if data.get("submit") in (True, "true", "1", 1):
        decl.status, decl.submitted_at = "SUBMITTED", timezone.now()
        decl.save(update_fields=["status", "submitted_at", "updated_at"])
    return decl


@transaction.atomic
def upload_proof(organization, employee, item_id, file, amount):
    st = get_settings(organization)
    if window_state(st.proof_window_start, st.proof_window_end) != "OPEN":
        raise TaxError("The proof submission window is closed.")
    item = TaxDeclarationItem.objects.select_for_update().filter(
        id=item_id or 0, declaration__employee=employee, declaration__organization=organization).first()
    if item is None:
        raise TaxError("Item not found.", http_status=404)
    if item.proof_status == "APPROVED":
        raise TaxError("This proof is already approved.")
    if file is None:
        raise TaxError("Validation failed.", {"file": ["Attach the proof (PDF or image)."]})
    ext = os.path.splitext(file.name or "")[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise TaxError("Validation failed.", {"file": ["PDF or image (jpg, png, webp, heic) only."]})
    if file.size > MAX_PROOF_MB * 1024 * 1024:
        raise TaxError("Validation failed.", {"file": [f"Larger than {MAX_PROOF_MB} MB."]})
    errors = {}
    proof_amount = _money(amount if amount not in (None, "") else item.declared_amount, "proof_amount", errors)
    if errors:
        raise TaxError("Validation failed.", errors)
    from common.s3_utils import delete_from_s3, upload_to_s3
    old_key = item.proof_file.name if item.proof_file else None
    key = upload_to_s3(file=file, folder=f"tax/{organization.id}/proofs")
    item.proof_file.name = key
    if old_key:
        transaction.on_commit(lambda: delete_from_s3(old_key))
    item.proof_amount, item.proof_status, item.proof_submitted_at = proof_amount, "PENDING", timezone.now()
    item.approved_amount, item.reviewed_by, item.reviewed_at, item.review_note = None, None, None, ""
    item.save()
    return item


@transaction.atomic
def review_proof(organization, item_id, approve, approved_amount, note, user):
    item = TaxDeclarationItem.objects.select_for_update().select_related("declaration__employee").filter(
        id=item_id or 0, declaration__organization=organization).first()
    if item is None:
        raise TaxError("Item not found.", http_status=404)
    if item.proof_status != "PENDING":
        raise TaxError("Only a proof under review can be approved or rejected.")
    errors = {}
    if approve:
        amt = _money(approved_amount if approved_amount not in (None, "") else item.proof_amount,
                     "approved_amount", errors)
        if amt is not None and item.proof_amount is not None and amt > item.proof_amount:
            errors["approved_amount"] = ["Cannot be more than the proof amount."]
        if errors:
            raise TaxError("Validation failed.", errors)
        item.approved_amount, item.proof_status = amt, "APPROVED"
    else:
        if not (note or "").strip():
            raise TaxError("Validation failed.", {"review_note": ["Say why the proof is rejected."]})
        item.approved_amount, item.proof_status = None, "REJECTED"
    item.reviewed_by, item.reviewed_at, item.review_note = user, timezone.now(), (note or "").strip()
    item.save()
    return item


# =========================================================
# ROWS
# =========================================================

def item_row(i, request=None):
    url = None
    if i.proof_file and i.proof_file.name:
        from common.s3_utils import get_s3_file_url
        try:
            url = get_s3_file_url(i.proof_file.name)
        except Exception:
            url = None
    return {"id": i.id, "section": i.section, "section_label": SECTIONS.get(i.section, i.section),
            "description": i.description, "declared_amount": str(i.declared_amount),
            "is_senior_citizen": i.is_senior_citizen, "proof_status": i.proof_status,
            "proof_amount": str(i.proof_amount) if i.proof_amount is not None else None, "proof_url": url,
            "proof_submitted_at": i.proof_submitted_at,
            "approved_amount": str(i.approved_amount) if i.approved_amount is not None else None,
            "reviewed_by_name": (i.reviewed_by.get_full_name() or i.reviewed_by.username) if i.reviewed_by else None,
            "reviewed_at": i.reviewed_at, "review_note": i.review_note}


def declaration_row(decl, employee, tax_year, st, request=None):
    e = employee
    base = {"tax_year": year_label(tax_year), "tax_year_start": tax_year,
            "employee": {"id": e.id, "employee_code": e.employee_code,
                         "name": f"{e.first_name} {e.last_name or ''}".strip(), "pan": e.pan_number or None},
            "windows": windows(st), "regime_locked": regime_locked(decl, st)}
    if decl is None:
        return base | {"id": None, "regime": default_regime(e), "regime_chosen_at": None, "status": "DRAFT",
                       "submitted_at": None, "metro_city": False, "landlord_name": "", "landlord_pan": "",
                       "prev_employer_name": "", "prev_taxable_salary": "0.00", "prev_tds": "0.00",
                       "prev_professional_tax": "0.00", "prev_pf": "0.00", "items": [],
                       "proof_counts": {"NOT_SUBMITTED": 0, "PENDING": 0, "APPROVED": 0, "REJECTED": 0}}
    items = list(decl.items.all())
    counts = {k: 0 for k in ("NOT_SUBMITTED", "PENDING", "APPROVED", "REJECTED")}
    for i in items:
        counts[i.proof_status] += 1
    return base | {
        "id": decl.id, "regime": decl.regime, "regime_chosen_at": decl.regime_chosen_at, "status": decl.status,
        "submitted_at": decl.submitted_at, "metro_city": decl.metro_city, "landlord_name": decl.landlord_name,
        "landlord_pan": decl.landlord_pan, "prev_employer_name": decl.prev_employer_name,
        "prev_taxable_salary": str(decl.prev_taxable_salary), "prev_tds": str(decl.prev_tds),
        "prev_professional_tax": str(decl.prev_professional_tax), "prev_pf": str(decl.prev_pf),
        "items": [item_row(i, request) for i in items], "proof_counts": counts,
    }


# =========================================================
# FORM 138 (old 24Q) DATA AND THE ANNUAL STATEMENT
# =========================================================

QUARTERS = {1: (4, 5, 6), 2: (7, 8, 9), 3: (10, 11, 12), 4: (1, 2, 3)}


def form138_report(organization, tax_year, quarter):
    from app.payroll.models import CompanyStatutorySettings, PayrollRecord
    from .engine import annual_worksheet
    if quarter not in QUARTERS:
        raise TaxError("Validation failed.", {"quarter": ["Use 1, 2, 3 or 4."]})
    start, end = year_bounds(tax_year)
    months = QUARTERS[quarter]
    recs = (PayrollRecord.objects.filter(organization=organization, generation_status="GENERATED",
                                         payroll_run__status="FINALIZED", payroll_run__period_end__gte=start,
                                         payroll_run__period_end__lte=end,
                                         payroll_run__period_end__month__in=months)
            .select_related("employee", "payroll_run").order_by(Length("employee__employee_code"), "employee__employee_code", "payroll_run__period_start"))
    st = CompanyStatutorySettings.objects.filter(organization=organization).first()
    rows = []
    for r in recs:
        e = r.employee
        rows.append({"employee_code": e.employee_code, "name": f"{e.first_name} {e.last_name or ''}".strip(),
                     "pan": e.pan_number or "PANNOTAVBL", "regime": (e.tax_regime or "NEW"),
                     "month": f"{r.payroll_run.period_end:%b %Y}", "paid_on": str(r.payroll_run.period_end),
                     "amount_paid": r.gross_earnings, "tds": r.tds,
                     "note": "" if e.pan_number else "No PAN: higher rate may apply"})
    columns = [{"key": "employee_code", "label": "Employee code", "type": "text"},
               {"key": "name", "label": "Name", "type": "text"}, {"key": "pan", "label": "PAN", "type": "text"},
               {"key": "regime", "label": "Regime", "type": "text"}, {"key": "month", "label": "Month", "type": "text"},
               {"key": "paid_on", "label": "Paid / credited on", "type": "text"},
               {"key": "amount_paid", "label": "Amount paid (₹)", "type": "money"},
               {"key": "tds", "label": "TDS (₹)", "type": "money"}, {"key": "note", "label": "Note", "type": "text"}]
    totals = {"amount_paid": q2(sum((x["amount_paid"] for x in rows), ZERO)), "tds": q2(sum((x["tds"] for x in rows), ZERO))}
    annual = []
    if quarter == 4:
        emp_ids = {r.employee_id for r in PayrollRecord.objects.filter(
            organization=organization, generation_status="GENERATED", payroll_run__status="FINALIZED",
            payroll_run__period_end__gte=start, payroll_run__period_end__lte=end)}
        from app.employees.models import Employee
        for e in Employee.objects.filter(id__in=emp_ids).order_by(Length("employee_code"), "employee_code"):
            try:
                ws = annual_worksheet(e, organization, tax_year, today=end)
            except TaxError as exc:
                annual.append({"employee_code": e.employee_code, "error": str(exc)})
                continue
            annual.append({"employee_code": e.employee_code, "name": ws["employee"]["name"],
                           "pan": ws["employee"]["pan"] or "PANNOTAVBL", "regime": ws["regime"],
                           "gross_salary": ws["income"]["gross_salary"], "hra_exempt": ws["exemptions"]["hra"],
                           "standard_deduction": ws["deductions"]["standard_deduction"],
                           "professional_tax": ws["deductions"]["professional_tax"],
                           "chapter_deductions": ws["deductions"]["chapter_total"],
                           "home_loan_interest": ws["deductions"]["home_loan_interest"],
                           "taxable_income": ws["taxable_income"], "tax": ws["tax"]["total_tax"],
                           "tds_this_employer": ws["tds"]["deducted_so_far"],
                           "tds_previous_employer": ws["tds"]["previous_employer_tds"],
                           "shortfall": ws["tds"]["remaining"], "excess": ws["tds"]["excess_deducted"]})
    return {
        "report": f"Form138_Q{quarter}", "title": f"Form 138 (old 24Q) data, {year_label(tax_year)} Q{quarter}",
        "filters": {"tax_year": year_label(tax_year), "quarter": f"Q{quarter}",
                    "TAN": (st.tan_number if st else None) or "not set",
                    "deductor": (st.tds_deductor_name if st else None) or organization.organization_name},
        "columns": columns, "rows": rows, "totals": totals, "annual_salary_details": annual,
    }


def _no_rupee_sign(value):
    """The PDF font has no ₹ glyph."""
    if isinstance(value, str):
        return value.replace("₹", "Rs. ")
    if isinstance(value, list):
        return [_no_rupee_sign(v) for v in value]
    if isinstance(value, dict):
        return {k: _no_rupee_sign(v) for k, v in value.items()}
    return value


def annual_statement_context(organization, employee, tax_year):
    from app.payroll.models import CompanyStatutorySettings
    from .engine import annual_worksheet
    start, end = year_bounds(tax_year)
    ws = _no_rupee_sign(annual_worksheet(employee, organization, tax_year, today=min(end, timezone.localdate())))
    st = CompanyStatutorySettings.objects.filter(organization=organization).first()
    return {"ws": ws, "organization": organization, "tan": (st.tan_number if st else None) or "-",
            "deductor": (st.tds_deductor_name if st else None) or organization.organization_name,
            "deductor_address": (st.tds_deductor_address if st else None) or "",
            "period": f"{start:%d %b %Y} to {end:%d %b %Y}", "generated": timezone.localtime(),
            "projected": ws["income"]["projected_months"] > 0}


def annual_statement_pdf(organization, employee, tax_year):
    from io import BytesIO
    from django.template.loader import render_to_string
    from xhtml2pdf import pisa
    html = render_to_string("tax_statement.html", annual_statement_context(organization, employee, tax_year))
    buf = BytesIO()
    result = pisa.CreatePDF(html, dest=buf, encoding="utf-8")
    if result.err:
        raise TaxError("Could not build the PDF.", http_status=500)
    return buf.getvalue()

