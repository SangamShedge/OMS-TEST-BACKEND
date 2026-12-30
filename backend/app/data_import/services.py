"""
Data import (batch 51): employees, opening leave balances, salary assignments.

  1. template(kind)          Excel: "Data" sheet (headers only), "Help" (what each column means + example),
                             "Lists" (departments, designations, ... used as dropdowns).
  2. preview(file)           every row checked with the same rules as the screens (employee create serializer,
                             salary bulk assign, leave balance rules). Nothing is saved; errors per row + column.
  3. confirm -> run          background, row by row in order; a failed row saves nothing, the others go on.
                             Employees get the next code (QS001 ...); optional logins + welcome emails.
Things that do not exist yet (department, designation, branch, leave type, salary structure, access role) are
errors, never created from the file.
"""
import csv
import io
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from .models import ImportJob

MAX_ROWS = 2000
MAX_BYTES = 5 * 1024 * 1024

# key, label, required, help, example
COLUMNS = {
    "EMPLOYEES": [
        ("first_name", "First name", True, "", "Ramesh"),
        ("middle_name", "Middle name", False, "", ""),
        ("last_name", "Last name", True, "", "Patil"),
        ("mobile", "Mobile", True, "10 digits", "9876543210"),
        ("personal_email", "Email", False, "Needed when logins are created", "ramesh@example.com"),
        ("date_of_birth", "Date of birth", False, "YYYY-MM-DD or DD-MM-YYYY", "1992-05-14"),
        ("gender", "Gender", False, "MALE / FEMALE / OTHER", "MALE"),
        ("joining_date", "Joining date", True, "YYYY-MM-DD or DD-MM-YYYY", "2024-04-01"),
        ("department", "Department", False, "Must already exist (Lists sheet)", "Sales"),
        ("designation", "Designation", False, "Must already exist (Lists sheet)", "Sales Executive"),
        ("branch", "Branch", False, "Must already exist (Lists sheet)", "Pune"),
        ("access_role", "Access role", False, "Must already exist (Lists sheet)", "Employee"),
        ("reporting_manager", "Reporting manager", False,
         "Employee code, or old staff number (also of a row above in this file)", "ST-001"),
        ("employment_type", "Employment type", False, "FULL_TIME / PART_TIME / CONTRACT / INTERN ... (Lists)",
         "FULL_TIME"),
        ("old_staff_number", "Old staff number", False, "Your earlier staff number (optional, unique)", "ST-045"),
        ("biometric_id", "Device ID", False, "Number in the attendance device (optional, unique)", "1023"),  # b63
        ("pan_number", "PAN", False, "", "ABCDE1234F"),
        ("pf_uan", "PF UAN", False, "", ""),
        ("esi_ip_number", "ESI number", False, "", ""),
        ("tax_regime", "Tax regime", False, "NEW / OLD", "NEW"),
        ("bank_account_number", "Bank account number", False, "", ""),
        ("bank_ifsc", "IFSC", False, "", ""),
        ("bank_name", "Bank name", False, "", ""),
        ("bank_branch", "Bank branch", False, "", ""),
        ("address", "Address", False, "", ""),
        ("state", "State", False, "", "Maharashtra"),
        ("district", "District", False, "", "Pune"),
        ("taluka", "Taluka", False, "", "Haveli"),
        ("pincode", "Pincode", False, "", "411001"),
        ("emergency_contact_name", "Emergency contact name", False, "", ""),
        ("emergency_contact_number", "Emergency contact number", False, "", ""),
        ("emergency_contact_relation", "Emergency contact relation", False, "", ""),
    ],
    "LEAVE_BALANCES": [
        ("employee", "Employee", True, "Employee code or old staff number", "QS001"),
        ("leave_type", "Leave type", True, "Code or name (Lists sheet)", "CL"),
        ("opening_balance", "Opening balance", True, "Days, e.g. 4.5", "4.5"),
        ("leave_year", "Leave year", False, "Default: this year", ""),
    ],
    "SALARY": [
        ("employee", "Employee", True, "Employee code or old staff number", "QS001"),
        ("salary_structure", "Salary structure", True, "Name (Lists sheet)", "Standard"),
        ("effective_from", "Effective from", True, "YYYY-MM-DD or DD-MM-YYYY", "2026-04-01"),
        ("annual_ctc", "Annual CTC", False, "Give annual CTC or monthly gross", "600000"),
        ("monthly_gross", "Monthly gross", False, "", ""),
    ],
}
PERMS = {"EMPLOYEES": ("employee.update",), "LEAVE_BALANCES": ("settings.manage",), "SALARY": ("salary.assign",)}
# Batch 63: attendance files (device / register). Preview goes through attendance/import/preview/ (column matching);
# this template is the simple register layout.
COLUMNS["ATTENDANCE"] = [
    ("employee", "Employee code", True, "Employee code or device ID", "QS001"),
    ("date", "Date", True, "DD-MM-YYYY or YYYY-MM-DD", "01-12-2026"),
    ("in_time", "In time", False, "HH:MM (24-hour) or 9:30 AM", "09:30"),
    ("out_time", "Out time", False, "HH:MM", "18:15"),
    ("status", "Status", False, "Only when there are no times: P / A / HD", ""),
]
PERMS["ATTENDANCE"] = ("attendance.correct",)
# Batch 66: company expenses (app/expenses/importer.py)
from app.expenses import importer as _exp_import     # noqa: E402
COLUMNS["EXPENSES"] = _exp_import.COLUMNS
PERMS["EXPENSES"] = ("expense.manage",)
ROW_LIMITS = {"EXPENSES": _exp_import.MAX_ROWS}


