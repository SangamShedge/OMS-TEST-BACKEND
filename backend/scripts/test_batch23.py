"""
Batch 23 checks: attendance/register/list/ with "format": "xlsx" (Excel of
the register grid; same scope and filters; no paging). JSON unchanged.

Run after migrate; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch23.py').read())"
"""
import sys
import traceback
from datetime import date, datetime, time
from io import BytesIO

from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.attendance.models import AttendancePunch, AttendanceRecord, EmployeeShiftAssignment, Shift
from app.calendar_app.models import CalendarHoliday, WeeklyOffRule
from app.employees.models import Department, Employee

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def run():
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b23_{name}", email=f"b23_{name}@x.test", mobile=f"23000000{n[0]:02d}",
                                   role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name="B23 Org", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}
    dept = Department.objects.create(organization=org, name="Ops")
    shift = Shift.objects.create(organization=org, name="General", start_time=time(9, 30), end_time=time(18, 30))
    WeeklyOffRule.objects.create(shift=shift, day_of_week=6, effective_from=date(2020, 1, 1))     # Sundays
    CalendarHoliday.objects.create(organization=org, date=date(2026, 11, 10), name="Festival")

    def employee(name, role=None, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        e = Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                    employee_code=f"B23-{name}", user=u, access_role=role,
                                    employment_status="ACTIVE", joining_date=date(2025, 1, 1), **kw)
        EmployeeShiftAssignment.objects.create(organization=org, employee=e, shift=shift, effective_from=date(2024, 1, 1))
        return e

    mgr = employee("mgr", roles["Department Manager"])
    a = employee("a", reports_to=mgr, department_ref=dept)
    c = employee("c")

    def aware(d, hh):
        return timezone.make_aware(datetime.combine(d, time(hh, 0)))

    AttendanceRecord.objects.create(organization=org, employee=a, work_date=date(2026, 11, 3), status="PRESENT",
                                    check_in=aware(date(2026, 11, 3), 9), check_out=aware(date(2026, 11, 3), 18))
    m = AttendanceRecord.objects.create(organization=org, employee=a, work_date=date(2026, 11, 4), status="HALF_DAY",
                                        check_in=aware(date(2026, 11, 4), 9), check_out=aware(date(2026, 11, 4), 13))
    AttendancePunch.objects.create(attendance=m, punch_type="CHECK_IN", punched_at=m.check_in, is_manual=True)
    AttendanceRecord.objects.create(organization=org, employee=a, work_date=date(2026, 11, 5), status="ABSENT")

    def client(u):
        cl = APIClient()
        cl.force_authenticate(u)
        return cl

    body = {"from_date": "2026-11-01", "to_date": "2026-11-30", "format": "xlsx"}
    r = client(owner).post("/attendance/register/list/", {**body, "page_size": 1}, format="json")
    ok = r.status_code == 200 and r["Content-Type"].startswith("application/vnd.openxmlformats")
    check("xlsx download", ok and "attendance_register_2026-11-01_2026-11-30.xlsx" in r["Content-Disposition"],
          (r.status_code, r.get("Content-Type"), r.get("Content-Disposition")))
    ws = load_workbook(BytesIO(r.content)).active
    values = [[c.value for c in row] for row in ws.iter_rows()]
    header_idx = next(i for i, row in enumerate(values) if row and row[0] == "Emp code")
    header = values[header_idx]
    check("headers: code, name, department, 30 dates, 8 totals", header[:3] == ["Emp code", "Name", "Department"]
          and header[3] == "01 Sun" and header[32] == "30 Mon" and header[33:41] == ["P", "HD", "A", "L", "WO", "H", "I", "PR"],
          header[:5] + header[30:])
    data_rows = [row for row in values[header_idx + 1:] if row and str(row[0]).startswith("B23-")]
    check("all employees, paging ignored", {row[0] for row in data_rows} == {"B23-mgr", "B23-a", "B23-c"},
          [row[0] for row in data_rows])
    row_a = next(row for row in data_rows if row[0] == "B23-a")
    col = {h: i for i, h in enumerate(header)}
    check("codes in cells (P, HD* manual, A, WO, H, blank)",
          row_a[col["03 Tue"]] == "P" and row_a[col["04 Wed"]] == "HD*" and row_a[col["05 Thu"]] == "A"
          and row_a[col["01 Sun"]] == "WO" and row_a[col["10 Tue"]] == "H" and row_a[col["02 Mon"]] in ("", None),
          {k: row_a[col[k]] for k in ("01 Sun", "02 Mon", "03 Tue", "04 Wed", "05 Thu", "10 Tue")})
    check("totals per employee", row_a[col["P"]] == 1 and row_a[col["HD"]] == 1 and row_a[col["A"]] == 1
          and row_a[col["WO"]] == 5 and row_a[col["H"]] == 1, row_a[33:])
    total_row = next(row for row in values if row and row[0] == "Total")
    check("totals row", total_row[col["WO"]] == 15 and total_row[col["H"]] == 3, total_row[33:])
    check("legend in the filters line", any("WO = Weekly off" in str(row[0]) for row in values[:4] if row))

    r = client(mgr.user).post("/attendance/register/list/", body, format="json")
    ws = load_workbook(BytesIO(r.content)).active
    codes = {row[0].value for row in ws.iter_rows() if row[0].value and str(row[0].value).startswith("B23-")}
    check("manager export: team scope only", "B23-a" in codes and "B23-c" not in codes, codes)
    r = client(owner).post("/attendance/register/list/", {**body, "department_id": dept.id}, format="json")
    ws = load_workbook(BytesIO(r.content)).active
    codes = {row[0].value for row in ws.iter_rows() if row[0].value and str(row[0].value).startswith("B23-")}
    check("filters apply to export", codes == {"B23-a"}, codes)

    r = client(owner).post("/attendance/register/list/", {"from_date": "2026-11-01", "to_date": "2026-11-30"}, format="json")
    check("without format: JSON unchanged", r.status_code == 200 and r.json()["data"]["employees"]
          and "pagination" in r.json(), r.status_code)
    from app.attendance.views import AttendanceRegisterListAPIView
    AttendanceRegisterListAPIView.MAX_EXPORT_EMPLOYEES = 2
    r = client(owner).post("/attendance/register/list/", body, format="json")
    AttendanceRegisterListAPIView.MAX_EXPORT_EMPLOYEES = 1000
    check("export over the limit -> 400 asks to narrow filters", r.status_code == 400 and "Narrow" in r.json()["message"],
          r.status_code)


try:
    with transaction.atomic():
        run()
        raise Rollback()
except Rollback:
    pass
except Exception:
    traceback.print_exc()
    RESULTS.append(("crashed", False))

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\nBatch 23: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
