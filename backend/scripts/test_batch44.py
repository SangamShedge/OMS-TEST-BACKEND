"""
Batch 44 checks: absent threshold (status rule, settings validation, recalculate command) and off-day work
extra pay (44b: automatic from attendance, multipliers, half days; comp-off + extra pay together with
comp-off days skipped / pending ones flagged; offset alone; comp-off refused after the payroll is final).
Attendance is mocked for payroll. Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch44.py').read())"
"""
import sys
import traceback
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock
from uuid import uuid4

from django.core.management import call_command
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

D = Decimal
RESULTS = []
TARGET = "app.payroll.services.computation.compute_attendance_counts"


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, fmt="json"):
    r = c.post("/" + url, data or {}, format=fmt)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def attendance(days):
    Z = D("0")
    return {"counts": {"working_days": D(days), "present_days": D(days), "half_days": Z, "absent_days": Z,
                       "paid_leave_days": Z, "unpaid_leave_days": Z, "holiday_days": Z, "weekly_off_days": Z,
                       "not_employed_days": Z, "not_employed_working_days": Z},
            "overtime_minutes": 0, "late_minutes": 0, "warnings": [], "notes": [], "requires_review": False,
            "sources": {}}


def line(items, code):
    return next((li for li in items if li["component_code"] == code), None)