class ImportError_(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def _norm(h):
    return re.sub(r"[^a-z0-9]", "", str(h or "").lower())


# ---------------------------------------------------------------- values
def _text(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _date(v):
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            continue
    raise ValueError("Use a date like 2024-04-01 or 01-04-2024.")


def _dec(v):
    if v in (None, ""):
        return None
    try:
        return Decimal(str(v).replace(",", "").strip())
    except InvalidOperation:
        raise ValueError("Use a number.")


# ---------------------------------------------------------------- reading
def read_file(upload):
    name = (getattr(upload, "name", "") or "").lower()
    if (getattr(upload, "size", 0) or 0) > MAX_BYTES:
        raise ImportError_("The file is larger than 5 MB.")
    if name.endswith(".csv"):
        text = upload.read().decode("utf-8-sig", errors="replace")
        rows = list(csv.reader(io.StringIO(text)))
    elif name.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        try:
            wb = load_workbook(upload, read_only=True, data_only=True)
        except Exception:
            raise ImportError_("Could not read this Excel file.")
        ws = wb["Data"] if "Data" in wb.sheetnames else wb.worksheets[0]
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
    else:
        raise ImportError_("Upload the template as .xlsx (or .csv).")
    rows = [r for r in rows if any(c not in (None, "") and str(c).strip() for c in r)]
    if not rows:
        raise ImportError_("The file is empty.")
    return rows[0], rows[1:]


def map_headers(kind, header):
    cols = COLUMNS[kind]
    lookup = {}
    for key, label, *_x in cols:
        lookup[_norm(key)] = key
        lookup[_norm(label)] = key
    index, unknown = {}, []
    for i, h in enumerate(header):
        k = lookup.get(_norm(h))
        if k and k not in index:
            index[k] = i
        elif _norm(h):
            unknown.append(str(h))
    missing = [label for key, label, req, *_x in cols if req and key not in index]
    if missing:
        raise ImportError_("Required columns are missing: " + ", ".join(missing) + ". Use the template.",
                           {"columns": missing})
    return index, unknown


# ---------------------------------------------------------------- lookups
class Ctx:
    def __init__(self, organization, options=None):
        from app.accounts.models import AccessRole, Branch
        from app.employees.models import Department, Designation, Employee
        self.org = organization
        self.options = options or {}
        self.dept = {d.name.lower(): d.id for d in Department.objects.filter(organization=organization)}
        self.desig = {d.name.lower(): d.id for d in Designation.objects.filter(organization=organization)}
        self.branch = {b.name.lower(): b.id for b in Branch.objects.filter(organization=organization)}
        self.role = {r.name.lower(): r.id for r in AccessRole.objects.filter(organization=organization)}
        emps = list(Employee.objects.filter(organization=organization).values(
            "id", "employee_code", "old_staff_number", "mobile", "personal_email"))
        self.by_code = {e["employee_code"].upper(): e["id"] for e in emps}
        self.by_old = {e["old_staff_number"].upper(): e["id"] for e in emps if e["old_staff_number"]}
        self.mobiles = {re.sub(r"\D", "", e["mobile"] or "") for e in emps if e["mobile"]}

    def employee(self, ref):
        r = _text(ref).upper()
        if not r:
            return None
        return self.by_code.get(r) or self.by_old.get(r) or self.by_code.get(r.replace("-", "")) \
            or self.by_old.get(r.replace("-", ""))


# ---------------------------------------------------------------- checking
def _employees(ctx, index, rows):
    from django.contrib.auth import get_user_model

    from app.employees.serializers import EmployeeCreateSerializer
    User = get_user_model()
    logins = bool(ctx.options.get("create_logins"))
    out, seen_mobile, seen_email, seen_old, file_old = [], {}, {}, {}, {}
    for n, raw in enumerate(rows, start=2):
        get = lambda k: raw[index[k]] if k in index and index[k] < len(raw) else None     # noqa: E731
        errs, data, refs = {}, {}, {}
        for key, _label, _req, *_x in COLUMNS["EMPLOYEES"]:
            if key in ("department", "designation", "branch", "access_role", "reporting_manager"):
                continue
            v = get(key)
            if key in ("date_of_birth", "joining_date"):
                try:
                    d = _date(v)
                    if d:
                        data[key] = d.isoformat()
                except ValueError as exc:
                    errs[key] = [str(exc)]
                continue
            t = _text(v)
            if key in ("mobile", "emergency_contact_number"):
                t = re.sub(r"\D", "", t)
            if key in ("gender", "employment_type", "tax_regime", "pan_number", "bank_ifsc"):
                t = t.upper()
            if t:
                data[key] = t
        if not data.get("joining_date") and "joining_date" not in errs:
            errs["joining_date"] = ["Required."]
        # Batch 53: every column the template marks required (mobile was let through empty).
        for key, _label, req, *_x in COLUMNS["EMPLOYEES"]:
            if req and key not in ("department", "designation", "branch", "access_role", "reporting_manager") \
                    and not data.get(key) and key not in errs:
                errs[key] = ["Required."]
        if data.get("mobile"):
            m = data["mobile"]
            if len(m) == 12 and m.startswith("91"):
                m = m[2:]
            elif len(m) == 11 and m.startswith("0"):
                m = m[1:]
            if len(m) != 10:
                errs.setdefault("mobile", []).append("Use a 10-digit mobile number.")
            data["mobile"] = m
        for col, table, field in (("department", ctx.dept, "department_id"), ("designation", ctx.desig, "designation_id"),
                                  ("branch", ctx.branch, "branch_id"), ("access_role", ctx.role, "access_role_id")):
            t = _text(get(col))
            if t:
                if t.lower() in table:
                    refs[field] = table[t.lower()]
                else:
                    errs[col] = [f"'{t}' does not exist. Create it first (Lists sheet shows what exists)."]
        mgr = _text(get("reporting_manager"))
        if mgr:
            eid = ctx.employee(mgr)
            if eid:
                refs["reports_to_id"] = eid
            elif mgr.upper() in file_old:
                refs["reports_to_row"] = file_old[mgr.upper()]
            else:
                errs["reporting_manager"] = [f"'{mgr}' not found (an existing employee code / old staff number, "
                                             f"or the old staff number of a row above)."]
        mob = data.get("mobile", "")
        if mob:
            if mob in ctx.mobiles:
                errs.setdefault("mobile", []).append("An employee with this mobile already exists.")
            elif mob in seen_mobile:
                errs.setdefault("mobile", []).append(f"Same mobile as row {seen_mobile[mob]}.")
            seen_mobile.setdefault(mob, n)
        em = data.get("personal_email", "").lower()
        if em:
            if em in seen_email:
                errs.setdefault("personal_email", []).append(f"Same email as row {seen_email[em]}.")
            seen_email.setdefault(em, n)
        old = data.get("old_staff_number", "").upper()
        if old:
            if old in seen_old:
                errs.setdefault("old_staff_number", []).append(f"Same old staff number as row {seen_old[old]}.")
            seen_old.setdefault(old, n)
        if logins:
            if not em:
                errs.setdefault("personal_email", []).append("Needed to create the login.")
            elif User.objects.filter(email__iexact=em).exists():
                errs.setdefault("personal_email", []).append("A login with this email already exists.")
            if mob and User.objects.filter(mobile=mob).exists():
                errs.setdefault("mobile", []).append("A login with this mobile already exists.")
        s = EmployeeCreateSerializer(data=data, context={"organization": ctx.org})
        if not s.is_valid():
            for k, v in s.errors.items():
                if k not in errs:
                    errs[k] = [str(x) for x in (v if isinstance(v, list) else [v])]
        if not errs and old:
            file_old[old] = n
        out.append({"row": n, "data": data, "refs": refs, "errors": errs,
                    "label": f"{data.get('first_name', '')} {data.get('last_name', '')}".strip()})
    return out


def _leave(ctx, index, rows):
    from app.leave.models import LeaveType
    types = list(LeaveType.objects.filter(organization=ctx.org, is_active=True).values("id", "code", "name"))
    by = {t["code"].lower(): t["id"] for t in types}
    by.update({t["name"].lower(): t["id"] for t in types})
    out, seen, year_now = [], {}, timezone.localdate().year
    for n, raw in enumerate(rows, start=2):
        get = lambda k: raw[index[k]] if k in index and index[k] < len(raw) else None     # noqa: E731
        errs, data = {}, {}
        eid = ctx.employee(get("employee"))
        if not eid:
            errs["employee"] = [f"'{_text(get('employee'))}' not found."]
        lt = by.get(_text(get("leave_type")).lower())
        if not lt:
            errs["leave_type"] = [f"'{_text(get('leave_type'))}' does not exist."]
        try:
            bal = _dec(get("opening_balance"))
            if bal is None or bal < 0 or bal > 365:
                raise ValueError("0 to 365 days.")
            data["opening_balance"] = str(bal)
        except ValueError as exc:
            errs["opening_balance"] = [str(exc)]
        try:
            y = int(_dec(get("leave_year")) or year_now)
            if not 2000 <= y <= 2100:
                raise ValueError
            data["leave_year"] = y
        except (ValueError, TypeError):
            errs["leave_year"] = ["A year like 2026."]
        key = (eid, lt, data.get("leave_year"))
        if eid and lt and key in seen:
            errs.setdefault("employee", []).append(f"Same employee and leave type as row {seen[key]}.")
        seen.setdefault(key, n)
        data.update({"employee_id": eid, "leave_type_id": lt})
        out.append({"row": n, "data": data, "refs": {}, "errors": errs, "label": _text(get("employee"))})
    return out


def _salary(ctx, index, rows):
    from app.payroll.models import PayrollSettings, SalaryStructure
    settings_obj = PayrollSettings.objects.filter(organization=ctx.org).first()
    if settings_obj is None:
        raise ImportError_("Set up payroll settings first (Payroll > Settings), then upload again.")
    from app.payroll.services.common import compute_cycle_period
    structures = {s.name.lower(): s.id for s in SalaryStructure.objects.filter(organization=ctx.org, is_active=True)}
    out, seen = [], {}
    for n, raw in enumerate(rows, start=2):
        get = lambda k: raw[index[k]] if k in index and index[k] < len(raw) else None     # noqa: E731
        errs, data = {}, {}
        eid = ctx.employee(get("employee"))
        if not eid:
            errs["employee"] = [f"'{_text(get('employee'))}' not found."]
        elif eid in seen:
            errs["employee"] = [f"Same employee as row {seen[eid]}."]
        seen.setdefault(eid, n)
        sid = structures.get(_text(get("salary_structure")).lower())
        if not sid:
            errs["salary_structure"] = [f"'{_text(get('salary_structure'))}' does not exist (or is inactive)."]
        try:
            d = _date(get("effective_from"))
            if not d:
                raise ValueError("Required.")
            cycle_start, _end = compute_cycle_period(cycle_start_day=settings_obj.cycle_start_day, reference=d)
            if d != cycle_start:
                raise ValueError(f"Must be a payroll cycle start ({cycle_start}).")
            data["effective_from"] = d.isoformat()
        except ValueError as exc:
            errs["effective_from"] = [str(exc)]
        for k in ("annual_ctc", "monthly_gross"):
            try:
                v = _dec(get(k))
                if v is not None:
                    if v <= 0:
                        raise ValueError("Must be more than 0.")
                    data[k] = str(v)
            except ValueError as exc:
                errs[k] = [str(exc)]
        if "annual_ctc" not in data and "monthly_gross" not in data and not ({"annual_ctc", "monthly_gross"} & set(errs)):
            errs["annual_ctc"] = ["Give annual CTC or monthly gross."]
        data.update({"employee_id": eid, "salary_structure_id": sid})
        out.append({"row": n, "data": data, "refs": {}, "errors": errs, "label": _text(get("employee"))})
    return out


CHECK = {"EMPLOYEES": _employees, "LEAVE_BALANCES": _leave, "SALARY": _salary,
         "EXPENSES": lambda ctx, index, rows: _exp_import.check(ctx, index, rows)}              # batch 66


def preview(organization, kind, upload, user, options=None):
    if kind not in COLUMNS:
        raise ImportError_("Validation failed.", {"kind": [" | ".join(COLUMNS)]})
    if kind == "ATTENDANCE":
        raise ImportError_("Attendance files go through attendance/import/inspect/ and attendance/import/preview/.")
    header, rows = read_file(upload)
    if not rows:
        raise ImportError_("The file has no rows under the header.")
    limit = ROW_LIMITS.get(kind, MAX_ROWS)
    if len(rows) > limit:
        raise ImportError_(f"At most {limit} rows per file; split it.")
    index, unknown = map_headers(kind, header)
    checked = CHECK[kind](Ctx(organization, options), index, rows)
    bad = sum(1 for r in checked if r["errors"])
    return ImportJob.objects.create(
        organization=organization, kind=kind, file_name=(getattr(upload, "name", "") or "")[:255],
        options={**(options or {}), "ignored_columns": unknown}, rows=checked, total_rows=len(checked),
        valid_rows=len(checked) - bad, error_rows=bad, created_by=user)


# ---------------------------------------------------------------- running
def _run_employee(job, item, ctx, row_to_employee, user):
    from app.accounts.models import OrganizationMembership
    from app.employees.serializers import EmployeeCreateSerializer
    from app.employees.services import apply_org_assignments, create_employee_user, resolve_org_assignments
    from common.numbering import employee_code
    from django.apps import apps as _apps
    if _apps.is_installed("app.subscriptions"):          # batch 54: plan employee limit, row by row
        from app.subscriptions.services import capacity_error
        limit_msg = capacity_error(job.organization)
        if limit_msg:
            raise ValueError(limit_msg)
    s = EmployeeCreateSerializer(data=item["data"], context={"organization": job.organization})
    if not s.is_valid():
        raise ValueError("; ".join(f"{k}: {' '.join(str(x) for x in v)}" for k, v in s.errors.items()))
    emp = s.save(organization=job.organization, created_by=user, updated_by=user,
                 employee_code=employee_code(job.organization))
    refs = dict(item["refs"])
    if "reports_to_row" in refs:
        mgr = row_to_employee.get(refs.pop("reports_to_row"))
        if mgr is None:
            raise ValueError("The reporting manager's row was not imported.")
        refs["reports_to_id"] = mgr
    if refs:
        changes, errs = resolve_org_assignments(refs, job.organization, employee=emp, can_assign_access=True)
        if errs:
            raise ValueError("; ".join(f"{k}: {v}" for k, v in errs.items()))
        apply_org_assignments(emp, changes, text_sent=set())
    login = None
    if job.options.get("create_logins"):
        u, _p = create_employee_user(emp, base_url=job.options.get("base_url"))
        OrganizationMembership.objects.update_or_create(organization=job.organization, user=u,
                                                        defaults={"is_active": True})
        login = u.username
    return emp, ({"employee_id": emp.id, "employee_code": emp.employee_code, "login": login})


def _run_leave(job, item, user):
    from app.employees.models import Employee
    from app.leave.models import EmployeeLeaveBalance, LeaveType
    from app.leave.services import create_leave_transaction, get_or_create_leave_balance
    d = item["data"]
    emp = Employee.objects.get(id=d["employee_id"], organization=job.organization)
    lt = LeaveType.objects.get(id=d["leave_type_id"], organization=job.organization)
    bal, _c = get_or_create_leave_balance(emp, lt, d["leave_year"], created_by=user)
    bal = EmployeeLeaveBalance.objects.select_for_update().get(pk=bal.pk)
    new = Decimal(d["opening_balance"])
    delta = new - bal.opening_balance
    if new + bal.allocated_days - bal.used_days - bal.pending_days < 0:
        raise ValueError("This opening balance would make the available balance negative (leave already used).")
    if delta:
        bal.opening_balance = new
        bal.save(update_fields=["opening_balance", "updated_at"])
        create_leave_transaction(balance=bal, transaction_type="CARRY_FORWARD", days=delta, created_by=user,
                                 remarks=f"Opening balance (import #{job.id})")
    return {"employee_code": emp.employee_code, "leave_type": lt.code, "leave_year": d["leave_year"],
            "opening_balance": str(new)}


def _run_salary(job, item, user):
    from app.payroll.services.processing import bulk_assign_salary
    d = item["data"]
    created = bulk_assign_salary(
        organization=job.organization, employee_ids=[d["employee_id"]], salary_structure_id=d["salary_structure_id"],
        effective_from=date.fromisoformat(d["effective_from"]), effective_to=None, reason=f"Import #{job.id}",
        assigned_by=user, annual_ctc=Decimal(d["annual_ctc"]) if d.get("annual_ctc") else None,
        monthly_gross=Decimal(d["monthly_gross"]) if d.get("monthly_gross") else None)
    a = created[0] if created else None
    return {"assignment_id": a.id if a else None, "employee_code": a.employee.employee_code if a else None}


def run(job):
    """Background: import the rows that passed the check. Each row in its own savepoint."""
    if job.status not in ("QUEUED", "RUNNING"):
        return job
    job.status, job.started_at = "RUNNING", timezone.now()
    job.save(update_fields=["status", "started_at"])
    user = job.confirmed_by or job.created_by
    results, done, failed, row_to_employee = [], 0, 0, {}
    try:
        ctx = Ctx(job.organization, job.options)
        for item in job.rows:
            if item["errors"]:
                results.append({"row": item["row"], "status": "SKIPPED", "label": item.get("label"),
                                "message": "Had errors in the check."})
                continue
            try:
                with transaction.atomic():
                    if job.kind == "EMPLOYEES":
                        emp, ref = _run_employee(job, item, ctx, row_to_employee, user)
                        row_to_employee[item["row"]] = emp.id
                    elif job.kind == "ATTENDANCE":                          # batch 63
                        from app.attendance.device_import import run_item
                        ref = run_item(job, item, user)
                    elif job.kind == "LEAVE_BALANCES":
                        ref = _run_leave(job, item, user)
                    elif job.kind == "EXPENSES":                            # batch 66
                        ref = _exp_import.run_item(job, item, user)
                    else:
                        ref = _run_salary(job, item, user)
                results.append({"row": item["row"], "status": "DONE", "label": item.get("label"), "ref": ref})
                done += 1
            except Exception as exc:          # noqa: BLE001 - report the row and go on
                msg = exc.detail if hasattr(exc, "detail") else str(exc)
                results.append({"row": item["row"], "status": "FAILED", "label": item.get("label"),
                                "message": str(msg)[:500]})
                failed += 1
        job.status = "DONE"
    except Exception as exc:                  # noqa: BLE001
        job.status, job.error = "FAILED", str(exc)[:1000]
    job.results, job.done_rows, job.failed_rows, job.finished_at = results, done, failed, timezone.now()
    job.save(update_fields=["status", "results", "done_rows", "failed_rows", "finished_at", "error"])
    if job.created_by_id:
        try:
            from app.communications.notification_service import notify
            notify(users=job.created_by, event_code="IMPORT_FINISHED",
                   title=f"{job.get_kind_display()} import finished",
                   body=f"{done} imported, {failed} failed, {job.error_rows} skipped (errors in the check).",
                   reference_type="import_job", reference_id=job.id)
        except Exception:
            pass
    return job


# ---------------------------------------------------------------- files
def template_workbook(organization, kind):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation
    cols = COLUMNS[kind]
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    bold = Font(bold=True, color="FFFFFF")
    fill = PatternFill("solid", fgColor="173B67")
    for i, (key, label, req, *_x) in enumerate(cols, start=1):
        c = ws.cell(row=1, column=i, value=label + (" *" if req else ""))
        c.font, c.fill = bold, fill
        ws.column_dimensions[c.column_letter].width = max(14, len(label) + 4)
    ws.freeze_panes = "A2"
    help_ws = wb.create_sheet("Help")
    help_ws.append(["Column", "Required", "What to fill", "Example"])
    for key, label, req, hlp, ex in cols:
        help_ws.append([label, "Yes" if req else "", hlp, ex])
    help_ws.append([])
    help_ws.append(["Fill the Data sheet from row 2. * = required. Do not change the header row."])
    lists = _lists(organization, kind)
    lw = wb.create_sheet("Lists")
    for ci, (title, values) in enumerate(lists.items(), start=1):
        lw.cell(row=1, column=ci, value=title).font = Font(bold=True)
        for ri, v in enumerate(values, start=2):
            lw.cell(row=ri, column=ci, value=v)
        if values:
            col_letter = lw.cell(row=1, column=ci).column_letter
            target = next((i for i, (k, l, *_x) in enumerate(cols, start=1) if l == title), None)
            if target:
                dv = DataValidation(type="list", formula1=f"=Lists!${col_letter}$2:${col_letter}${len(values) + 1}",
                                    allow_blank=True)
                ws.add_data_validation(dv)
                letter = ws.cell(row=1, column=target).column_letter
                dv.add(f"{letter}2:{letter}{MAX_ROWS + 1}")
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _lists(organization, kind):
    from app.accounts.models import AccessRole, Branch
    from app.employees.models import Department, Designation, Employee
    if kind == "EMPLOYEES":
        return {
            "Department": list(Department.objects.filter(organization=organization).values_list("name", flat=True)),
            "Designation": list(Designation.objects.filter(organization=organization).values_list("name", flat=True)),
            "Branch": list(Branch.objects.filter(organization=organization).values_list("name", flat=True)),
            "Access role": list(AccessRole.objects.filter(organization=organization).values_list("name", flat=True)),
            "Gender": ["MALE", "FEMALE", "OTHER"],
            "Employment type": [c[0] for c in Employee.EMPLOYMENT_TYPE_CHOICES],
            "Tax regime": ["NEW", "OLD"],
        }
    if kind == "ATTENDANCE":
        return {"Status": ["P", "A", "HD"]}
    if kind == "EXPENSES":                                        # batch 66
        return _exp_import.lists(organization)
    if kind == "LEAVE_BALANCES":
        from app.leave.models import LeaveType
        return {"Leave type": list(LeaveType.objects.filter(organization=organization, is_active=True)
                                   .values_list("code", flat=True))}
    from app.payroll.models import SalaryStructure
    return {"Salary structure": list(SalaryStructure.objects.filter(organization=organization, is_active=True)
                                     .values_list("name", flat=True))}


def result_report(job):
    rows = []
    for r in job.results or []:
        ref = r.get("ref") or {}
        rows.append({"row": r["row"], "status": r["status"], "name": r.get("label") or "",
                     "code": ref.get("employee_code") or ref.get("expense_number") or "", "login": ref.get("login") or "",
                     "message": r.get("message") or ""})
    if not job.results:
        for r in job.rows:
            rows.append({"row": r["row"], "status": "ERROR" if r["errors"] else "OK", "name": r.get("label") or "",
                         "code": "", "login": "",
                         "message": "; ".join(f"{k}: {' '.join(v)}" for k, v in r["errors"].items())})
    cols = [("row", "Row", "number"), ("status", "Status", "text"), ("name", "Name / employee", "text"),
            ("code", "Expense number" if job.kind == "EXPENSES" else "Employee code", "text"),
            ("login", "Login", "text"), ("message", "Message", "text")]
    return {"report": f"import_{job.id}", "title": f"{job.get_kind_display()} import #{job.id}",
            "filters": {"file": job.file_name, "status": job.status},
            "columns": [{"key": k, "label": l, "type": t} for k, l, t in cols], "rows": rows}


def job_row(job, full=False):
    row = {"id": job.id, "kind": job.kind, "kind_label": job.get_kind_display(), "status": job.status,
           "status_label": job.get_status_display(), "file_name": job.file_name,
           "create_logins": bool((job.options or {}).get("create_logins")), "total_rows": job.total_rows,
           "valid_rows": job.valid_rows, "error_rows": job.error_rows, "done_rows": job.done_rows,
           "failed_rows": job.failed_rows, "error": job.error or None,
           "ignored_columns": (job.options or {}).get("ignored_columns") or [],
           "created_by_name": (job.created_by.get_full_name() or job.created_by.username) if job.created_by else None,
           "created_at": job.created_at, "started_at": job.started_at, "finished_at": job.finished_at}
    if full:
        row["errors"] = [{"row": r["row"], "label": r.get("label"), "errors": r["errors"]}
                         for r in job.rows if r["errors"]][:500]
        row["sample"] = [{"row": r["row"], "label": r.get("label"), "data": r["data"]}
                         for r in job.rows if not r["errors"]][:20]
        row["results"] = job.results[:2000]
        if job.kind == "ATTENDANCE":                             # batch 63
            o = job.options or {}
            row["attendance"] = {k: o.get(k) for k in ("shape", "mapping", "date_order", "match_by", "overwrite",
                                                       "summary", "unmatched", "bad_rows", "file_rows",
                                                       "draft_payrolls", "date_from", "date_to", "profile_id", "undo")}
            row["days"] = [r["data"] for r in job.rows[:300]]
        if job.kind == "EMPLOYEES" and job.status == "PREVIEW":
            # Batch 54: how many more active employees the plan allows (None = no limit)
            from django.apps import apps as _apps
            if _apps.is_installed("app.subscriptions"):
                from app.subscriptions.services import employee_room
                limit, active, room = employee_room(job.organization)
                row["plan_limit"] = {"limit": limit, "active": active, "room": room,
                                     "over_by": max(job.valid_rows - room, 0) if room is not None else 0}
    return row
