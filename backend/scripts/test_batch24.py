"""
Batch 24 checks: weekly-off work credit against ABSENT days and the
late / overtime offset (PayrollSettings.weekly_off_work_adjustment_enabled,
PayrollSettings.adjust_late_with_overtime).

Run after makemigrations + migrate; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch24.py').read())"
"""
import sys
import traceback
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.db import transaction
from rest_framework.test import APIClient

from app.accounts.models import Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee
from app.payroll.models import (
    EmployeeSalaryAssignment, PayrollRun, PayrollSettings, SalaryComponent, SalaryStructure,
    SalaryStructureComponent,
)
from app.payroll.services.attendance import classify_period
from app.payroll.services.computation import compute_payslip_data, offset_late_with_overtime
from app.payroll.services.processing import generate_payroll

RESULTS = []
D = Decimal
P_START, P_END = date(2026, 12, 1), date(2026, 12, 31)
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
        return r.status_code, {"raw": r.content[:200]}


def rec(status):
    return SimpleNamespace(status=status, overtime_minutes=0, late_minutes=0)


def attendance(late=0, ot_minutes=0, absent=0):
    Z = D("0")
    return {
        "counts": {"working_days": D(31), "present_days": D(31 - absent), "half_days": Z, "absent_days": D(absent),
                   "paid_leave_days": Z, "unpaid_leave_days": Z, "holiday_days": Z, "weekly_off_days": Z,
                   "not_employed_days": Z, "not_employed_working_days": Z},
        "overtime_minutes": ot_minutes, "late_minutes": late, "warnings": [], "notes": [],
        "requires_review": False, "sources": {},
    }


def line(data, code):
    return next((li for li in data["line_items"] if li["component_code"] == code), None)


def classify_tests():
    # Dec 1-10: 6 and 7 are weekly offs, everything else a working day
    def day_info(d):
        if d.day in (6, 7):
            return {"day_type": "WEEKLY_OFF", "pay_type": "PAID"}
        return {"day_type": "WORKING_DAY", "pay_type": "PAID"}

    start, end = date(2026, 12, 1), date(2026, 12, 10)
    records = {date(2026, 12, d): rec("PRESENT") for d in range(1, 11)}
    records[date(2026, 12, 2)] = rec("ABSENT")
    records[date(2026, 12, 3)] = rec("ABSENT")
    records[date(2026, 12, 6)] = rec("PRESENT")    # worked weekly off
    del records[date(2026, 12, 7)]                 # weekly off, not worked
    common = dict(day_info=day_info, leave_map={}, missing_action="ABSENT", today=date(2027, 1, 1))

    out = classify_period(start, end, records=records, **common)
    check("setting off: absent unchanged, no credit",
          out["counts"]["absent_days"] == 2 and out["weekly_off_adjustment"]["weekly_off_credit_days"] == 0
          and out["sources"]["worked_on_weekly_off_days"] == 1, out["weekly_off_adjustment"])

    out = classify_period(start, end, records=records, weekly_off_credit=True, **common)
    wa = out["weekly_off_adjustment"]
    check("1 weekly off worked offsets 1 of 2 absent days",
          out["counts"]["absent_days"] == 1 and wa["absent_days_before_adjustment"] == 2
          and wa["weekly_off_credit_days"] == 1 and wa["weekly_off_worked_days"] == 1, wa)
    check("credit is noted, attendance present count unchanged",
          any("adjusted against work on weekly off" in n for n in out["notes"])
          and out["counts"]["present_days"] == 6, (out["notes"], out["counts"]["present_days"]))

    r2 = dict(records)
    r2[date(2026, 12, 6)] = rec("HALF_DAY")
    out = classify_period(start, end, records=r2, weekly_off_credit=True, **common)
    check("HALF_DAY on a weekly off = 0.5 credit",
          out["counts"]["absent_days"] == D("1.5") and out["weekly_off_adjustment"]["weekly_off_credit_days"] == D("0.5"),
          out["weekly_off_adjustment"])

    r3 = dict(records)
    r3[date(2026, 12, 7)] = rec("PRESENT")
    r3[date(2026, 12, 3)] = rec("PRESENT")    # only 1 absent left, 2 weekly offs worked
    out = classify_period(start, end, records=r3, weekly_off_credit=True, **common)
    check("credit capped at the absent days (2 worked, 1 absent -> 0 absent)",
          out["counts"]["absent_days"] == 0 and out["weekly_off_adjustment"]["weekly_off_credit_days"] == 1
          and out["weekly_off_adjustment"]["weekly_off_worked_days"] == 2, out["weekly_off_adjustment"])

    r4 = dict(records)
    r4[date(2026, 12, 2)] = rec("PRESENT")
    r4[date(2026, 12, 3)] = rec("PRESENT")
    del r4[date(2026, 12, 4)]                  # missing record treated as absent
    out = classify_period(start, end, records=r4, weekly_off_credit=True, **common)
    check("missing record treated as absent is not offset",
          out["counts"]["absent_days"] == 1 and out["weekly_off_adjustment"]["weekly_off_credit_days"] == 0,
          out["weekly_off_adjustment"])

    def holiday_info(d):
        if d.day == 6:
            return {"day_type": "HOLIDAY", "pay_type": "PAID"}
        return day_info(d)
    out = classify_period(start, end, records=records, weekly_off_credit=True,
                          **{**common, "day_info": holiday_info})
    check("work on a paid holiday gives no credit",
          out["counts"]["absent_days"] == 2 and out["weekly_off_adjustment"]["weekly_off_credit_days"] == 0,
          out["weekly_off_adjustment"])
    # (the DB wrapper is checked end to end below through generate_payroll)


