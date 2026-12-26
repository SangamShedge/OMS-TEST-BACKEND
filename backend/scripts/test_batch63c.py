"""
Batch 63c checks: overtime cancels late by day or by pay period, for both late rules, end to end through the real
attendance records and the payslip (late deduction minutes, overtime paid, half days). Rolled back.

Data: November 2026 (Sundays off), every working day PRESENT 09:00-18:00. Late 20 min on the first 6 working days
(d1..d6). Overtime: 30 min on d1, 25 min on d5 (total 55).

    python manage.py shell -c "exec(open('scripts/test_batch63c.py', encoding='utf-8').read())"
"""
import sys
import traceback
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

RESULTS = []
P_START, P_END = date(2026, 11, 1), date(2026, 11, 30)


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {str(detail)[:700]}"))


class Rollback(Exception):
    pass


def aware(d, hh, mm=0):
    return timezone.make_aware(datetime.combine(d, time(hh, mm)))


def line(data, code):
    return next((li for li in data["line_items"] if li["component_code"] == code), None)


def run():
    from app.accounts.models import Organization, OrganizationMembership, Role, User
    from app.accounts.services import seed_organization_defaults
    from app.attendance.models import AttendanceRecord, AttendanceSettings, EmployeeShiftAssignment, Shift
    from app.calendar_app.models import WeeklyOffRule
    from app.employees.models import Employee
    from app.payroll.models import (EmployeeSalaryAssignment, PayrollSettings, SalaryComponent, SalaryStructure,
                                    SalaryStructureComponent)
    from app.payroll.services.attendance import compute_attendance_counts
    from app.payroll.services.computation import compute_payslip_data

    tag = uuid4().hex[:6]
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    owner = User.objects.create(username=f"b63c_{tag}", email=f"b63c_{tag}@x.test", mobile=f"69{tag[:4]}0001"[:10],
                                role=role)
    org = Organization.objects.create(organization_name=f"B63c {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    AttendanceSettings.objects.update_or_create(organization=org, defaults={"auto_mark_absent": False})
    u = User.objects.create(username=f"b63c_e_{tag}", email=f"b63c_e_{tag}@x.test", mobile=f"69{tag[:4]}0002"[:10],
                            role=role)
    OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
    emp = Employee.objects.create(organization=org, first_name="Late", last_name="Ot", employee_code=f"B63C-{tag}",
                                  user=u, employment_status="ACTIVE", joining_date=date(2025, 1, 1))
    shift = Shift.objects.create(organization=org, name=f"Day {tag}", start_time=time(9, 0), end_time=time(18, 0))
    WeeklyOffRule.objects.create(shift=shift, day_of_week=6, effective_from=date(2020, 1, 1))
    EmployeeShiftAssignment.objects.create(organization=org, employee=emp, shift=shift, effective_from=date(2025, 1, 1))
    ps, _ = PayrollSettings.objects.update_or_create(organization=org, defaults={
        "cycle_start_day": 1, "payslip_mode": "SIMPLE", "salary_basis": "CALENDAR_DAYS", "overtime_enabled": True,
        "overtime_rate_multiplier": D("1.00"), "standard_work_hours_per_day": D("8.00")})
    basic = SalaryComponent.objects.create(organization=org, name="Basic", code="BASIC", component_type="EARNING",
                                           calculation_type="FIXED", component_role="BASIC")
    st = SalaryStructure.objects.create(organization=org, name=f"Flat {tag}", code=f"F{tag}")
    SalaryStructureComponent.objects.create(salary_structure=st, salary_component=basic, amount=D("30000"))
    EmployeeSalaryAssignment.objects.create(organization=org, employee=emp, salary_structure=st, effective_from=P_START)

    work = [P_START + timedelta(days=i) for i in range(30) if (P_START + timedelta(days=i)).weekday() != 6]
    d = work[:6]
    ot = {d[0]: 30, d[4]: 25}
    recs = {}
    for day in work:
        late = 20 if day in d else 0
        recs[day] = AttendanceRecord.objects.create(
            organization=org, employee=emp, work_date=day, status="PRESENT", check_in=aware(day, 9, late // 60 + 0),
            check_out=aware(day, 18), late_minutes=late, overtime_minutes=ot.get(day, 0), entry_source="PUNCH")

    def setup(**kw):
        for k, v in kw.items():
            setattr(ps, k, v)
        ps.save()
        return compute_payslip_data(emp, org, P_START, P_END)

    # ---- per-minute deduction
    data = setup(late_penalty_mode="PER_MINUTE", overtime_covers_late=False, late_ot_basis="PERIOD")
    check("per minute, cover off: 120 late min deducted, 55 OT min paid",
          line(data, "LATE")["calculation_details"]["late_minutes"] == "120"
          and line(data, "OT")["calculation_details"]["hours"] == "0.92", (line(data, "LATE"), line(data, "OT")))
    data = setup(overtime_covers_late=True, late_ot_basis="PERIOD")
    check("per minute + whole period: 55 cancelled -> 65 late min deducted, no OT paid",
          line(data, "LATE")["calculation_details"]["late_minutes"] == "65" and line(data, "OT") is None
          and data["breakdown"]["late_overtime_adjusted_minutes"] == 55
          and data["breakdown"]["late_overtime_basis"] == "PERIOD", (line(data, "LATE"), data["breakdown"]))
    check("old switch reads true for per minute + whole period", ps.adjust_late_with_overtime is True)
    data = setup(late_ot_basis="SAME_DAY")
    check("per minute + same day: 20 + 20 cancelled -> 80 late min deducted, 15 OT min paid (0.25 h)",
          line(data, "LATE")["calculation_details"]["late_minutes"] == "80"
          and line(data, "OT")["calculation_details"]["hours"] == "0.25"
          and data["breakdown"]["late_overtime_adjusted_minutes"] == 40, (line(data, "LATE"), line(data, "OT")))
    check("old switch reads false for same day", ps.adjust_late_with_overtime is False)
    rate = D(data["breakdown"]["per_day_rate"]) / D("480")
    check("late amount = minutes x per-minute rate", abs(line(data, "LATE")["amount"] - (rate * 80)) < D("0.02"),
          (line(data, "LATE")["amount"], rate * 80))

    # ---- record only + cover: overtime still reduced (old behaviour)
    data = setup(late_penalty_mode="NONE", late_ot_basis="PERIOD")
    check("record only + whole period: no late line, OT reduced by 55 (none paid)",
          line(data, "LATE") is None and line(data, "OT") is None, (line(data, "LATE"), line(data, "OT")))

    # ---- every 4th late day = half day
    data = setup(late_penalty_mode="COUNT_RULE", late_free_count=3, late_penalty="HALF_DAY",
                 overtime_covers_late=False)
    lr = data["breakdown"]["late_rule"]
    check("4th-late rule, cover off: d4 is a half day, 55 OT min paid, no late line",
          lr["penalty_days"] == [str(d[3])] and data["half_days"] == D("1") and line(data, "LATE") is None
          and line(data, "OT")["calculation_details"]["hours"] == "0.92", (lr, data["half_days"]))
    full_pay = D("30000")
    lop = line(data, "LOP")
    check("half day costs half a day's pay (LOP line 500; net = 30000 + OT pay - 500)",
          lop and lop["amount"] == D("500.00") and data["net"] == full_pay + line(data, "OT")["amount"] - D("500.00"),
          (lop, data["net"]))
    data = setup(overtime_covers_late=True, late_ot_basis="SAME_DAY")
    lr = data["breakdown"]["late_rule"]
    check("4th-late + same day: d1 and d5 cancelled, counted d2 d3 d4 d6 -> d6 half day, 15 OT min paid",
          lr["covered_by_overtime"] == [str(d[0]), str(d[4])] and lr["penalty_days"] == [str(d[5])]
          and lr["ot_used_minutes"] == 40 and line(data, "OT")["calculation_details"]["hours"] == "0.25", lr)
    data = setup(late_ot_basis="PERIOD")
    lr = data["breakdown"]["late_rule"]
    check("4th-late + whole period: pool 55 cancels d1, d2 (40), d3 needs 20 > 15 left -> d6 half day",
          lr["covered_by_overtime"] == [str(d[0]), str(d[1])] and lr["penalty_days"] == [str(d[5])]
          and lr["ot_used_minutes"] == 40 and line(data, "OT")["calculation_details"]["hours"] == "0.25"
          and data["half_days"] == D("1"), lr)
    AttendanceRecord.objects.filter(pk=recs[work[10]].pk).update(overtime_minutes=70)    # pool 125
    data = setup()
    lr = data["breakdown"]["late_rule"]
    check("4th-late + whole period, 125 OT min: all 6 late days cancelled, no half day, 5 OT min paid",
          len(lr["covered_by_overtime"]) == 6 and not lr["penalty_days"] and data["half_days"] == D("0")
          and line(data, "OT")["calculation_details"]["hours"] == "0.08", (lr, line(data, "OT")))
    data = setup(overtime_enabled=False)
    lr = data["breakdown"]["late_rule"]
    check("overtime pay off: overtime still cancels late days (no OT line)", len(lr["covered_by_overtime"]) == 6
          and line(data, "OT") is None and data["half_days"] == D("0"), lr)
    AttendanceRecord.objects.filter(pk=recs[work[10]].pk).update(overtime_minutes=0)
    data = setup(overtime_enabled=True, late_penalty="FULL_DAY", late_ot_basis="PERIOD")
    check("full-day penalty with whole period: d6 absent", data["absent_days"] == D("1")
          and data["breakdown"]["late_rule"]["penalty_days"] == [str(d[5])], data["absent_days"])
    check("old switch false for the 4th-late rule", ps.adjust_late_with_overtime is False)

    # ---- employee message + API
    setup(late_penalty="HALF_DAY")
    C = APIClient()
    C.force_authenticate(u)
    s, b = C.post("/attendance/my-late/", {"reference": "2026-11"}, format="json"), None
    body = s.json()
    m = (body.get("data") or {}).get("message", "")
    check("my-late tells the employee about overtime", s.status_code == 200 and "cancelled by this pay period's overtime"
          in m and body["data"]["overtime_used_for_late"] == 40, m)
    ps.late_penalty_mode = "PER_MINUTE"
    ps.late_ot_basis = "SAME_DAY"
    ps.save()
    body = C.post("/attendance/my-late/", {"reference": "2026-11"}, format="json").json()
    m = body["data"]["message"]
    check("per-minute message: minutes cancelled and minutes deducted", "40 minutes cancelled by that day's overtime"
          in m and "80 late minutes will be deducted" in m, m)
    A = APIClient()
    A.force_authenticate(owner)
    r = A.post("/payroll/settings/", {"late_ot_basis": "SAME_DAY", "overtime_covers_late": True}, format="json").json()
    check("settings API saves late_ot_basis", r["data"]["late_ot_basis"] == "SAME_DAY"
          and r["data"]["adjust_late_with_overtime"] is False, r.get("data"))
    r = A.post("/payroll/settings/", {"adjust_late_with_overtime": True, "late_penalty_mode": "PER_MINUTE"},
               format="json").json()
    ps.refresh_from_db()
    check("old switch sent -> whole period", ps.late_ot_basis == "PERIOD" and ps.overtime_covers_late, r.get("data"))
    r = A.post("/payroll/settings/", {"late_ot_basis": "WEEKLY"}, format="json")
    check("late_ot_basis must be SAME_DAY or PERIOD", r.status_code == 400, r.status_code)


try:
    with transaction.atomic():
        run()
        raise Rollback
except Rollback:
    pass
except Exception:
    traceback.print_exc()
    RESULTS.append(("unexpected error", False))

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\nBatch 63c: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
