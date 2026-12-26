"""
Batch 64b checks: forgot password asks the authenticator code only when the company switch
reset_requires_app_code (super admins: platform superadmin_reset_app_code) is on AND the person's sign-in uses the
app. Default off = email code only, even with an app connected. Rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch64b.py', encoding='utf-8').read())"
"""
import sys
import traceback
from datetime import timedelta
from unittest import mock
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {str(detail)[:600]}"))


class Rollback(Exception):
    pass


def post(c, url, data=None):
    r = c.post("/" + url, data or {}, format="json")
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    import pyotp
    from app.accounts import views as acc_views
    from app.accounts.models import (CompanySecuritySettings, EmailOTP, Organization, OrganizationMembership,
                                     PlatformSecuritySettings, Role, User, UserSecurity)
    from app.accounts.security import otp_hash, reset_needs_app

    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    n = [0]

    def user(name, superuser=False):
        n[0] += 1
        return User.objects.create(username=f"b64b_{name}_{tag}", email=f"b64b_{name}_{tag}@x.test",
                                   mobile=f"74{dg}{n[0]:05d}"[:10], role=role, is_superuser=superuser)

    owner = user("owner")
    org = Organization.objects.create(organization_name=f"B64b {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    cs, _ = CompanySecuritySettings.objects.get_or_create(organization=org)
    plat = PlatformSecuritySettings.get()
    PlatformSecuritySettings.objects.filter(pk=plat.pk).update(superadmin_reset_app_code=False)

    def with_app(u):
        secret = pyotp.random_base32()
        UserSecurity.objects.update_or_create(user=u, defaults={
            "totp_secret": secret, "totp_confirmed_at": timezone.now(), "two_factor_method": "APP"})
        return secret

    a = user("a")
    OrganizationMembership.objects.create(organization=org, user=a, is_active=True)
    secret = with_app(a)

    def setc(**kw):
        CompanySecuritySettings.objects.filter(pk=cs.pk).update(**kw)

    check("defaults: company switch off, platform switch off", cs.reset_requires_app_code is False
          and PlatformSecuritySettings.get().superadmin_reset_app_code is False)
    check("switch off + app connected -> email code only", reset_needs_app(a) is False)
    setc(reset_requires_app_code=True, admin_2fa="OPTIONAL")
    check("switch on + sign-in uses the app -> asks the app code", reset_needs_app(a) is True)
    setc(admin_2fa="OFF")
    check("switch on but company 2-step OFF (sign-in doesn't ask) -> email only", reset_needs_app(a) is False)
    setc(admin_2fa="OPTIONAL", allow_app_2fa=False)
    check("switch on but app not allowed by the company -> email only", reset_needs_app(a) is False)
    setc(allow_app_2fa=True)
    UserSecurity.objects.filter(user=a).update(totp_secret="", totp_confirmed_at=None, two_factor_method="EMAIL")
    check("switch on but app removed -> email only", reset_needs_app(a) is False)
    secret = with_app(a)

    su = user("su", superuser=True)
    with_app(su)
    PlatformSecuritySettings.objects.filter(pk=plat.pk).update(superadmin_2fa=True)
    check("super admin: platform switch off -> email only", reset_needs_app(su) is False)
    PlatformSecuritySettings.objects.filter(pk=plat.pk).update(superadmin_reset_app_code=True)
    check("super admin: platform switch on + app -> asks", reset_needs_app(su) is True)

    # API flow
    anon = APIClient()
    with mock.patch.object(acc_views.ForgotPasswordAPIView, "throttle_classes", []), \
            mock.patch.object(acc_views.VerifyOTPAPIView, "throttle_classes", []):
        def otp(email):
            EmailOTP.objects.create(email=email, otp=otp_hash(email, "654321"), purpose="FORGOT_PASSWORD",
                                    expires_at=timezone.now() + timedelta(minutes=10))
            return post(anon, "accounts/verify-otp/", {"email": email, "otp": "654321", "purpose": "FORGOT_PASSWORD"})
        body = {"email": a.email, "new_password": "Hq!4mZx#8vRt", "confirm_password": "Hq!4mZx#8vRt"}
        setc(reset_requires_app_code=False)
        s, b = otp(a.email)
        check("API, switch off: verify-otp says no second step", s == 200 and b["data"]["second_step"]["required"] is False, b)
        s, b = post(anon, "accounts/forgot-password/", body)
        check("API, switch off: reset with email code only, app connected", s == 200, b)
        setc(reset_requires_app_code=True)
        s, b = otp(a.email)
        check("API, switch on: verify-otp asks APP / RECOVERY", s == 200 and b["data"]["second_step"]["required"] is True, b)
        s, b = post(anon, "accounts/forgot-password/", {**body, "new_password": "Bt$6nQw!2pLk",
                                                        "confirm_password": "Bt$6nQw!2pLk"})
        check("API, switch on: no code refused", s == 400, b)
        s, b = post(anon, "accounts/forgot-password/", {**body, "new_password": "Bt$6nQw!2pLk",
                                                        "confirm_password": "Bt$6nQw!2pLk",
                                                        "totp_code": pyotp.TOTP(secret).now()})
        check("API, switch on: right app code -> reset", s == 200, b)

    C = APIClient()
    C.force_authenticate(owner)
    s, b = post(C, "accounts/security/settings/", {})
    check("company security settings show reset_requires_app_code", s == 200 and "reset_requires_app_code" in b["data"], b)
    s, b = post(C, "accounts/security/settings/", {"reset_requires_app_code": False})
    check("company can turn it off", s == 200 and b["data"]["reset_requires_app_code"] is False, b)
    S = APIClient()
    S.force_authenticate(su)
    s, b = post(S, "accounts/su/security/settings/", {"superadmin_reset_app_code": False})
    check("platform security settings: superadmin_reset_app_code saved", s == 200
          and b["data"]["superadmin_reset_app_code"] is False, b)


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
print(f"\nBatch 64b: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
