"""
Batch 42 checks: backdated leave (per leave type backdate_days, never into a finalised payroll period,
approval refused after payroll is finalised, HR applies on behalf), resignation withdrawn by the employee
notifies the approvers, location master update APIs (rename / code / move / re-activate, duplicates
refused, super admin only, include_inactive). Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch42.py').read())"
"""
import sys
import traceback
from datetime import date, timedelta
from unittest import mock
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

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
    from app.attendance.models import AttendanceRecord
    from app.communications.models import Notification
    from app.leave.models import LeaveApplication
    from app.location_master.models import DistrictMaster, PincodeOffice, StateMaster, TalukaMaster
    from app.payroll.models import PayrollRecord, PayrollRun

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role, **kw):
        n[0] += 1
        return User.objects.create(username=f"b42_{name}_{tag}", email=f"b42_{name}_{tag}@x.test",
                                   mobile=f"42{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title(), **kw)

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B42 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B42-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2024, 1, 1))

    hr = employee("hr", roles["HR Manager"])
    a = employee("a")
    b = employee("b")
    su = user("su", admin_role, is_superuser=True)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CO, CH, CA, CB, CS = (client(x) for x in (owner, hr.user, a.user, b.user, su))
    today = timezone.localdate()

    def day(back):
        d = today - timedelta(days=back)
        return d if d.year == today.year else None

    # ================= leave types
    s, body = post(CO, "leave/types/create/", {"name": "Sick", "code": f"SL{tag[:3]}", "annual_allocation": "12",
                                               "backdate_days": 999})
    check("backdate_days above 365 refused", s == 400, body)
    s, body = post(CO, "leave/types/create/", {"name": "Sick", "code": f"SL{tag[:3]}", "annual_allocation": "12",
                                               "backdate_days": 7})
    sick = body.get("data") or {}
    s2, body2 = post(CO, "leave/types/create/", {"name": "Casual", "code": f"CL{tag[:3]}", "annual_allocation": "12"})
    casual = body2.get("data") or {}
    check("leave types: backdate_days saved (7) and defaults to 0", s == 201 and sick.get("backdate_days") == 7
          and casual.get("backdate_days") == 0, (body, body2))
    s, body = post(CA, "leave/types/list/")
    check("types/list shows backdate_days to employees", s == 200
          and any(t.get("backdate_days") == 7 for t in (body.get("data") or [])), body)

    def apply(c, lt, start, end=None, url="leave/applications/create/", **extra):
        return post(c, url, {"leave_type_id": lt["id"], "start_date": str(start), "end_date": str(end or start),
                             "reason": "unwell", **extra})

    if day(12) is None:
        print("NOTE: early January, past-date checks need dates in the same year; most leave checks skipped.")
    else:
        # ================= employee backdating
        s, body = apply(CA, casual, day(1))
        check("casual (0 days back): yesterday refused, as before", s == 400 and "past dates" in body.get("message", ""), body)
        s, body = apply(CA, sick, day(10))
        check("sick (7 days back): 10 days ago refused with the earliest date", s == 400
              and "at most 7 day(s) back" in body.get("message", ""), body)
        AttendanceRecord.objects.create(organization=org, employee=a, work_date=day(3), status="ABSENT")
        s, body = apply(CA, sick, day(3))
        app3 = body.get("data") or {}
        check("sick: 3 days ago accepted (pending)", s == 201 and app3.get("status") == "PENDING", body)
        s, body = post(CH, "leave/applications/review/", {"application_id": app3.get("id"), "decision": "APPROVED"})
        rec = AttendanceRecord.objects.filter(employee=a, work_date=day(3)).first()
        check("approving a backdated leave turns that absent day into ON_LEAVE", s == 200 and rec.status == "ON_LEAVE",
              (s, body, rec and rec.status))

        # ================= finalised payroll guards
        run_ = PayrollRun.objects.create(organization=org, period_start=day(6), period_end=day(5), status="FINALIZED")
        PayrollRecord.objects.create(payroll_run=run_, organization=org, employee=a, generation_status="GENERATED")
        s, body = apply(CA, sick, day(6), day(4))
        check("employee: dates inside a finalised payroll refused", s == 400 and "finalised" in body.get("message", ""), body)
        s, body = apply(CB, sick, day(6))
        check("another employee not in that payroll run can still apply", s == 201, body)
        s, body = apply(CA, sick, day(2))
        pend = body.get("data") or {}
        run2 = PayrollRun.objects.create(organization=org, period_start=day(2), period_end=day(2), status="FINALIZED")
        PayrollRecord.objects.create(payroll_run=run2, organization=org, employee=a, generation_status="GENERATED")
        s, body = post(CH, "leave/applications/review/", {"application_id": pend.get("id"), "decision": "APPROVED"})
        check("approval refused once that payroll is finalised (balance untouched)", s == 400
              and "finalised" in body.get("message", "")
              and LeaveApplication.objects.get(id=pend["id"]).status == "PENDING", body)
        s, body = post(CH, "leave/applications/review/", {"application_id": pend.get("id"), "decision": "REJECTED"})
        check("it can still be rejected", s == 200, body)

        # ================= HR applies on behalf
        s, body = apply(CA, casual, day(12), url="leave/applications/create-for/", employee_id=b.id)
        check("employee cannot use create-for", s == 403, s)
        s, body = apply(CH, casual, day(12), url="leave/applications/create-for/", employee_id=hr.id)
        check("HR create-for for themself refused", s == 403, body)
        Notification.objects.filter(recipient=b.user).delete()
        s, body = apply(CH, casual, day(12), url="leave/applications/create-for/", employee_id=b.id)
        ob = body.get("data") or {}
        check("HR applies 12 days back for an employee (casual = 0 days for employees)", s == 201
              and ob.get("status") == "PENDING", body)
        check("employee is told 'Leave applied for you'",
              Notification.objects.filter(recipient=b.user, event_code="LEAVE_APPLIED_ON_BEHALF").exists())
        s, body = apply(CH, casual, day(5), url="leave/applications/create-for/", employee_id=a.id)
        check("HR on behalf: still not into a finalised payroll", s == 400 and "finalised" in body.get("message", ""), body)
        s, body = apply(CH, casual, day(12), url="leave/applications/create-for/", employee_id=b.id)
        check("overlap still refused on behalf", s == 400, body)

    # ================= resignation withdrawn by the employee
    s, body = post(CA, "exits/my/resign/", {"last_working_day": str(today + timedelta(days=60)), "reason": "x"})
    ex_id = (body.get("data") or {}).get("id")
    Notification.objects.filter(event_code="EXIT_WITHDRAWN_BY_EMPLOYEE").delete()
    s, body = post(CA, "exits/my/withdraw/", {"exit_id": ex_id, "note": "Staying after all"})
    got = Notification.objects.filter(event_code="EXIT_WITHDRAWN_BY_EMPLOYEE", reference_id=ex_id)
    check("withdrawn: the approvers (HR) are told, with the note; not the employee", s == 200
          and got.filter(recipient=hr.user).exists() and not got.filter(recipient=a.user).exists()
          and "Staying after all" in got.first().body, (s, body, list(got.values_list("recipient__username", flat=True))))

    # ================= location master update
    st1 = StateMaster.objects.create(state_name=f"Alphaland {tag}", state_code=f"Q{tag[:3].upper()}")
    st2 = StateMaster.objects.create(state_name=f"Betaland {tag}", state_code=f"R{tag[:3].upper()}")
    d1 = DistrictMaster.objects.create(state=st1, district_name="North Side")
    d2 = DistrictMaster.objects.create(state=st1, district_name="South Side")
    t1 = TalukaMaster.objects.create(state=st1, district=d1, taluka_name="Riverbank")
    TalukaMaster.objects.create(state=st1, district=d2, taluka_name="Riverbank")
    t3 = TalukaMaster.objects.create(state=st1, district=d1, taluka_name="Hilltop")
    po = PincodeOffice.objects.create(pincode="961001", office_name="Hill B.O", locality="Hill", state=st1,
                                      district=d1, taluka=t3)

    s, body = post(CO, "location_master/states/update/", {"state_id": st1.id, "state_name": "x"})
    check("update: super admin only", s == 403, s)
    s, body = post(CS, "location_master/states/update/", {"state_id": st1.id, "state_name": f"  betaLAND   {tag} "})
    check("state rename to another state's name (any case / spacing) refused", s == 400 and "state_name" in body["errors"], body)
    s, body = post(CS, "location_master/states/update/", {"state_id": st1.id, "state_code": st2.state_code.lower()})
    check("state code used by another state refused", s == 400 and "state_code" in body["errors"], body)
    s, body = post(CS, "location_master/states/update/", {"state_id": st1.id, "state_name": f"Alpha Land {tag}"})
    check("state renamed", s == 200 and body["data"]["state_name"] == f"Alpha Land {tag}"
          and body["data"]["is_active"] is True, body)
    s, body = post(CS, "location_master/states/update/", {"state_id": st1.id})
    check("nothing to change -> 400", s == 400, body)

    s, body = post(CS, "location_master/districts/update/", {"district_id": d1.id, "district_name": "south  side"})
    check("district duplicate in the same state refused", s == 400 and "district_name" in body["errors"], body)
    post(CS, "location_master/states/deactivate/", {"state_id": st2.id})
    d3 = DistrictMaster.objects.create(state=st2, district_name="Far", is_active=False)
    s, body = post(CS, "location_master/districts/update/", {"district_id": d3.id, "is_active": True})
    check("cannot re-activate a district of an inactive state", s == 400 and "is_active" in body["errors"], body)
    s, body = post(CS, "location_master/states/list/", {"include_inactive": True, "search": "Betaland"})
    check("include_inactive (super admin) lists deactivated states with is_active false", s == 200
          and body["data"] and body["data"][0]["is_active"] is False, body)
    s, body = post(CA, "location_master/states/list/", {"include_inactive": True, "search": "Betaland"})
    check("include_inactive ignored for others (active rows only)", s == 200 and body["data"] == [], body)
    s, body = post(CS, "location_master/states/update/", {"state_id": st2.id, "is_active": True})
    check("state re-activated", s == 200 and StateMaster.objects.get(id=st2.id).is_active, body)

    s, body = post(CS, "location_master/talukas/update/", {"taluka_id": t1.id, "district_id": d2.id})
    check("taluka move into a district that already has it refused", s == 400 and "taluka_name" in body["errors"], body)
    s, body = post(CS, "location_master/talukas/update/", {"taluka_id": t3.id, "district_id": d2.id,
                                                           "taluka_name": "Hill Top"})
    po.refresh_from_db()
    check("taluka renamed + moved; its pincode offices follow the new district",
          s == 200 and body["data"]["district_id"] == d2.id and body["data"]["taluka_name"] == "Hill Top"
          and body["post_offices_moved"] == 1 and po.district_id == d2.id, body)
    s, body = post(CS, "location_master/talukas/update/", {"taluka_id": t3.id, "is_active": "yes"})
    check("is_active must be true / false", s == 400, body)


def main():
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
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
        oc.stop()
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\nBatch 42: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
