"""
Batch 29 checks: gate pass on the approval engine + owner override, shift
breaks, comp-off, branch / optional holidays, probation, optional pagination,
statutory explanation + rates in effect, arrears.

Run after the settings / urls lines, makemigrations (approvals attendance
employees calendar_app leave payroll), migrate,
seed_org_access --update-defaults; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch29.py').read())"
"""
import sys
import traceback
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest import mock
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Branch, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.approvals.models import ApprovalRequest, ApprovalWorkflow
from app.attendance.models import AttendanceRecord, Shift
from app.calendar_app.models import CalendarHoliday
from app.calendar_app.services import find_holiday, get_calendar_day
from app.employees.models import Employee, ProbationEvent
from app.gatepass.models import GatePassSettings
from app.leave.models import CompOffRequest, EmployeeLeaveBalance

D = Decimal
RESULTS = []
TODAY = timezone.localdate()
CLOCK = [timezone.make_aware(datetime.combine(TODAY, time(10, 0)))]
TARGET = "app.payroll.services.computation.compute_attendance_counts"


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


def attendance(days):
    Z = D("0")
    return {
        "counts": {"working_days": D(days), "present_days": D(days), "half_days": Z, "absent_days": Z,
                   "paid_leave_days": Z, "unpaid_leave_days": Z, "holiday_days": Z, "weekly_off_days": Z,
                   "not_employed_days": Z, "not_employed_working_days": Z},
        "overtime_minutes": 0, "late_minutes": 0, "warnings": [], "notes": [],
        "requires_review": False, "sources": {},
    }


def line(items, code):
    return next((li for li in items if li["component_code"] == code), None)


