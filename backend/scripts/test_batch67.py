"""
Batch 67 checks: overtime policy. Attendance settings: checkout_window_hours (was fixed 4 h), overtime_max_minutes_per_day
(rest kept as overtime_excess_minutes), overtime_rounding_minutes (down), overtime_count_early_arrival. Payroll setting
overtime_max_minutes_per_period (before late offset and pay; payslip note). Defaults behave as before. Rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch67.py', encoding='utf-8').read())"
"""
import sys
import traceback
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as NS
from unittest import mock
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {str(detail)[:600]}"))


class Rollback(Exception):
    pass


def run():
    from app.accounts.models import Organization, OrganizationMembership, Role, User
    from app.accounts.services import seed_organization_defaults
    from app.attendance.models import AttendanceRecord, AttendanceSettings, EmployeeShiftAssignment, Shift
    from app.attendance.services import calculate_attendance, checkout_window, overtime_for, process_attendance_punch
    from app.calendar_app.models import WeeklyOffRule
    from app.employees.models import Employee
    from app.payroll.models import PayrollSettings

    tz = timezone.get_current_timezone()

    def at(d, h, m=0):
        return timezone.make_aware(datetime.combine(d, time(h, m)), tz)

    d0 = date(2026, 12, 7)                                     # a Monday

    def day(ci, co, s=(9, 0), e=(18, 0)):
        return NS(check_in=at(d0, *ci), check_out=at(d0, *co), scheduled_start=at(d0, *s), scheduled_end=at(d0, *e))

    def st(**kw):
        base = dict(overtime_minimum_minutes=0, overtime_include_threshold=True, overtime_rounding_minutes=0,
                    overtime_max_minutes_per_day=240, overtime_count_early_arrival=False)
        base.update(kw)
        return NS(**base)

    # ---------------------------------------------------------------- 1. daily rules
    check("defaults: every minute counts (47 min -> 47)", overtime_for(day((9, 0), (18, 47)), st()) == (47, 0))
    check("rounding down to 30: 47 -> 30, 1h20 -> 1h, 8 -> 0",
          overtime_for(day((9, 0), (18, 47)), st(overtime_rounding_minutes=30)) == (30, 0)
          and overtime_for(day((9, 0), (19, 20)), st(overtime_rounding_minutes=30)) == (60, 0)
          and overtime_for(day((9, 0), (18, 8)), st(overtime_rounding_minutes=30)) == (0, 0))
    check("rounding down to 15: 47 -> 45", overtime_for(day((9, 0), (18, 47)), st(overtime_rounding_minutes=15)) == (45, 0))
    check("minimum 30: 20 min ignored; counted in full once reached (include threshold)",
          overtime_for(day((9, 0), (18, 20)), st(overtime_minimum_minutes=30)) == (0, 0)
          and overtime_for(day((9, 0), (18, 50)), st(overtime_minimum_minutes=30)) == (50, 0))
    check("minimum 30 not included: 50 -> 20", overtime_for(day((9, 0), (18, 50)),
                                                           st(overtime_minimum_minutes=30, overtime_include_threshold=False)) == (20, 0))
    check("daily maximum 4 h: 5 h -> 4 h counted, 1 h excess", overtime_for(day((9, 0), (23, 0)), st()) == (240, 60))
    check("daily maximum 0 = no limit", overtime_for(day((9, 0), (23, 0)), st(overtime_max_minutes_per_day=0)) == (300, 0))
    check("early arrival off (default): 8:00 in, 18:30 out -> 30",
          overtime_for(day((8, 0), (18, 30)), st()) == (30, 0))
    check("early arrival on: 8:00 in, 18:30 out -> 90", overtime_for(day((8, 0), (18, 30)),
                                                                     st(overtime_count_early_arrival=True)) == (90, 0))
    check("order: early + after -> minimum -> rounding -> cap (8:10 in, 22:20 out, round 30, cap 4 h)",
          overtime_for(day((8, 10), (22, 20)), st(overtime_count_early_arrival=True, overtime_rounding_minutes=30))
          == (240, 60), overtime_for(day((8, 10), (22, 20)), st(overtime_count_early_arrival=True, overtime_rounding_minutes=30)))
    check("left early: no overtime", overtime_for(day((9, 0), (17, 0)), st()) == (0, 0))

    # ---------------------------------------------------------------- 2. settings API + real records
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    owner = User.objects.create(username=f"b67_{tag}", email=f"b67_{tag}@x.test", mobile=f"79{dg}00001", role=role)
    org = Organization.objects.create(organization_name=f"B67 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    AttendanceSettings.objects.update_or_create(organization=org, defaults={
        "auto_mark_absent": False, "photo_required": False, "location_required": False})
    PayrollSettings.objects.update_or_create(organization=org, defaults={"cycle_start_day": 1, "overtime_enabled": True})
    A = APIClient()
    A.force_authenticate(owner)
    r = A.post("/attendance/settings/", {}, format="json")
    d = (r.json().get("data") or {}) if r.status_code == 200 else {}
    check("attendance settings show the new fields with old-behaviour defaults",
          d.get("checkout_window_hours") == 4 and d.get("overtime_max_minutes_per_day") == 240
          and d.get("overtime_rounding_minutes") == 0 and d.get("overtime_count_early_arrival") is False, d)
    r = A.post("/attendance/settings/", {"checkout_window_hours": 8, "overtime_rounding_minutes": 15,
                                               "overtime_max_minutes_per_day": 180}, format="json")
    check("change window / rounding / daily maximum", r.status_code == 200 and AttendanceSettings.objects.get(
        organization=org).checkout_window_hours == 8, r.content[:300])
    r = A.post("/attendance/settings/", {"checkout_window_hours": 20}, format="json")
    r2 = A.post("/attendance/settings/", {"overtime_rounding_minutes": 10}, format="json")
    check("window 1-16 h, rounding only 0 / 15 / 30", r.status_code == 400 and r2.status_code == 400,
          (r.status_code, r2.status_code))
    r = A.post("/payroll/settings/", {}, format="json")
    check("payroll settings show overtime_max_minutes_per_period (0 = no limit)",
          r.status_code == 200 and (r.json().get("data") or {}).get("overtime_max_minutes_per_period") == 0, r.content[:300])

    u = User.objects.create(username=f"b67e_{tag}", email=f"b67e_{tag}@x.test", mobile=f"79{dg}00002", role=role)
    OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
    e = Employee.objects.create(organization=org, first_name="Ravi", last_name="T", employee_code=f"B67{tag}", user=u,
                                employment_status="ACTIVE", joining_date=date(2025, 1, 1), mobile=f"78{dg}00002")
    sh = Shift.objects.create(organization=org, name=f"Day {tag}", start_time=time(9), end_time=time(18))
    WeeklyOffRule.objects.create(shift=sh, day_of_week=6, effective_from=date(2020, 1, 1))
    EmployeeShiftAssignment.objects.create(organization=org, employee=e, shift=sh, effective_from=date(2025, 1, 1))
    rec = AttendanceRecord.objects.create(organization=org, employee=e, work_date=d0, shift=sh, status="INCOMPLETE",
                                          check_in=at(d0, 9), check_out=at(d0, 22, 10), scheduled_start=at(d0, 9),
                                          scheduled_end=at(d0, 18))
    calculate_attendance(rec)
    rec.refresh_from_db()
    check("record: 4 h 10 min after shift, round 15, max 3 h -> 180 counted, 60 excess",
          rec.overtime_minutes == 180 and rec.overtime_excess_minutes == 60, (rec.overtime_minutes, rec.overtime_excess_minutes))

    # ---------------------------------------------------------------- 3. check-out window
    check("checkout_window helper follows the setting", checkout_window(org) == timedelta(hours=8))
    today = timezone.localdate()
    AttendanceRecord.objects.filter(pk=rec.pk).delete()
    open_rec = AttendanceRecord.objects.create(organization=org, employee=e, work_date=today, shift=sh,
                                               status="INCOMPLETE", check_in=at(today, 9), scheduled_start=at(today, 9),
                                               scheduled_end=at(today, 18))
    AttendanceSettings.objects.filter(organization=org).update(checkout_window_hours=4)
    with mock.patch("django.utils.timezone.now", return_value=at(today, 23, 0)):
        try:
            process_attendance_punch(e, org)
            refused = False
        except ValueError:
            refused = True
    check("window 4 h: check-out 5 h after shift end refused (as before)", refused)
    AttendanceSettings.objects.filter(organization=org).update(checkout_window_hours=8)
    with mock.patch("django.utils.timezone.now", return_value=at(today, 23, 0)):
        att, punch = process_attendance_punch(e, org)
    att.refresh_from_db()
    check("window 8 h: same check-out accepted; overtime capped by the daily maximum",
          att.pk == open_rec.pk and att.check_out is not None and att.overtime_minutes == 180
          and att.overtime_excess_minutes == 120, (att.check_out, att.overtime_minutes, att.overtime_excess_minutes))

    # ---------------------------------------------------------------- 4. pay period maximum
    from app.payroll.services.attendance import classify_period
    recs = {date(2026, 11, i): NS(status="PRESENT", overtime_minutes=120, late_minutes=0, check_in=None)
            for i in range(2, 8)}

    def info(dd):
        return {"is_holiday": False, "is_weekly_off": False, "is_working_day": True}

    try:
        res = classify_period(date(2026, 11, 2), date(2026, 11, 7), day_info=info, records=recs, leave_map={},
                              missing_action="ABSENT", today=date(2026, 12, 31), overtime_cap=300)
        ok = res["overtime_minutes"] == 300 and res["overtime_recorded_minutes"] == 720 \
            and any("pay period maximum" in x for x in res["notes"])
    except Exception as exc:
        ok, res = False, exc
    check("pay period maximum: 12 h recorded -> 5 h counted, note added", ok, res)
    res2 = classify_period(date(2026, 11, 2), date(2026, 11, 7), day_info=info, records=recs, leave_map={},
                           missing_action="ABSENT", today=date(2026, 12, 31))
    check("no period maximum (default): all 12 h counted", res2["overtime_minutes"] == 720)
    from app.payroll.services.computation import overtime_cap_details
    check("Overtime line gets the cap details only when capped",
          overtime_cap_details({"overtime_recorded_minutes": 720, "overtime_minutes": 300})
          == {"overtime_recorded_minutes": 720, "overtime_period_cap_minutes": 300}
          and overtime_cap_details({"overtime_recorded_minutes": 300, "overtime_minutes": 300}) == {})
    from app.payroll.services.payslip_view import line_note
    item = NS(component_code="OT", calculation_details={"hours": "5.00", "overtime_period_cap_minutes": 300})
    check("payslip note says 'pay period maximum'", line_note(item, {}, "FULL") == "5 h, pay period maximum",
          line_note(item, {}, "FULL"))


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
print(f"\nBatch 67: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
