"""
Batch 41 checks: audit log APIs (company scoped, masking, changes, record history, summary, sign-ins,
CSV export, my activity, super admin, back-fill, purge, failed sign-ins) and branded emails (OTP, account,
employee account, shared layout, logo, plain-text part). Mail goes to Django's in-memory outbox.
Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch41.py').read())"
"""
import sys
import traceback
from datetime import date, timedelta
from io import StringIO
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from django.core import mail
from django.core.management import call_command
from django.db import transaction
from django.test.utils import override_settings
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
        return r.status_code, r.json(), r
    except Exception:
        return r.status_code, {}, r


def run():
    from app.audit.models import ActivityLog
    from app.audit.services import log_activity

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role, **kw):
        n[0] += 1
        u = User.objects.create(username=f"b41_{name}_{tag}", email=f"b41_{name}_{tag}@x.test",
                                mobile=f"41{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title(), **kw)
        u.set_password("Secret#123")
        u.save()
        return u

    def make_org(label):
        owner = user(f"owner{label}", admin_role)
        org = Organization.objects.create(organization_name=f"B41{label} {tag}", owner=owner)
        OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
        seed_organization_defaults(org)
        return org, owner

    org, owner = make_org("a")
    org2, owner2 = make_org("b")
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B41-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2024, 1, 1))

    hr = employee("hr", roles["HR Manager"])
    plain = employee("plain")
    su = user("su", admin_role, is_superuser=True)
    anon = APIClient()

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CO, CO2, CH, CE, CS = (client(x) for x in (owner, owner2, hr.user, plain.user, su))

    # ================= audit: company on every entry, failed sign-ins
    with mock.patch("rest_framework.throttling.SimpleRateThrottle.allow_request", return_value=True):
        s, _, _ = post(anon, "accounts/login/", {"username": plain.user.username, "password": "wrong"})
        s2, _, _ = post(anon, "accounts/login/", {"username": f"nobody_{tag}", "password": "x"})
        s3, _, _ = post(anon, "accounts/login/", {"username": plain.user.username, "password": "Secret#123"})
    fail = ActivityLog.objects.filter(action="LOGIN_FAILED", user=plain.user).first()
    check("wrong password: LOGIN_FAILED for that user, in their company", s == 401 and fail
          and fail.organization_id == org.id and "wrong password" in fail.description, fail and fail.description)
    unknown = ActivityLog.objects.filter(action="LOGIN_FAILED", description__contains=f"nobody_{tag}").first()
    check("unknown account: LOGIN_FAILED at platform level (no company)", s2 == 401 and unknown
          and unknown.organization_id is None, unknown)
    ok = ActivityLog.objects.filter(action="LOGIN", user=plain.user).first()
    check("successful sign-in gets the company automatically", s3 == 200 and ok and ok.organization_id == org.id, ok)

    req = SimpleNamespace(user=hr.user, data={}, META={"REMOTE_ADDR": "10.0.0.9", "HTTP_USER_AGENT": "Mozilla/5.0 (Windows NT 10.0) Chrome/120"},
                          method="POST", path="/employees/update/", get_full_path=lambda: "/employees/update/")
    e1 = log_activity(request=req, action="UPDATE", module="EMPLOYEE", object_type="Employee", object_id=plain.id,
                      description="Bank details changed",
                      old_data={"bank_account_number": "111122223333", "designation": "Clerk", "password": "x"},
                      new_data={"bank_account_number": "999988887777", "designation": "Senior clerk"})
    e2 = log_activity(request=req, action="UPDATE", module="EMPLOYEE", object_type="Employee", object_id=plain.id,
                      description="Phone changed", old_data={"phone": "1"}, new_data={"phone": "2"})
    other = log_activity(user=owner2, action="CREATE", module="PAYROLL", description=f"other company {tag}")
    check("log_activity fills the company from the user", e1.organization_id == org.id and other.organization_id == org2.id)

    # ================= list / permissions / isolation
    s, b, _ = post(CH, "audit/list/")
    check("HR Manager cannot read the audit log (owner only by default)", s == 403, s)
    s, b, _ = post(CE, "audit/list/")
    check("plain employee 403", s == 403, s)
    s, b, _ = post(CO, "audit/list/", {"module": "EMPLOYEE", "page": 1})
    ids = [r["id"] for r in b.get("data", [])]
    check("owner: list filtered by module, newest first, paged", s == 200 and ids[:2] == [e2.id, e1.id]
          and b["pagination"]["total"] == 2 and b["data"][0]["user"]["employee_code"] == hr.employee_code
          and b["data"][0]["device"] == "Chrome on Windows", b)
    s, b, _ = post(CO, "audit/list/", {"search": f"other company {tag}"})
    check("another company's entries are not visible", s == 200 and b["data"] == [], b)
    s, b, _ = post(CO, "audit/list/", {"action": ["LOGIN", "LOGIN_FAILED"], "employee_id": plain.id})
    check("filter by several actions + employee", {r["action"] for r in b["data"]} == {"LOGIN", "LOGIN_FAILED"}, b)
    s, b, _ = post(CO, "audit/list/", {"date_from": "bad"})
    check("bad date -> 400", s == 400, b)

    # ================= detail: masking + changes
    s, b, _ = post(CO, "audit/detail/", {"log_id": e1.id})
    d = b.get("data") or {}
    ch = {c["field"]: c for c in d.get("changes", [])}
    check("detail: bank account masked (last 4 only), password hidden, changed fields listed",
          s == 200 and d["new_data"]["bank_account_number"] == "********7777"
          and d["old_data"]["password"] == "********" and set(ch) == {"bank_account_number", "designation", "password"}
          and ch["designation"]["new"] == "Senior clerk" and d["request_path"] == "/employees/update/", d)
    s, b, _ = post(CO2, "audit/detail/", {"log_id": e1.id})
    check("detail of another company's entry -> 404", s == 404, s)

    # ================= record history
    s, b, _ = post(CO, "audit/record-history/", {"object_type": "employee", "object_id": plain.id})
    ent = b.get("data", {}).get("entries", [])
    check("record history: oldest first with changes", s == 200 and [x["id"] for x in ent] == [e1.id, e2.id]
          and ent[1]["changes"] == [{"field": "phone", "old": "1", "new": "2"}], b)
    s, b, _ = post(CO, "audit/record-history/", {})
    check("record history needs type and id", s == 400, b)

    # ================= summary / logins
    for _ in range(3):
        log_activity(request=SimpleNamespace(user=None, data={}, META={"REMOTE_ADDR": "203.0.113.7"}, method="POST",
                                             path="/accounts/login/", get_full_path=lambda: "/accounts/login/"),
                     user=plain.user, action="LOGIN_FAILED", module="AUTH", description="wrong password")
    s, b, _ = post(CO, "audit/summary/")
    d = b.get("data") or {}
    check("summary: totals, failed sign-ins with the top IP", s == 200 and d["failed_sign_ins"] == 4
          and d["failed_by_ip"][0] == {"ip_address": "203.0.113.7", "count": 3} and d["sign_ins"] >= 1
          and d["by_action"].get("UPDATE") == 2 and d["by_day"], d)
    s, b, _ = post(CO, "audit/logins/", {"employee_id": plain.id, "failed_only": True})
    check("sign-in history: failed only", s == 200 and len(b["data"]) == 4
          and all(r["action"] == "LOGIN_FAILED" for r in b["data"]), b)

    # ================= export
    today = timezone.localdate()
    s, b, r = post(CO, "audit/export/", {"date_from": str(today - timedelta(days=200)), "date_to": str(today)})
    check("export: at most 93 days", s == 400, b)
    s, b, r = post(CO, "audit/export/", {"date_from": str(today), "date_to": str(today), "module": "EMPLOYEE"})
    body = r.content.decode("utf-8-sig") if s == 200 else ""
    check("export: CSV with header, masked-safe changed fields, and the export itself is audited",
          s == 200 and r["Content-Type"].startswith("text/csv") and body.splitlines()[0].startswith("Time,User")
          and "bank_account_number" in body and "999988887777" not in body
          and ActivityLog.objects.filter(organization=org, module="AUDIT", action="DOWNLOAD").exists(), body[:300])
    s, b, r = post(CE, "audit/export/", {"date_from": str(today), "date_to": str(today)})
    check("export needs audit.export", s == 403, s)

    # ================= my activity / super admin
    s, b, _ = post(CE, "audit/my/activity/")
    check("my activity: only my sign-in events", s == 200 and b["data"]
          and all(x["action"] in ("LOGIN", "LOGIN_FAILED", "LOGOUT", "PASSWORD_CHANGE") for x in b["data"])
          and len(b["data"]) == ActivityLog.objects.filter(user=plain.user, action__in=("LOGIN", "LOGIN_FAILED")).count(), b)
    s, b, _ = post(CO, "audit/su/list/")
    check("super admin list: owner 403", s == 403, s)
    s, b, _ = post(CS, "audit/su/list/", {"organization_id": "none", "search": f"nobody_{tag}"})
    check("super admin: platform-level entries (organization none)", s == 200 and len(b["data"]) == 1
          and b["data"][0]["organization"] is None, b)
    s, b, _ = post(CS, "audit/su/list/", {"organization_id": org2.id})
    check("super admin: filter one company", s == 200 and all(x["organization"]["id"] == org2.id for x in b["data"])
          and b["data"], b)

    # ================= back-fill, purge
    old = ActivityLog.objects.create(user=hr.user, action="UPDATE", module="OLD", description="before batch 41")
    multi = user("multi")
    OrganizationMembership.objects.create(organization=org, user=multi, is_active=True)
    OrganizationMembership.objects.create(organization=org2, user=multi, is_active=True)
    amb = ActivityLog.objects.create(user=multi, action="UPDATE", module="OLD")
    out = StringIO()
    call_command("backfill_audit_organization", stdout=out)
    old.refresh_from_db()
    amb.refresh_from_db()
    check("back-fill: single-company user gets the company; a user in two companies stays platform level",
          old.organization_id == org.id and amb.organization_id is None, out.getvalue())
    ActivityLog.objects.filter(id=old.id).update(created_at=timezone.now() - timedelta(days=400))
    out = StringIO()
    call_command("purge_audit_logs", "--dry-run", stdout=out)
    still = ActivityLog.objects.filter(id=old.id).exists()
    call_command("purge_audit_logs", stdout=StringIO())
    check("purge: dry run keeps, real run deletes entries older than 365 days; recent ones stay",
          still and not ActivityLog.objects.filter(id=old.id).exists() and ActivityLog.objects.filter(id=e1.id).exists())

    # ================= emails
    from app.accounts.services import send_otp_email, send_user_registration_email
    from app.employees.services import _send_employee_account_email
    from common.emails import render_branded

    with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
                           DEFAULT_FROM_EMAIL="no-reply@x.test", FRONTEND_URL="https://app.x.test"):
        mail.outbox = []
        send_otp_email(plain.user.email, "482915", "FORGOT_PASSWORD")
        m = mail.outbox[0]
        html = m.alternatives[0][0]
        check("OTP email: purpose subject with company, HTML with the big code + warning, plain text too",
              m.subject == f"Reset your password - {org.organization_name}" and "482915" in html
              and "Keep this code private" in html and "expires in <strong>5 minutes</strong>" in html
              and "482915" in m.body and "Project Management ERP" not in html + m.subject
              and "#173b67" in html, (m.subject, m.body))
        mail.outbox = []
        send_otp_email(f"stranger_{tag}@x.test", "111222", "EMAIL_VERIFICATION")
        m = mail.outbox[0]
        check("OTP for an unknown email: product name, verification wording", m.subject.startswith("Verify your email - ")
              and "Confirm this email address" in m.alternatives[0][0], m.subject)
        mail.outbox = []
        with mock.patch("rest_framework.throttling.SimpleRateThrottle.allow_request", return_value=True):
            s, b, _ = post(anon, "accounts/send-otp/", {"email": plain.user.email, "purpose": "LOGIN"})
        check("send-otp API sends the branded email", s == 200 and len(mail.outbox) == 1
              and mail.outbox[0].subject.startswith("Your sign-in code") and mail.outbox[0].alternatives, (s, b))

        mail.outbox = []
        send_user_registration_email(plain.user, "Temp#999")
        m = mail.outbox[0]
        check("registration email: shared layout, no old 'Project Management ERP' name",
              "Temp#999" in m.alternatives[0][0] and "Project Management ERP" not in m.alternatives[0][0] + m.subject + m.body
              and "Sign in" in m.alternatives[0][0], m.subject)
        mail.outbox = []
        _send_employee_account_email(plain.user.id, "Init#1", plain.id)
        m = mail.outbox[0]
        h = m.alternatives[0][0]
        check("employee account email: company, employee code, sign-in button, plain text",
              org.organization_name in h and plain.employee_code in h and "https://app.x.test/login" in h
              and plain.employee_code in m.body and m.subject == f"Your employee account - {org.organization_name}", m.subject)

        with mock.patch("common.emails._logo", return_value=(b"\x89PNG\r\n\x1a\nfake", "logo.png", "png")):
            mail.outbox = []
            send_otp_email(plain.user.email, "777000", "LOGIN")
            m = mail.outbox[0]
        check("company logo shown inline (cid:company_logo attached)", "cid:company_logo" in m.alternatives[0][0]
              and any(getattr(a, "get", lambda *_: None)("Content-ID") == "<company_logo>" for a in m.attachments),
              [type(a) for a in m.attachments])
        html, text, _ = render_branded("email/otp.html", {"otp": "1", "purpose_title": "T", "purpose_text": "x",
                                                          "minutes": 5})
        check("without a company: product name in header and footer", "My Office HRMS" in html
              or "Sent by" in html, html[:200])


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
    print(f"\nBatch 41: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
