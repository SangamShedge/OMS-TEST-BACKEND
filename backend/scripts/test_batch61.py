"""
Batch 61 checks: 2-step admin tier (sensitive permissions), email-code failure notice, email codes stored as hashes,
authenticator app (setup / confirm / sign-in / no reuse / recovery codes / email fallback / disable), allowed
methods, 2-step reset by admin and super admin (one sign-in without code), "Continue with Google" (token checks,
link by Google id, both ways sign-in, company / platform switches, email change), sign-up with Google, clean-up.
Google's token check and emails are mocked; everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch61.py', encoding='utf-8').read())"
"""
import sys
import traceback
from datetime import date, timedelta
from unittest import mock
from uuid import uuid4

from django.core import mail
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Permission, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

RESULTS = []
PWD = "Good#Pass2026x"
LOCMEM = "django.core.mail.backends.locmem.EmailBackend"
WEB_ID, ANDROID_ID = "web-111.apps.googleusercontent.com", "android-222.apps.googleusercontent.com"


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
    import pyotp
    from app.accounts import google_auth, security
    from app.accounts.models import (CompanySecuritySettings, EmailOTP, LoginChallenge, PlatformSecuritySettings,
                                     RecoveryCode, SocialLogin, TrustedDevice, UserSecurity)
    from app.accounts.permission_catalog import PERMISSIONS
    from app.accounts.views import LoginRateThrottle
    from app.subscriptions.models import PlatformSubscriptionSettings, Plan
    from app.subscriptions.services import seed_default_plans
    from app.subscriptions.views import SignupThrottle

    seed_default_plans()
    for code, group, label in PERMISSIONS:
        Permission.objects.get_or_create(code=code, defaults={"group": group, "label": label})
    patches = [mock.patch.object(LoginRateThrottle, "allow_request", return_value=True),
               mock.patch.object(SignupThrottle, "allow_request", return_value=True),
               mock.patch("django.db.transaction.on_commit", side_effect=lambda f, *a, **k: f()),
               override_settings(EMAIL_BACKEND=LOCMEM)]
    for p in patches:
        p.start() if hasattr(p, "start") else p.enable()
    try:
        _run(pyotp, google_auth, security, CompanySecuritySettings, EmailOTP, LoginChallenge,
             PlatformSecuritySettings, RecoveryCode, SocialLogin, TrustedDevice, UserSecurity,
             PlatformSubscriptionSettings, Plan)
    finally:
        for p in patches:
            p.stop() if hasattr(p, "stop") else p.disable()


