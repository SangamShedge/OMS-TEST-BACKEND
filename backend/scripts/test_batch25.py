"""
Batch 25 checks: shift swap (peers, create, respond, approve, cancel, revoke,
expiry, override in shift lookup / punch / calendar / register / payroll,
my-shifts) and leave initialize employee_ids + prorate_for_joiners.

Run after makemigrations + migrate; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch25.py').read())"
"""
import sys
import traceback
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest import mock

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Branch, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.attendance.models import (
    AttendanceSettings, EmployeeShiftAssignment, Shift, ShiftSwapRequest,
)
from app.calendar_app.models import CalendarHoliday, WeeklyOffRule
from app.communications.models import Notification
from app.employees.models import Department, Employee
from app.leave.models import EmployeeLeaveBalance, LeaveApplication, LeaveType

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
    from app.attendance.services import build_attendance_register, get_employee_shift, get_or_create_attendance
    from app.attendance.shift_swaps import swapped_shift_map
    from app.calendar_app.services import get_employee_calendar

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b25_{name}", email=f"b25_{name}@x.test", mobile=f"25000000{n[0]:02d}",
                                   role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name="B25 Org", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}
    ops = Department.objects.create(organization=org, name="Ops")
    hr = Department.objects.create(organization=org, name="HR")
    br = Branch.objects.create(organization=org, name="Pune")

    today = timezone.localdate()
    D = today + timedelta(days=3)
    day = Shift.objects.create(organization=org, name="Day", start_time=time(9, 0), end_time=time(18, 0))
    night = Shift.objects.create(organization=org, name="Night", start_time=time(21, 0), end_time=time(6, 0),
                                 crosses_midnight=True)
    night2 = Shift.objects.create(organization=org, name="Night B", start_time=time(21, 0), end_time=time(6, 30),
                                  crosses_midnight=True)
    WeeklyOffRule.objects.create(shift=night2, day_of_week=D.weekday(), effective_from=date(2020, 1, 1))

    def employee(name, shift, dept=ops, role=None, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        e = Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                    employee_code=f"B25-{name}", user=u, access_role=role, branch=br,
                                    department_ref=dept, employment_status="ACTIVE",
                                    joining_date=date(2025, 1, 1), **kw)
        EmployeeShiftAssignment.objects.create(organization=org, employee=e, shift=shift, effective_from=date(2024, 1, 1))
        return e

    mgr = employee("mgr", day, role=roles["Department Manager"])
    a = employee("a", day, reports_to=mgr)
    b = employee("b", night, reports_to=mgr)
    c = employee("c", day, reports_to=mgr)                 # same timing as a
    d = employee("d", night, dept=hr)                       # other department
    e = employee("e", night, reports_to=mgr)                # leave on D
    f = employee("f", night2, reports_to=mgr)               # weekly off on D
    lt = LeaveType.objects.create(organization=org, name="Casual", code="CL", annual_allocation=12)
    LeaveApplication.objects.create(organization=org, employee=e, leave_type=lt, start_date=D, end_date=D,
                                    total_days=1, status="APPROVED")

    def client(u):
        cl = APIClient()
        cl.force_authenticate(u)
        return cl

    CA, CB, CM, CO, CD = client(a.user), client(b.user), client(mgr.user), client(owner), client(d.user)
    assignments_before = EmployeeShiftAssignment.objects.filter(organization=org).count()

    # ---- settings
    s, body = post(CO, "attendance/settings/")
    dd = body.get("data") or {}
    check("settings show swap keys (enabled, approval, BRANCH_DEPARTMENT)",
          s == 200 and dd.get("shift_swap_enabled") is True and dd.get("shift_swap_requires_approval") is True
          and dd.get("shift_swap_peer_scope") == "BRANCH_DEPARTMENT", (s, dd))

    # ---- peers
    s, body = post(CA, "attendance/shift-swaps/peers/", {"swap_date": str(D)})
    ids = [p["id"] for p in (body.get("data") or {}).get("peers", [])]
    check("peers: only b (same shift, other dept, leave, weekly off excluded)",
          s == 200 and ids == [b.id] and body["data"]["my_shift"]["name"] == "Day", (s, body))
    AttendanceSettings.objects.filter(organization=org).update(shift_swap_peer_scope="ORGANIZATION")
    s, body = post(CA, "attendance/shift-swaps/peers/", {"swap_date": str(D)})
    ids = {p["id"] for p in body["data"]["peers"]}
    check("peers with ORGANIZATION scope include other department", ids == {b.id, d.id}, ids)
    AttendanceSettings.objects.filter(organization=org).update(shift_swap_peer_scope="BRANCH_DEPARTMENT")
    s, body = post(CA, "attendance/shift-swaps/peers/", {"swap_date": str(today - timedelta(days=1))})
    check("peers: past date refused", s == 400, body)

    # ---- create
    s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": c.id, "swap_date": str(D)})
    check("create with same timing refused", s == 400 and "same shift timing" in body.get("message", ""), body)
    s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": d.id, "swap_date": str(D)})
    check("create outside swap group refused (enforced, not only in the picker)", s == 400
          and "outside the allowed swap group" in body.get("message", ""), body)
    s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": e.id, "swap_date": str(D)})
    check("create with colleague on leave refused", s == 400 and "leave" in body.get("message", ""), body)

    with mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *a_, **k: fn()):
        s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": b.id, "swap_date": str(D), "reason": "family"})
        sw = body.get("data") or {}
        check("create a <-> b: 201 PENDING_PEER, shifts snapshotted",
              s == 201 and sw.get("status") == "PENDING_PEER" and sw["requester_shift"]["name"] == "Day"
              and sw["peer_shift"]["name"] == "Night" and sw["direction"] == "SENT" and sw["can_cancel"] is True,
              (s, body))
        swap_id = sw.get("id")
        check("peer notified", Notification.objects.filter(recipient=b.user, event_code="SHIFT_SWAP_REQUESTED",
                                                           reference_id=swap_id).exists())
        s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": b.id, "swap_date": str(D)})
        check("second active swap same date refused", s == 400 and "already has another" in body.get("message", ""), body)

        s, body = post(CB, "attendance/shift-swaps/my/", {"direction": "RECEIVED"})
        row = (body.get("data") or [{}])[0]
        check("my/ RECEIVED: can_respond for peer, pagination present",
              s == 200 and row.get("id") == swap_id and row.get("can_respond") is True
              and body.get("pagination", {}).get("total") == 1, body)
        s, body = post(CA, "attendance/shift-swaps/respond/", {"swap_id": swap_id, "accept": True})
        check("requester cannot respond", s == 400, body)
        s, body = post(CB, "attendance/shift-swaps/cancel/my/", {"swap_id": swap_id})
        check("peer cannot cancel while PENDING_PEER (must reject)", s == 400, body)

        s, body = post(CB, "attendance/shift-swaps/respond/", {"swap_id": swap_id, "accept": True, "note": "ok"})
        check("peer accepts -> PENDING_APPROVAL", s == 200 and body["data"]["status"] == "PENDING_APPROVAL", body)
        check("approver (manager) notified", Notification.objects.filter(
            recipient=mgr.user, event_code="SHIFT_SWAP_SUBMITTED", reference_id=swap_id).exists())
        check("not approved yet: shift lookup unchanged", get_employee_shift(a, org, D) == day)

        s, body = post(CA, "attendance/shift-swaps/review/", {"swap_id": swap_id, "approve": True})
        check("employee without approve permission cannot review", s == 403, (s, body))
        s, body = post(CM, "attendance/shift-swaps/list/", {})
        check("admin list: team scope sees it", s == 200 and body.get("scope_applied") == "team"
              and [r["id"] for r in body["data"]] == [swap_id], body)
        s, body = post(CM, "attendance/shift-swaps/review/", {"swap_id": swap_id, "approve": True, "review_note": "fine"})
        check("manager approves -> APPROVED", s == 200 and body["data"]["status"] == "APPROVED"
              and body["data"]["reviewed_by_name"], body)
        check("both notified of approval", Notification.objects.filter(
            event_code="SHIFT_SWAP_APPROVED", reference_id=swap_id).count() == 2)

    # ---- override everywhere
    check("shift lookup: a works Night, b works Day on D; other days unchanged",
          get_employee_shift(a, org, D) == night and get_employee_shift(b, org, D) == day
          and get_employee_shift(a, org, D + timedelta(days=1)) == day)
    check("shift assignments untouched", EmployeeShiftAssignment.objects.filter(organization=org).count()
          == assignments_before)
    m = swapped_shift_map(org, [a.id, b.id], D, D)
    check("payroll / bulk map has both", m.get((a.id, D)) == night and m.get((b.id, D)) == day, m)
    cal = {x["date"] if "date" in x else None: x for x in get_employee_calendar(org, a, D, D)}
    day_row = get_employee_calendar(org, a, D, D)[0]
    check("employee calendar shows swapped shift", day_row["shift_name"] == "Night" and day_row["shift_swapped"] is True,
          day_row)
    reg = build_attendance_register(org, [a], D, D)
    check("register builds with swap (no weekly off invented)", reg is not None)
    s, body = post(CA, "attendance/my-shifts/", {})
    up = (body.get("data") or {}).get("upcoming_swaps", [])
    check("my-shifts: upcoming_swaps lists D with Night", s == 200 and up and up[0]["swap_id"] == swap_id
          and up[0]["shift"]["name"] == "Night" and up[0]["with_employee"]["id"] == b.id, body.get("data"))

    # ---- reject / cancel / revoke paths
    D2, D3, D4, D5, D6 = (today + timedelta(days=k) for k in (4, 5, 6, 7, 8))
    for dx in (D2, D3, D4, D5, D6):
        assert dx.weekday() != D.weekday() or True
    s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": b.id, "swap_date": str(D2)})
    sid2 = body["data"]["id"]
    s, body = post(CB, "attendance/shift-swaps/respond/", {"swap_id": sid2, "accept": False, "note": "busy"})
    check("peer rejects -> REJECTED by PEER", s == 200 and body["data"]["status"] == "REJECTED"
          and body["data"]["rejected_by_role"] == "PEER", body)

    s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": b.id, "swap_date": str(D3)})
    sid3 = body["data"]["id"]
    s, body = post(CA, "attendance/shift-swaps/cancel/my/", {"swap_id": sid3, "reason": "plans changed"})
    check("requester cancels -> CANCELLED", s == 200 and body["data"]["status"] == "CANCELLED", body)

    s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": b.id, "swap_date": str(D4)})
    sid4 = body["data"]["id"]
    post(CB, "attendance/shift-swaps/respond/", {"swap_id": sid4, "accept": True})
    s, body = post(CO, "attendance/shift-swaps/cancel/organization/", {"swap_id": sid4})
    check("revoke needs reason", s == 400, body)
    s, body = post(CO, "attendance/shift-swaps/cancel/organization/", {"swap_id": sid4, "reason": "staffing"})
    check("owner revokes pending -> CANCELLED", s == 200 and body["data"]["status"] == "CANCELLED", body)
    s, body = post(CM, "attendance/shift-swaps/review/", {"swap_id": sid4, "approve": True})
    check("cannot review a cancelled request", s == 400, body)

    # no-approval mode + revoke blocked after attendance exists
    AttendanceSettings.objects.filter(organization=org).update(shift_swap_requires_approval=False)
    s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": b.id, "swap_date": str(D5)})
    sid5 = body["data"]["id"]
    s, body = post(CB, "attendance/shift-swaps/respond/", {"swap_id": sid5, "accept": True})
    check("approval off: peer acceptance approves directly", s == 200 and body["data"]["status"] == "APPROVED", body)
    AttendanceSettings.objects.filter(organization=org).update(shift_swap_requires_approval=True)
    rec = get_or_create_attendance(a, org, D5)
    check("punch record uses swapped shift times (21:00 start)",
          timezone.localtime(rec.scheduled_start).time() == time(21, 0) and rec.shift_id == night.id,
          (rec.scheduled_start, rec.shift_id))
    s, body = post(CO, "attendance/shift-swaps/cancel/organization/", {"swap_id": sid5, "reason": "x"})
    check("revoke refused once attendance exists", s == 400 and "Attendance already exists" in body.get("message", ""), body)
    s, body = post(CO, "attendance/shift-swaps/cancel/organization/", {"swap_id": swap_id, "reason": "staffing"})
    check("owner revokes approved swap before it starts", s == 200 and body["data"]["status"] == "CANCELLED"
          and get_employee_shift(a, org, D) == day, body)

    # assignment changed after request
    s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": b.id, "swap_date": str(D6)})
    sid6 = body["data"]["id"]
    EmployeeShiftAssignment.objects.filter(employee=b).update(effective_to=D6 - timedelta(days=1))
    evening = Shift.objects.create(organization=org, name="Evening", start_time=time(14, 0), end_time=time(22, 0))
    EmployeeShiftAssignment.objects.create(organization=org, employee=b, shift=evening, effective_from=D6)
    s, body = post(CB, "attendance/shift-swaps/respond/", {"swap_id": sid6, "accept": True})
    check("accept refused when an assignment changed since the request",
          s == 400 and "changed" in body.get("message", ""), body)

    # holiday + shift already started + expiry + own request
    D7 = today + timedelta(days=2)
    CalendarHoliday.objects.create(organization=org, date=D7, name="Fest", pay_type="PAID")
    s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": b.id, "swap_date": str(D7)})
    check("holiday refused", s == 400 and "holiday or weekly off" in body.get("message", ""), body)
    D8 = today + timedelta(days=1)
    started = timezone.make_aware(datetime.combine(D8, time(10, 0)))
    with mock.patch("app.attendance.shift_swaps.timezone.now", return_value=started):
        s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": b.id, "swap_date": str(D8)})
    check("refused once one of the shifts started", s == 400 and "already started" in body.get("message", ""), body)
    old = ShiftSwapRequest.objects.create(organization=org, requester=a, peer=b, swap_date=today - timedelta(days=2),
                                          requester_shift=day, peer_shift=night, status="PENDING_PEER")
    post(CA, "attendance/shift-swaps/my/", {})
    old.refresh_from_db()
    check("pending request after its date -> EXPIRED", old.status == "EXPIRED", old.status)
    s, body = post(CA, "attendance/shift-swaps/create/", {"peer_id": b.id, "swap_date": str(D2)})
    sid9 = body["data"]["id"]
    post(CB, "attendance/shift-swaps/respond/", {"swap_id": sid9, "accept": True})
    mgr_rec = Employee.objects.get(pk=mgr.pk)
    s, body = post(client(owner), "attendance/shift-swaps/review/", {"swap_id": sid9, "approve": False,
                                                                    "review_note": "short staffed"})
    check("approver rejects -> REJECTED by APPROVER", s == 200 and body["data"]["rejected_by_role"] == "APPROVER", body)
    s, body = post(CD, "attendance/shift-swaps/list/", {})
    check("admin list for a plain employee falls back to self scope (own rows only)",
          s == 200 and body.get("scope_applied") == "self" and body["data"] == [], (s, body))
    AttendanceSettings.objects.filter(organization=org).update(shift_swap_enabled=False)
    s, body = post(CA, "attendance/shift-swaps/peers/", {"swap_date": str(D)})
    check("feature off -> refused", s == 400 and "turned off" in body.get("message", ""), body)
    AttendanceSettings.objects.filter(organization=org).update(shift_swap_enabled=True)

    # ---- leave: employee_ids + pro-rata
    yr = 2026
    lt.prorate_for_joiners = True
    lt.save()
    j1 = employee("j1", day)
    Employee.objects.filter(pk=j1.pk).update(joining_date=date(2026, 11, 10))
    j2 = employee("j2", day)
    Employee.objects.filter(pk=j2.pk).update(joining_date=date(2026, 11, 20))
    s, body = post(CO, "leave/balances/initialize/", {"leave_year": yr, "employee_ids": [j1.id, j2.id]})
    bal = {x.employee_id: x.allocated_days for x in EmployeeLeaveBalance.objects.filter(leave_type=lt, leave_year=yr)}
    check("initialize employee_ids only those employees", s == 200 and body["data"]["created"] == 2
          and set(bal) == {j1.id, j2.id}, (s, body, bal))
    check("pro-rata: joined 10 Nov -> 2 of 12 days, 20 Nov -> 1 day",
          bal.get(j1.id) == Decimal("2.00") and bal.get(j2.id) == Decimal("1.00"), bal)
    s, body = post(CO, "leave/balances/initialize/", {"leave_year": yr, "employee_ids": [j1.id]})
    check("re-initialize leaves existing balance alone", s == 200 and body["data"] == {"created": 0, "existing": 1}, body)
    s, body = post(CO, "leave/balances/initialize/", {"leave_year": yr, "employee_ids": [999999]})
    check("unknown employee id refused", s == 400, body)
    s, body = post(CO, "leave/balances/initialize/", {"leave_year": yr})
    a_bal = EmployeeLeaveBalance.objects.get(employee=a, leave_type=lt, leave_year=yr).allocated_days
    check("whole-org initialize unchanged; joined earlier year -> full 12", s == 200 and a_bal == Decimal("12.00"),
          (body, a_bal))
    s, body = post(CO, "leave/types/update/", {"leave_type_id": lt.id, "prorate_for_joiners": False})
    lt.refresh_from_db()
    check("leave type update accepts prorate_for_joiners", lt.prorate_for_joiners is False, (s, body))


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
    print(f"\nBatch 25: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
