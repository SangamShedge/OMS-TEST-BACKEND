"""
Batch 44 checks: absent threshold (status rule, settings validation, recalculate command) and off-day work
extra pay (one-of-three switches, claims as credit_type PAY, approval, payroll line, finalise / reopen,
claims after the period, full & final line + settle / unsettle, comp-off still LEAVE).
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

    # ================= one-of-three switches
    PayrollSettings.objects.filter(organization=org).delete()
    PayrollSettings.objects.create(organization=org, cycle_start_day=1, payslip_mode="SIMPLE",
                                   salary_basis="FIXED_30")
    s, body = post(CO, "payroll/settings/", {"weekly_off_work_adjustment_enabled": True,
                                             "off_day_extra_pay_enabled": True})
    check("payroll: offset + extra pay together refused", s == 400 and "off_day_extra_pay_enabled"
          in body.get("errors", {}), body)
    s, body = post(CO, "payroll/settings/", {"weekly_off_work_adjustment_enabled": True})
    s, body = post(CO, "payroll/settings/", {"weekly_off_work_adjustment_enabled": False,
                                             "off_day_extra_pay_enabled": True,
                                             "off_day_holiday_multiplier": "2.00"})
    check("payroll: switch offset -> extra pay in one call", s == 200 and body["data"]["off_day_extra_pay_enabled"]
          is True and body["data"]["weekly_off_work_adjustment_enabled"] is False
          and body["data"]["comp_off_enabled"] is False and body["data"]["off_day_holiday_multiplier"] == "2.00", body)
    s, body = post(CO, "payroll/settings/", {"off_day_weekly_off_multiplier": "9"})
    check("payroll: multiplier range 0.5-5", s == 400, body)
    s, body = post(CO, "attendance/settings/", {"comp_off_enabled": True})
    check("attendance: comp-off refused while extra pay is on", s == 400 and "comp_off_enabled"
          in body.get("errors", {}), body)
    s, body = post(CO, "attendance/settings/")
    check("attendance: payroll options show extra pay on",
          body["data"]["payroll_off_day_options"]["off_day_extra_pay_enabled"] is True, body)

    # ================= salary for payroll
    basic = SalaryComponent.objects.create(organization=org, name="Basic", code="BASIC", component_type="EARNING",
                                           calculation_type="FIXED", component_role="BASIC")
    st = SalaryStructure.objects.create(organization=org, name="Flat", code="FLAT")
    SalaryStructureComponent.objects.create(salary_structure=st, salary_component=basic, amount=D("30000"))
    EmployeeSalaryAssignment.objects.create(organization=org, employee=a, salary_structure=st,
                                            effective_from=date(2024, 1, 1))

    # ================= claims (credit_type PAY)
    wday = today - timedelta(days=2)
    hday = today - timedelta(days=4)
    uday = today - timedelta(days=5)
    CalendarHoliday.objects.create(organization=org, name="Paid day", date=hday, is_active=True)
    CalendarHoliday.objects.create(organization=org, name="Unpaid day", date=uday, is_active=True, pay_type="UNPAID")
    for d, stt in ((wday, "PRESENT"), (hday, "HALF_DAY"), (uday, "PRESENT")):
        AttendanceRecord.objects.update_or_create(organization=org, employee=a, work_date=d,
                                                  defaults={"status": stt})
    from app.calendar_app import services as cal
    real = cal.get_calendar_day

    def fake_day(**kw):
        if kw.get("target_date") == wday:
            return {"date": wday, "day_type": "WEEKLY_OFF", "is_working_day": False, "pay_type": None}
        return real(**kw)

    with mock.patch("app.calendar_app.services.get_calendar_day", side_effect=fake_day):
        s, body = post(CA, "leave/comp-off/request/", {"work_date": str(wday), "reason": "Release"})
        c1 = body.get("data") or {}
        check("claim on a weekly off -> credit_type PAY", s == 201 and c1.get("credit_type") == "PAY"
              and body.get("message") == "Extra pay requested." and D(c1.get("days", "0")) == 1, body)
        s, body = post(CA, "leave/comp-off/request/", {"work_date": str(hday)})
        c2 = body.get("data") or {}
        check("claim on a paid holiday (half day)", s == 201 and D(c2.get("days", "0")) == D("0.5")
              and c2.get("day_type") == "HOLIDAY", body)
        s, body = post(CA, "leave/comp-off/request/", {"work_date": str(uday)})
        check("unpaid holiday refused for extra pay", s == 400 and "unpaid" in str(body.get("errors")), body)
    s, body = post(CA, "leave/comp-off/my/")
    check("summary: mode EXTRA_PAY, enabled", s == 200 and body["summary"]["mode"] == "EXTRA_PAY"
          and body["summary"]["enabled"] is True, body.get("summary"))
    s, body = post(CH, "leave/comp-off/list/", {"credit_type": "PAY"})
    check("list filter credit_type", s == 200 and {r["id"] for r in body["data"]} == {c1["id"], c2["id"]}, body)
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
    oc.start()
    try:
        s, body = post(CH, "leave/comp-off/review/", {"request_id": c1["id"], "approve": True})
        check("approve: no leave credited", s == 200 and body["data"]["status"] == "APPROVED"
              and "next payroll" in body.get("message", "")
              and not EmployeeLeaveBalance.objects.filter(employee=a, leave_type__code="COMP_OFF").exists(), body)
        from app.communications.models import Notification
        nt = Notification.objects.filter(recipient=a.user, event_code="COMP_OFF_APPROVED").order_by("-id").first()
        check("employee told it is paid with salary", nt is not None and "salary" in nt.body, nt and nt.body)
        post(CH, "leave/comp-off/review/", {"request_id": c2["id"], "approve": True})
    finally:
        oc.stop()

    # ================= payroll
    p_start = today.replace(day=1)
    p_end = (p_start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance((p_end - p_start).days + 1)):
        data = compute_payslip_data(a, org, p_start, p_end)
    li = line(data["line_items"], "OFF_DAY_PAY")
    # FIXED_30: 30000 / 30 = 1000 a day. weekly off 1 x 1000 x 1 + holiday 0.5 x 1000 x 2 = 2000
    check("payroll: OFF_DAY_PAY = 1 x 1000 x 1 + 0.5 x 1000 x 2", li is not None and li["amount"] == D("2000.00"),
          li)
    check("payroll: line details list both claims", li and set(li["calculation_details"]["claim_ids"])
          == {c1["id"], c2["id"]}, li)
    check("payroll: gross includes it", data["gross_earnings"] == D("32000.00"), data["gross_earnings"])
    ps = PayrollSettings.objects.get(organization=org)
    amt_before, _ = off_day_pay.build(a, ps, D("1000"), min(wday, hday) - timedelta(days=1))
    amt_one, det_one = off_day_pay.build(a, ps, D("1000"), hday)
    check("claims after the period end wait for a later run", amt_before == 0 and amt_one == D("1000.00")
          and det_one["claim_ids"] == [c2["id"]], (amt_before, amt_one))
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance((p_end - p_start).days + 1)):
        r = PayrollRun.objects.create(organization=org, period_start=p_start, period_end=p_end)
        generate_payroll(r)
        finalize_payroll(r)
    x1 = CompOffRequest.objects.get(id=c1["id"])
    x2 = CompOffRequest.objects.get(id=c2["id"])
    check("finalise: claims paid (amount, record, via PAYROLL)", x1.paid_on and x1.paid_via == "PAYROLL"
          and x1.paid_amount == D("1000.00") and x2.paid_amount == D("1000.00") and x2.paid_multiplier == D("2.00")
          and x1.paid_record_id is not None, (x1.paid_amount, x2.paid_amount, x1.paid_via))
    s, body = post(CA, "leave/comp-off/my/")
    row = next((x for x in body["data"] if x["id"] == c1["id"]), {})
    check("my list: paid_amount / paid_on / paid_via", row.get("paid_amount") == "1000.00" and row.get("paid_via")
          == "PAYROLL" and D(body["summary"]["extra_pay_paid_amount"]) == D("2000.00"), row)
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance((p_end - p_start).days + 1)):
        data2 = compute_payslip_data(a, org, p_start, p_end)
    check("paid claims not paid again", line(data2["line_items"], "OFF_DAY_PAY") is None)
    off_day_pay.on_run_reopened(r)
    x1.refresh_from_db()
    check("reopen: claim back to unpaid", x1.paid_on is None and x1.paid_record_id is None and x1.paid_amount is None)

    # ================= full & final helpers
    lines = off_day_pay.fnf_line(a, org, today, D("1000"))
    check("F&F line: same amount", len(lines) == 1 and lines[0]["amount"] == D("2000.00")
          and lines[0]["code"] == "OFF_DAY_PAY", lines)
    off_day_pay.settle_fnf(lines[0]["details"], today)
    x1.refresh_from_db()
    check("F&F paid: claims settled via FNF", x1.paid_via == "FNF" and x1.paid_amount == D("1000.00"))
    off_day_pay.unsettle_fnf(lines[0]["details"])
    x1.refresh_from_db()
    check("F&F unmark: back to unpaid", x1.paid_on is None and x1.paid_via == "")

    # ================= comp-off mode still credits leave
    PayrollSettings.objects.filter(organization=org).update(off_day_extra_pay_enabled=False)
    s, body = post(CO, "attendance/settings/", {"comp_off_enabled": True})
    check("comp-off can be turned on once extra pay is off", s == 200, body)
    s, body = post(CO, "payroll/settings/", {"off_day_extra_pay_enabled": True})
    check("payroll: extra pay refused while comp-off is on", s == 400 and "Comp-off" in str(body.get("errors")), body)
    check("payroll settings show comp_off_enabled true", post(CO, "payroll/settings/")[1]["data"]["comp_off_enabled"]
          is True)
    d3 = today - timedelta(days=6)
    AttendanceRecord.objects.update_or_create(organization=org, employee=b, work_date=d3,
                                              defaults={"status": "PRESENT"})
    with mock.patch("app.calendar_app.services.get_calendar_day",
                    side_effect=lambda **kw: {"date": d3, "day_type": "WEEKLY_OFF", "is_working_day": False}):
        s, body = post(CB, "leave/comp-off/request/", {"work_date": str(d3)})
    check("comp-off mode: credit_type LEAVE", s == 201 and body["data"]["credit_type"] == "LEAVE"
          and body.get("message") == "Comp-off requested.", body)
    s, body = post(CH, "leave/comp-off/review/", {"request_id": body["data"]["id"], "approve": True})
    bal = EmployeeLeaveBalance.objects.filter(employee=b, leave_type__code="COMP_OFF").first()
    check("comp-off mode: leave credited as before", s == 200 and bal and bal.available == 1, body)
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
