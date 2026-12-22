"""
Batch 56 checks: public sign-up (closed by default, validation, email code, tries, resend, expiry, company + owner +
trial + accepted terms, signed in), Terms / Privacy versions and re-acceptance, company data export (ZIP, owner only,
expiry), deletion of a closed company's data after the retention period (preview, confirmation, what is deleted /
kept, logins anonymised), daily warnings. Storage and email are mocked; everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch56.py').read())"
"""
import io
import json
import sys
import traceback
import zipfile
from datetime import date, timedelta
from decimal import Decimal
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
    if r.get("Content-Type", "").startswith("application/zip"):
        return r.status_code, {"zip": r.content}
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from app.subscriptions import dataprivacy, signup
    from app.subscriptions.models import (DataExport, Invoice, LegalAcceptance, LegalDocument, OrganizationPurge,
                                          PlatformSubscriptionSettings, SignupRequest, Subscription, SubscriptionEvent)
    from app.subscriptions.services import seed_default_plans
    from app.subscriptions.views import SignupThrottle

    seed_default_plans()
    thr = mock.patch.object(SignupThrottle, "allow_request", return_value=True)
    thr.start()
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    anon = APIClient()
    sup = User.objects.create(username=f"b56_su_{tag}", email=f"b56_su_{tag}@x.test", mobile=f"56{dg}00001",
                              role=admin_role, is_superuser=True)
    CS = APIClient()
    CS.force_authenticate(sup)
    cfg = PlatformSubscriptionSettings.get()
    cfg.public_signup_enabled = False
    cfg.save()

    # ================= 1. public pages; sign-up closed by default
    s, body = post(anon, "subscriptions/public/plans/")
    check("public plans without a token", s == 200 and body["data"]["signup_open"] is False
          and len(body["data"]["plans"]) >= 3, body)
    good = {"organization_name": f"B56 Signup {tag}", "first_name": "Asha", "last_name": "K",
            "email": f"asha_{tag}@x.test", "mobile": f"+91 76{dg}00002", "password": "Strong#Pass2026",
            "accept_terms": True}
    s, body = post(anon, "subscriptions/signup/start/", good)
    check("sign-up closed until the super admin opens it (403)", s == 403, body)
    s, body = post(CS, "subscriptions/su/settings/", {"public_signup_enabled": True, "data_retention_days": 90,
                                                      "deletion_warning_days": "30,7"})
    check("super admin opens sign-up", s == 200 and body["data"]["public_signup_enabled"] is True, body)

    # ================= 2. legal documents
    s, body = post(CS, "subscriptions/su/legal/publish/", {"kind": "TERMS", "version": f"t1{tag}", "title": "Terms"})
    check("publish needs text or a URL", s == 400 and "content" in body.get("errors", {}), body)
    post(CS, "subscriptions/su/legal/publish/", {"kind": "TERMS", "version": f"t1{tag}", "title": "Terms",
                                                 "content": "Be nice."})
    post(CS, "subscriptions/su/legal/publish/", {"kind": "PRIVACY", "version": f"p1{tag}", "title": "Privacy",
                                                 "url": "https://example.com/privacy"})
    s, body = post(anon, "subscriptions/public/legal/")
    kinds = {d["kind"]: d["version"] for d in body.get("data") or []}
    check("public legal: current Terms + Privacy", kinds == {"TERMS": f"t1{tag}", "PRIVACY": f"p1{tag}"}, kinds)

    # ================= 3. validation
    s, body = post(anon, "subscriptions/signup/start/", {**good, "accept_terms": False, "email": "bad",
                                                         "mobile": "123", "password": "123"})
    errs = body.get("errors", {})
    check("start: terms, email, mobile and password checked",
          s == 400 and {"accept_terms", "email", "mobile", "password"} <= set(errs), errs)
    s, body = post(anon, "subscriptions/signup/start/", {**good, "email": sup.email})
    check("start: existing email refused", s == 400 and "email" in body.get("errors", {}), body)

    # ================= 4. codes: wrong tries, resend, expiry
    with mock.patch.object(signup.secrets, "randbelow", return_value=123456):
        s, body = post(anon, "subscriptions/signup/start/", good)
    token = (body.get("data") or {}).get("signup_token")
    req = SignupRequest.objects.get(token=token)
    check("start: 201, request kept with a hashed password and code",
          s == 201 and req.status == "PENDING" and req.password_hash.startswith(("pbkdf2", "argon2", "bcrypt"))
          and "123456" not in req.otp_hash and req.mobile == f"76{dg}00002", body)
    s, body = post(anon, "subscriptions/signup/verify/", {"signup_token": token, "code": "000000"})
    check("wrong code: tries left shown", s == 400 and "4 tries left" in body["message"], body)
    s, body = post(anon, "subscriptions/signup/resend/", {"signup_token": token})
    check("resend within a minute refused (429)", s == 429, body)
    SignupRequest.objects.filter(id=req.id).update(last_sent_at=timezone.now() - timedelta(minutes=2))
    with mock.patch.object(signup.secrets, "randbelow", return_value=654321):
        s, body = post(anon, "subscriptions/signup/resend/", {"signup_token": token})
    check("resend after a minute: new code, tries reset", s == 200
          and SignupRequest.objects.get(id=req.id).attempts == 0, body)
    s, body = post(anon, "subscriptions/signup/verify/", {"signup_token": token, "code": "123456"})
    check("the old code no longer works", s == 400, body)
    SignupRequest.objects.filter(id=req.id).update(attempts=5)
    s, body = post(anon, "subscriptions/signup/verify/", {"signup_token": token, "code": "654321"})
    check("5 wrong tries: blocked (429)", s == 429, body)
    SignupRequest.objects.filter(id=req.id).update(attempts=0, created_at=timezone.now() - timedelta(hours=25))
    s, body = post(anon, "subscriptions/signup/verify/", {"signup_token": token, "code": "654321"})
    check("older than 24 hours: expired (410)", s == 410, body)

    # ================= 5. success
    with mock.patch.object(signup.secrets, "randbelow", return_value=111111):
        s, body = post(anon, "subscriptions/signup/start/", good)
    token = body["data"]["signup_token"]
    s, body = post(anon, "subscriptions/signup/verify/", {"signup_token": token, "code": "111111"})
    d = body.get("data") or {}
    org = Organization.objects.filter(organization_name=good["organization_name"]).first()
    owner = User.objects.filter(email=good["email"]).first()
    check("verify: company + owner + membership + tokens",
          s == 201 and d.get("access") and org and owner and org.owner_id == owner.id
          and OrganizationMembership.objects.filter(organization=org, user=owner, is_active=True).exists()
          and owner.check_password(good["password"]), body)
    sub = Subscription.objects.filter(organization=org).first()
    check("verify: trial of the default plan, access roles + settings seeded",
          sub and sub.status == "TRIAL" and AccessRole.objects.filter(organization=org).exists(), sub)
    check("verify: Terms + Privacy acceptance recorded with the versions",
          LegalAcceptance.objects.filter(user=owner, organization=org).count() == 2
          and SignupRequest.objects.get(token=token).status == "DONE")
    CO = APIClient()
    CO.credentials(HTTP_AUTHORIZATION=f"Bearer {d['access']}")
    s, body = post(CO, "accounts/my-profile/")
    check("the new owner is signed in; nothing to accept", s == 200
          and body["data"]["plan_access"]["legal_to_accept"] == [] and body["data"]["is_org_owner"], body)
    s, body = post(anon, "subscriptions/signup/verify/", {"signup_token": token, "code": "111111"})
    check("a finished sign-up cannot be used again", s == 410, body)

    # ================= 6. new Terms version -> owner asked again
    post(CS, "subscriptions/su/legal/publish/", {"kind": "TERMS", "version": f"t2{tag}", "title": "Terms v2",
                                                 "content": "Be nicer."})
    s, body = post(CO, "subscriptions/my-access/")
    check("new Terms version: owner must accept it", body["data"]["legal_to_accept"] == ["TERMS"], body)
    s, body = post(CO, "subscriptions/legal/accept/", {"kinds": ["TERMS"]})
    check("legal/accept clears it", s == 200 and body["data"]["legal_to_accept"] == [], body)
    check("only one current Terms", LegalDocument.objects.filter(kind="TERMS", is_current=True).count() == 1)

    # ================= 7. data export
    n = [0]

    def employee(name, login=False):
        n[0] += 1
        u = None
        if login:
            u = User.objects.create(username=f"b56_{name}_{tag}", email=f"b56_{name}_{tag}@x.test",
                                    mobile=f"86{dg}{n[0]:05d}"[:10], role=emp_role)
            OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B56-{name}-{tag}", user=u, employment_status="ACTIVE",
                                       joining_date=date(2024, 1, 1), mobile=f"96{dg}{n[0]:05d}"[:10],
                                       pan_number="ABCDE1234F", profile_photo=f"employees/profile/b56_{tag}_{name}.jpg")
    e1 = employee("e1", login=True)
    employee("e2")
    s, body = post(CO, "subscriptions/data-export/request/")
    ex = DataExport.objects.filter(organization=org).first()
    s2, b2 = post(CO, "subscriptions/data-export/request/")
    check("export requested (owner); a second one while preparing refused",
          s == 201 and ex and ex.status == "QUEUED" and s2 == 400, (body, b2))
    CE = APIClient()
    CE.force_authenticate(e1.user)
    s, body = post(CE, "subscriptions/data-export/request/")
    check("an employee cannot export company data", s == 403, s)
    saved = {}

    def fake_save(key, data):
        saved[key] = data
        return key

    with mock.patch.object(dataprivacy, "save_file", side_effect=fake_save), \
            mock.patch("app.communications.notification_service.notify"):
        dataprivacy.build_export(ex)
    ex.refresh_from_db()
    z = zipfile.ZipFile(io.BytesIO(saved.get(ex.file_key, b"")))
    names = z.namelist()
    emps = json.loads(z.read("data/employees.Employee.json")) if "data/employees.Employee.json" in names else []
    logins = json.loads(z.read("data/logins.json"))
    check("export ZIP: tables, logins (no passwords), company, files list, README",
          ex.status == "DONE" and len(emps) == 2 and "README.txt" in names and "files.csv" in names
          and "data/company.json" in names and all("password" not in r for r in logins)
          and ex.summary["tables"]["employees.Employee"] == 2 and ex.summary["files"] >= 2, (ex.error, names[:8]))
    with mock.patch.object(dataprivacy, "open_file", return_value=io.BytesIO(saved[ex.file_key])):
        s, body = post(CO, "subscriptions/data-export/download/", {"export_id": ex.id})
    check("owner downloads the ZIP", s == 200 and body.get("zip", b"")[:2] == b"PK", s)
    DataExport.objects.filter(id=ex.id).update(expires_at=timezone.now() - timedelta(minutes=1))
    with mock.patch.object(dataprivacy, "delete_files", return_value=({ex.file_key}, 0)) as df:
        dataprivacy.expire_exports()
    check("expired export: file removed, status EXPIRED", df.called and
          DataExport.objects.get(id=ex.id).status == "EXPIRED")

    # ================= 8. deletion of a closed company's data
    inv = Invoice.objects.create(organization=org, kind="MANUAL", status="PAID", number=f"T/{tag}", lines=[],
                                 subtotal=Decimal("10"), total=Decimal("11.80"), issued_on=TODAY, due_on=TODAY)
    s, body = post(CS, "subscriptions/su/deletion/preview/", {"organization_id": org.id})
    check("preview of an open company: NOT_CLOSED", s == 200 and body["data"]["state"] == "NOT_CLOSED", body)
    s, body = post(CS, "subscriptions/su/deletion/run/", {"organization_id": org.id, "confirm_name": org.organization_name,
                                                          "reason": "x"})
    check("an open company's data cannot be deleted", s == 400, body)
    Organization.objects.filter(id=org.id).update(status="CLOSED", is_active=False,
                                                  status_changed_at=timezone.now() - timedelta(days=10))
    org.refresh_from_db()
    s, body = post(CS, "subscriptions/su/deletion/run/", {"organization_id": org.id, "confirm_name": org.organization_name,
                                                          "reason": "Asked"})
    check("inside the retention period: refused with the date", s == 400 and "retention" in body["message"], body)
    with mock.patch("app.communications.notification_service.notify"):
        out = dataprivacy.deletion_daily(on=TODAY + timedelta(days=73))
        dataprivacy.deletion_daily(on=TODAY + timedelta(days=73))
    check("daily: one warning when 7 days are left", SubscriptionEvent.objects.filter(
        organization=org, event_type="DELETION_WARNING").count() == 1, out)
    Organization.objects.filter(id=org.id).update(status_changed_at=timezone.now() - timedelta(days=100))
    org.refresh_from_db()
    with mock.patch("app.communications.notification_service.notify"):
        dataprivacy.deletion_daily()
    check("daily: deletion due -> super admins told", SubscriptionEvent.objects.filter(
        organization=org, event_type="DELETION_DUE").exists())
    s, body = post(CS, "subscriptions/su/deletion/preview/", {"organization_id": org.id})
    p = body.get("data") or {}
    check("preview: DUE, rows per table, files, logins to anonymise, kept tables",
          p.get("state") == "DUE" and p["rows"].get("employees.Employee") == 2 and p["files"] >= 2
          and p["logins_to_anonymise"] == 2 and "subscriptions.Invoice" in p["kept"], p)
    s, body = post(CS, "subscriptions/su/deletion/run/", {"organization_id": org.id, "confirm_name": "wrong",
                                                          "reason": "Asked"})
    check("wrong typed name refused", s == 400 and "confirm_name" in body.get("errors", {}), body)
    s, body = post(CS, "subscriptions/su/deletion/run/", {"organization_id": org.id, "confirm_name": org.organization_name,
                                                          "reason": "Owner asked; retention over"})
    purge = OrganizationPurge.objects.filter(organization=org).first()
    check("deletion started (record kept)", s == 201 and purge and purge.status == "QUEUED", body)
    with mock.patch.object(dataprivacy, "delete_files", side_effect=lambda keys: (set(keys), 0)) as df:
        dataprivacy.run_purge(purge)
    purge.refresh_from_db()
    org.refresh_from_db()
    owner.refresh_from_db()
    check("deletion DONE: employees and settings gone, files deleted",
          purge.status == "DONE" and not Employee.objects.filter(organization=org).exists()
          and not AccessRole.objects.filter(organization=org).exists() and purge.files_deleted >= 2,
          (purge.status, purge.error, purge.summary.get("not_deleted")))
    check("company anonymised; logins anonymised and off; memberships gone",
          org.organization_name == f"Deleted company {org.id}" and not owner.is_active
          and owner.email.endswith("@deleted.invalid") and not owner.has_usable_password()
          and not OrganizationMembership.objects.filter(organization=org).exists(), (org.organization_name, owner.email))
    check("kept: invoices, subscription history, the deletion record",
          Invoice.objects.filter(id=inv.id).exists() and SubscriptionEvent.objects.filter(organization=org).exists()
          and OrganizationPurge.objects.filter(id=purge.id, status="DONE").exists())
    s, body = post(CS, "subscriptions/su/deletion/run/", {"organization_id": org.id, "confirm_name": org.organization_name,
                                                          "reason": "again"})
    check("already deleted: refused", s == 400 and "already" in body["message"], body)
    s, body = post(CS, "subscriptions/su/deletion/list/")
    check("deletion list + history", s == 200 and any(h["id"] == purge.id for h in body["data"]["history"]), body)
    s, body = post(CS, "subscriptions/su/signups/list/", {"search": tag})
    check("super admin sees sign-ups", s == 200 and any(r["status"] == "DONE" for r in body["data"]), body)
    thr.stop()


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
print(f"\nBatch 56: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
