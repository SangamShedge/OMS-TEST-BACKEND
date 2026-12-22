"""
Batch 58b checks: modules switched off for the whole platform (default: social media), and the social media
app on the company model (organization, perm social.manage, audit, no page tokens in answers, Meta connect
carries the company, old rows backfilled). Meta is never called (mocked). Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch58b.py', encoding='utf-8').read())"
"""
import io
import sys
import traceback
from unittest import mock
from uuid import uuid4

from django.core import signing
from django.core.management import call_command
from django.db import transaction
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Permission, Role, User
from app.accounts.services import seed_organization_defaults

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
    from app.audit.models import ActivityLog
    from app.social_media.models import SocialAccount, SocialPost
    from app.social_media.services.authentication import META_OAUTH_STATE_SALT
    from app.subscriptions.models import Plan, PlatformSubscriptionSettings
    from app.subscriptions.services import assign_plan, seed_default_plans

    seed_default_plans()
    from app.accounts.permission_catalog import PERMISSIONS
    for code, group, label in PERMISSIONS:                  # the catalog sync (platform setup does the same)
        Permission.objects.get_or_create(code=code, defaults={"group": group, "label": label})

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]

    def user(name, role=emp_role, **kw):
        n[0] += 1
        return User.objects.create(username=f"b58b_{name}_{tag}", email=f"b58b_{name}_{tag}@x.test",
                                   mobile=f"59{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(), **kw)

    def company(label):
        o = user(f"owner{label}", admin_role)
        org = Organization.objects.create(organization_name=f"B58b {label} {tag}", owner=o)
        OrganizationMembership.objects.create(organization=org, user=o, is_active=True)
        seed_organization_defaults(org)
        return org, o

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    org, owner = company("A")
    org_b, owner_b = company("B")
    emp = user("emp")
    OrganizationMembership.objects.create(organization=org, user=emp, is_active=True)
    marketer = user("mkt")
    OrganizationMembership.objects.create(organization=org, user=marketer, is_active=True)
    from app.employees.models import Employee
    role = AccessRole.objects.create(organization=org, name=f"Marketing {tag}")
    role.permissions.add(Permission.objects.get(code="social.manage"))
    Employee.objects.create(organization=org, first_name="Mkt", last_name="T", employee_code=f"B58B-M-{tag}",
                            user=marketer, access_role=role, employment_status="ACTIVE", mobile=f"69{dg}00001")
    CO, CB, CE, CM = client(owner), client(owner_b), client(emp), client(marketer)
    su = user("su", admin_role, is_superuser=True)
    CS = client(su)

    # ================= 1. platform module switch (default: social media off)
    cfg = PlatformSubscriptionSettings.get()
    cfg.disabled_modules = ["social_media"]
    cfg.save()
    s, body = post(CS, "subscriptions/su/settings/")
    mods = {m["code"]: m["available"] for m in body["data"]["modules"]}
    check("SU settings: disabled_modules = social_media, catalogue marks it unavailable",
          s == 200 and body["data"]["disabled_modules"] == ["social_media"] and mods["social_media"] is False
          and mods["payroll"] is True, body["data"].get("disabled_modules"))
    check("new settings rows default to social media off",
          PlatformSubscriptionSettings._meta.get_field("disabled_modules").default() == ["social_media"])
    s, body = post(CO, "social_media/posts/list/")
    check("company without a plan (unlimited): social media 403 MODULE_NOT_AVAILABLE",
          s == 403 and body["data"]["reason"] == "MODULE_NOT_AVAILABLE", body)
    s, body = post(CO, "subscriptions/my-access/")
    check("my-access: social media not listed", s == 200 and "social_media" not in body["data"]["modules"],
          body.get("data", {}).get("modules"))
    s, body = post(APIClient(), "subscriptions/public/plans/")
    pro = next((p for p in body["data"]["plans"] if p["code"] == "PRO"), {})
    check("pricing page: no social media in the catalogue or in Pro",
          "social_media" not in [m["code"] for m in body["data"]["modules"]]
          and "social_media" not in pro.get("module_codes", []) and pro.get("module_codes"), pro.get("module_codes"))
    s, body = post(CS, "subscriptions/su/modules/")
    check("SU module list keeps every module with an 'available' flag",
          any(m["code"] == "social_media" and m["available"] is False for m in body["data"]["modules"]), body)
    s, body = post(CS, "subscriptions/su/overrides/add/", {"organization_id": org.id, "kind": "MODULE_GRANT",
                                                           "module": "social_media", "reason": "try"})
    check("granting a switched-off module to one company is refused", s == 400 and "module" in body.get("errors", {}),
          body)
    s, body = post(CS, "subscriptions/su/settings/", {"disabled_modules": ["nope"]})
    check("unknown module code refused", s == 400 and "disabled_modules" in body.get("errors", {}), body)
    pro_plan = Plan.objects.get(code="PRO")
    assign_plan(org_b, pro_plan, su, status="ACTIVE")
    s, body = post(CB, "social_media/posts/list/")
    check("company on Pro (plan lists social media): still 403 while switched off",
          s == 403 and body["data"]["reason"] == "MODULE_NOT_AVAILABLE", body)
    s, body = post(CS, "social_media/posts/list/")
    check("super admin is not blocked by the switch", s != 403 or body.get("data", {}).get("reason") != "MODULE_NOT_AVAILABLE",
          (s, body))

    # ================= 2. switch it on
    s, body = post(CS, "subscriptions/su/settings/", {"disabled_modules": []})
    check("SU switches social media on", s == 200 and body["data"]["disabled_modules"] == [], body.get("data"))
    s, body = post(CO, "social_media/posts/list/")
    check("owner (unlimited company) can use it now", s == 200, body)
    s, body = post(CE, "social_media/posts/list/")
    check("employee without social.manage: 403", s == 403, s)
    s, body = post(CM, "social_media/posts/list/")
    check("access role with social.manage: allowed", s == 200, body)
    basic = Plan.objects.get(code="BASIC")
    assign_plan(org_b, basic, su, status="ACTIVE")
    s, body = post(CB, "social_media/posts/list/")
    check("company on Basic: MODULE_NOT_IN_PLAN as before", s == 403 and body["data"]["reason"] == "MODULE_NOT_IN_PLAN",
          body)
    assign_plan(org_b, pro_plan, su, status="ACTIVE")

    # ================= 3. company scoping, audit
    s, body = post(CM, "social_media/posts/create/", {"caption": f"Hello {tag}"})
    pid = (body.get("data") or {}).get("id")
    p = SocialPost.objects.filter(id=pid).first()
    check("post created for the company (by the marketer)", s == 201 and p and p.organization_id == org.id, body)
    s, body = post(CO, "social_media/posts/detail/", {"post_id": pid})
    check("the owner sees the marketer's post (company-wide, not per user)", s == 200 and body["data"]["id"] == pid,
          body)
    s, body = post(CB, "social_media/posts/detail/", {"post_id": pid})
    check("another company cannot see it (404)", s == 404, s)
    legacy = SocialPost.objects.create(caption="old", status="DRAFT", created_by=owner)
    s, body = post(CO, "social_media/posts/list/")
    ids = [r["id"] for r in body["data"]["results"]]
    check("rows from before (no company) still visible to their creator", pid in ids and legacy.id in ids, ids)
    s, body = post(CM, "social_media/posts/list/")
    check("...but not to other users until backfilled", legacy.id not in [r["id"] for r in body["data"]["results"]],
          body)
    check("audit entry for the new post", ActivityLog.objects.filter(organization=org, module="SOCIAL_MEDIA",
                                                                     object_id=str(pid)).exists()
          or ActivityLog.objects.filter(organization=org, module="SOCIAL_MEDIA").exists())

    # ================= 4. accounts: no token in answers
    acc = SocialAccount.objects.create(organization=org, platform="FACEBOOK", account_name="Page A",
                                       account_id=f"pg{tag}", access_token="SECRET-PAGE-TOKEN", created_by=owner)
    s, body = post(CM, "social_media/accounts/list/")
    row = next((a for a in body.get("data", []) if a["id"] == acc.id), {})
    check("accounts list: company's account shown, access_token never sent",
          s == 200 and row and "access_token" not in row and "SECRET" not in str(body), row)
    s, body = post(CB, "social_media/accounts/deactivate/", {"account_id": acc.id})
    check("another company cannot deactivate it", s == 404, s)
    s, body = post(CM, "social_media/accounts/deactivate/", {"account_id": acc.id})
    acc.refresh_from_db()
    check("marketer deactivates it (audited)", s == 200 and acc.is_active is False
          and ActivityLog.objects.filter(organization=org, module="SOCIAL_MEDIA", action="UPDATE").exists(), body)

    # ================= 5. Meta connect carries the company
    with mock.patch("app.social_media.views.get_meta_login_url", side_effect=lambda state: f"https://meta.test/?state={state}"):
        r = CM.get("/social_media/meta/connect/")
    url = r.json()["data"]["authorization_url"]
    state = url.split("state=", 1)[1]
    payload = signing.loads(state, salt=META_OAUTH_STATE_SALT)
    check("connect URL state = user + company", payload == {"u": marketer.id, "o": org.id}, payload)
    seen = {}

    def fake_connect(user, code, organization=None):
        seen["org"] = organization
        a = SocialAccount.objects.create(organization=organization, platform="INSTAGRAM", account_name="IG",
                                         account_id=f"ig{tag}", access_token="T", created_by=user)
        return {"accounts": [a], "pages_found": 1, "expires_in": 100}
    with mock.patch("app.social_media.views.connect_meta_account", side_effect=fake_connect):
        r = APIClient().get(f"/social_media/meta/callback/?code=abc&state={state}")
    check("callback (no token, signed state): accounts saved for that company",
          r.status_code == 200 and seen.get("org") == org
          and SocialAccount.objects.filter(account_id=f"ig{tag}", organization=org).exists(), r.status_code)
    bad_state = signing.dumps({"u": emp.id, "o": org.id}, salt=META_OAUTH_STATE_SALT)
    seen.clear()
    with mock.patch("app.social_media.views.connect_meta_account", side_effect=fake_connect):
        r = APIClient().get(f"/social_media/meta/callback/?code=abc&state={bad_state}")
    check("callback for a user without social.manage: nothing connected", "org" not in seen, seen)

    # ================= 6. backfill command
    out = io.StringIO()
    call_command("social_set_organization", stdout=out)
    legacy.refresh_from_db()
    check("social_set_organization gives old rows their company", legacy.organization_id == org.id, out.getvalue())
    s, body = post(CM, "social_media/posts/list/")
    check("after the backfill the whole company sees it", legacy.id in [r["id"] for r in body["data"]["results"]],
          body)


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
print(f"\nBatch 58b: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
