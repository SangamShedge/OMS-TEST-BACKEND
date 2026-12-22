"""
Batch 54 checks: plans, company subscriptions, module lock, overrides, employee limit, trial / read-only,
grace after the renewal date, super admin tools, admin plan page, storage usage per company, daily job.
Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch54.py').read())"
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
TODAY = timezone.localdate()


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
    from app.storage_manager import services as storage
    from app.storage_manager.models import StorageUsageSnapshot
    from app.subscriptions import services as svc
    from app.subscriptions.daily import run_daily
    from app.subscriptions.models import (PlatformSubscriptionSettings, Plan, Subscription, SubscriptionEvent,
                                          SubscriptionOverride)

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]

    def user(name, role=emp_role, su=False):
        n[0] += 1
        return User.objects.create(username=f"b54_{name}_{tag}", email=f"b54_{name}_{tag}@x.test",
                                   mobile=f"54{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(),
                                   last_name="T", is_superuser=su)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    sup = user("su", admin_role, su=True)
    CS = client(sup)

    # ================= 1. platform setup seeds plans + default trial plan
    s, body = post(CS, "accounts/platform/setup/run/", {"confirm": True})
    item = next((i for i in (body.get("data") or {}).get("items", []) if i["key"] == "plans"), None)
    check("platform setup: plans item ok / added", s == 200 and item and item["status"] in ("added", "ok"), body)
    check("plans BASIC / STANDARD / PRO exist; default plan set",
          Plan.objects.filter(code__in=["BASIC", "STANDARD", "PRO"]).count() == 3
          and PlatformSubscriptionSettings.get().default_plan_id is not None)
    s, body = post(CS, "accounts/platform/setup/run/", {"confirm": True})
    item = next((i for i in body["data"]["items"] if i["key"] == "plans"), None)
    check("platform setup second run: nothing new for plans", item and item["status"] == "ok", item)
    basic = Plan.objects.get(code="BASIC")
    standard = Plan.objects.get(code="STANDARD")
    cfg = PlatformSubscriptionSettings.get()
    cfg.new_company_trial, cfg.trial_days, cfg.grace_days = True, 14, 7
    cfg.default_plan = Plan.objects.get(code="PRO")
    cfg.save()

    # ================= 2. new company via API -> trial of the default plan
    s, body = post(CS, "accounts/organization/create/", {"organization_name": f"B54 New {tag}"})
    new_org = Organization.objects.get(organization_name=f"B54 New {tag}")
    sub = Subscription.objects.filter(organization=new_org).first()
    check("new company starts a 14-day trial of the default plan",
          s == 201 and sub and sub.status == "TRIAL" and sub.plan.code == "PRO"
          and sub.trial_ends_on == TODAY + timedelta(days=14)
          and SubscriptionEvent.objects.filter(organization=new_org, event_type="TRIAL_STARTED").exists(), body)

    # ================= company under test (created directly: no plan yet)
    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B54 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, **kw):
        n[0] += 1
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B54-{name}-{tag}", user=u, employment_status="ACTIVE",
                                       joining_date=date(2024, 1, 1), mobile=f"64{dg}{n[0]:05d}"[:10],
                                       personal_email=f"b54e_{name}_{tag}@x.test", **kw)

    e1 = employee("e1")
    e2 = employee("e2")
    CO, CE = client(owner), client(e1.user)

    s, body = post(CO, "recruitment/applicant/list/")
    check("no plan: every module open (companies from before plans)", s == 200, (s, body.get("message")))
    s, body = post(CE, "subscriptions/my-access/")
    check("my-access without a plan: has_plan false, all modules",
          s == 200 and body["data"]["has_plan"] is False and "recruitment" in body["data"]["modules"], body)

    # ================= 3. Basic: module lock
    s, body = post(CS, "subscriptions/su/company/assign-plan/", {"organization_id": org.id, "plan_id": basic.id,
                                                                 "period_end": str(TODAY + timedelta(days=30)),
                                                                 "reason": "Signed Basic"})
    check("SU assigns Basic (ACTIVE, renews in 30 days)", s == 200 and body["data"]["plan"]["code"] == "BASIC"
          and body["data"]["effective_status"] == "ACTIVE", body)
    s, body = post(CO, "recruitment/applicant/list/")
    check("Basic: recruitment refused 403 MODULE_NOT_IN_PLAN with the usual envelope",
          s == 403 and body.get("status") is False and body["data"]["reason"] == "MODULE_NOT_IN_PLAN"
          and body["data"]["module"] == "recruitment" and "not in your plan" in body["message"], body)
    s1, _b = post(CO, "attendance/shifts/list/")
    s2, _b = post(CO, "employees/list/")
    s3, b3 = post(CO, "payroll/arrears/list/")
    check("Basic: attendance + core open, payroll extras refused",
          s1 == 200 and s2 == 200 and s3 == 403 and b3["data"]["module"] == "payroll_extras", (s1, s2, s3))
    s, body = post(CE, "assets/asset/my-assets/")
    check("employee app gets the same lock (assets)", s == 403, s)
    s, body = post(CE, "accounts/my-profile/")
    pa = body["data"].get("plan_access") or {}
    check("my-profile: plan_access with Basic modules", pa.get("plan") == "Basic"
          and sorted(pa.get("modules", [])) == ["attendance", "leave", "payroll"] and pa.get("read_only") is False, pa)
    s, body = post(CS, "recruitment/applicant/list/", {"organization_id": org.id})
    check("super admin is never blocked by a plan", s != 403 or body.get("data", {}).get("reason") is None, body)

    # ================= 4. overrides
    s, body = post(CS, "subscriptions/su/overrides/add/", {"organization_id": org.id, "kind": "MODULE_GRANT",
                                                           "module": "recruitment"})
    check("override without a reason refused", s == 400 and "reason" in body.get("errors", {}), body)
    s, body = post(CS, "subscriptions/su/overrides/add/", {"organization_id": org.id, "kind": "MODULE_GRANT",
                                                           "module": "recruitment", "reason": "Pilot",
                                                           "ends_on": str(TODAY + timedelta(days=10))})
    grant_id = (body.get("data") or {}).get("override", {}).get("id")
    s2, _b = post(CO, "recruitment/applicant/list/")
    check("MODULE_GRANT recruitment (until +10 days) opens it", s == 201 and s2 == 200, body)
    post(CS, "subscriptions/su/overrides/add/", {"organization_id": org.id, "kind": "MODULE_REMOVE",
                                                 "module": "attendance", "reason": "Test"})
    s, _b = post(CO, "attendance/shifts/list/")
    check("MODULE_REMOVE attendance closes it", s == 403, s)
    rm = SubscriptionOverride.objects.get(organization=org, module="attendance", is_active=True)
    s, body = post(CS, "subscriptions/su/overrides/remove/", {"override_id": rm.id, "reason": "Done"})
    s2, _b = post(CO, "attendance/shifts/list/")
    check("removing the override restores the plan", s == 200 and s2 == 200, body)
    SubscriptionOverride.objects.filter(id=grant_id).update(ends_on=TODAY - timedelta(days=1))
    s, _b = post(CO, "recruitment/applicant/list/")
    check("an override past its end date no longer applies", s == 403, s)
    s, body = post(CS, "subscriptions/su/overrides/add/", {"organization_id": org.id, "kind": "MODULE_GRANT",
                                                           "module": "recruitment", "reason": "x",
                                                           "ends_on": str(TODAY - timedelta(days=1))})
    check("override end date in the past refused", s == 400, body)
    post(CS, "subscriptions/su/overrides/add/", {"organization_id": org.id, "kind": "PRICE", "value": "999",
                                                 "reason": "Discount"})

    # ================= 5. employee limit
    active = Employee.objects.filter(organization=org, is_active=True).count()
    s, body = post(CS, "subscriptions/su/overrides/add/", {"organization_id": org.id, "kind": "EMPLOYEE_LIMIT",
                                                           "value": str(active), "reason": "Cap test"})
    s, body = post(CO, "employees/create/", {"first_name": "New", "last_name": "One", "mobile": f"74{dg}00001",
                                             "joining_date": str(TODAY)})
    check("employee limit reached: create refused 403 EMPLOYEE_LIMIT",
          s == 403 and body["data"]["reason"] == "EMPLOYEE_LIMIT" and "limit" in body["message"].lower(), body)
    Employee.objects.filter(id=e2.id).update(is_active=False, employment_status="RESIGNED")
    post(CS, "subscriptions/su/overrides/add/", {"organization_id": org.id, "kind": "EMPLOYEE_LIMIT",
                                                 "value": str(active - 1), "reason": "Cap test 2"})
    s, body = post(CO, "employees/reactivate/", {"employee_id": e2.id})
    check("employee limit: reactivate refused too", s == 403 and body["data"]["reason"] == "EMPLOYEE_LIMIT", body)
    s, body = post(CS, "subscriptions/su/overrides/add/", {"organization_id": org.id, "kind": "EMPLOYEE_LIMIT",
                                                           "value": "UNLIMITED", "reason": "Lifted"})
    s, body = post(CO, "employees/reactivate/", {"employee_id": e2.id})
    check("UNLIMITED override: reactivate works", s == 200, body)
    check("only one EMPLOYEE_LIMIT override in force (newer replaces older)",
          SubscriptionOverride.objects.filter(organization=org, kind="EMPLOYEE_LIMIT", is_active=True).count() == 1)

    # ================= 6. admin plan page
    s, body = post(CO, "subscriptions/my-plan/")
    d = body.get("data") or {}
    srcs = {m["code"]: m["source"] for m in d.get("modules", [])}
    check("my-plan: Basic, modules with source, employees vs limit, price override hidden",
          s == 200 and d["plan"]["code"] == "BASIC" and srcs["attendance"] == "PLAN"
          and srcs["recruitment"] == "NOT_IN_PLAN" and d["employees"]["limit"] is None
          and all(o["kind"] != "PRICE" for o in d["overrides"]) and "custom_price" not in d, d)
    s, body = post(CO, "subscriptions/plans/compare/")
    check("compare: current plan marked", s == 200 and any(p["is_current"] and p["code"] == "BASIC"
                                                           for p in body["data"]["plans"]), body)
    s, body = post(CO, "subscriptions/history/")
    check("history: visible events only (no price)", s == 200 and body["data"]
          and not any("price" in e["message"].lower() for e in body["data"]), body)
    s, body = post(CO, "subscriptions/request-change/", {"plan_id": standard.id, "note": "Need assets"})
    check("request-change: recorded for the platform team", s == 201 and SubscriptionEvent.objects.filter(
        organization=org, event_type="CHANGE_REQUESTED").exists(), body)
    s, body = post(CE, "subscriptions/my-plan/")
    check("plain employee cannot open the plan page", s == 403, s)

    # ================= 7. storage per company
    emp_doc_key = f"employees/profile/b54_{tag}.jpg"
    Employee.objects.filter(id=e1.id).update(profile_photo=emp_doc_key)

    def fake_list(prefix=""):
        yield emp_doc_key, 900 * 1048576, timezone.now()

    snap = StorageUsageSnapshot.objects.create(status="RUNNING")
    with mock.patch.object(storage, "list_objects", side_effect=fake_list):
        storage.take_snapshot(snap)
    row = next((r for r in snap.by_organization if r.get("organization_id") == org.id), {})
    check("storage scan: per company by type + largest file with its record",
          snap.status == "DONE" and row.get("categories", [{}])[0].get("category") == "EMPLOYEE_FILES"
          and row.get("largest", [{}])[0].get("record_type") == "Employee"
          and row["largest"][0]["record_id"] == e1.id, row)
    post(CS, "subscriptions/su/overrides/add/", {"organization_id": org.id, "kind": "STORAGE_QUOTA",
                                                 "value": "1000", "reason": "Quota test"})
    s, body = post(CO, "subscriptions/storage/summary/")
    check("storage summary: 900 MB of 1000 MB -> WARNING",
          s == 200 and body["data"]["quota_mb"] == 1000 and body["data"]["level"] == "WARNING", body)
    s1, b1 = post(CO, "subscriptions/storage/breakdown/")
    s2, b2 = post(CO, "subscriptions/storage/largest-files/")
    s3, b3 = post(CO, "subscriptions/storage/history/")
    check("storage breakdown / largest files / history",
          s1 == 200 and b1["data"]["categories"][0]["mb"] == 900.0 and s2 == 200
          and b2["data"]["files"][0]["name"] == f"b54_{tag}.jpg" and s3 == 200 and b3["data"], (b1, b2, b3))

    # ================= 8. renewal date passed: grace, then read-only
    sub = Subscription.objects.get(organization=org)
    sub.current_period_end = TODAY - timedelta(days=3)
    sub.save()
    s, body = post(CO, "subscriptions/my-access/")
    s2, _b = post(CO, "employees/update/", {"employee_id": e1.id, "first_name": "Eone"})
    check("3 days after renewal date: PAST_DUE in grace, changes still allowed",
          body["data"]["status"] == "PAST_DUE" and body["data"]["read_only"] is False and s2 == 200, body)
    sub.current_period_end = TODAY - timedelta(days=8)
    sub.save()
    s, body = post(CO, "employees/update/", {"employee_id": e1.id, "first_name": "Etwo"})
    check("after grace: read-only, changes refused 403 READ_ONLY",
          s == 403 and body["data"]["reason"] == "READ_ONLY" and "read-only" in body["message"], body)
    s1, _b = post(CO, "employees/list/")
    s2, _b = post(CO, "subscriptions/my-plan/")
    s3, _b = post(CE, "payroll/my/payslips/")
    check("read-only: lists, plan page and my payslips still open", (s1, s2, s3) == (200, 200, 200), (s1, s2, s3))

    # ================= 9. trial ended -> read-only; extend trial reopens
    s, body = post(CS, "subscriptions/su/company/assign-plan/", {"organization_id": org.id, "plan_id": basic.id,
                                                                 "status": "TRIAL", "trial_days": 5})
    Subscription.objects.filter(organization=org).update(trial_ends_on=TODAY - timedelta(days=1))
    s, body = post(CO, "employees/update/", {"employee_id": e1.id, "first_name": "Ethree"})
    check("trial ended: read-only with the trial wording", s == 403 and "trial has ended" in body["message"], body)
    s, body = post(CS, "subscriptions/su/company/extend-trial/", {"organization_id": org.id, "days": 7,
                                                                  "reason": "More time"})
    s2, _b = post(CO, "employees/update/", {"employee_id": e1.id, "first_name": "Efour"})
    check("extend trial by 7 days reopens changes", s == 200 and body["data"]["trial_days_left"] == 7 and s2 == 200,
          body)

    # ================= 10. daily job
    Subscription.objects.filter(organization=org).update(trial_ends_on=TODAY + timedelta(days=2))
    with mock.patch("app.communications.notification_service.notify"):
        out1 = run_daily()
        out2 = run_daily()
    check("daily: trial reminder sent once", out1["reminders"] >= 1 and SubscriptionEvent.objects.filter(
        organization=org, event_type="TRIAL_REMINDER").count() == 1, (out1, out2))
    Subscription.objects.filter(organization=org).update(trial_ends_on=TODAY - timedelta(days=1))
    with mock.patch("app.communications.notification_service.notify"):
        run_daily()
    check("daily: ended trial stored as EXPIRED", Subscription.objects.get(organization=org).status == "EXPIRED")
    s, body = post(CS, "subscriptions/su/company/set-status/", {"organization_id": org.id, "status": "ACTIVE",
                                                                "period_end": str(TODAY + timedelta(days=30)),
                                                                "reason": "Paid by bank transfer"})
    check("SU set-status ACTIVE (paid offline) ends read-only",
          s == 200 and body["data"]["effective_status"] == "ACTIVE" and body["data"]["read_only"] is False, body)

    # ================= 11. super admin tools
    s, body = post(CS, "subscriptions/su/plans/save/", {"code": f"T{tag}".upper(), "name": "Test plan",
                                                        "modules": ["attendance", "nope"]})
    check("plan save: unknown module refused", s == 400 and "modules" in body.get("errors", {}), body)
    s, body = post(CS, "subscriptions/su/plans/save/", {"code": f"T{tag}", "name": "Test plan",
                                                        "modules": ["leave", "attendance"], "employee_limit": 10,
                                                        "price_per_employee": "49.5"})
    pid = (body.get("data") or {}).get("id")
    check("plan created; modules kept in catalogue order",
          s == 201 and [m["code"] for m in body["data"]["modules"]] == ["attendance", "leave"]
          and body["data"]["price_per_employee"] == "49.50", body)
    s, body = post(CS, "subscriptions/su/plans/set-active/", {"plan_id": cfg.default_plan_id, "is_active": False})
    check("cannot switch off the default trial plan", s == 400, body)
    s, body = post(CS, "subscriptions/su/plans/set-active/", {"plan_id": pid, "is_active": False})
    s2, b2 = post(CS, "subscriptions/su/company/assign-plan/", {"organization_id": org.id, "plan_id": pid})
    check("switched-off plan cannot be assigned", s == 200 and s2 == 400, b2)
    s, body = post(CS, "subscriptions/su/companies/list/", {"search": f"B54 {tag}"})
    row = next((r for r in body.get("data") or [] if r["organization_id"] == org.id), None)
    check("companies list: plan, status, employees, storage",
          s == 200 and row and row["plan"]["code"] == "BASIC" and row["status"] == "ACTIVE"
          and row["storage_mb"] == 900.0, row)
    s, body = post(CS, "subscriptions/su/company/detail/", {"organization_id": org.id})
    d = body.get("data") or {}
    check("company detail: overrides (also removed), full history, custom price",
          s == 200 and len(d.get("all_overrides", [])) >= 6 and len(d.get("history", [])) >= 8
          and d.get("custom_price") == "999.00", (len(d.get("all_overrides", [])), len(d.get("history", []))))
    s, body = post(CS, "subscriptions/su/dashboard/")
    check("dashboard: counts by status and plan", s == 200 and body["data"]["by_status"].get("ACTIVE", 0) >= 1
          and body["data"]["by_plan"].get("Basic", 0) >= 1, body.get("data", {}).get("by_status"))
    s, body = post(CS, "subscriptions/su/settings/", {"trial_days": 0})
    check("settings: trial_days 0 refused", s == 400, body)
    s, body = post(CO, "subscriptions/su/plans/list/")
    check("company owner cannot use super admin plan tools", s == 403, s)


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
print(f"\nBatch 54: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
