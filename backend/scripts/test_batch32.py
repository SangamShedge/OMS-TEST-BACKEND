"""
Batch 32 checks: reporting managers without an access role — my-profile block, my-team,
team/pending + summary, first-step approval in all 8 team flows (only on #RM endpoints,
only their own team, direct reach by default), 2 levels (manager -> HR), notifications,
setting switch, and everything a manager without a role must still be refused.
The clock is fixed at 10:00 today.

Run after makemigrations approvals, migrate; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch32.py').read())"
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

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

D = Decimal
RESULTS = []
TODAY = timezone.localdate()
CLOCK = [timezone.make_aware(datetime.combine(TODAY, time(10, 0)))]


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None):
    r = c.post("/" + url, data or {}, format="json")
    if r.get("Content-Type", "").startswith("application/vnd.openxmlformats"):
        return r.status_code, {"xlsx": True}
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from app.attendance.models import AttendanceCorrection, AttendanceRecord, Shift, ShiftSwapRequest
    from app.audit.models import ActivityLog
    from app.calendar_app.models import CalendarHoliday, OptionalHolidaySelection
    from app.communications.models import Notification
    from app.leave.models import CompOffRequest, LeaveApplication, LeaveType
    from app.worklog.models import WorkEntry

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b32_{name}_{tag}", email=f"b32_{name}_{tag}@x.test",
                                   mobile=f"32{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B32 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B32-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2024, 1, 1), **kw)

    hr = employee("hr", roles["HR Manager"])
    hr2 = employee("hr2", roles["HR Manager"])
    m = employee("m", reports_to=hr)                 # manager, NO role
    r1 = employee("r1", reports_to=m)
    r2 = employee("r2", reports_to=m)
    r3 = employee("r3", reports_to=r1)               # below r1 (not a direct report of m)
    x = employee("x", reports_to=hr)                 # outside m's team

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CO, CH, CH2, CM, C1, C2, CX = (client(u) for u in (owner, hr.user, hr2.user, m.user, r1.user, r2.user, x.user))

    # ================= my-profile / my-team
    s, body = post(CM, "accounts/my-profile/")
    rm = (body.get("data") or {}).get("reporting_manager") or {}
    check("my-profile: m is a reporting manager (2 direct, team 2, DIRECT, 10 codes), no role permissions added",
          s == 200 and rm.get("is_reporting_manager") is True and rm.get("direct_reports") == 2
          and rm.get("team_size") == 2 and rm.get("reach") == "DIRECT" and len(rm.get("rm_permissions", [])) == 10
          and "leave.approve" not in body["data"]["permissions"], rm)
    s, body = post(CX, "accounts/my-profile/")
    check("my-profile: x manages nobody", body["data"]["reporting_manager"]["is_reporting_manager"] is False
          and body["data"]["reporting_manager"]["rm_permissions"] == [], body["data"].get("reporting_manager"))
    s, body = post(CM, "employees/my-team/")
    check("my-team: r1 and r2, basic fields only", s == 200 and body["count"] == 2
          and {r["id"] for r in body["data"]} == {r1.id, r2.id} and all(r["is_direct"] for r in body["data"])
          and "pan_number" not in body["data"][0] and "today" in body["data"][0], body)
    s, body = post(CX, "employees/my-team/")
    check("my-team: empty for x", s == 200 and body["data"] == [] and body["count"] == 0, body)

    # ================= one request of every team flow from r2
    lt = LeaveType.objects.create(organization=org, name="Casual", code=f"CL{tag[:3]}", annual_allocation=12)
    from app.leave.services import create_leave_application
    wd = TODAY + timedelta(days=10)
    while wd.weekday() >= 5:
        wd += timedelta(days=1)

    def leave_for(e, d=wd):
        try:
            return create_leave_application(e, org, lt, d, d, "r", created_by=e.user)
        except ValueError:
            return LeaveApplication.objects.create(organization=org, employee=e, leave_type=lt, start_date=d,
                                                   end_date=d, total_days=1, reason="r")

    la = leave_for(r2)
    day = TODAY - timedelta(days=2)
    rec = AttendanceRecord.objects.create(organization=org, employee=r2, work_date=day, status="ABSENT")
    corr = AttendanceCorrection.objects.create(attendance=rec, field_name="STATUS", new_value="PRESENT",
                                               reason="was there", requested_by=r2.user)
    sh1 = Shift.objects.create(organization=org, name="Day", start_time=time(9), end_time=time(18))
    sh2 = Shift.objects.create(organization=org, name="Late", start_time=time(13), end_time=time(22))
    from app.attendance.models import EmployeeShiftAssignment
    for e_, sh_ in ((r2, sh1), (r1, sh2)):
        EmployeeShiftAssignment.objects.create(organization=org, employee=e_, shift=sh_, effective_from=date(2024, 1, 1))
    sw = ShiftSwapRequest.objects.create(organization=org, requester=r2, peer=r1, swap_date=TODAY + timedelta(days=5),
                                         requester_shift=sh1, peer_shift=sh2, status="PENDING_APPROVAL")
    co = CompOffRequest.objects.create(organization=org, employee=r2, work_date=day, day_type="HOLIDAY",
                                       days=D("1"), reason="release")
    hol = CalendarHoliday.objects.create(organization=org, name="Opt", date=TODAY + timedelta(days=20),
                                         is_optional=True, is_active=True)
    oh = OptionalHolidaySelection.objects.create(organization=org, employee=r2, holiday=hol)
    we = WorkEntry.objects.create(organization=org, employee=r2, work_date=day, title="Report", start_time=time(9),
                                  end_time=time(10), duration_minutes=60, status="SUBMITTED")
    s, body = post(C2, "gatepass/create/", {"pass_date": str(TODAY), "reason": "Bank", "out_time": "14:00",
                                            "expected_return_time": "15:00"})
    gp = body.get("data") or {}
    check("gate pass request notifies the reporting manager (no role)", s == 201 and Notification.objects.filter(
        recipient=m.user, event_code="GATEPASS_REQUESTED").exists(), (s, body))
    s, body = post(C2, "exits/my/resign/", {"reason": "Studies", "reason_category": "HIGHER_STUDIES"})
    ex = body.get("data") or {}
    check("resignation notifies the reporting manager", s == 201 and Notification.objects.filter(
        recipient=m.user, event_code="EXIT_SUBMITTED").exists(), (s, body))

    # ================= team/pending + summary
    s, body = post(CM, "approvals/team/pending/")
    counts = body.get("counts", {})
    check("team/pending: one item in each of the 8 flows", s == 200 and body["total"] == 8
          and set(counts) == {"LEAVE", "ATTENDANCE_REQUEST", "SHIFT_SWAP", "COMP_OFF", "OPTIONAL_HOLIDAY", "GATEPASS",
                              "WORKLOG", "EXIT"} and all(v == 1 for v in counts.values()), (s, counts))
    items = body.get("data", [])
    s, body = post(CM, "approvals/team/summary/")
    check("team/summary total 8", s == 200 and body["data"]["total"] == 8, body)
    s, body = post(CX, "approvals/team/pending/")
    check("team/pending empty for x", s == 200 and body["total"] == 0, body)
    s, body = post(CM, "leave/applications/list/", {"scope": "all"})
    check("leave list clamps to team for the manager (only r2's leave, not x / r3)", s == 200
          and {r["employee"] for r in body["data"]} == {r2.id}, body.get("data"))

    # ================= refused for a manager without a role
    refused = [
        ("reports/leave/", {}), ("reports/attendance/", {}), ("reports/employees/", {}),
        ("gatepass/list/", {"format": "xlsx"}), ("worklog/list/", {"format": "xlsx"}),
        ("leave/applications/cancel/organization/", {"application_id": la.id}),
        ("attendance/shift-swaps/cancel/organization/", {"swap_id": sw.id}),
        ("gatepass/issue/", {"employee_id": r1.id}), ("gatepass/revoke/", {"gate_pass_id": gp.get("id")}),
        ("exits/initiate/", {"employee_id": r1.id}), ("exits/update/", {"exit_id": ex.get("id")}),
        ("exits/fnf/calculate/", {"exit_id": ex.get("id")}), ("employees/detail/", {"employee_id": r1.id}),
        ("expenses/reimbursements/review/", {"reimbursement_id": 1, "approve": True}),
        ("tax/declarations/list/", {}), ("approvals/workflows/", {}), ("approvals/manager-settings/", {}),
        ("leave/applications/review/", {"application_id": leave_for(x, wd + timedelta(days=1)).id,
                                        "decision": "APPROVED"}),
        ("leave/applications/review/", {"application_id": leave_for(r3, wd + timedelta(days=2)).id,
                                        "decision": "APPROVED"}),
    ]
    bad = []
    for url, data in refused:
        s, body = post(CM, url, data)
        if s not in (403, 404) or (s == 404 and url not in ("exits/update/", "exits/fnf/calculate/")):
            bad.append((url, s, body.get("message")))
    check(f"{len(refused)} non-#RM / outside-team calls refused (403)", not bad, bad)
    s, body = post(CM, "attendance/list/", {"scope": "team"})
    check("team attendance list (not #RM) stays self-only", s in (200, 403) and all(
        (r.get("employee") or {}).get("id", r.get("employee_id")) in (m.id, None) for r in (body.get("data") or [])),
        body.get("data"))

    # ================= approve every item through its own endpoint
    results = []
    for it in items:
        s, body = post(CM, it["review_endpoint"], it["approve_request"])
        results.append((it["module"], s, body.get("message")))
    check("manager approves all 8 through the existing review endpoints", all(s == 200 for _m, s, _x in results),
          results)
    la.refresh_from_db(); corr.refresh_from_db(); sw.refresh_from_db(); co.refresh_from_db(); oh.refresh_from_db()
    we.refresh_from_db()
    from app.exits.models import ExitRequest
    from app.gatepass.models import GatePass
    check("all 8 records approved", la.status == "APPROVED" and corr.status in ("APPROVED", "APPLIED")
          and sw.status == "APPROVED" and co.status == "APPROVED" and oh.status == "APPROVED"
          and we.status == "APPROVED" and GatePass.objects.get(id=gp["id"]).status == "APPROVED"
          and ExitRequest.objects.get(id=ex["id"]).status == "APPROVED",
          (la.status, corr.status, sw.status, co.status, oh.status, we.status))
    check("audit marks approvals made as reporting manager", ActivityLog.objects.filter(
        description__icontains="as reporting manager").count() >= 8,
          ActivityLog.objects.filter(description__icontains="as reporting manager").count())
    s, body = post(CM, "approvals/team/pending/")
    check("team/pending now empty", body["total"] == 0, body.get("counts"))

    # ================= own request, 2 levels
    la_m = leave_for(m, wd + timedelta(days=3))
    s, body = post(CM, "leave/applications/review/", {"application_id": la_m.id, "decision": "APPROVED"})
    check("manager cannot approve own leave", s == 403, s)
    post(CO, "approvals/workflows/", {"module": "LEAVE", "levels": 2})
    la2 = leave_for(r1, wd + timedelta(days=4))
    s, body = post(CM, "leave/applications/review/", {"application_id": la2.id, "decision": "APPROVED"})
    check("2 levels: manager does stage 1 -> PENDING at stage 2", s == 200 and body["data"]["status"] == "PENDING"
          and body["data"]["approval"]["current_stage"] == 2, body)
    s, body = post(CM, "leave/applications/review/", {"application_id": la2.id, "decision": "APPROVED"})
    check("manager cannot do stage 2", s == 403, s)
    s, body = post(CM, "approvals/team/pending/")
    check("stage-2 item not in the manager's team/pending", body["total"] == 0, body.get("counts"))
    s, body = post(CH, "leave/applications/review/", {"application_id": la2.id, "decision": "APPROVED"})
    la2.refresh_from_db()
    check("HR finishes stage 2 -> APPROVED (manager -> HR)", s == 200 and la2.status == "APPROVED", body)

    # ================= a role that already covers a flow decides it (no team-only rights for everyone)
    from app.accounts.models import AccessRolePermission, Permission
    viewer = AccessRole.objects.create(organization=org, name=f"Leave viewer {tag}")
    AccessRolePermission.objects.create(access_role=viewer, permission=Permission.objects.get(code="leave.view_all"))
    m2 = employee("m2", viewer, reports_to=hr)
    r4 = employee("r4", reports_to=m2)
    CM2 = client(m2.user)
    s1, b1 = post(CM2, "leave/applications/review/", {"application_id": leave_for(x, wd + timedelta(days=6)).id,
                                                      "decision": "APPROVED"})
    s2, b2 = post(CM2, "leave/applications/review/", {"application_id": leave_for(r4, wd + timedelta(days=6)).id,
                                                      "decision": "APPROVED"})
    s3, b3 = post(CM2, "gatepass/list/", {})
    s, body = post(CM2, "accounts/my-profile/")
    rmp = body["data"]["reporting_manager"]["rm_permissions"]
    check("role with leave.view_all (no approve): cannot approve anyone's leave, still a manager for other flows",
          s1 == 403 and s2 == 403 and s3 == 200 and "leave.approve" not in rmp and "gatepass.approve" in rmp,
          (s1, s2, s3, rmp))

    # ================= reach ALL_LEVELS, then setting off
    s, body = post(CM, "approvals/manager-settings/", {"reach": "ALL_LEVELS"})
    check("employee cannot change manager settings", s == 403, s)
    s, body = post(CO, "approvals/manager-settings/", {"reach": "ALL_LEVELS"})
    check("owner sets reach ALL_LEVELS", s == 200 and body["data"]["reach"] == "ALL_LEVELS", body)
    s, body = post(CM, "employees/my-team/")
    check("ALL_LEVELS: my-team includes r3 (not direct)", body["count"] == 3
          and any(r["id"] == r3.id and r["is_direct"] is False for r in body["data"]), body)
    la3 = LeaveApplication.objects.filter(employee=r3, status="PENDING").first()
    s, body = post(CM, "leave/applications/review/", {"application_id": la3.id, "decision": "APPROVED"})
    check("ALL_LEVELS: manager reaches r3's first step", s == 200, (s, body))
    post(CO, "approvals/manager-settings/", {"enabled": False, "reach": "DIRECT"})
    la4 = leave_for(r2, wd + timedelta(days=5))
    s, body = post(CM, "leave/applications/review/", {"application_id": la4.id, "decision": "APPROVED"})
    check("setting off: manager without a role refused again", s == 403, s)
    s, body = post(CM, "accounts/my-profile/")
    check("setting off: my-profile not a manager, my-team empty",
          body["data"]["reporting_manager"]["is_reporting_manager"] is False
          and post(CM, "employees/my-team/")[1]["count"] == 0, body["data"]["reporting_manager"])
    s, body = post(CH2, "leave/applications/review/", {"application_id": la4.id, "decision": "APPROVED"})
    check("roles unaffected: HR still approves", s == 200, (s, body))


def main():
    clock = mock.patch("django.utils.timezone.now", side_effect=lambda: CLOCK[0])
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
    clock.start()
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
        clock.stop()
        oc.stop()
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\nBatch 32: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
