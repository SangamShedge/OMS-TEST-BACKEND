"""
Batch 21 checks: forgot-password needs a verified OTP (single use, logs out
everywhere), change-password ends other sessions, logout / logout-all, and
masking of bank account / UPI / PAN by viewer (same keys; masked value sent
back on update is ignored).

Run after migrate; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch21.py').read())"
"""
import sys
import traceback
from datetime import date, timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from app.accounts.models import AccessRole, EmailOTP, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.communications.models import DeviceToken
from app.employees.models import Employee
from app.vendors.models import Vendor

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
    cache.clear()          # throttle counters
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        u = User.objects.create(username=f"b21_{name}", email=f"b21_{name}@x.test", mobile=f"21000000{n[0]:02d}",
                                role=role, first_name=name.title())
        u.set_password("OldPass#2026")
        u.save()
        return u

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name="B21 Org", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B21-{name}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2025, 1, 1), **kw)

    hr = employee("hr", roles["HR Manager"])
    mgr = employee("mgr", roles["Department Manager"])
    ravi = employee("ravi", reports_to=mgr, bank_account_number="50100234567890", bank_ifsc="HDFC0001234",
                    upi_id="ravi@okhdfc", pan_number="ABCDE1234F")

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    anon = APIClient()

    # ================= FORGOT PASSWORD
    email = ravi.user.email
    body = {"email": email, "new_password": "NewPass#2026x", "confirm_password": "NewPass#2026x"}
    s, b = post(anon, "accounts/forgot-password/", body)
    ravi.user.refresh_from_db()
    check("forgot-password without verified OTP -> 400, password unchanged",
          s == 400 and "OTP" in b["message"] and ravi.user.check_password("OldPass#2026"), (s, b))
    s, b2 = post(anon, "accounts/forgot-password/", {**body, "email": "nobody@x.test"})
    check("unknown email gets the same answer (no account probing)", s == 400 and b2["message"] == b["message"], b2)

    EmailOTP.objects.create(email=email, otp="111111", purpose="FORGOT_PASSWORD", is_verified=True,
                            verified_at=timezone.now() - timedelta(minutes=11),
                            expires_at=timezone.now() - timedelta(minutes=10))
    s, b = post(anon, "accounts/forgot-password/", body)
    check("OTP verified more than 10 minutes ago -> 400", s == 400, b)

    EmailOTP.objects.create(email=email, otp="222222", purpose="LOGIN", is_verified=True,
                            verified_at=timezone.now(), expires_at=timezone.now() + timedelta(minutes=5))
    s, b = post(anon, "accounts/forgot-password/", body)
    check("OTP verified for another purpose (LOGIN) -> 400", s == 400, b)

    old_refresh = RefreshToken.for_user(ravi.user)
    # real flow: send-otp -> verify-otp -> forgot-password
    sent = {}                                     # batch 61: only a hash is stored, so read the code from the email
    from unittest import mock as _mock
    with _mock.patch("app.accounts.views.send_otp_email", side_effect=lambda e, code, *a, **k: sent.update(code=code)):
        s, b = post(anon, "accounts/send-otp/", {"email": email, "purpose": "FORGOT_PASSWORD"})
    rec = EmailOTP.objects.filter(email=email, purpose="FORGOT_PASSWORD", is_verified=False).order_by("-id").first()
    check("setup: send-otp works (throttle rate '5/10minutes' parses)", s == 200 and rec is not None, (s, b))
    s, b = post(anon, "accounts/verify-otp/", {"email": email, "otp": sent.get("code"), "purpose": "FORGOT_PASSWORD"})
    check("setup: OTP verified", s == 200, b)
    s, b = post(anon, "accounts/forgot-password/", body)
    ravi.user.refresh_from_db()
    check("verified OTP -> password reset (same response as before)",
          s == 200 and b["message"].startswith("Password reset successfully") and ravi.user.check_password("NewPass#2026x"),
          (s, b))
    s, b = post(anon, "accounts/forgot-password/", {**body, "new_password": "Again#2026x", "confirm_password": "Again#2026x"})
    check("same OTP cannot be used twice", s == 400, b)
    s, b = post(anon, "accounts/refresh-token/", {"refresh": str(old_refresh)})
    check("reset logs out existing sessions (old refresh refused)", s != 200, (s, b))

    # verify-otp without purpose (UI may not send it) still works
    rec = EmailOTP.objects.create(email=email, otp="444444", purpose=None,
                                  expires_at=timezone.now() + timedelta(minutes=5))
    s, b = post(anon, "accounts/verify-otp/", {"email": email, "otp": "444444"})
    s, b = post(anon, "accounts/forgot-password/", {**body, "new_password": "Third#2026x", "confirm_password": "Third#2026x"})
    check("OTP verified without purpose also accepted", s == 200, b)

    # ================= CHANGE PASSWORD ends other sessions
    ravi.user.refresh_from_db()
    other_session = RefreshToken.for_user(ravi.user)
    s, b = post(client(ravi.user), "accounts/change-password/", {
        "old_password": "Third#2026x", "new_password": "Fourth#2026x", "confirm_password": "Fourth#2026x"})
    check("change-password unchanged response", s == 200, b)
    s, b = post(anon, "accounts/refresh-token/", {"refresh": str(other_session)})
    check("change-password ends other sessions", s != 200, (s, b))

    # ================= LOGOUT / LOGOUT-ALL
    r1 = RefreshToken.for_user(hr.user)
    r2 = RefreshToken.for_user(hr.user)
    DeviceToken.objects.create(user=hr.user, token="fcm-hr-1", device_type="ANDROID")
    DeviceToken.objects.create(user=hr.user, token="fcm-hr-2", device_type="ANDROID")
    s, b = post(anon, "accounts/logout/", {})
    check("logout without refresh -> 400", s == 400, b)
    s, b = post(anon, "accounts/logout/", {"refresh": str(r1), "device_token": "fcm-hr-1"})
    check("logout -> 200", s == 200 and b["message"] == "Logged out.", b)
    s, _ = post(anon, "accounts/refresh-token/", {"refresh": str(r1)})
    s2, _ = post(anon, "accounts/refresh-token/", {"refresh": str(r2)})
    check("logged-out refresh refused, other device still works", s != 200 and s2 == 200, (s, s2))
    check("this device's push token off, other still on",
          not DeviceToken.objects.get(token="fcm-hr-1").is_active and DeviceToken.objects.get(token="fcm-hr-2").is_active)
    s, b = post(anon, "accounts/logout/", {"refresh": str(r1)})
    check("logout twice is harmless (200)", s == 200, b)
    r3 = RefreshToken.for_user(hr.user)
    s, b = post(anon, "accounts/logout-all/", {})
    check("logout-all needs login", s == 401, s)
    s, b = post(client(hr.user), "accounts/logout-all/", {})
    s3, _ = post(anon, "accounts/refresh-token/", {"refresh": str(r3)})
    check("logout-all: every session ended, all push tokens off",
          s == 200 and b["data"]["sessions_ended"] >= 1 and s3 != 200
          and not DeviceToken.objects.filter(user=hr.user, is_active=True).exists(), (b, s3))

    # ================= MASKING
    def detail(c):
        return post(c, "employees/detail/", {"employee_id": ravi.id})

    s, b = detail(client(hr.user))
    d = b.get("data", {})
    check("HR (employee.update) sees full bank / UPI / PAN",
          s == 200 and d["bank_account_number"] == "50100234567890" and d["upi_id"] == "ravi@okhdfc"
          and d["pan_number"] == "ABCDE1234F", d)
    s, b = detail(client(mgr.user))
    d = b.get("data", {})
    check("team manager sees masked values, same keys",
          s == 200 and d["bank_account_number"] == "XXXXXXXXXX7890" and d["upi_id"] == "ra**@okhdfc"
          and d["pan_number"] == "XXXXXX234F" and d["bank_ifsc"] == "HDFC0001234", d)
    s, b = post(client(mgr.user), "employees/list/", {})
    row = next((x for x in b.get("data", []) if x.get("id") == ravi.id), None) if isinstance(b.get("data"), list) else None
    if row is None and isinstance(b.get("data"), dict):
        row = next((x for x in b["data"].get("results", b["data"].get("items", [])) if x.get("id") == ravi.id), None)
    check("list masked for the manager", row is not None and row.get("bank_account_number") == "XXXXXXXXXX7890", row)
    s, b = post(client(ravi.user), "employees/my-profile/", {})
    check("employee sees own details in full", s == 200 and b["data"]["bank_account_number"] == "50100234567890"
          and b["data"]["upi_id"] == "ravi@okhdfc", b.get("data"))

    s, b = post(client(hr.user), "employees/update/", {"employee_id": ravi.id, "bank_account_number": "XXXXXXXXXX7890",
                                                      "upi_id": "ra**@okhdfc", "pan_number": "XXXXXX234F",
                                                      "bank_name": "HDFC Bank"})
    ravi.refresh_from_db()
    check("masked values sent back unchanged are ignored, other fields saved",
          s == 200 and ravi.bank_account_number == "50100234567890" and ravi.upi_id == "ravi@okhdfc"
          and ravi.pan_number == "ABCDE1234F" and ravi.bank_name == "HDFC Bank", (s, b))
    s, b = post(client(hr.user), "employees/update/", {"employee_id": ravi.id, "bank_account_number": "50100999988776"})
    ravi.refresh_from_db()
    check("newly typed value is saved", s == 200 and ravi.bank_account_number == "50100999988776", b)

    vendor = Vendor.objects.create(organization=org, vendor_name="Acme", bank_account_holder_name="Acme",
                                   bank_account_number="123456789012", bank_ifsc="SBIN0000001", upi_id="acme@oksbi")
    s, b = post(client(owner), "vendors/detail/", {"vendor_id": vendor.id})
    d = b.get("data", {})
    check("vendor detail: payout_beneficiary unchanged (batch 22 adds full details for vendor.manage)",
          s == 200 and d["payout_beneficiary"]["bank_account_last_four"] == "9012", d)


try:
    with transaction.atomic(), \
            patch("rest_framework.throttling.SimpleRateThrottle.allow_request", return_value=True), \
            patch("app.accounts.views.send_otp_email", return_value=1):     # batch 41: OTP goes through the branded helper
        run()
        raise Rollback()
except Rollback:
    pass
except Exception:
    traceback.print_exc()
    RESULTS.append(("crashed", False))

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\nBatch 21: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