def run():
    classify_tests()

    o = offset_late_with_overtime(SimpleNamespace(adjust_late_with_overtime=True), 30, 20)
    check("offset late 30 / OT 20 -> 20 adjusted, late 10, OT 0",
          (o["adjusted_minutes"], o["late_minutes_after_adjustment"], o["overtime_minutes_after_adjustment"]) == (20, 10, 0), o)
    o = offset_late_with_overtime(SimpleNamespace(adjust_late_with_overtime=True), 20, 30)
    check("offset late 20 / OT 30 -> 20 adjusted, late 0, OT 10",
          (o["adjusted_minutes"], o["late_minutes_after_adjustment"], o["overtime_minutes_after_adjustment"]) == (20, 0, 10), o)
    o = offset_late_with_overtime(SimpleNamespace(adjust_late_with_overtime=False), 30, 20)
    check("offset off -> nothing adjusted", o["adjusted_minutes"] == 0 and o["late_minutes_after_adjustment"] == 30, o)

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    owner = User.objects.create(username="b24_owner", email="b24_owner@x.test", mobile="8000002401", role=admin_role)
    org = Organization.objects.create(organization_name="B24 Org", owner=owner, email="hr@b24.test")
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    C = APIClient()
    C.force_authenticate(user=owner)

    emp = Employee.objects.create(organization=org, first_name="Ot", last_name="Late", employee_code="B24-1",
                                  employment_status="ACTIVE")
    ps = PayrollSettings.objects.create(organization=org, cycle_start_day=1, payslip_mode="SIMPLE",
                                        salary_basis="CALENDAR_DAYS", overtime_enabled=False,
                                        late_deduction_enabled=True)
    basic = SalaryComponent.objects.create(organization=org, name="Basic", code="BASIC", component_type="EARNING",
                                           calculation_type="FIXED", component_role="BASIC")
    structure = SalaryStructure.objects.create(organization=org, name="Flat", code="FLAT")
    SalaryStructureComponent.objects.create(salary_structure=structure, salary_component=basic, amount=D("31000"))
    EmployeeSalaryAssignment.objects.create(organization=org, employee=emp, salary_structure=structure,
                                            effective_from=P_START)

    # ---- settings API
    s, b = post(C, "payroll/settings/")
    d = b.get("data") or {}
    check("settings GET shows both new switches (false by default)",
          s == 200 and d.get("adjust_late_with_overtime") is False
          and d.get("weekly_off_work_adjustment_enabled") is False, (s, d))

    # ---- setting off: unchanged behaviour (late 30 min x 2.0833 = 62.50)
    with mock.patch(TARGET, return_value=attendance(late=30, ot_minutes=20)):
        data = compute_payslip_data(emp, org, P_START, P_END)
    lt = line(data, "LATE")
    check("offset off: full 30 late minutes deducted (62.50), breakdown keys present",
          lt and lt["amount"] == D("62.50") and data["breakdown"]["late_overtime_adjusted_minutes"] == 0
          and data["breakdown"]["adjust_late_with_overtime"] is False, (lt, data["breakdown"]))

    s, b = post(C, "payroll/settings/", {"adjust_late_with_overtime": True, "weekly_off_work_adjustment_enabled": True})
    d = b.get("data") or {}
    check("settings update saves both switches",
          s == 200 and d.get("adjust_late_with_overtime") is True and d.get("weekly_off_work_adjustment_enabled") is True,
          (s, b))

    # ---- late 30 / OT 20, OT pay off -> 10 late minutes deducted (20.83)
    with mock.patch(TARGET, return_value=attendance(late=30, ot_minutes=20)):
        data = compute_payslip_data(emp, org, P_START, P_END)
    lt, bd = line(data, "LATE"), data["breakdown"]
    check("late 30 / OT 20: 10 minutes deducted (20.83), no OT line",
          lt and lt["amount"] == D("20.83") and lt["calculation_details"]["late_minutes"] == "10"
          and line(data, "OT") is None, (lt, line(data, "OT")))
    check("raw late_minutes / overtime_hours kept; breakdown shows the offset",
          data["late_minutes"] == 30 and data["overtime_hours"] == D("0.33")
          and bd["late_overtime_adjusted_minutes"] == 20 and bd["late_minutes_after_adjustment"] == 10
          and bd["overtime_minutes_after_adjustment"] == 0, (data["late_minutes"], data["overtime_hours"], bd))
    check("LATE line shows recorded minutes", lt["calculation_details"].get("recorded_late_minutes") == "30"
          and lt["calculation_details"].get("late_overtime_adjusted_minutes") == "20", lt["calculation_details"])

    # ---- 120 late, 120 OT -> no deduction
    with mock.patch(TARGET, return_value=attendance(late=120, ot_minutes=120)):
        data = compute_payslip_data(emp, org, P_START, P_END)
    check("late 120 / OT 120: no late deduction", line(data, "LATE") is None and data["net"] == D("31000.00"),
          (line(data, "LATE"), data["net"]))

    # ---- late 20 / OT 30, OT pay on -> 10 OT minutes paid
    ps.refresh_from_db()
    ps.overtime_enabled = True
    ps.save()
    with mock.patch(TARGET, return_value=attendance(late=20, ot_minutes=30)):
        data = compute_payslip_data(emp, org, P_START, P_END)
    ot = line(data, "OT")
    check("late 20 / OT 30: no late line, OT paid for 0.17 h",
          line(data, "LATE") is None and ot and ot["calculation_details"]["hours"] == "0.17"
          and ot["calculation_details"].get("recorded_overtime_minutes") == "30", (line(data, "LATE"), ot))

    # ---- calculator applies the offset
    body = {"period_start": str(P_START), "period_end": str(P_END), "salary_structure_id": structure.id,
            "present_days": 31, "payslip_mode": "SIMPLE"}
    s, b = post(C, "payroll/calculator/", {**body, "late_minutes": 30, "overtime_hours": "0.5"})
    items = (b.get("data") or {}).get("line_items", [])
    lt = next((li for li in items if li["component_code"] == "LATE"), None)
    check("calculator: late 30 / OT 30 offset -> no LATE / OT line, settings_used shows switch",
          s == 200 and lt is None and not any(li["component_code"] == "OT" for li in items)
          and b["data"]["settings_used"]["adjust_late_with_overtime"] is True, (s, b.get("message"), items))
    ps.overtime_enabled = False
    ps.save()

    # ---- weekly-off credit through the real DB path (generate_payroll)
    from app.payroll.services import attendance as att

    def day_info_db(*, organization, target_date, shift, **_kw):
        if target_date.weekday() == 6:  # Sundays
            return {"day_type": "WEEKLY_OFF", "pay_type": "PAID"}
        return {"day_type": "WORKING_DAY", "pay_type": "PAID"}

    from app.attendance.models import AttendanceRecord
    rec_fields = {f.name for f in AttendanceRecord._meta.get_fields()}
    made = 0
    d0 = P_START
    from datetime import timedelta
    while d0 <= P_END:
        status = "PRESENT"
        if d0 in (date(2026, 12, 8), date(2026, 12, 9)):
            status = "ABSENT"
        if d0.weekday() == 6 and d0 != date(2026, 12, 13):
            d0 += timedelta(days=1)
            continue
        kw = {"organization": org, "employee": emp, "work_date": d0, "status": status}
        AttendanceRecord.objects.create(**{k: v for k, v in kw.items() if k in rec_fields})
        made += 1
        d0 += timedelta(days=1)

    run_obj = PayrollRun.objects.create(organization=org, period_start=P_START, period_end=P_END)
    with mock.patch.object(att, "get_calendar_day", side_effect=day_info_db), \
            mock.patch.object(att, "get_employee_shift", return_value=None):
        generate_payroll(run_obj)
    r = run_obj.records.get(employee=emp)
    bd = r.breakdown
    check("generate: 2 absent, 1 Sunday worked -> stored absent_days 1",
          r.absent_days == D("1") and D(bd.get("absent_days_before_adjustment")) == 2
          and D(bd.get("weekly_off_credit_days")) == 1 and bd.get("weekly_off_work_adjustment_enabled") is True,
          (r.absent_days, {k: bd.get(k) for k in ("absent_days_before_adjustment", "weekly_off_credit_days")}))
    check("attendance records untouched (Sunday stays PRESENT, absences stay ABSENT)",
          AttendanceRecord.objects.filter(employee=emp, status="ABSENT").count() == 2
          and AttendanceRecord.objects.get(employee=emp, work_date=date(2026, 12, 13)).status == "PRESENT")
    lop = next((li for li in r.line_items.all() if li.component_code == "LOP"), None)
    check("LOP charged for 1 day (1000.00)", lop is not None and lop.amount == D("1000.00"),
          lop.amount if lop else None)


def main():
    try:
        with transaction.atomic():
            run()
            raise Rollback()
    except Rollback:
        pass
    except Exception:
        traceback.print_exc()
        RESULTS.append(("unexpected exception", False))

    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\n{passed}/{len(RESULTS)} checks passed. All changes rolled back.")
    if passed != len(RESULTS):
        sys.exit(1)


main()
