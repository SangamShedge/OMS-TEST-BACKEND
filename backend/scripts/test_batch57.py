"""
Batch 57 checks: company / platform security settings, lockout, 2-step sign-in (required / optional / forced /
super admin), trusted devices, password rules and expiry, idle sign-out, device limit, PAN / bank encryption,
sign-up modes (CLOSED / REQUEST leads / OPEN), approve / reject / link leads, "waiting for the first payment" start.
Emails are not sent (rolled back). Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch57.py').read())"
"""
import sys
import traceback
from datetime import date, timedelta
from unittest import mock
from uuid import uuid4

from django.db import connection, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

RESULTS = []
TODAY = timezone.localdate()
PWD = "Good#Pass2026x"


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
    from app.accounts import security
    from app.accounts.models import (CompanySecuritySettings, PlatformSecuritySettings, TrustedDevice,
                                     UserSecurity)
    from app.accounts.views import LoginRateThrottle
    from app.subscriptions import leads, signup
    from app.subscriptions.models import DemoRequest, PlatformSubscriptionSettings, Plan, Subscription
    from app.subscriptions.services import seed_default_plans
    from app.subscriptions.views import SignupThrottle
    from common import fields

    seed_default_plans()
    patches = [mock.patch.object(LoginRateThrottle, "allow_request", return_value=True),
               mock.patch.object(SignupThrottle, "allow_request", return_value=True)]
    for p in patches:
        p.start()
    plat = PlatformSecuritySettings.get()
    plat.superadmin_2fa, plat.force_admin_2fa = False, False
    plat.save()
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]

    def user(name, role=emp_role, su=False):
        n[0] += 1
        u = User.objects.create(username=f"b57_{name}_{tag}", email=f"b57_{name}_{tag}@x.test",
                                mobile=f"57{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(), last_name="T",
                                is_superuser=su)
        u.set_password(PWD)
        u.save()
        return u

    anon = APIClient()

    def login(u, pwd=PWD, **extra):
        return post(anon, "accounts/login/", {"username": u.username, "password": pwd, **extra})

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B57 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    emp_user = user("emp")
    OrganizationMembership.objects.create(organization=org, user=emp_user, is_active=True)
    emp = Employee.objects.create(organization=org, first_name="Emp", last_name="T", employee_code=f"B57-E-{tag}",
                                  user=emp_user, employment_status="ACTIVE", joining_date=date(2024, 1, 1),
                                  mobile=f"67{dg}00001")
    sup = user("su", admin_role, su=True)
    CO, CE, CS = APIClient(), APIClient(), APIClient()
    CO.force_authenticate(owner)
    CE.force_authenticate(emp_user)
    CS.force_authenticate(sup)

    # ================= 1. defaults and settings
    s, body = login(emp_user)
    check("default: employee signs in directly (no code), password_change_required false",
          s == 200 and body["data"].get("access") and body["data"]["password_change_required"] is False, body)
    s, body = post(CE, "accounts/security/settings/", {"lockout_attempts": 3})
    check("employee cannot change security settings", s == 403, s)
    s, body = post(CO, "accounts/security/settings/", {"admin_2fa": "MAYBE", "lockout_attempts": 99})
    check("settings validated", s == 400 and {"admin_2fa", "lockout_attempts"} <= set(body.get("errors", {})), body)
    s, body = post(CO, "accounts/security/settings/", {"lockout_attempts": 3, "lockout_minutes": 10})
    check("owner saves lockout 3 tries / 10 minutes", s == 200 and body["data"]["lockout_attempts"] == 3, body)

    # ================= 2. lockout
    s1, _ = login(emp_user, "wrong1")
    s2, _ = login(emp_user, "wrong2")
    s3, b3 = login(emp_user, "wrong3")
    s4, b4 = login(emp_user)
    check("3rd wrong password locks; the right one is refused while locked",
          (s1, s2) == (401, 401) and s3 == 403 and b3["data"]["reason"] == "LOCKED" and s4 == 403, (s3, b3, s4, b4))
    s, body = post(CO, "accounts/security/unlock/", {"employee_id": emp.id})
    s2, b2 = login(emp_user)
    check("admin unlocks; sign-in works again", s == 200 and s2 == 200 and b2["data"].get("access"), (body, b2))

    # ================= 3. 2-step sign-in REQUIRED for employees
    post(CO, "accounts/security/settings/", {"employee_2fa": "REQUIRED", "trust_device_days": 30})
    with mock.patch.object(security.secrets, "randbelow", return_value=123456):
        s, body = login(emp_user)
    d = body.get("data") or {}
    check("REQUIRED: sign-in answers with a code challenge, no tokens",
          s == 200 and d.get("two_factor_required") and d.get("challenge_token") and "access" not in d
          and d["sent_to"].endswith("@x.test"), body)
    tok = d["challenge_token"]
    s, body = post(anon, "accounts/login/resend-2fa/", {"challenge_token": tok})
    check("new code within a minute refused (429)", s == 429, body)
    s, body = post(anon, "accounts/login/verify-2fa/", {"challenge_token": tok, "code": "000000"})
    check("wrong code: tries left", s == 400 and "4 tries left" in body["message"], body)
    s, body = post(anon, "accounts/login/verify-2fa/", {"challenge_token": tok, "code": "123456",
                                                        "trust_device": True})
    device = (body.get("data") or {}).get("trusted_device_token")
    check("right code: tokens + trusted device token", s == 200 and body["data"].get("access") and device, body)
    s, body = post(anon, "accounts/login/verify-2fa/", {"challenge_token": tok, "code": "123456"})
    check("a used challenge cannot be reused (410)", s == 410, body)
    s, body = login(emp_user, trusted_device_token=device)
    check("trusted device: no code asked", s == 200 and body["data"].get("access"), body)
    CEj = APIClient()
    CEj.credentials(HTTP_AUTHORIZATION=f"Bearer {body['data']['access']}")
    s, body = post(CEj, "accounts/security/my/")
    check("security/my: rule REQUIRED, one trusted device", s == 200 and body["data"]["two_factor_rule"] == "REQUIRED"
          and len(body["data"]["trusted_devices"]) == 1, body)
    post(CEj, "accounts/security/my/devices/revoke/", {"all": True})
    s, body = login(emp_user, trusted_device_token=device)
    check("after forgetting devices the code is asked again", body["data"].get("two_factor_required"), body)

    # ================= 4. OPTIONAL: own choice
    post(CO, "accounts/security/settings/", {"employee_2fa": "OPTIONAL"})
    s, body = post(CE, "accounts/security/my/two-factor/", {"enable": True, "password": "nope"})
    check("own 2-step switch needs the password", s == 400, body)
    s, body = post(CE, "accounts/security/my/two-factor/", {"enable": True, "password": PWD})
    s2, b2 = login(emp_user)
    check("OPTIONAL + switched on by the person: code asked", s == 200 and b2["data"].get("two_factor_required"), b2)
    post(CE, "accounts/security/my/two-factor/", {"enable": False, "password": PWD})
    s2, b2 = login(emp_user)
    check("switched off again: direct sign-in", b2["data"].get("access"), b2)
    post(CO, "accounts/security/settings/", {"employee_2fa": "OFF"})
    s, body = post(CE, "accounts/security/my/two-factor/", {"enable": True, "password": PWD})
    check("OFF by the company: the person cannot switch it on", s == 400, body)

    # ================= 5. forced for admins by the platform; super admin
    post(CO, "accounts/security/settings/", {"admin_2fa": "OFF"})
    s, body = login(owner)
    check("admin 2-step OFF: owner signs in directly", body["data"].get("access"), body)
    s, body = post(CS, "accounts/su/security/settings/", {"force_admin_2fa": True})
    s2, b2 = login(owner)
    check("platform forces admin 2-step: owner gets a code even with company OFF",
          s == 200 and b2["data"].get("two_factor_required"), b2)
    post(CS, "accounts/su/security/settings/", {"force_admin_2fa": False})
    s, body = post(CS, "accounts/su/security/settings/", {})
    check("super admin settings warn while super admin 2-step is off", body["data"]["warnings"], body)
    post(CS, "accounts/su/security/settings/", {"superadmin_2fa": True})
    s, body = login(sup)
    check("super admin 2-step on: code asked", body["data"].get("two_factor_required"), body)
    s, body = post(CO, "accounts/su/security/settings/", {"superadmin_2fa": False})
    check("company owner cannot change platform security", s == 403, s)
    post(CS, "accounts/su/security/settings/", {"superadmin_2fa": False})

    # ================= 6. password rules and expiry
    post(CO, "accounts/security/settings/", {"password_min_length": 12, "password_require_mix": True,
                                             "password_expiry_days": 30})
    s, body = post(CE, "accounts/change-password/", {"old_password": PWD, "new_password": "short1",
                                                     "confirm_password": "short1"})
    check("change password: company rules (length + mix)", s == 400 and len(body["errors"]["new_password"]) == 2, body)
    new = "Much#Better2027Pw"
    s, body = post(CE, "accounts/change-password/", {"old_password": PWD, "new_password": new, "confirm_password": new})
    sec = UserSecurity.objects.get(user=emp_user)
    check("strong password saved; change date recorded", s == 200 and sec.password_changed_at is not None, body)
    UserSecurity.objects.filter(user=emp_user).update(password_changed_at=timezone.now() - timedelta(days=40))
    s, body = login(emp_user, new)
    check("password older than 30 days: password_change_required true", body["data"]["password_change_required"], body)
    s, body = post(CE, "accounts/my-profile/")
    check("my-profile shows it too", body["data"]["password_change_required"] is True, body["data"].get("password_change_required"))
    post(CO, "accounts/security/settings/", {"password_expiry_days": 0, "password_min_length": 8,
                                             "password_require_mix": False})

    # ================= 7. idle sign-out
    post(CO, "accounts/security/settings/", {"idle_timeout_minutes": 15})
    s, body = login(emp_user, new)
    C = APIClient()
    C.credentials(HTTP_AUTHORIZATION=f"Bearer {body['data']['access']}")
    s, _ = post(C, "accounts/my-profile/")
    UserSecurity.objects.filter(user=emp_user).update(last_activity_at=timezone.now() - timedelta(minutes=20))
    s2, b2 = post(C, "accounts/my-profile/")
    s3, b3 = post(C, "accounts/my-profile/")
    check("idle 20 minutes (limit 15): signed out (401 IDLE_TIMEOUT), the old token stays refused",
          s == 200 and s2 == 401 and b2["data"]["reason"] == "IDLE_TIMEOUT" and s3 == 401
          and b3["data"]["reason"] == "SIGNED_OUT", (s, b2, b3))
    import time
    time.sleep(1.1)
    s, body = login(emp_user, new)
    C.credentials(HTTP_AUTHORIZATION=f"Bearer {body['data']['access']}")
    s2, _ = post(C, "accounts/my-profile/")
    check("signing in again works", s2 == 200, s2)
    post(CO, "accounts/security/settings/", {"idle_timeout_minutes": 0})

    # ================= 8. device limit
    post(CO, "accounts/security/settings/", {"max_devices": 1})
    s, first = login(emp_user, new)
    s, second = login(emp_user, new)
    s3, b3 = post(anon, "accounts/refresh-token/", {"refresh": first["data"]["refresh"]})
    check("max 1 device: the newest sign-in signs the older one out",
          second["data"].get("devices_signed_out", 0) >= 1 and s3 in (400, 401), (second["data"].get("devices_signed_out"), s3))
    post(CO, "accounts/security/settings/", {"max_devices": 0})

    # ================= 9. PAN / bank encryption
    from cryptography.fernet import Fernet
    key = Fernet.generate_key().decode()
    with override_settings(FIELD_ENCRYPTION_KEY=key):
        fields.reset_cache()
        Employee.objects.filter(id=emp.id).update(pan_number="ABCDE1234F", bank_account_number="50100234567890")
        with connection.cursor() as cur:
            cur.execute(f"SELECT pan_number, bank_account_number FROM {Employee._meta.db_table} WHERE id=%s", [emp.id])
            raw = cur.fetchone()
        e = Employee.objects.get(id=emp.id)
        check("with the key: stored encrypted, read as plain",
              raw[0].startswith("enc1:") and raw[1].startswith("enc1:") and e.pan_number == "ABCDE1234F"
              and e.bank_account_number == "50100234567890", raw)
        s, body = post(CO, "employees/detail/", {"employee_id": emp.id})
        check("API shows the plain value to employee.update", s == 200 and body["data"]["pan_number"] == "ABCDE1234F",
              body.get("data", {}).get("pan_number"))
        with connection.cursor() as cur:
            cur.execute(f"UPDATE {Employee._meta.db_table} SET pan_number=%s WHERE id=%s", ["PLAIN1234X", emp.id])
        from django.core.management import call_command
        import io
        out = io.StringIO()
        call_command("encrypt_sensitive_fields", stdout=out)
        with connection.cursor() as cur:
            cur.execute(f"SELECT pan_number FROM {Employee._meta.db_table} WHERE id=%s", [emp.id])
            raw2 = cur.fetchone()[0]
        check("encrypt_sensitive_fields encrypts old plain values", raw2.startswith("enc1:")
              and Employee.objects.get(id=emp.id).pan_number == "PLAIN1234X", (out.getvalue(), raw2[:10]))
    fields.reset_cache()
    with mock.patch.object(fields, "_key", return_value=""):
        fields.reset_cache()
        Employee.objects.filter(id=emp.id).update(pan_number="ZZZZZ9999Z")
        with connection.cursor() as cur:
            cur.execute(f"SELECT pan_number FROM {Employee._meta.db_table} WHERE id=%s", [emp.id])
            raw3 = cur.fetchone()[0]
        check("without the key: plain text as before", raw3 == "ZZZZZ9999Z", raw3)
    fields.reset_cache()

    # ================= 10. sign-up modes
    cfg = PlatformSubscriptionSettings.get()
    cfg.signup_mode, cfg.public_signup_enabled = "CLOSED", False
    cfg.save()
    lead_data = {"company_name": f"B57 Lead {tag}", "contact_name": "Ravi Kumar", "email": f"ravi_{tag}@x.test",
                 "mobile": f"77{dg}00001", "employee_count": "40", "city": "Pune", "message": "Demo please"}
    s1, _ = post(anon, "subscriptions/lead/submit/", lead_data)
    s2, _ = post(anon, "subscriptions/signup/start/", {"organization_name": "X"})
    check("CLOSED: no requests and no sign-up (403)", (s1, s2) == (403, 403), (s1, s2))
    s, body = post(CS, "subscriptions/su/settings/", {"signup_mode": "REQUEST"})
    s2, b2 = post(anon, "subscriptions/public/plans/")
    check("super admin sets REQUEST; pricing page shows request_open",
          s == 200 and body["data"]["signup_mode"] == "REQUEST" and b2["data"]["request_open"]
          and not b2["data"]["signup_open"], b2.get("data"))
    s, _ = post(anon, "subscriptions/signup/start/", {"organization_name": "X"})
    check("REQUEST: self sign-up stays closed", s == 403, s)
    with mock.patch.object(leads.secrets, "randbelow", return_value=222222):
        s, body = post(anon, "subscriptions/lead/submit/", lead_data)
    rtok = (body.get("data") or {}).get("request_token")
    check("request submitted: code emailed, nothing created yet",
          s == 201 and rtok and not Organization.objects.filter(organization_name=lead_data["company_name"]).exists()
          and not User.objects.filter(email=lead_data["email"]).exists(), body)
    s, body = post(anon, "subscriptions/lead/verify/", {"request_token": rtok, "code": "111111"})
    check("wrong code refused", s == 400, body)
    s, body = post(anon, "subscriptions/lead/verify/", {"request_token": rtok, "code": "222222"})
    lead = DemoRequest.objects.get(token=rtok)
    check("right code: request is NEW for the team; still nothing created",
          s == 200 and lead.status == "NEW" and not User.objects.filter(email=lead_data["email"]).exists(), body)
    s, body = post(anon, "subscriptions/lead/submit/", lead_data)
    check("same email again within 30 days: 'we already have your request'", s == 400 and "already" in body["message"],
          body)
    s, body = post(CS, "subscriptions/su/leads/list/", {"search": tag})
    check("super admin lead list with counts", s == 200 and body["data"]["counts"]["NEW"] >= 1
          and any(r["id"] == lead.id for r in body["data"]["rows"]), body.get("data", {}).get("counts"))
    s, body = post(CS, "subscriptions/su/leads/update/", {"lead_id": lead.id, "status": "CONTACTED",
                                                          "note": "Called, demo Friday",
                                                          "follow_up_on": str(TODAY + timedelta(days=2))})
    check("status, note and follow-up saved", s == 200 and body["data"]["status"] == "CONTACTED"
          and body["data"]["notes"][0]["text"] == "Called, demo Friday", body)
    std = Plan.objects.get(code="STANDARD")
    with mock.patch("app.communications.notification_service.notify"):
        s, body = post(CS, "subscriptions/su/leads/approve/", {"lead_id": lead.id, "plan_id": std.id, "trial_days": 7})
    lead.refresh_from_db()
    new_org = Organization.objects.filter(organization_name=lead_data["company_name"]).first()
    new_owner = User.objects.filter(email=lead_data["email"]).first()
    sub = Subscription.objects.filter(organization=new_org).first()
    check("approve: company + owner (temporary password) + 7-day Standard trial; request APPROVED",
          s == 201 and new_org and new_owner and new_org.owner_id == new_owner.id and lead.status == "APPROVED"
          and sub.plan_id == std.id and sub.status == "TRIAL" and sub.trial_ends_on == TODAY + timedelta(days=7)
          and new_owner.password_is_temporary, body)
    s, body = post(CS, "subscriptions/su/leads/approve/", {"lead_id": lead.id, "plan_id": std.id})
    check("an approved request cannot be approved again", s == 400, body)

    def make_lead(i, status="NEW"):
        return DemoRequest.objects.create(token=uuid4().hex, company_name=f"B57 L{i} {tag}", contact_name=f"Lead {i}",
                                          email=f"lead{i}_{tag}@x.test", mobile=f"78{dg}0000{i}", status=status)
    l2 = make_lead(2)
    s, body = post(CS, "subscriptions/su/leads/approve/", {"lead_id": l2.id, "plan_id": std.id, "trial_days": 0})
    org2 = Organization.objects.get(organization_name=l2.company_name)
    sub2 = Subscription.objects.get(organization=org2)
    owner2 = org2.owner
    C2 = APIClient()
    C2.force_authenticate(owner2)
    s2, b2 = post(C2, "employees/create/", {"first_name": "A", "last_name": "B", "mobile": f"88{dg}00001",
                                            "joining_date": str(TODAY)})
    s3, b3 = post(C2, "subscriptions/billing/quote/", {"plan_id": std.id})
    check("approve without trial: waits for the first payment (read-only), can still pay",
          s == 201 and sub2.status == "UNPAID" and s2 == 403 and "first payment" in b2["message"]
          and s3 == 200 and b3["data"]["type"] == "NEW", (sub2.status, b2, b3))
    l3 = make_lead(3)
    s, body = post(CS, "subscriptions/su/leads/reject/", {"lead_id": l3.id})
    s2, b2 = post(CS, "subscriptions/su/leads/reject/", {"lead_id": l3.id, "reason": "Not a fit"})
    check("reject needs a reason", s == 400 and s2 == 200 and b2["data"]["status"] == "REJECTED", (body, b2))
    l4 = make_lead(4)
    s, body = post(CS, "subscriptions/su/leads/link/", {"lead_id": l4.id, "organization_id": org.id})
    check("link a request to a company made by hand", s == 200 and body["data"]["organization_id"] == org.id, body)
    s, body = post(CO, "subscriptions/su/leads/list/")
    check("company owner cannot see leads", s == 403, s)

    # ================= 11. OPEN with the trial switched off -> pay first
    cfg = PlatformSubscriptionSettings.get()
    cfg.new_company_trial = False
    cfg.save()
    s, body = post(CS, "subscriptions/su/settings/", {"public_signup_enabled": True})
    check("old switch public_signup_enabled true = OPEN", body["data"]["signup_mode"] == "OPEN", body.get("data"))
    good = {"organization_name": f"B57 Open {tag}", "first_name": "Meera", "email": f"meera_{tag}@x.test",
            "mobile": f"79{dg}00001", "password": "Strong#Pass2026", "accept_terms": True}
    with mock.patch.object(signup.secrets, "randbelow", return_value=333333):
        s, body = post(anon, "subscriptions/signup/start/", good)
    s, body = post(anon, "subscriptions/signup/verify/", {"signup_token": body["data"]["signup_token"], "code": "333333"})
    org3 = Organization.objects.get(organization_name=good["organization_name"])
    sub3 = Subscription.objects.get(organization=org3)
    check("OPEN sign-up with the trial off: no free access, waits for the first payment",
          s == 201 and sub3.status == "UNPAID" and body["data"]["plan"]["read_only"] is True, (sub3.status, body.get("data", {}).get("plan")))
    for p in patches:
        p.stop()


try:
    with transaction.atomic():
        run()
        raise Rollback
except Rollback:
    pass
except Exception:
    traceback.print_exc()
    RESULTS.append(("unexpected error", False))
finally:
    try:
        from common import fields as _f
        _f.reset_cache()
    except Exception:
        pass

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\nBatch 57: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