def _run(pyotp, google_auth, security, CompanySecuritySettings, EmailOTP, LoginChallenge, PlatformSecuritySettings,
         RecoveryCode, SocialLogin, TrustedDevice, UserSecurity, PlatformSubscriptionSettings, Plan):
    plat = PlatformSecuritySettings.get()
    plat.superadmin_2fa = plat.force_admin_2fa = False
    plat.google_login_enabled = plat.google_signup_enabled = True
    plat.save()
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]

    def user(name, role=emp_role, su=False):
        n[0] += 1
        u = User.objects.create(username=f"b61_{name}_{tag}", email=f"b61_{name}_{tag}@x.test",
                                mobile=f"61{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(), last_name="T",
                                is_superuser=su)
        u.set_password(PWD)
        u.save()
        return u

    anon = APIClient()

    def login(u, **extra):
        return post(anon, "accounts/login/", {"username": u.username, "password": PWD, **extra})

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B61 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)

    def emp(name, access_role=None):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        e = Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                    employee_code=f"B61-{name}-{tag}", user=u, employment_status="ACTIVE",
                                    joining_date=date(2024, 1, 1), access_role=access_role)
        return e

    lead_role = AccessRole.objects.create(organization=org, name=f"Team lead {tag}")
    lead_role.permissions.add(Permission.objects.get(code="leave.approve"))
    hr_role = AccessRole.objects.create(organization=org, name=f"HR {tag}")
    for c in ("employee.update", "employee.view_all"):
        hr_role.permissions.add(Permission.objects.get(code=c))
    plain, lead, hr = emp("plain"), emp("lead", lead_role), emp("hr", hr_role)
    sup = user("su", admin_role, su=True)
    CO, CP, CL, CH, CS = client(owner), client(plain.user), client(lead.user), client(hr.user), client(sup)

    # ================= 1. admin tier (option A)
    post(CO, "accounts/security/settings/", {"admin_2fa": "OFF", "employee_2fa": "REQUIRED"})
    s, b = post(CL, "accounts/security/my/")
    check("access role without sensitive permission = EMPLOYEE tier (employee rule REQUIRED)",
          s == 200 and b["data"]["tier"] == "EMPLOYEE" and b["data"]["two_factor_rule"] == "REQUIRED", b.get("data"))
    s, b = post(CH, "accounts/security/my/")
    check("access role with employee.update = ADMIN tier (admin rule OFF)",
          b["data"]["tier"] == "ADMIN" and b["data"]["two_factor_rule"] == "OFF", b.get("data"))
    s, b = post(CO, "accounts/security/my/")
    check("owner = ADMIN tier", b["data"]["tier"] == "ADMIN", b.get("data"))
    s, b = login(hr.user)
    check("HR (admin tier, rule OFF) signs in without a code", s == 200 and b["data"].get("access"), b)

    # ================= 2. email code failure is reported
    with mock.patch("app.accounts.services.send_otp_email", side_effect=RuntimeError("smtp down")):
        s, b = login(lead.user)
    d = b.get("data") or {}
    ch = LoginChallenge.objects.filter(token=d.get("challenge_token")).first()
    check("code email failed: challenge given, email_sent false, clear message",
          s == 200 and d.get("email_sent") is False and "could not send" in b["message"] and ch and ch.email_failed,
          b)
    LoginChallenge.objects.filter(id=ch.id).update(last_sent_at=timezone.now() - timedelta(minutes=2))
    with mock.patch("app.accounts.services.send_otp_email", side_effect=RuntimeError("smtp down")):
        s, b = post(anon, "accounts/login/resend-2fa/", {"challenge_token": d["challenge_token"]})
    check("resend also failing: 502 + email_sent false", s == 502 and b["data"]["email_sent"] is False, b)
    LoginChallenge.objects.filter(id=ch.id).update(last_sent_at=timezone.now() - timedelta(minutes=2))
    s, b = post(anon, "accounts/login/resend-2fa/", {"challenge_token": d["challenge_token"]})
    check("resend working again: sent", s == 200 and b["data"]["email_sent"] is True, b)

    # ================= 3. email codes stored as hashes
    sent = {}
    with mock.patch("app.accounts.views.send_otp_email", side_effect=lambda e, c, *a, **k: sent.update(code=c)):
        s, b = post(anon, "accounts/send-otp/", {"email": plain.user.email, "purpose": "EMAIL_VERIFICATION"})
    rec = EmailOTP.objects.filter(email=plain.user.email).order_by("-id").first()
    check("send-otp stores a hash, not the code", s == 200 and rec.otp.startswith("h1$") and sent["code"] not in rec.otp,
          rec.otp if rec else None)
    s, b = post(anon, "accounts/verify-otp/", {"email": plain.user.email, "otp": "000000" if sent["code"] != "000000"
                                               else "111111", "purpose": "EMAIL_VERIFICATION"})
    check("wrong email code refused", s == 400, b)
    s, b = post(anon, "accounts/verify-otp/", {"email": plain.user.email, "otp": sent["code"],
                                               "purpose": "EMAIL_VERIFICATION"})
    check("right email code accepted", s == 200, b)
    EmailOTP.objects.create(email=plain.user.email, otp="654321", purpose="CHANGE_EMAIL",
                            expires_at=timezone.now() + timedelta(minutes=5))
    s, b = post(anon, "accounts/verify-otp/", {"email": plain.user.email, "otp": "654321", "purpose": "CHANGE_EMAIL"})
    check("code saved before batch 61 (plain) still works during the change-over", s == 200, b)

    # ================= 4. authenticator app
    post(CO, "accounts/security/settings/", {"allow_app_2fa": False})
    s, b = post(CP, "accounts/security/my/app-2fa/setup/", {"password": PWD})
    check("company does not allow the app: 403", s == 403, b)
    s, b = post(CO, "accounts/security/settings/", {"allow_app_2fa": False, "allow_email_2fa": False})
    check("cannot switch off both methods", s == 400 and "allow_email_2fa" in b.get("errors", {}), b)
    post(CO, "accounts/security/settings/", {"allow_app_2fa": True})
    s, b = post(CP, "accounts/security/my/app-2fa/setup/", {"password": "wrong"})
    check("setup needs the password", s == 400, b)
    s, b = post(CP, "accounts/security/my/app-2fa/setup/", {"password": PWD})
    d = b.get("data") or {}
    secret = d.get("secret")
    check("setup: otpauth link with issuer + secret", s == 200 and d["otpauth_uri"].startswith("otpauth://totp/")
          and "My%20Office%20HRMS" in d["otpauth_uri"] and secret, d)
    sec = UserSecurity.objects.get(user=plain.user)
    check("app not active before confirm", not sec.totp_secret and sec.two_factor_method == "EMAIL")
    s, b = post(CP, "accounts/security/my/app-2fa/confirm/", {"code": "000000"})
    check("confirm with a wrong code refused", s == 400, b)
    totp = pyotp.TOTP(secret)
    s, b = post(CP, "accounts/security/my/app-2fa/confirm/", {"code": totp.now()})
    codes = (b.get("data") or {}).get("recovery_codes") or []
    check("confirm: app on, 10 recovery codes shown once", s == 200 and b["data"]["method"] == "APP"
          and len(codes) == 10 and RecoveryCode.objects.filter(user=plain.user).count() == 10, b)
    check("recovery codes stored as hashes", not RecoveryCode.objects.filter(
        user=plain.user, code_hash__contains=codes[0].replace("-", "")).exists())
    check("security notice email sent", any("Authenticator app turned on" in m.subject for m in mail.outbox))
    s, b = post(CP, "accounts/security/my/")
    check("security/my: method APP, app_configured, 10 codes left", b["data"]["method"] == "APP"
          and b["data"]["app_configured"] and b["data"]["recovery_codes_left"] == 10, b["data"])
    mail.outbox = []
    s, b = login(plain.user)
    d = b.get("data") or {}
    check("sign-in: channel APP, methods APP/EMAIL/RECOVERY, no email sent",
          s == 200 and d.get("channel") == "APP" and d.get("methods") == ["APP", "EMAIL", "RECOVERY"]
          and "sent_to" not in d and not mail.outbox, b)
    step = int(timezone.now().timestamp()) // 30
    # the confirm already used the current step: the next step's code is accepted (±1), then not again
    nxt = totp.at((step + 1) * 30)
    s, b = post(anon, "accounts/login/verify-2fa/", {"challenge_token": d["challenge_token"], "code": nxt})
    check("app code accepted -> tokens", s == 200 and b["data"].get("access"), b)
    s, b = login(plain.user)
    s, b = post(anon, "accounts/login/verify-2fa/", {"challenge_token": b["data"]["challenge_token"], "code": nxt})
    check("the same app code cannot be used twice", s == 400, b)
    tok = login(plain.user)[1]["data"]["challenge_token"]
    s, b = post(anon, "accounts/login/verify-2fa/", {"challenge_token": tok, "code": codes[0], "method": "RECOVERY"})
    check("recovery code signs in", s == 200 and b["data"].get("access"), b)
    tok = login(plain.user)[1]["data"]["challenge_token"]
    s, b = post(anon, "accounts/login/verify-2fa/", {"challenge_token": tok, "code": codes[0], "method": "RECOVERY"})
    check("a recovery code works once", s == 400, b)
    s, b = post(anon, "accounts/login/resend-2fa/", {"challenge_token": tok})
    check("resend on an app sign-in without method: 400", s == 400, b)
    with mock.patch.object(security.secrets, "randbelow", return_value=246810):
        s, b = post(anon, "accounts/login/resend-2fa/", {"challenge_token": tok, "method": "EMAIL"})
    check("'send code by email instead' switches the sign-in to email", s == 200
          and LoginChallenge.objects.get(token=tok).channel == "EMAIL", b)
    s, b = post(anon, "accounts/login/verify-2fa/", {"challenge_token": tok, "code": "246810"})
    check("emailed code then signs in", s == 200 and b["data"].get("access"), b)
    post(CO, "accounts/security/settings/", {"allow_email_2fa": False})
    tok = login(plain.user)[1]
    check("email off: methods APP/RECOVERY only", tok["data"]["methods"] == ["APP", "RECOVERY"], tok["data"])
    s, b = post(anon, "accounts/login/resend-2fa/", {"challenge_token": tok["data"]["challenge_token"],
                                                     "method": "EMAIL"})
    check("email off: fallback refused (403)", s == 403, b)
    post(CO, "accounts/security/settings/", {"allow_email_2fa": True})
    s, b = post(CP, "accounts/security/my/recovery-codes/", {"password": PWD})
    check("new recovery codes: 10, old ones gone", s == 200 and len(b["data"]["recovery_codes"]) == 10
          and RecoveryCode.objects.filter(user=plain.user).count() == 10, b)
    s, b = post(CP, "accounts/security/my/app-2fa/disable/", {"password": PWD, "code": "000000"})
    check("disable needs a valid code", s == 400, b)
    fresh_codes = post(CP, "accounts/security/my/recovery-codes/", {"password": PWD})[1]["data"]["recovery_codes"]
    s, b = post(CP, "accounts/security/my/app-2fa/disable/", {"password": PWD, "code": fresh_codes[0]})
    check("disable with a recovery code: back to email codes", s == 200 and b["data"]["method"] == "EMAIL"
          and not UserSecurity.objects.get(user=plain.user).totp_secret
          and not RecoveryCode.objects.filter(user=plain.user).exists(), b)

    # ================= 5. reset 2-step (admin / super admin)
    post(CP, "accounts/security/my/app-2fa/setup/", {"password": PWD})
    sec = UserSecurity.objects.get(user=plain.user)
    post(CP, "accounts/security/my/app-2fa/confirm/", {"code": pyotp.TOTP(sec.totp_pending_secret).now()})
    TrustedDevice.objects.create(user=plain.user, token_hash=f"x{tag}", expires_at=timezone.now() + timedelta(days=5))
    s, b = post(CL, "accounts/security/two-factor/reset/", {"employee_id": plain.id})
    check("reset needs employee.update (403)", s == 403, s)
    mail.outbox = []
    s, b = post(CH, "accounts/security/two-factor/reset/", {"employee_id": plain.id, "allow_skip": True})
    sec = UserSecurity.objects.get(user=plain.user)
    check("reset: app + recovery codes removed, devices forgotten, skip for 24 h",
          s == 200 and not sec.totp_secret and sec.two_factor_method == "EMAIL" and sec.skip_2fa_until
          and not RecoveryCode.objects.filter(user=plain.user).exists()
          and not TrustedDevice.objects.filter(user=plain.user, revoked=False).exists(), b)
    check("the person is emailed about the reset", any("2-step sign-in was reset" in m.subject and
                                                        plain.user.email in m.to for m in mail.outbox))
    s, b = login(plain.user)
    check("next sign-in needs no code (once)", s == 200 and b["data"].get("access"), b)
    s, b = login(plain.user)
    check("after that the company rule (REQUIRED) asks again", b["data"].get("two_factor_required"), b)
    s, b = post(CH, "accounts/security/two-factor/reset/", {"employee_id": 0})
    check("unknown employee: 404", s == 404, s)
    owner_emp = Employee.objects.create(organization=org, first_name="Own", last_name="T",
                                        employee_code=f"B61-own-{tag}", user=owner, employment_status="ACTIVE",
                                        joining_date=date(2024, 1, 1))
    s, b = post(CH, "accounts/security/two-factor/reset/", {"employee_id": owner_emp.id})
    check("HR cannot reset the owner (403)", s == 403, b)
    s, b = post(CS, "accounts/security/two-factor/reset/", {"user_id": owner.id})
    check("super admin can reset any login", s == 200, b)

    # ================= 6. Continue with Google
    def gtoken(email, sub="g-sub-1", aud=WEB_ID, verified=True):
        return {"iss": "https://accounts.google.com", "aud": aud, "sub": sub, "email": email,
                "email_verified": verified, "given_name": "Gina", "family_name": "G"}

    def glogin(info, **extra):
        with mock.patch.object(google_auth, "_decode", return_value=info):
            return post(anon, "accounts/login/google/", {"id_token": "x.y.z", **extra})

    with override_settings(GOOGLE_CLIENT_IDS=""):
        s, b = glogin(gtoken(lead.user.email))
    check("GOOGLE_CLIENT_IDS empty: Google sign-in off (503)", s == 503 and b["data"]["reason"] == "NOT_CONFIGURED", b)
    with override_settings(GOOGLE_CLIENT_IDS=f"{WEB_ID},{ANDROID_ID}"):
        s, b = glogin(gtoken(lead.user.email, aud="someone-else"))
        check("token for another app refused (401)", s == 401 and b["data"]["reason"] == "WRONG_AUDIENCE", b)
        s, b = glogin(gtoken(lead.user.email, verified=False))
        check("unverified Google email refused", s == 401 and b["data"]["reason"] == "EMAIL_NOT_VERIFIED", b)
        with mock.patch.object(google_auth, "_decode", side_effect=ValueError("expired")):
            s, b = post(anon, "accounts/login/google/", {"id_token": "bad"})
        check("bad / expired token refused", s == 401 and b["data"]["reason"] == "BAD_TOKEN", b)
        s, b = glogin(gtoken(f"nobody_{tag}@gmail.test"))
        check("Google email with no login: 404, no account made", s == 404 and b["data"]["reason"] == "NO_ACCOUNT"
              and not User.objects.filter(email=f"nobody_{tag}@gmail.test").exists(), b)
        post(CO, "accounts/security/settings/", {"employee_2fa": "OPTIONAL"})
        UserSecurity.objects.filter(user=lead.user).update(two_factor_enabled=True)
        s, b = glogin(gtoken(lead.user.email.upper(), aud=ANDROID_ID))
        check("existing login, OPTIONAL rule: Google signs in without a code, Google linked",
              s == 200 and b["data"].get("access") and SocialLogin.objects.filter(user=lead.user,
                                                                                    subject="g-sub-1").exists(), b)
        s, b = login(lead.user)
        check("password sign-in still works (code asked: own choice on)", s == 200
              and b["data"].get("two_factor_required"), b)
        post(CO, "accounts/security/settings/", {"employee_2fa": "REQUIRED"})
        s, b = glogin(gtoken(lead.user.email))
        check("REQUIRED rule: Google sign-in still asks for the code", s == 200
              and b["data"].get("two_factor_required") and b["data"]["channel"] == "EMAIL", b)
        s, b = glogin(gtoken(lead.user.email, sub="g-sub-OTHER"))
        check("another Google account with the same email cannot use the login", s == 403
              and b["data"]["reason"] == "OTHER_GOOGLE_ACCOUNT", b)
        post(CO, "accounts/security/settings/", {"allow_google_login": False, "employee_2fa": "OFF"})
        s, b = glogin(gtoken(lead.user.email))
        check("company switched Google off: 403", s == 403 and b["data"]["reason"] == "GOOGLE_OFF_FOR_COMPANY", b)
        post(CO, "accounts/security/settings/", {"allow_google_login": True})
        plat.google_login_enabled = False
        plat.save()
        s, b = glogin(gtoken(lead.user.email))
        check("platform switched Google off: 403", s == 403 and b["data"]["reason"] == "GOOGLE_OFF", b)
        plat.google_login_enabled = True
        plat.save()
        s, b = post(CL, "accounts/security/my/")
        check("security/my: google_available + google_linked + has_password", b["data"]["google_available"]
              and b["data"]["google_linked"] and b["data"]["has_password"], b["data"])
        s, b = post(CL, "accounts/security/my/google/unlink/", {"password": "wrong"})
        check("unlink needs the password", s == 400, b)
        s, b = post(CL, "accounts/security/my/google/unlink/", {"password": PWD})
        check("unlink removes the link", s == 200 and not SocialLogin.objects.filter(user=lead.user).exists(), b)
        s, b = glogin(gtoken(lead.user.email))
        check("Google again links again", s == 200 and SocialLogin.objects.filter(user=lead.user).exists(), b)
        old_email = lead.user.email
        lead.user.email = f"b61_new_{tag}@x.test"
        lead.user.save(update_fields=["email"])
        s, b = glogin(gtoken(old_email))
        check("login email changed: old Google account no longer signs in, link removed", s == 404
              and not SocialLogin.objects.filter(user=lead.user).exists(), b)
        lead.user.refresh_from_db()
        UserSecurity.objects.filter(user=lead.user).update(locked_until=timezone.now() + timedelta(minutes=5))
        s, b = glogin(gtoken(lead.user.email, sub="g-sub-new"))
        check("locked login: Google refused too", s == 403, b)
        UserSecurity.objects.filter(user=lead.user).update(locked_until=None)

        # ================= 7. sign-up with Google
        cfg = PlatformSubscriptionSettings.get()
        cfg.signup_mode = "OPEN"
        if cfg.default_plan_id is None:
            cfg.default_plan = Plan.objects.filter(is_active=True).first()
        cfg.save()
        s, b = post(anon, "subscriptions/public/plans/")
        check("public plans: google_signup_open", s == 200 and b["data"]["google_signup_open"] is True, b.get("data"))
        gmail = f"founder_{tag}@gmail.test"
        info = gtoken(gmail, sub=f"g-founder-{tag}")

        def gsignup(**data):
            with mock.patch.object(google_auth, "_decode", return_value=info):
                return post(anon, "subscriptions/signup/google/", {"id_token": "x", **data})

        s, b = gsignup(organization_name="", mobile="12", accept_terms=False)
        check("Google sign-up validated (company, mobile, terms)", s == 400 and {"organization_name", "mobile",
              "accept_terms"} <= set(b.get("errors", {})), b)
        s, b = gsignup(organization_name=f"B61 Google Co {tag}", mobile=f"98{dg}61610"[:10], accept_terms=True)
        u = User.objects.filter(email=gmail).first()
        check("Google sign-up: company + owner, signed in, no password yet, Google linked",
              s == 201 and b["data"].get("access") and b["data"]["has_password"] is False and u
              and not u.has_usable_password() and SocialLogin.objects.filter(user=u).exists()
              and Organization.objects.filter(owner=u).exists(), b)
        s, b = gsignup(organization_name=f"B61 Google Co2 {tag}", mobile=f"98{dg}61611"[:10], accept_terms=True)
        check("same Google email again: 409 sign in instead", s == 409, b)
        s, b = post(anon, "subscriptions/signup/start/", {"organization_name": f"B61 X {tag}", "first_name": "X",
                                                          "email": gmail, "mobile": f"98{dg}61612"[:10],
                                                          "password": "Strong#Pass2026", "accept_terms": True})
        check("normal sign-up with that email: refused (one email = one account)", s == 400
              and "email" in b.get("errors", {}), b)
        s, b = glogin(info)
        check("Google sign-up owner signs in with Google", s == 200 and b["data"].get("access"), b)
        s, b = post(client(u), "accounts/security/my/google/unlink/", {"password": ""})
        check("cannot unlink Google before setting a password", s == 400 and "Set a password" in b["message"], b)
        u.set_password(PWD)
        u.save()
        s, b = post(anon, "accounts/login/", {"username": gmail, "password": PWD})
        check("after setting a password: password sign-in works too", s == 200 and (b["data"].get("access")
              or b["data"].get("two_factor_required")), b)
        plat.google_signup_enabled = False
        plat.save()
        info = gtoken(f"other_{tag}@gmail.test", sub=f"g-o-{tag}")
        s, b = gsignup(organization_name=f"B61 G3 {tag}", mobile=f"98{dg}61613"[:10], accept_terms=True)
        check("platform switched Google sign-up off: 403", s == 403, b)
        plat.google_signup_enabled = True
        plat.save()
        s, b = post(CS, "accounts/su/security/settings/", {"google_signup_enabled": False})
        check("SU settings: google switches + google_configured", s == 200 and b["data"]["google_signup_enabled"] is False
              and b["data"]["google_configured"] is True, b.get("data"))
        post(CS, "accounts/su/security/settings/", {"google_signup_enabled": True})

    # ================= 8. clean-up
    old = timezone.now() - timedelta(days=8)
    e1 = EmailOTP.objects.create(email=f"old_{tag}@x.test", otp="h1$x", expires_at=old)
    EmailOTP.objects.filter(id=e1.id).update(created_at=old)
    c1 = LoginChallenge.objects.create(token=f"old-{tag}", user=plain.user, code_hash="!", expires_at=old,
                                       last_sent_at=old)
    LoginChallenge.objects.filter(id=c1.id).update(created_at=old)
    fresh = EmailOTP.objects.create(email=f"new_{tag}@x.test", otp="h1$y", expires_at=timezone.now())
    res = security.cleanup_codes(days=7)
    check("clean-up: old codes + challenges deleted, fresh kept", not EmailOTP.objects.filter(id=e1.id).exists()
          and not LoginChallenge.objects.filter(id=c1.id).exists() and EmailOTP.objects.filter(id=fresh.id).exists()
          and res["email_codes"] >= 1, res)
    from app.accounts.tasks import security_codes_cleanup_task
    check("clean-up task runs", isinstance(security_codes_cleanup_task(), dict))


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
print(f"\nBatch 61: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