def run():
    from app.attendance.models import AttendanceCorrection, AttendanceRecord, AttendanceSettings
    from app.attendance.services import calculate_attendance
    from app.calendar_app.models import CalendarHoliday
    from app.leave.models import CompOffRequest, EmployeeLeaveBalance
    from app.payroll.models import (EmployeeSalaryAssignment, PayrollRun, PayrollSettings, SalaryComponent,
                                    SalaryStructure, SalaryStructureComponent)
    from app.payroll.services import off_day_pay
    from app.payroll.services.computation import compute_payslip_data
    from app.payroll.services.processing import finalize_payroll, generate_payroll

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b44_{name}_{tag}", email=f"b44_{name}_{tag}@x.test",
                                   mobile=f"44{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B44 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B44-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2024, 1, 1))

    hr = employee("hr", roles["HR Manager"])
    a = employee("a")
    b = employee("b")

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CO, CH, CA, CB = (client(x) for x in (owner, hr.user, a.user, b.user))
    today = timezone.localdate()
    tz = timezone.get_current_timezone()

    def at(d, h, m=0):
        return timezone.make_aware(datetime.combine(d, time(h, m)), tz)

    # ================= absent threshold: settings
    s, body = post(CO, "attendance/settings/")
    check("settings: absent_threshold_minutes 0 by default + payroll options shown",
          s == 200 and body["data"].get("absent_threshold_minutes") == 0
          and body["data"].get("payroll_off_day_options") == {"weekly_off_work_adjustment_enabled": False,
                                                              "off_day_extra_pay_enabled": False}, body)
    s, body = post(CO, "attendance/settings/", {"absent_threshold_minutes": 240})
    check("settings: not below the half-day threshold -> 400", s == 400 and "absent_threshold_minutes"
          in body.get("errors", {}), body)
    s, body = post(CO, "attendance/settings/", {"absent_threshold_minutes": 300, "half_day_threshold_minutes": 360})
    check("settings: allowed when the half-day threshold is raised in the same call", s == 200, body)
    s, body = post(CO, "attendance/settings/", {"absent_threshold_minutes": 60, "half_day_threshold_minutes": 240})
    check("settings: 60 saved", s == 200 and body["data"]["absent_threshold_minutes"] == 60, body)

    # ================= status rule
    d0 = today - timedelta(days=3)

    def rec(emp, d, h1, m1, h2, m2, status="PRESENT"):
        r = AttendanceRecord.objects.create(organization=org, employee=emp, work_date=d, status=status,
                                            check_in=at(d, h1, m1), check_out=at(d, h2, m2))
        calculate_attendance(r)
        return r

    r1 = rec(a, d0, 9, 0, 9, 1)
    check("1 minute of work -> ABSENT", r1.status == "ABSENT", (r1.status, r1.net_work_minutes))
    r2 = rec(a, d0 - timedelta(days=1), 9, 0, 11, 0)
    check("2 hours -> HALF_DAY (between 60 and 240)", r2.status == "HALF_DAY", r2.status)
    r3 = rec(a, d0 - timedelta(days=2), 9, 0, 17, 0)
    check("8 hours -> PRESENT", r3.status == "PRESENT", r3.status)
    AttendanceSettings.objects.filter(organization=org).update(absent_threshold_minutes=0)
    r4 = rec(b, d0, 9, 0, 9, 1)
    check("threshold 0 (off): 1 minute stays HALF_DAY as before", r4.status == "HALF_DAY", r4.status)

    # ================= recalculate command
    AttendanceSettings.objects.filter(organization=org).update(absent_threshold_minutes=60)
    r5 = rec(b, d0 - timedelta(days=1), 9, 0, 9, 20)            # HALF_DAY? no: threshold 60 -> ABSENT
    AttendanceRecord.objects.filter(id=r5.id).update(status="HALF_DAY")
    r6 = rec(b, d0 - timedelta(days=2), 9, 0, 9, 10)
    AttendanceRecord.objects.filter(id=r6.id).update(status="PRESENT")
    AttendanceCorrection.objects.create(attendance=r6, field_name="STATUS", old_value="ABSENT", new_value="PRESENT",
                                        reason="HR decided", status="APPLIED")
    r7 = rec(b, d0 - timedelta(days=4), 9, 0, 9, 5)
    AttendanceRecord.objects.filter(id=r7.id).update(status="HALF_DAY")
    out = StringIO()
    args = ["--org", str(org.id), "--from", str(d0 - timedelta(days=10)), "--to", str(d0)]
    call_command("recalculate_attendance_status", *args, "--dry-run", stdout=out)
    r5.refresh_from_db()
    check("recalc dry run: nothing saved", r5.status == "HALF_DAY" and "DRY RUN" in out.getvalue(), out.getvalue())
    closed = {r7.work_date}
    with mock.patch("app.leave.services.payroll_closed_period",
                    side_effect=lambda e, s1, s2: object() if s1 in closed and e.id == b.id else None):
        out = StringIO()
        call_command("recalculate_attendance_status", *args, stdout=out)
    r5.refresh_from_db(); r6.refresh_from_db(); r7.refresh_from_db()
    txt = out.getvalue()
    check("recalc: HALF_DAY with 20 min -> ABSENT", r5.status == "ABSENT", (r5.status, txt))
    check("recalc: status set by an approved correction kept", r6.status == "PRESENT", r6.status)
    check("recalc: day in a finalised payroll kept", r7.status == "HALF_DAY", r7.status)
    check("recalc: summary counts", "skipped_correction   1" in txt and "skipped_payroll      1" in txt
          and "HALF_DAY -> ABSENT" in txt, txt)
    try:
        call_command("recalculate_attendance_status", "--org", str(org.id), "--from", "2026-12-10", "--to", "2026-12-01",
                     stdout=StringIO())
        check("recalc: --to before --from refused", False)
    except Exception as exc:
        check("recalc: --to before --from refused", "before" in str(exc), str(exc))

    # ================= switches (44b: comp-off + extra pay together allowed; offset alone)
    PayrollSettings.objects.filter(organization=org).delete()
    PayrollSettings.objects.create(organization=org, cycle_start_day=1, payslip_mode="SIMPLE",
                                   salary_basis="FIXED_30")
    s, body = post(CO, "payroll/settings/", {"weekly_off_work_adjustment_enabled": True,
                                             "off_day_extra_pay_enabled": True})
    check("payroll: offset + extra pay together refused", s == 400 and "off_day_extra_pay_enabled"
          in body.get("errors", {}), body)
    s, body = post(CO, "payroll/settings/", {"weekly_off_work_adjustment_enabled": True})
    s, body = post(CO, "attendance/settings/", {"comp_off_enabled": True})
    check("attendance: comp-off refused while offset is on", s == 400, body)
    s, body = post(CO, "payroll/settings/", {"weekly_off_work_adjustment_enabled": False,
                                             "off_day_extra_pay_enabled": True,
                                             "off_day_holiday_multiplier": "2.00"})
    check("payroll: offset -> extra pay in one call", s == 200 and body["data"]["off_day_extra_pay_enabled"]
          is True and body["data"]["weekly_off_work_adjustment_enabled"] is False
          and body["data"]["off_day_holiday_multiplier"] == "2.00", body)
    s, body = post(CO, "payroll/settings/", {"off_day_weekly_off_multiplier": "9"})
    check("payroll: multiplier range 0.5-5", s == 400, body)
    s, body = post(CO, "payroll/settings/", {"weekly_off_work_adjustment_enabled": True})
    check("payroll: offset refused while extra pay is on", s == 400, body)

    # ================= salary
    basic = SalaryComponent.objects.create(organization=org, name="Basic", code="BASIC", component_type="EARNING",
                                           calculation_type="FIXED", component_role="BASIC")
    st = SalaryStructure.objects.create(organization=org, name="Flat", code="FLAT")
    SalaryStructureComponent.objects.create(salary_structure=st, salary_component=basic, amount=D("30000"))
    EmployeeSalaryAssignment.objects.create(organization=org, employee=a, salary_structure=st,
                                            effective_from=date(2024, 1, 1))
    ps = PayrollSettings.objects.get(organization=org)
    p_start = today.replace(day=1)
    p_end = (p_start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    w1, w2, h1 = p_start + timedelta(days=2), p_start + timedelta(days=9), p_start + timedelta(days=4)

    def att(rows):
        x = attendance((p_end - p_start).days + 1)
        x["off_day_work"] = rows
        return x

    rows = [{"date": w1, "day_type": "WEEKLY_OFF", "days": D("1")},
            {"date": h1, "day_type": "HOLIDAY", "days": D("0.5")},
            {"date": w2, "day_type": "WEEKLY_OFF", "days": D("1")}]

    # ================= extra pay only: automatic
    s, body = post(CA, "leave/comp-off/my/")
    check("44c: summary as before batch 44 (no mode), comp-off off", s == 200 and "mode" not in body["summary"]
          and body["summary"]["enabled"] is False, body.get("summary"))
    s, body = post(CA, "leave/comp-off/request/", {"work_date": str(today - timedelta(days=1))})
    check("comp-off off: request refused (comp-off not enabled)", s == 400 and "not enabled" in body.get("message", ""),
          body)
    with mock.patch(TARGET, side_effect=lambda *x, **k: att(rows)):
        data = compute_payslip_data(a, org, p_start, p_end)
    li = line(data["line_items"], "OFF_DAY_PAY")
    # FIXED_30: 1000 a day. weekly offs 2 x 1000 x 1 + holiday half day 0.5 x 1000 x 2 = 3000
    check("automatic: 2 weekly offs x1 + half holiday x2 = 3000", li is not None and li["amount"] == D("3000.00"), li)
    check("automatic: gross includes it", data["gross_earnings"] == D("33000.00"), data["gross_earnings"])
    check("automatic: per-day details", li and len(li["calculation_details"]["days"]) == 3
          and li["calculation_details"]["days"][1]["multiplier"] == "2.00", li)
    PayrollSettings.objects.filter(organization=org).update(off_day_extra_pay_enabled=False)
    with mock.patch(TARGET, side_effect=lambda *x, **k: att(rows)):
        data = compute_payslip_data(a, org, p_start, p_end)
    check("switch off: no extra pay", line(data["line_items"], "OFF_DAY_PAY") is None)
    PayrollSettings.objects.filter(organization=org).update(off_day_extra_pay_enabled=True)

    # ================= both on: employee may take comp-off for a day instead
    s, body = post(CO, "attendance/settings/", {"comp_off_enabled": True})
    check("comp-off + extra pay together allowed", s == 200, body)
    check("payroll settings show comp_off_enabled true", post(CO, "payroll/settings/")[1]["data"]["comp_off_enabled"]
          is True)
    s, body = post(CA, "leave/comp-off/my/")
    check("44c: comp-off on -> enabled true, no mode key", "mode" not in body["summary"]
          and body["summary"]["enabled"] is True, body.get("summary"))
    c_ok = CompOffRequest.objects.create(organization=org, employee=a, work_date=w1, day_type="WEEKLY_OFF",
                                         days=D("1"), status="APPROVED")
    c_pend = CompOffRequest.objects.create(organization=org, employee=a, work_date=w2, day_type="WEEKLY_OFF",
                                           days=D("1"), status="PENDING")
    CompOffRequest.objects.create(organization=org, employee=a, work_date=h1, day_type="HOLIDAY",
                                  days=D("0.5"), status="REJECTED")
    with mock.patch(TARGET, side_effect=lambda *x, **k: att(rows)):
        data = compute_payslip_data(a, org, p_start, p_end)
    li = line(data["line_items"], "OFF_DAY_PAY")
    check("both: approved + pending comp-off days not paid, rejected one paid (1000)",
          li is not None and li["amount"] == D("1000.00")
          and len(li["calculation_details"]["skipped_for_comp_off"]) == 2, li)
    check("both: pending comp-off -> needs review with a warning", data["requires_review"] is True
          and any("pending" in w for w in data["breakdown"]["warnings"]), data["breakdown"]["warnings"])
    c_pend.status = "REJECTED"
    c_pend.save()
    with mock.patch(TARGET, side_effect=lambda *x, **k: att(rows)):
        data = compute_payslip_data(a, org, p_start, p_end)
    check("both: once rejected the day is paid (2000)", line(data["line_items"], "OFF_DAY_PAY")["amount"]
          == D("2000.00"), line(data["line_items"], "OFF_DAY_PAY"))

    # request in BOTH mode, refused once that day's payroll is finalised
    d3 = today - timedelta(days=6)
    AttendanceRecord.objects.update_or_create(organization=org, employee=b, work_date=d3,
                                              defaults={"status": "PRESENT"})
    fake = lambda **kw: {"date": d3, "day_type": "WEEKLY_OFF", "is_working_day": False}
    with mock.patch("app.calendar_app.services.get_calendar_day", side_effect=fake), \
            mock.patch("app.leave.services.payroll_closed_period", return_value=object()):
        s, body = post(CB, "leave/comp-off/request/", {"work_date": str(d3)})
    check("both: comp-off refused for a day in a finalised payroll", s == 400 and "finalised" in str(body.get("errors")),
          body)
    with mock.patch("app.calendar_app.services.get_calendar_day", side_effect=fake):
        s, body = post(CB, "leave/comp-off/request/", {"work_date": str(d3)})
    check("both: comp-off requested; row has no credit_type / paid_* keys (44c)", s == 201
          and not ({"credit_type", "paid_amount", "paid_on", "paid_via"} & set(body["data"]))
          and body.get("message") == "Comp-off requested.", body)
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
    oc.start()
    try:
        s, body = post(CH, "leave/comp-off/review/", {"request_id": body["data"]["id"], "approve": True})
    finally:
        oc.stop()
    bal = EmployeeLeaveBalance.objects.filter(employee=b, leave_type__code="COMP_OFF").first()
    check("both: comp-off approved -> leave credited", s == 200 and bal and bal.available == 1, body)

    # ================= real classifier counts half days on weekly offs / paid holidays
    from app.payroll.services.attendance import classify_period
    days = {w1: {"day_type": "WEEKLY_OFF"}, h1: {"day_type": "HOLIDAY", "pay_type": "PAID"}}
    recs = {w1: mock.Mock(status="HALF_DAY", overtime_minutes=0, late_minutes=0),
            h1: mock.Mock(status="PRESENT", overtime_minutes=0, late_minutes=0)}
    try:
        res = classify_period(w1, h1, day_info=lambda d: days.get(d, {"day_type": "WORKING_DAY"}),
                              records=recs, leave_map={}, missing_action="REVIEW", today=h1 + timedelta(days=1))
        got = {r["date"]: (r["day_type"], r["days"]) for r in res.get("off_day_work", [])}
        check("classifier: half weekly off 0.5, paid holiday 1", got.get(w1) == ("WEEKLY_OFF", D("0.5"))
              and got.get(h1) == ("HOLIDAY", D("1")), got)
    except TypeError as exc:
        check("classifier signature", False, str(exc))

    # ================= nothing on
    PayrollSettings.objects.filter(organization=org).update(off_day_extra_pay_enabled=False)
    AttendanceSettings.objects.filter(organization=org).update(comp_off_enabled=False)
    s, body = post(CB, "leave/comp-off/request/", {"work_date": str(d3)})
    check("nothing enabled -> request refused", s == 400 and "not enabled" in body.get("message", ""), body)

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
print(f"\nBatch 44: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
