"""
Batch 20 checks: one absent rule for auto_mark_absent_task and
attendance/bulk-mark-absent/ (catch-up days, cancelled leave days, pending
requests, joining date, stale ABSENT on holidays / weekly offs, same
employee filter). Request / response unchanged.

Run after migrate; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch20.py').read())"
"""
import sys
import traceback
from datetime import date, time, timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.attendance.models import (
    AttendanceCorrection, AttendanceRecord, AttendanceSettings, EmployeeShiftAssignment, Shift,
)
from app.calendar_app.models import CalendarHoliday, WeeklyOffRule
from app.employees.models import Employee

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def run():
    from app.attendance.tasks import auto_mark_absent_task

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b20_{name}", email=f"b20_{name}@x.test", mobile=f"20000000{n[0]:02d}",
                                   role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name="B20 Org", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    AttendanceSettings.objects.update_or_create(organization=org, defaults=dict(
        auto_mark_absent=True, absent_after_minutes=0, default_start_time=time(0, 0), default_end_time=time(8, 0)))
    C = APIClient()
    C.force_authenticate(owner)

    today = timezone.localdate()
    early = Shift.objects.create(organization=org, name="Early", start_time=time(0, 0), end_time=time(8, 0))
    late = Shift.objects.create(organization=org, name="Late", start_time=time(23, 59), end_time=time(23, 59, 59))
    d_off = today - timedelta(days=3)
    WeeklyOffRule.objects.create(shift=early, day_of_week=d_off.weekday(), effective_from=date(2020, 1, 1))
    d_hol = today - timedelta(days=4)
    if d_hol.weekday() == d_off.weekday():
        d_hol = today - timedelta(days=5)

    def employee(name, shift=early, joining=date(2025, 1, 1), status="ACTIVE"):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        e = Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                    employee_code=f"B20-{name}", user=u, employment_status=status,
                                    joining_date=joining)
        if shift:
            EmployeeShiftAssignment.objects.create(organization=org, employee=e, shift=shift,
                                                   effective_from=date(2024, 1, 1))
        return e

    a = employee("a")
    joiner = employee("joiner", joining=today - timedelta(days=2))
    longleave = employee("longleave", status="ON_LEAVE")
    noshift = employee("noshift", shift=None)
    night = employee("night", shift=late)

    # existing data in the window
    d_cancel = today - timedelta(days=2)
    if d_cancel in (d_off, d_hol):
        d_cancel = today - timedelta(days=1)
    AttendanceRecord.objects.create(organization=org, employee=a, work_date=d_cancel, status="INCOMPLETE")  # cancelled leave
    d_pending = today - timedelta(days=6)
    pend_rec = AttendanceRecord.objects.create(organization=org, employee=a, work_date=d_pending, status="INCOMPLETE")
    AttendanceCorrection.objects.create(attendance=pend_rec, field_name="CHECK_IN", new_value="x",
                                        reason="forgot", requested_by=a.user, status="PENDING")
    d_leave = today - timedelta(days=7)
    AttendanceRecord.objects.create(organization=org, employee=a, work_date=d_leave, status="ON_LEAVE")
    stale = AttendanceRecord.objects.create(organization=org, employee=a, work_date=d_hol, status="ABSENT")
    CalendarHoliday.objects.create(organization=org, date=d_hol, name="Added later")

    result = auto_mark_absent_task()
    recs = {r.work_date: r.status for r in AttendanceRecord.objects.filter(employee=a)}
    window = [today - timedelta(days=k) for k in range(0, 8)]
    expected_absent = {d for d in window if d not in (d_off, d_hol, d_pending, d_leave)}
    got_absent = {d for d, st in recs.items() if st == "ABSENT"}
    check("task catches up the last 7 days + today (working days only)", got_absent == expected_absent,
          (sorted(got_absent), sorted(expected_absent), result))
    check("no record on weekly off", d_off not in recs, recs.get(d_off))
    check("stale ABSENT on a holiday added later is removed", d_hol not in recs
          and not AttendanceRecord.objects.filter(pk=stale.pk).exists() and result["absents_cleared"] >= 1, result)
    check("cancelled-leave empty day -> ABSENT", recs.get(d_cancel) == "ABSENT", recs.get(d_cancel))
    check("pending missed-day request day untouched", recs.get(d_pending) == "INCOMPLETE", recs.get(d_pending))
    check("leave day untouched", recs.get(d_leave) == "ON_LEAVE")
    jrecs = set(AttendanceRecord.objects.filter(employee=joiner).values_list("work_date", flat=True))
    check("joiner: nothing before joining date", all(d >= joiner.joining_date for d in jrecs) and jrecs, sorted(jrecs))
    check("employment status ON_LEAVE handled like the bulk API",
          AttendanceRecord.objects.filter(employee=longleave, status="ABSENT").exists())
    check("no shift -> never marked", not AttendanceRecord.objects.filter(employee=noshift).exists())
    check("today before cutoff (23:59 shift) not marked, past days are",
          not AttendanceRecord.objects.filter(employee=night, work_date=today).exists()
          and AttendanceRecord.objects.filter(employee=night, work_date=today - timedelta(days=1), status="ABSENT").exists())
    check("task result keys", {"employees_marked_absent", "employees_skipped", "absents_cleared", "from_date"} <= set(result))

    before = AttendanceRecord.objects.filter(organization=org).count()
    result2 = auto_mark_absent_task()
    check("second run: nothing new", result2["employees_marked_absent"] == 0
          and AttendanceRecord.objects.filter(organization=org).count() == before, result2)

    # ================= bulk API (outside the task window)
    b_from, b_to = today - timedelta(days=20), today - timedelta(days=10)
    b2 = employee("bulk2", joining=today - timedelta(days=15))
    d_b_cancel = today - timedelta(days=12)
    if d_b_cancel.weekday() == d_off.weekday():
        d_b_cancel = today - timedelta(days=13)
    AttendanceRecord.objects.create(organization=org, employee=a, work_date=d_b_cancel, status="INCOMPLETE")
    d_b_hol = today - timedelta(days=11)
    if d_b_hol.weekday() == d_off.weekday() or d_b_hol == d_b_cancel:
        d_b_hol = today - timedelta(days=14)
    AttendanceRecord.objects.create(organization=org, employee=a, work_date=d_b_hol, status="ABSENT")
    CalendarHoliday.objects.create(organization=org, date=d_b_hol, name="Later 2")

    r = C.post("/attendance/bulk-mark-absent/", {"from_date": str(b_from), "to_date": str(b_to),
                                                 "employee_ids": [a.id, b2.id]}, format="json")
    body = r.json()
    check("bulk response keys unchanged", set(body["data"]) == {"created_count", "skipped_existing",
                                                                "skipped_non_working", "employees_processed",
                                                                "from_date", "to_date"}, body)
    arecs = {x.work_date: x.status for x in AttendanceRecord.objects.filter(employee=a, work_date__range=(b_from, b_to))}
    check("bulk: cancelled-leave empty day -> ABSENT", arecs.get(d_b_cancel) == "ABSENT", arecs.get(d_b_cancel))
    check("bulk: stale ABSENT on later holiday removed", d_b_hol not in arecs, arecs.get(d_b_hol))
    b2recs = set(AttendanceRecord.objects.filter(employee=b2).values_list("work_date", flat=True))
    check("bulk: joining date respected", b2recs and min(b2recs) >= b2.joining_date, sorted(b2recs))
    r2 = C.post("/attendance/bulk-mark-absent/", {"from_date": str(b_from), "to_date": str(b_to),
                                                  "employee_ids": [a.id, b2.id]}, format="json")
    check("bulk second run creates nothing", r2.json()["data"]["created_count"] == 0, r2.json())
    r3 = C.post("/attendance/bulk-mark-absent/", {"from_date": str(b_from), "to_date": str(b_to),
                                                  "employee_ids": [longleave.id]}, format="json")
    check("bulk still accepts employment status ON_LEAVE", r3.status_code in (200, 201), r3.json())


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
print(f"\nBatch 20: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