def run():
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b29_{name}_{tag}", email=f"b29_{name}_{tag}@x.test",
                                   mobile=f"29{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B29 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}
    b1 = Branch.objects.create(organization=org, name="Pune")
    b2 = Branch.objects.create(organization=org, name="Mumbai")

    def employee(name, role=None, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B29-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2025, 1, 1), **kw)

    hr = employee("hr", roles["HR Manager"], branch=b1)
    mgr = employee("mgr", roles["Department Manager"], reports_to=hr, branch=b1)
    pm = employee("pm", roles["Payroll Manager"], branch=b1)
    a = employee("a", reports_to=mgr, branch=b1)
    b = employee("b", reports_to=mgr, branch=b2)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CO, CH, CM, CP, CA, CB = (client(x) for x in (owner, hr.user, mgr.user, pm.user, a.user, b.user))

    # ================= approvals: levels + owner override
    s, body = post(CO, "approvals/workflows/")
    rows = {r["module"]: r for r in body.get("data", [])}
    check("workflows list new modules with allowed_levels + owner_override",
          s == 200 and {"GATEPASS", "COMP_OFF", "OPTIONAL_HOLIDAY"} <= set(rows) and "LOAN" not in rows
          and rows["GATEPASS"]["allowed_levels"] == [0, 1, 2] and rows["LEAVE"]["allowed_levels"] == [1, 2]
          and rows["COMP_OFF"]["owner_override"] is True, rows.get("GATEPASS"))
    s, body = post(CO, "approvals/workflows/", {"module": "LEAVE", "levels": 0})
    check("0 levels refused for LEAVE", s == 400, body)
    s, body = post(CO, "approvals/workflows/", {"module": "GATEPASS", "levels": 2})
    check("GATEPASS set to 2 levels via approvals", s == 200, body)
    s, body = post(CH, "gatepass/settings/")
    check("gatepass/settings shows engine levels (2)", s == 200 and body["data"]["approval_levels"] == 2, body)
    post(CH, "gatepass/settings/", {"approval_levels": 1})
    check("gatepass/settings update syncs the workflow",
          ApprovalWorkflow.objects.get(organization=org, module="GATEPASS").levels == 1
          and GatePassSettings.objects.get(organization=org).approval_levels == 1)
    post(CO, "approvals/workflows/", {"module": "GATEPASS", "levels": 2})

    # ================= gate pass, 2 levels, mirrored into the engine
    req = lambda **k: {"pass_date": str(TODAY), "reason": "Bank", **k}  # noqa: E731
    s, body = post(CA, "gatepass/create/", req(out_time="14:00", expected_return_time="15:00"))
    gp = body.get("data") or {}
    check("gate pass created at stage 1 of 2", s == 201 and gp.get("approval", {}).get("levels") == 2, body)
    s, body = post(CM, "gatepass/review/", {"gate_pass_id": gp["id"], "approve": True})
    ar = ApprovalRequest.objects.filter(organization=org, module="GATEPASS", object_key=str(gp["id"])).first()
    check("stage 1 approved -> ApprovalRequest GATEPASS at stage 2",
          s == 200 and ar is not None and ar.status == "PENDING" and ar.current_stage == 2, (s, body, ar))
    s, body = post(CH, "approvals/inbox/")
    check("HR inbox shows the gate pass", s == 200 and any(r.get("module") == "GATEPASS" for r in body["data"]), body)
    s, body = post(CH, "gatepass/review/", {"gate_pass_id": gp["id"], "approve": True})
    ar.refresh_from_db()
    check("HR final approval -> APPROVED, engine request closed",
          s == 200 and body["data"]["status"] == "APPROVED" and ar.status == "APPROVED", (body, ar.status))
    s, body = post(CA, "gatepass/create/", req(out_time="16:00", expected_return_time="16:30"))
    g2 = body["data"]["id"]
    s1, _ = post(CO, "gatepass/review/", {"gate_pass_id": g2, "approve": True})
    s2, body = post(CO, "gatepass/review/", {"gate_pass_id": g2, "approve": True})
    check("owner (override on) can do both stages", s1 == 200 and s2 == 200 and body["data"]["status"] == "APPROVED",
          (s1, s2, body))
    s, body = post(CO, "approvals/workflows/", {"module": "GATEPASS", "owner_override": False})
    check("owner_override saved (partial update keeps levels)", s == 200
          and ApprovalWorkflow.objects.get(organization=org, module="GATEPASS").owner_override is False
          and ApprovalWorkflow.objects.get(organization=org, module="GATEPASS").levels == 2, body)
    s, body = post(CA, "gatepass/create/", req(out_time="17:00", expected_return_time="17:30"))
    g3 = body["data"]["id"]
    post(CO, "gatepass/review/", {"gate_pass_id": g3, "approve": True})
    s, body = post(CO, "gatepass/review/", {"gate_pass_id": g3, "approve": True})
    check("owner override off: stage-1 owner cannot do stage 2", s == 403, (s, body))
    post(CA, "gatepass/cancel/", {"gate_pass_id": g3})
    check("cancel closes the engine request", not ApprovalRequest.objects.filter(
        organization=org, module="GATEPASS", object_key=str(g3), status="PENDING").exists())
    post(CO, "approvals/workflows/", {"module": "GATEPASS", "levels": 0, "owner_override": True})
    s, body = post(CA, "gatepass/create/", req(out_time="18:00", expected_return_time="18:30"))
    check("0 levels: pass auto-approved", s == 201 and body["data"]["status"] == "APPROVED", body)

    # ================= breaks
    s, body = post(CO, "attendance/shifts/create/", {
        "name": "General", "start_time": "09:00", "end_time": "18:00",
        "breaks": [{"name": "Lunch", "break_type": "LUNCH", "start_time": "13:00", "end_time": "13:30", "is_paid": False},
                   {"name": "Tea", "break_type": "TEA", "start_time": "16:00", "end_time": "16:15", "is_paid": True}]})
    sh = body.get("data") or {}
    check("shift created with 2 breaks", s in (200, 201) and len(sh.get("breaks", [])) == 2, body)
    s, body = post(CO, "attendance/shifts/create/", {
        "name": "Bad", "start_time": "09:00", "end_time": "18:00",
        "breaks": [{"name": "Late", "start_time": "19:00", "end_time": "19:30"}]})
    check("break outside the shift refused", s == 400, body)
    s, body = post(CO, "attendance/shifts/create/", {
        "name": "Bad2", "start_time": "09:00", "end_time": "18:00",
        "breaks": [{"name": "x", "start_time": "13:00", "end_time": "14:00"},
                   {"name": "y", "start_time": "13:30", "end_time": "14:30"}]})
    check("overlapping breaks refused", s == 400, body)
    shift = Shift.objects.get(id=sh["id"])
    from app.attendance.services import calculate_attendance, get_attendance_settings
    st = get_attendance_settings(org)
    day = TODAY - timedelta(days=1)
    mk = lambda h, m=0: timezone.make_aware(datetime.combine(day, time(h, m)))  # noqa: E731
    recd = AttendanceRecord.objects.create(organization=org, employee=hr, work_date=day, shift=shift,
                                           scheduled_start=mk(9), scheduled_end=mk(18),
                                           check_in=mk(9), check_out=mk(18), status="PRESENT")
    calculate_attendance(recd)
    check("deduct off: net 540, nothing deducted", recd.net_work_minutes == 540 and recd.break_minutes_deducted == 0,
          (recd.net_work_minutes, recd.break_minutes_deducted))
    st.deduct_unpaid_breaks = True
    st.save()
    calculate_attendance(recd)
    check("deduct on: unpaid lunch 30 deducted (paid tea kept)",
          recd.net_work_minutes == 510 and recd.break_minutes_deducted == 30, (recd.net_work_minutes,))
    recd.check_out = mk(13, 10)
    calculate_attendance(recd)
    check("left at 13:10: only 10 lunch minutes deducted", recd.break_minutes_deducted == 10, recd.break_minutes_deducted)
    s, body = post(CO, "attendance/settings/")
    check("settings expose new fields", s == 200 and body["data"].get("deduct_unpaid_breaks") is True
          and body["data"].get("comp_off_enabled") is False and "max_optional_holidays_per_year" in body["data"], body)

    # ================= comp-off
    post(CO, "payroll/settings/", {"weekly_off_work_adjustment_enabled": True})
    s, body = post(CO, "attendance/settings/", {"comp_off_enabled": True})
    check("comp-off refused while payroll weekly-off credit is on", s == 400, body)
    post(CO, "payroll/settings/", {"weekly_off_work_adjustment_enabled": False})
    s, body = post(CO, "attendance/settings/", {"comp_off_enabled": True, "comp_off_expiry_days": 30})
    check("comp-off enabled", s == 200 and body["data"]["comp_off_enabled"] is True, body)
    s, body = post(CO, "payroll/settings/", {"weekly_off_work_adjustment_enabled": True})
    check("payroll weekly-off credit refused while comp-off is on", s == 400, body)
    hday = TODAY - timedelta(days=5)
    CalendarHoliday.objects.create(organization=org, name="Founders day", date=hday, is_active=True)
    AttendanceRecord.objects.create(organization=org, employee=a, work_date=hday, status="PRESENT")
    s, body = post(CA, "leave/comp-off/request/", {"work_date": str(TODAY - timedelta(days=6)), "reason": "x"})
    check("comp-off refused for a working day", s == 400, body)
    s, body = post(CA, "leave/comp-off/request/", {"work_date": str(hday), "reason": "Release"})
    co = body.get("data") or {}
    check("comp-off requested for holiday work (1 day)", s == 201 and co.get("status") == "PENDING"
          and D(co.get("days", "0")) == 1, body)
    s, body = post(CA, "leave/comp-off/request/", {"work_date": str(hday)})
    check("second request for the same day refused", s == 400, body)
    s, body = post(CA, "leave/comp-off/review/", {"request_id": co["id"], "approve": True})
    check("employee cannot review", s == 403, s)
    s, body = post(CM, "leave/comp-off/review/", {"request_id": co["id"], "approve": True})
    bal = EmployeeLeaveBalance.objects.filter(employee=a, leave_type__code="COMP_OFF").first()
    check("manager approves -> 1 day credited to Comp Off balance",
          s == 200 and body["data"]["status"] == "APPROVED" and bal and bal.available == 1, (s, body))
    s, body = post(CA, "leave/comp-off/my/")
    check("my list summary shows 1 available", s == 200 and D(body["summary"]["available_days"]) == 1, body)
    from app.leave.comp_off import expire_comp_offs
    expired = expire_comp_offs(org, today=TODAY + timedelta(days=60))
    bal.refresh_from_db()
    check("unused comp-off expires after expiry days", expired == 1 and bal.available == 0, (expired, bal.available))
    check("expiry recorded on the request", CompOffRequest.objects.get(id=co["id"]).expired_days == 1)

    # ================= branch holidays
    hb = TODAY + timedelta(days=20)
    s, body = post(CO, "calendar/holidays/create/", {"name": "Pune day", "date": str(hb), "branch_ids": [b1.id]})
    check("branch holiday created", s in (200, 201) and [x["id"] for x in body["data"].get("branches", [])] == [b1.id],
          body)
    s, body = post(CO, "calendar/holidays/create/", {"name": "Pune again", "date": str(hb), "branch_ids": [b1.id]})
    check("second holiday same date + same branch refused", s == 400, body)
    s, body = post(CO, "calendar/holidays/create/", {"name": "Mumbai day", "date": str(hb), "branch_ids": [b2.id]})
    check("same date, other branch allowed", s in (200, 201), body)
    s, body = post(CO, "calendar/holidays/create/", {"name": "All", "date": str(hb)})
    check("same date for all branches refused (overlaps)", s == 400, body)
    ha, hbh = find_holiday(org, hb, a), find_holiday(org, hb, b)
    check("each branch gets its own holiday", ha and ha.name == "Pune day" and hbh and hbh.name == "Mumbai day",
          (ha, hbh))
    check("no employee -> branch holidays do not apply", find_holiday(org, hb) is None)

    # ================= optional holidays
    ho = TODAY + timedelta(days=25)
    oh1 = CalendarHoliday.objects.create(organization=org, name="Optional 1", date=ho, is_optional=True, is_active=True)
    oh2 = CalendarHoliday.objects.create(organization=org, name="Optional 2", date=ho + timedelta(days=1),
                                         is_optional=True, is_active=True)
    check("optional holiday is a working day until requested",
          get_calendar_day(organization=org, target_date=ho, employee=a)["day_type"] != "HOLIDAY")
    st.refresh_from_db()
    st.max_optional_holidays_per_year = 1
    st.save()
    s, body = post(CA, "calendar/optional-holidays/available/", {"year": ho.year})
    check("available lists both + quota 1", s == 200 and len(body["data"]) >= 2 and body["quota"]["allowed"] == 1, body)
    s, body = post(CA, "calendar/optional-holidays/request/", {"holiday_id": oh1.id})
    sel = body.get("data") or {}
    check("optional holiday requested", s == 201 and sel.get("status") == "PENDING", body)
    s, body = post(CA, "calendar/optional-holidays/request/", {"holiday_id": oh2.id})
    check("quota reached -> refused", s == 400, body)
    s, body = post(CM, "calendar/optional-holidays/review/", {"request_id": sel["id"], "approve": True})
    check("manager approves", s == 200 and body["data"]["status"] == "APPROVED", body)
    check("approved optional holiday is a HOLIDAY for that employee only",
          get_calendar_day(organization=org, target_date=ho, employee=a)["day_type"] == "HOLIDAY"
          and get_calendar_day(organization=org, target_date=ho, employee=b)["day_type"] != "HOLIDAY")
    s, body = post(CA, "calendar/optional-holidays/cancel/", {"request_id": sel["id"]})
    check("cancel before the day frees it", s == 200 and get_calendar_day(
        organization=org, target_date=ho, employee=a)["day_type"] != "HOLIDAY", body)

    # ================= probation
    a.confirmation_status, a.probation_end_date = "ON_PROBATION", TODAY + timedelta(days=5)
    a.save()
    s, body = post(CH, "employees/probation/list/", {"due_within_days": 7})
    check("probation list (due in 7 days) shows a", s == 200 and [r["employee_id"] for r in body["data"]] == [a.id], body)
    s, body = post(CH, "employees/probation/extend/", {"employee_id": a.id, "new_end_date": str(TODAY - timedelta(days=1))})
    check("extend to an earlier date refused", s == 400, body)
    new_end = TODAY + timedelta(days=60)
    s, body = post(CH, "employees/probation/extend/", {"employee_id": a.id, "new_end_date": str(new_end), "note": "More time"})
    a.refresh_from_db()
    check("extend saves end date + event", s == 200 and a.probation_end_date == new_end
          and ProbationEvent.objects.filter(employee=a, action="EXTENDED").exists(), body)
    s, body = post(CA, "employees/probation/confirm/", {"employee_id": a.id})
    check("employee cannot confirm", s == 403, s)
    s, body = post(CH, "employees/probation/confirm/", {"employee_id": a.id})
    a.refresh_from_db()
    check("HR confirms -> CONFIRMED", s == 200 and a.confirmation_status == "CONFIRMED" and a.confirmed_on == TODAY, body)
    s, body = post(CH, "employees/probation/confirm/", {"employee_id": a.id})
    check("confirming twice refused", s == 400, body)
    b.confirmation_status, b.probation_end_date = "ON_PROBATION", TODAY + timedelta(days=3)
    b.save()
    from app.employees.probation import send_probation_reminders
    first = send_probation_reminders(TODAY)
    again = send_probation_reminders(TODAY)
    check("reminder sent once per end date", first and not again, (first, again))

    # ================= pagination
    s, body = post(CO, "employees/list/")
    check("no page -> full list, no pagination key", s == 200 and "pagination" not in body and len(body["data"]) >= 5,
          len(body.get("data", [])))
    s, body = post(CO, "employees/list/", {"page": 2, "page_size": 2})
    check("page 2 of size 2", s == 200 and len(body["data"]) == 2 and body["pagination"]["page"] == 2
          and body["pagination"]["total"] >= 5, body.get("pagination"))
    s, body = post(CO, "employees/list/", {"page": "x"})
    check("bad page -> 400", s == 400, body)

    # ================= statutory
    s, body = post(CP, "payroll/statutory/effective/", {"as_of_date": str(TODAY)})
    check("statutory/effective returns rates + applicability", s == 200 and "applies" in body["data"]
          and any(r["component_code"] == "PF_EMPLOYEE" for r in body["data"].get("rates", [])), body)
    s, body = post(CA, "payroll/statutory/effective/")
    check("employee cannot read statutory/effective", s == 403, s)

    # ================= payroll fixture
    from app.payroll.models import (
        ArrearEntry, EmployeeSalaryAssignment, PayrollRun, PayrollSettings, SalaryComponent, SalaryStructure,
        SalaryStructureComponent,
    )
    from app.payroll.services.computation import compute_payslip_data
    from app.payroll.services.processing import finalize_payroll, generate_payroll
    PayrollSettings.objects.filter(organization=org).delete()
    PayrollSettings.objects.create(organization=org, cycle_start_day=1, payslip_mode="SIMPLE",
                                   salary_basis="CALENDAR_DAYS")
    basic = SalaryComponent.objects.create(organization=org, name="Basic", code="BASIC", component_type="EARNING",
                                           calculation_type="FIXED", component_role="BASIC")
    structure = SalaryStructure.objects.create(organization=org, name="Flat", code="FLAT")
    ssc = SalaryStructureComponent.objects.create(salary_structure=structure, salary_component=basic, amount=D("30000"))
    EmployeeSalaryAssignment.objects.create(organization=org, employee=b, salary_structure=structure,
                                            effective_from=date(2026, 1, 1))
    m0 = TODAY.replace(day=1)
    prev_end = m0 - timedelta(days=1)
    prev_start = prev_end.replace(day=1)
    m_end = (m0 + timedelta(days=32)).replace(day=1) - timedelta(days=1)

    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(31)):
        prev_run = PayrollRun.objects.create(organization=org, period_start=prev_start, period_end=prev_end)
        generate_payroll(prev_run)
        finalize_payroll(prev_run)
    prev_rec = prev_run.records.get(employee=b)
    check("previous month paid 30000", prev_rec.gross_earnings == D("30000.00"), prev_rec.gross_earnings)

    # ================= arrears
    ssc.amount = D("33000")
    ssc.save()
    s, body = post(CP, "payroll/arrears/calculate/", {"employee_id": b.id, "from_date": str(prev_start), "dry_run": True})
    check("arrears preview: +3000, nothing saved", s == 200 and D(body["data"]["total"]) == 3000
          and not ArrearEntry.objects.filter(employee=b).exists(), body)
    s, body = post(CP, "payroll/arrears/calculate/", {"employee_id": b.id, "from_date": str(prev_start)})
    check("arrears created", s == 200 and body["data"]["created"] == 1, body)
    s, body = post(CP, "payroll/arrears/calculate/", {"employee_id": b.id, "from_date": str(prev_start)})
    check("recalculating the same run is skipped", s == 200 and body["data"]["created"] == 0, body)

    # ================= arrears paid in the next run
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(31)):
        data = compute_payslip_data(b, org, m0, m_end)
    arr = line(data["line_items"], "ARREARS")
    check("payslip has ARREARS +3000", arr and arr["amount"] == D("3000.00"), data["line_items"])
    check("net = 33000 + 3000", data["net"] == D("36000.00"), data["net"])
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(31)):
        run_now = PayrollRun.objects.create(organization=org, period_start=m0, period_end=m_end)
        generate_payroll(run_now)
        finalize_payroll(run_now)
    check("finalise marks arrears PAID", ArrearEntry.objects.get(employee=b).status == "PAID")
    from app.payroll.services.arrears import on_run_reopened as arrears_reopened
    arrears_reopened(run_now)
    check("reopen puts arrears back to PENDING", ArrearEntry.objects.get(employee=b).status == "PENDING")
    e = ArrearEntry.objects.get(employee=b)
    s, body = post(CP, "payroll/arrears/cancel/", {"arrear_id": e.id})
    e.refresh_from_db()
    check("pending arrear can be cancelled", s == 200 and e.status == "CANCELLED", body)


def main():
    patcher = mock.patch("django.utils.timezone.now", side_effect=lambda: CLOCK[0])
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
    patcher.start()
    oc.start()
    try:
        with transaction.atomic():
            run()
            raise Rollback()
    except Rollback:
        pass
    except Exception:
        traceback.print_exc()
        RESULTS.append(("unexpected exception", False))
    finally:
        patcher.stop()
        oc.stop()
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\nBatch 29: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
