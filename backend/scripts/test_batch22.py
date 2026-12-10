"""
Batch 22 checks: attendance/register/list/ (employee x date grid with
holidays, weekly offs, leave, scope, filters, paging) and vendor bank / UPI
details (full for vendor.manage, masked otherwise, masked value ignored on
update).

Run after migrate; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch22.py').read())"
"""
import sys
import traceback
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, AccessRolePermission, Organization, OrganizationMembership, Permission, Role, User
from app.accounts.services import seed_organization_defaults
from app.attendance.models import AttendancePunch, AttendanceRecord, EmployeeShiftAssignment, Shift
from app.attendance.services import build_attendance_register
from app.calendar_app.models import CalendarHoliday, WeeklyOffRule
from app.calendar_app.services import get_calendar_day
from app.employees.models import Department, Employee
from app.leave.models import LeaveApplication, LeaveType
from app.vendors.models import Vendor

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None):
    r = c.post("/" + url, data or {}, format="json")
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b22_{name}", email=f"b22_{name}@x.test", mobile=f"22000000{n[0]:02d}",
                                   role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name="B22 Org", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}
    dept = Department.objects.create(organization=org, name="Ops")

    F, T = date(2026, 11, 1), date(2026, 11, 30)           # Nov 2026: 1st is a Sunday
    shift = Shift.objects.create(organization=org, name="General", start_time=time(9, 30), end_time=time(18, 30))
    WeeklyOffRule.objects.create(shift=shift, day_of_week=6, effective_from=date(2020, 1, 1))            # every Sunday
    WeeklyOffRule.objects.create(shift=shift, day_of_week=5, week_of_month=2, effective_from=date(2020, 1, 1))  # 2nd Sat
    CalendarHoliday.objects.create(organization=org, date=date(2026, 11, 10), name="Festival", pay_type="PAID")

    def employee(name, role=None, joining=date(2025, 1, 1), **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        e = Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                    employee_code=f"B22-{name}", user=u, access_role=role,
                                    employment_status="ACTIVE", joining_date=joining, **kw)
        EmployeeShiftAssignment.objects.create(organization=org, employee=e, shift=shift, effective_from=date(2024, 1, 1))
        return e

    mgr = employee("mgr", roles["Department Manager"])
    a = employee("a", reports_to=mgr, department_ref=dept)
    b = employee("b", reports_to=mgr)
    c = employee("c")
    late_joiner = employee("late", joining=date(2026, 11, 20))
    C = {k: (lambda u: (lambda cl: (cl.force_authenticate(u), cl)[1])(APIClient()))(v.user) for k, v in
         dict(mgr=mgr, a=a, c=c).items()}
    C["owner"] = APIClient()
    C["owner"].force_authenticate(owner)

    def aware(d, hh, mm=0):
        return timezone.make_aware(datetime.combine(d, time(hh, mm)))

    r_present = AttendanceRecord.objects.create(organization=org, employee=a, work_date=date(2026, 11, 3), status="PRESENT",
                                                check_in=aware(date(2026, 11, 3), 9, 37), check_out=aware(date(2026, 11, 3), 18, 40))
    r_manual = AttendanceRecord.objects.create(organization=org, employee=a, work_date=date(2026, 11, 4), status="PRESENT",
                                               check_in=aware(date(2026, 11, 4), 9, 30), check_out=aware(date(2026, 11, 4), 18, 30))
    AttendancePunch.objects.create(attendance=r_manual, punch_type="CHECK_IN", punched_at=r_manual.check_in, is_manual=True)
    AttendanceRecord.objects.create(organization=org, employee=a, work_date=date(2026, 11, 5), status="ABSENT")
    lt = LeaveType.objects.create(organization=org, name="Casual Leave", code="CL", annual_allocation=8)
    LeaveApplication.objects.create(organization=org, employee=a, leave_type=lt, start_date=date(2026, 11, 6),
                                    end_date=date(2026, 11, 6), total_days=1, reason="x", status="APPROVED")
    AttendanceRecord.objects.create(organization=org, employee=a, work_date=date(2026, 11, 6), status="ON_LEAVE")
    AttendanceRecord.objects.create(organization=org, employee=a, work_date=date(2026, 11, 8), status="PRESENT",
                                    check_in=aware(date(2026, 11, 8), 10), check_out=aware(date(2026, 11, 8), 14))   # worked on Sunday
    AttendanceRecord.objects.create(organization=org, employee=b, work_date=date(2026, 11, 3), status="HALF_DAY",
                                    check_in=aware(date(2026, 11, 3), 13), check_out=aware(date(2026, 11, 3), 17))

    s, body = post(C["owner"], "attendance/register/list/", {"from_date": str(F), "to_date": str(T)})
    d = body.get("data") or {}
    rows = {r["employee_code"]: r for r in d.get("employees", [])}
    check("owner: all employees, 30 dates, scope all, pagination", s == 200 and len(d["dates"]) == 30
          and set(rows) == {"B22-mgr", "B22-a", "B22-b", "B22-c", "B22-late"} and body["scope_applied"] == "all"
          and body["pagination"]["total"] == 5, (s, body.get("message"), list(rows)))
    A = rows["B22-a"]["days"]
    check("record cells: status, record_id, in / out", A["2026-11-03"] == {"status": "PRESENT", "record_id": r_present.id,
                                                                            "in": "09:37", "out": "18:40"}, A.get("2026-11-03"))
    check("manual correction flagged", A["2026-11-04"].get("manual") is True, A.get("2026-11-04"))
    check("absent cell", A["2026-11-05"]["status"] == "ABSENT")
    check("leave cell with leave type", A["2026-11-06"]["status"] == "ON_LEAVE" and A["2026-11-06"]["leave_type"] == "Casual Leave",
          A.get("2026-11-06"))
    check("worked on weekly off: record + day_off", A["2026-11-08"]["status"] == "PRESENT" and A["2026-11-08"]["day_off"] == "WEEKLY_OFF",
          A.get("2026-11-08"))
    check("holiday cell (org-wide)", A["2026-11-10"] == {"status": "HOLIDAY", "holiday_name": "Festival", "pay_type": "PAID"}
          and rows["B22-c"]["days"]["2026-11-10"]["status"] == "HOLIDAY", A.get("2026-11-10"))
    check("every Sunday + 2nd Saturday weekly off, other Saturdays blank",
          A["2026-11-01"]["status"] == "WEEKLY_OFF" and A["2026-11-15"]["status"] == "WEEKLY_OFF"
          and A["2026-11-14"]["status"] == "WEEKLY_OFF" and "2026-11-07" not in A and "2026-11-21" not in A,
          {k: A.get(k) for k in ("2026-11-07", "2026-11-14", "2026-11-21")})
    check("empty working day has no cell", "2026-11-02" not in A and "2026-11-11" not in A)
    L = rows["B22-late"]["days"]
    check("nothing before joining date", all(k >= "2026-11-20" for k in L) and "2026-11-22" in L, sorted(L))
    t = rows["B22-a"]["totals"]
    check("totals", t["PRESENT"] == 3 and t["ABSENT"] == 1 and t["ON_LEAVE"] == 1 and t["HOLIDAY"] == 1
          and t["WEEKLY_OFF"] == 5, t)                       # Sundays 1,15,22,29 (8th worked) + 2nd Sat 14
    check("holidays list", [{k: v for k, v in h.items() if k != "branch_ids"} for h in d["holidays"]]
          == [{"date": "2026-11-10", "name": "Festival", "pay_type": "PAID", "is_optional": False}])

    # same answer as the calendar service for every employee-day
    mismatches = []
    for emp in (a, c, late_joiner):
        cells = rows[emp.employee_code]["days"]
        day = F
        while day <= T:
            cal = get_calendar_day(organization=org, target_date=day, shift=shift)["day_type"]
            cell = cells.get(str(day), {})
            got = cell.get("day_off") or (cell.get("status") if cell.get("status") in ("HOLIDAY", "WEEKLY_OFF") else "WORKING_DAY")
            if day >= (emp.joining_date or F) and got != cal:
                mismatches.append((emp.employee_code, str(day), got, cal))
            day += timedelta(days=1)
    check("weekly off / holiday match calendar_app.get_calendar_day", not mismatches, mismatches[:5])

    s, body = post(C["mgr"], "attendance/register/list/", {"from_date": str(F), "to_date": str(T)})
    codes = {r["employee_code"] for r in body["data"]["employees"]}
    check("manager: team scope only", s == 200 and body["scope_applied"] == "team" and codes >= {"B22-a", "B22-b"}
          and "B22-c" not in codes, (body.get("scope_applied"), codes))
    s, body = post(C["c"], "attendance/register/list/", {"from_date": str(F), "to_date": str(T)})
    codes = [r["employee_code"] for r in body["data"]["employees"]]
    check("employee: own row only", s == 200 and body["scope_applied"] == "self" and codes == ["B22-c"], codes)
    s, body = post(C["owner"], "attendance/register/list/", {"from_date": str(F), "to_date": str(T),
                                                             "department_id": dept.id})
    check("department filter", [r["employee_code"] for r in body["data"]["employees"]] == ["B22-a"])
    s, body = post(C["owner"], "attendance/register/list/", {"from_date": str(F), "to_date": str(T), "search": "b22-b"})
    check("search", [r["employee_code"] for r in body["data"]["employees"]] == ["B22-b"])
    s, body = post(C["owner"], "attendance/register/list/", {"from_date": str(F), "to_date": str(T), "page_size": 2, "page": 2})
    check("paging", len(body["data"]["employees"]) == 2 and body["pagination"]["total_pages"] == 3, body.get("pagination"))
    s, body = post(C["owner"], "attendance/register/list/", {"from_date": "2026-10-01", "to_date": "2026-12-15"})
    check("range over 62 days -> 400", s == 400, body)
    s, body = post(C["owner"], "attendance/register/list/", {"from_date": "2026-11-30", "to_date": "2026-11-01"})
    check("from after to -> 400", s == 400, body)
    s, body = post(C["owner"], "attendance/register/list/", {})
    check("default = current month", s == 200 and body["data"]["from_date"].endswith("-01"), body.get("data", {}).get("from_date"))

    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    emps = list(Employee.objects.filter(organization=org))
    with CaptureQueriesContext(connection) as ctx:
        build_attendance_register(org, emps, F, T)
    # batch 29: +1 constant query (holiday branches)
    check("fixed number of queries (no per-day queries)", len(ctx.captured_queries) <= 9, len(ctx.captured_queries))

    # ================= vendor details
    vendor = Vendor.objects.create(organization=org, vendor_name="Acme", bank_account_holder_name="Acme",
                                   bank_account_number="123456789012", bank_ifsc="SBIN0000001", upi_id="acme@oksbi")
    exp = employee("exp")
    role = AccessRole.objects.create(organization=org, name="Expense only")
    AccessRolePermission.objects.create(access_role=role, permission=Permission.objects.get(code="expense.manage"))
    exp.access_role = role
    exp.save(update_fields=["access_role"])
    ce = APIClient()
    ce.force_authenticate(exp.user)
    s, b = post(C["owner"], "vendors/detail/", {"vendor_id": vendor.id})
    d = b.get("data", {})
    check("vendor.manage sees full bank / UPI + payout_beneficiary", s == 200 and d["bank_account_number"] == "123456789012"
          and d["upi_id"] == "acme@oksbi" and d["bank_ifsc"] == "SBIN0000001" and d["bank_account_holder_name"] == "Acme"
          and d["payout_beneficiary"]["bank_account_last_four"] == "9012", d)
    s, b = post(ce, "vendors/detail/", {"vendor_id": vendor.id})
    d = b.get("data", {})
    check("expense.manage only sees masked", s == 200 and d["bank_account_number"] == "XXXXXXXX9012"
          and d["upi_id"] == "ac**@oksbi" and d["bank_ifsc"] == "SBIN0000001", d)
    s, b = post(C["owner"], "vendors/list/", {})
    check("vendor list still without bank details", s == 200 and all("bank_account_number" not in v for v in b["data"]), b)
    s, b = post(C["owner"], "vendors/update/", {"vendor_id": vendor.id, "bank_account_number": "XXXXXXXX9012",
                                               "upi_id": "ac**@oksbi", "company_name": "Acme Pvt"})
    vendor.refresh_from_db()
    check("update ignores masked values, saves others", s == 200 and vendor.bank_account_number == "123456789012"
          and vendor.upi_id == "acme@oksbi" and vendor.company_name == "Acme Pvt", b)
    s, b = post(C["owner"], "vendors/update/", {"vendor_id": vendor.id, "bank_account_number": "998877665544"})
    vendor.refresh_from_db()
    check("update saves a newly typed value", s == 200 and vendor.bank_account_number == "998877665544"
          and b["data"]["bank_account_number"] == "998877665544", b)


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
print(f"\nBatch 22: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
