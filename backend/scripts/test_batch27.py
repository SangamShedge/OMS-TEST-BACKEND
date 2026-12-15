"""
Batch 27 checks: Gate Pass — request, 0 / 1 / 2 approval levels, issue,
revoke, cancel, SELF / DESK / NONE exit tracking, overdue + late return,
limits, leave, end-of-day expiry, scope, desk list, export, reports.
The clock is fixed at 10:00 today so the result does not depend on when
it runs.

Run after the settings / urls lines, makemigrations gatepass, migrate,
seed_org_access --update-defaults; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch27.py').read())"
"""
import re
import sys
import traceback
from datetime import date, datetime, time, timedelta
from unittest import mock

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.communications.models import Notification
from app.employees.models import Employee
from app.gatepass.models import GatePass, GatePassSettings
from app.leave.models import LeaveApplication, LeaveType

RESULTS = []
REAL_NOW = timezone.now
TODAY = timezone.localdate()
CLOCK = [timezone.make_aware(datetime.combine(TODAY, time(10, 0)))]


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def at(h, m=0):
    CLOCK[0] = timezone.make_aware(datetime.combine(TODAY, time(h, m)))


def post(c, url, data=None):
    r = c.post("/" + url, data or {}, format="json")
    if r.get("Content-Type", "").startswith("application/vnd.openxmlformats"):
        return r.status_code, {"xlsx": True}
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
        return User.objects.create(username=f"b27_{name}", email=f"b27_{name}@x.test", mobile=f"27000000{n[0]:02d}",
                                   role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name="B27 Org", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B27-{name}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2025, 1, 1), **kw)

    hr = employee("hr", roles["HR Manager"])
    mgr = employee("mgr", roles["Department Manager"], reports_to=hr)
    desk = employee("desk", roles["HR Executive"])
    a = employee("a", reports_to=mgr)
    b = employee("b")

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CA, CB, CM, CH, CD, CO = (client(x) for x in (a.user, b.user, mgr.user, hr.user, desk.user, owner))
    req = lambda **k: {"pass_date": str(TODAY), "reason": "Bank work", **k}   # noqa: E731

    # ---- settings
    s, body = post(CH, "gatepass/settings/")
    d = body.get("data") or {}
    check("settings defaults: 1 level, SELF, same day, 240 min", s == 200 and d.get("approval_levels") == 1
          and d.get("exit_tracking") == "SELF" and d.get("same_day_only") is True
          and d.get("max_minutes_per_pass") == 240, body)
    s, body = post(CA, "gatepass/settings/", {"approval_levels": 2})
    check("employee cannot change settings", s == 403, s)

    # ---- request + validation
    s, body = post(CA, "gatepass/create/", req(out_time="11:00", expected_return_time="12:00"))
    p1 = body.get("data") or {}
    check("request -> PENDING at stage 1 of 1", s == 201 and p1.get("status") == "PENDING"
          and p1["approval"]["current_stage"] == 1 and p1["planned_minutes"] == 60
          and re.match(r"^GP\d{6}$", p1["pass_number"]), body)
    check("reporting manager notified", Notification.objects.filter(recipient=mgr.user, event_code="GATEPASS_REQUESTED",
                                                                    reference_id=p1.get("id")).exists())
    s, body = post(CA, "gatepass/create/", req(out_time="11:30", expected_return_time="12:30"))
    check("overlapping pass refused", s == 400 and "out_time" in body.get("errors", {}), body)
    s, body = post(CA, "gatepass/create/", req(pass_date=str(TODAY + timedelta(days=1)), out_time="11:00",
                                               expected_return_time="12:00"))
    check("tomorrow refused when same_day_only", s == 400 and "pass_date" in body.get("errors", {}), body)
    s, body = post(CA, "gatepass/create/", req(out_time="13:00", expected_return_time="12:00"))
    check("return before out refused", s == 400 and "expected_return_time" in body.get("errors", {}), body)
    s, body = post(CA, "gatepass/create/", req(out_time="13:00", expected_return_time="18:00"))
    check("longer than 240 min refused", s == 400 and "240" in str(body.get("errors")), body)
    s, body = post(CA, "gatepass/create/", req(out_time="08:00", expected_return_time="09:00"))
    check("time already passed refused", s == 400 and "out_time" in body.get("errors", {}), body)
    s, body = post(CA, "gatepass/create/", req(out_time="13:00"))
    check("returning pass needs expected_return_time", s == 400 and "expected_return_time" in body.get("errors", {}), body)

    # ---- review stage 1
    s, body = post(CH, "gatepass/review/", {"gate_pass_id": p1["id"], "approve": True})
    check("stage-2 approver cannot act on stage 1", s == 403, (s, body))
    s, body = post(CM, "gatepass/list/", {"awaiting_me": True})
    check("manager list awaiting_me shows it", s == 200 and [r["id"] for r in body["data"]] == [p1["id"]]
          and body["data"][0]["actions"]["can_review"] is True, body)
    s, body = post(CM, "gatepass/review/", {"gate_pass_id": p1["id"], "approve": True, "note": "ok"})
    check("manager approves -> APPROVED, employee notified", s == 200 and body["data"]["status"] == "APPROVED"
          and Notification.objects.filter(recipient=a.user, event_code="GATEPASS_APPROVED").exists(), body)

    # ---- SELF marking
    s, body = post(CD, "gatepass/desk/mark-out/", {"gate_pass_id": p1["id"]})
    check("desk marking refused in SELF mode", s == 400 and "employee in the app" in body.get("message", ""), body)
    at(11, 5)
    s, body = post(CA, "gatepass/my/mark-out/", {"gate_pass_id": p1["id"], "latitude": "18.52", "longitude": "73.85"})
    check("employee marks out -> OUT", s == 200 and body["data"]["status"] == "OUT"
          and body["data"]["movement"]["out_method"] == "SELF", body)
    at(12, 40)
    s, body = post(CA, "gatepass/my/mark-in/", {"gate_pass_id": p1["id"]})
    check("back 40 min after expected: late 25 (15 grace) -> CLOSED", s == 200 and body["data"]["status"] == "CLOSED"
          and body["data"]["movement"]["late_return_minutes"] == 25, body)
    s, body = post(CA, "gatepass/cancel/", {"gate_pass_id": p1["id"]})
    check("closed pass cannot be cancelled", s == 400, body)

    # ---- two levels + DESK
    at(13, 0)
    post(CH, "gatepass/settings/", {"approval_levels": 2, "exit_tracking": "DESK"})
    s, body = post(CA, "gatepass/create/", req(out_time="14:00", expected_return_time="15:00"))
    p2 = body["data"]
    check("2 levels: stage 1 of 2", p2["approval"]["levels"] == 2 and p2["approval"]["current_stage"] == 1
          and [x["status"] for x in p2["approval"]["stages"]] == ["PENDING", "WAITING"], p2["approval"])
    s, body = post(CM, "gatepass/review/", {"gate_pass_id": p2["id"], "approve": True})
    check("stage 1 approved -> still PENDING at stage 2, HR notified",
          s == 200 and body["data"]["status"] == "PENDING" and body["data"]["approval"]["current_stage"] == 2
          and Notification.objects.filter(recipient=hr.user, event_code="GATEPASS_REQUESTED",
                                          reference_id=p2["id"]).exists(), body)
    s, body = post(CM, "gatepass/review/", {"gate_pass_id": p2["id"], "approve": True})
    check("manager cannot approve stage 2", s == 403, s)
    s, body = post(CH, "gatepass/review/", {"gate_pass_id": p2["id"], "approve": True})
    check("HR approves stage 2 -> APPROVED, both stages shown", s == 200 and body["data"]["status"] == "APPROVED"
          and [x["status"] for x in body["data"]["approval"]["stages"]] == ["APPROVED", "APPROVED"], body)
    s, body = post(CA, "gatepass/my/mark-out/", {"gate_pass_id": p2["id"]})
    check("employee self-marking refused in DESK mode", s == 400, body)
    s, body = post(CD, "gatepass/desk/list/")
    check("desk list: 1 expected", s == 200 and body["counts"]["expected"] == 1 and body["exit_tracking"] == "DESK", body)
    at(14, 2)
    s, body = post(CD, "gatepass/desk/mark-out/", {"gate_pass_id": p2["id"]})
    check("desk marks out, employee notified", s == 200 and body["data"]["status"] == "OUT"
          and Notification.objects.filter(recipient=a.user, event_code="GATEPASS_OUT").exists(), body)
    at(15, 20)
    s, body = post(CD, "gatepass/desk/list/", {"section": "OUT"})
    check("overdue after return time + grace", body["counts"]["overdue"] == 1 and body["data"][0]["overdue"] is True, body)
    s, body = post(CH, "gatepass/list/", {"overdue_only": True})
    check("admin overdue_only filter", [r["id"] for r in body["data"]] == [p2["id"]], body)
    s, body = post(CD, "gatepass/desk/mark-in/", {"gate_pass_id": p2["id"]})
    check("desk marks in: 5 min late", s == 200 and body["data"]["movement"]["late_return_minutes"] == 5, body)

    # ---- reject
    s, body = post(CA, "gatepass/create/", req(out_time="16:00", expected_return_time="16:30"))
    p3 = body["data"]["id"]
    s, body = post(CM, "gatepass/review/", {"gate_pass_id": p3, "approve": False})
    check("reject needs a note", s == 400 and "note" in body.get("errors", {}), body)
    s, body = post(CM, "gatepass/review/", {"gate_pass_id": p3, "approve": False, "note": "Busy day"})
    check("rejected at stage 1, employee notified", s == 200 and body["data"]["status"] == "REJECTED"
          and body["data"]["approval"]["stages"][0]["status"] == "REJECTED"
          and Notification.objects.filter(recipient=a.user, event_code="GATEPASS_REJECTED").exists(), body)

    # ---- issue / revoke / cancel
    s, body = post(CM, "gatepass/issue/", {"employee_id": a.id, "pass_date": str(TODAY), "out_time": "16:00",
                                           "returning": False, "pass_type": "OFFICIAL", "reason": "Courier to client"})
    p4 = body.get("data") or {}
    check("manager issues pass to team member -> APPROVED, issued", s == 201 and p4.get("status") == "APPROVED"
          and p4["approval"]["issued"] is True and p4["issued_by_name"]
          and Notification.objects.filter(recipient=a.user, event_code="GATEPASS_ISSUED").exists(), body)
    s, body = post(CM, "gatepass/issue/", {"employee_id": b.id, "pass_date": str(TODAY), "out_time": "17:00",
                                           "returning": False, "reason": "x"})
    check("issue outside team refused", s == 403, s)
    s, body = post(CM, "gatepass/issue/", {"employee_id": mgr.id, "pass_date": str(TODAY), "out_time": "17:00",
                                           "returning": False, "reason": "x"})
    check("issue to yourself refused", s == 403, s)
    s, body = post(CA, "gatepass/issue/", {"employee_id": b.id, "pass_date": str(TODAY), "out_time": "17:00",
                                           "returning": False, "reason": "x"})
    check("employee cannot issue", s == 403, s)
    s, body = post(CM, "gatepass/revoke/", {"gate_pass_id": p4["id"]})
    check("revoke needs reason", s == 400, body)
    s, body = post(CM, "gatepass/revoke/", {"gate_pass_id": p4["id"], "reason": "Not needed"})
    check("manager revokes approved pass", s == 200 and body["data"]["status"] == "CANCELLED", body)

    # ---- 0 levels + NONE tracking + monthly limit
    post(CH, "gatepass/settings/", {"approval_levels": 0, "exit_tracking": "NONE"})
    s, body = post(CB, "gatepass/create/", req(out_time="16:00", expected_return_time="17:00"))
    p5 = body.get("data") or {}
    check("0 levels: approved on request", s == 201 and p5.get("status") == "APPROVED"
          and p5["approval"]["levels"] == 0, body)
    s, body = post(CB, "gatepass/my/mark-out/", {"gate_pass_id": p5["id"]})
    check("NONE tracking: marking refused", s == 400 and "turned off" in body.get("message", ""), body)
    s, body = post(CB, "gatepass/cancel/", {"gate_pass_id": p5["id"], "reason": "plans changed"})
    check("employee cancels approved pass", s == 200 and body["data"]["status"] == "CANCELLED", body)
    post(CH, "gatepass/settings/", {"max_passes_per_month": 1})
    s, body = post(CB, "gatepass/create/", req(out_time="17:00", expected_return_time="17:30"))
    check("first personal pass of the month ok (cancelled ones not counted)", s == 201, body)
    s, body = post(CB, "gatepass/create/", req(out_time="18:00", expected_return_time="18:30"))
    check("monthly personal limit reached", s == 400 and "Monthly limit" in str(body.get("errors")), body)
    s, body = post(CB, "gatepass/create/", req(out_time="18:00", expected_return_time="18:30", pass_type="OFFICIAL"))
    check("official pass not counted in the limit", s == 201, body)
    s, body = post(CB, "gatepass/my/list/")
    check("my list + rules", s == 200 and body["rules"]["personal_passes_this_month"] == 1
          and body["rules"]["max_passes_per_month"] == 1 and body["pagination"]["total"] == 3, body.get("rules"))

    # ---- leave
    lt = LeaveType.objects.create(organization=org, name="CL", code="CL", annual_allocation=12)
    LeaveApplication.objects.create(organization=org, employee=desk, leave_type=lt, start_date=TODAY, end_date=TODAY,
                                    total_days=1, status="APPROVED")
    s, body = post(CD, "gatepass/create/", req(out_time="16:00", expected_return_time="16:30"))
    check("refused on approved leave day", s == 400 and "leave" in str(body.get("errors")), body)

    # ---- end-of-day expiry
    y = TODAY - timedelta(days=1)
    mk = lambda st, **k: GatePass.objects.create(organization=org, employee=b, pass_number=f"GP-T-{st}-{len(k)}",  # noqa
                                                  pass_date=y, out_time=time(11), expected_return_time=time(12),
                                                  reason="x", status=st, approval_levels=1, **k)
    g_pending, g_appr, g_out = mk("PENDING", current_stage=1), mk("APPROVED"), mk("OUT", actual_out_at=CLOCK[0])
    post(CB, "gatepass/my/list/")
    g_pending.refresh_from_db(); g_appr.refresh_from_db(); g_out.refresh_from_db()
    check("day ended: pending -> EXPIRED, approved (NONE mode) -> CLOSED, out -> CLOSED + return_not_recorded",
          (g_pending.status, g_appr.status, g_out.status, g_out.return_not_recorded)
          == ("EXPIRED", "CLOSED", "CLOSED", True),
          (g_pending.status, g_appr.status, g_out.status, g_out.return_not_recorded))

    # ---- scope, detail, export, reports
    s, body = post(CB, "gatepass/list/")
    check("plain employee admin list = own only", s == 200 and body["scope_applied"] == "self"
          and all(r["employee"]["id"] == b.id for r in body["data"]), body.get("scope_applied"))
    s, body = post(CM, "gatepass/list/")
    check("manager sees team only", s == 200 and {r["employee"]["id"] for r in body["data"]} == {a.id}, body.get("scope_applied"))
    s, body = post(CD, "gatepass/detail/", {"gate_pass_id": p2["id"]})
    acts = [h["action"] for h in body.get("data", {}).get("history", [])]
    check("desk opens detail with history", s == 200 and acts == ["REQUESTED", "APPROVED", "APPROVED", "OUT", "IN"], acts)
    s, body = post(CB, "gatepass/detail/", {"gate_pass_id": p2["id"]})
    check("other employee cannot open it", s == 404, s)
    s, body = post(CH, "gatepass/list/", {"format": "xlsx"})
    check("list export xlsx", s == 200 and body.get("xlsx"), (s, body))
    s, body = post(CO, "reports/list/")
    check("reports list includes Gate passes", any(r["key"] == "gatepass" for r in body["data"]["reports"]), s)
    s, body = post(CH, "reports/gatepass/")
    row = next((r for r in body.get("data", {}).get("rows", []) if r["pass_number"] == p1["pass_number"]), {})
    check("reports/gatepass row: actual out / in, 95 min away, 25 late", s == 200 and row.get("actual_out") == "11:05"
          and row.get("actual_in") == "12:40" and row.get("minutes_away") == 95
          and row.get("late_return_minutes") == 25, row)
    s, body = post(CB, "reports/gatepass/")
    check("reports/gatepass refused without view codes", s == 403, s)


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
    print(f"\nBatch 27: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
