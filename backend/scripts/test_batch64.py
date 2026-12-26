"""
Batch 64 checks: public links from .env, forgot password asks for the authenticator code, default Self client,
asset documents + expiry reminder, project payment plan / receive payment / Overdue / automatic reminders,
overtime shown next to late, attendance register totals + summary. Rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch64.py', encoding='utf-8').read())"
"""
import sys
import traceback
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from unittest import mock
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import RequestFactory, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {str(detail)[:700]}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, fmt="json"):
    r = c.post("/" + url, data or {}, format=fmt)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from app.accounts import views as acc_views
    from app.accounts.models import EmailOTP, Organization, OrganizationMembership, Role, User, UserSecurity
    from app.accounts.security import new_recovery_codes, otp_hash
    from app.accounts.services import seed_organization_defaults
    from app.assets.models import Asset, AssetCategory, AssetDocument
    from app.attendance.models import AttendanceRecord
    from app.attendance.services import build_attendance_register, register_to_report
    from app.clients.models import Client
    from app.clients.services import ensure_self_client
    from app.employees.models import Employee
    from app.payments import plans
    from app.payments.models import PaymentReminderLog, ProjectPayment, ProjectPaymentTransaction
    from app.projects.models import Project

    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    owner = User.objects.create(username=f"b64_o_{tag}", email=f"b64_o_{tag}@x.test", mobile=f"72{dg}00001",
                                role=role)
    org = Organization.objects.create(organization_name=f"B64 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    emp = Employee.objects.create(organization=org, first_name="Ravi", last_name="T", employee_code=f"R-{tag}",
                                  user=owner, employment_status="ACTIVE", joining_date=date(2024, 1, 1),
                                  mobile=f"73{dg}00001")
    C = APIClient()
    C.force_authenticate(owner)
    today = timezone.localdate()

    # ---------------------------------------------------------------- 1. public links
    from app.accounts.password_setup import base_url
    from app.recruitment.openings import careers_url
    from common.links import public_base, public_url
    req = RequestFactory().get("/", HTTP_HOST="api.internal.test")
    with override_settings(PUBLIC_BACKEND_URL="https://connect.example.com/"):
        check("PUBLIC_BACKEND_URL wins over the request host", public_base(req) == "https://connect.example.com"
              and public_url("/recruitment/jobs/x/", req) == "https://connect.example.com/recruitment/jobs/x/",
              public_url("/x/", req))
        check("set-password links use it too (with and without a request)",
              base_url(req) == base_url() == "https://connect.example.com", (base_url(req), base_url()))
        page = mock.Mock(slug="acme")
        check("careers / job links use it", careers_url(req, page, "R1")
              == "https://connect.example.com/recruitment/careers/acme/?ref=R1", careers_url(req, page))
    with override_settings(PUBLIC_BACKEND_URL=""):
        check("empty -> request host, as before", public_base(req) == "http://api.internal.test", public_base(req))
        check("no request and nothing set -> relative path", public_url("x/") == "/x/", public_url("x/"))

    # ---------------------------------------------------------------- 2. forgot password + authenticator
    import pyotp
    anon = APIClient()
    with mock.patch.object(acc_views.ForgotPasswordAPIView, "throttle_classes", []), \
            mock.patch.object(acc_views.VerifyOTPAPIView, "throttle_classes", []):
        def otp_for(email):
            EmailOTP.objects.create(email=email, otp=otp_hash(email, "123456"), purpose="FORGOT_PASSWORD",
                                    expires_at=timezone.now() + timedelta(minutes=10))
            return post(anon, "accounts/verify-otp/", {"email": email, "otp": "123456", "purpose": "FORGOT_PASSWORD"})

        plain = User.objects.create(username=f"b64_p_{tag}", email=f"b64_p_{tag}@x.test", mobile=f"72{dg}00002",
                                    role=role)
        s, b = otp_for(plain.email)
        check("verify-otp: no authenticator -> second_step not required",
              s == 200 and b["data"]["second_step"]["required"] is False, b)
        s, b = post(anon, "accounts/forgot-password/", {"email": plain.email, "new_password": "Zq!9vLm#2xPw",
                                                        "confirm_password": "Zq!9vLm#2xPw"})
        check("reset works without a code when no authenticator", s == 200, b)

        appu = User.objects.create(username=f"b64_a_{tag}", email=f"b64_a_{tag}@x.test", mobile=f"72{dg}00003",
                                   role=role)
        OrganizationMembership.objects.create(organization=org, user=appu, is_active=True)   # 64b: company switch on
        from app.accounts.models import CompanySecuritySettings
        CompanySecuritySettings.objects.update_or_create(organization=org, defaults={"reset_requires_app_code": True})
        secret = pyotp.random_base32()
        UserSecurity.objects.update_or_create(user=appu, defaults={
            "totp_secret": secret, "totp_confirmed_at": timezone.now(), "two_factor_method": "APP"})
        s, b = otp_for(appu.email)
        check("verify-otp: authenticator on -> second_step APP / RECOVERY",
              s == 200 and b["data"]["second_step"]["required"] is True
              and b["data"]["second_step"]["methods"] == ["APP", "RECOVERY"], b)
        body = {"email": appu.email, "new_password": "Kp#7wQz!3rTn", "confirm_password": "Kp#7wQz!3rTn"}
        s, b = post(anon, "accounts/forgot-password/", body)
        check("no code -> refused, asks for it", s == 400 and "totp_code" in b.get("errors", {}), b)
        s, b = post(anon, "accounts/forgot-password/", {**body, "totp_code": "000000"})
        check("wrong code -> refused with tries left", s == 400 and b["data"]["remaining_attempts"] == 4, b)
        check("email code still valid after a wrong app code", EmailOTP.objects.filter(
            email=appu.email, is_verified=True).exists())
        s, b = post(anon, "accounts/forgot-password/", {**body, "totp_code": pyotp.TOTP(secret).now()})
        check("right authenticator code -> password reset", s == 200, b)
        appu.refresh_from_db()
        check("new password works", appu.check_password("Kp#7wQz!3rTn"))
        codes = new_recovery_codes(appu)
        otp_for(appu.email)
        s, b = post(anon, "accounts/forgot-password/", {**body, "new_password": "Wn$5tYx!8kLp",
                                                        "confirm_password": "Wn$5tYx!8kLp", "recovery_code": codes[0]})
        check("a recovery code works instead of the app code", s == 200, b)
        s, b = post(anon, "accounts/forgot-password/", {"email": f"nobody_{tag}@x.test", "new_password": "Wn$5tYx!8kLp",
                                                        "confirm_password": "Wn$5tYx!8kLp", "totp_code": "123456"})
        check("unknown email: same 'verify the OTP' answer", s == 400 and "OTP" in b["message"], b)

    # ---------------------------------------------------------------- 3. Self client
    selfc, made = ensure_self_client(org, owner)
    check("Self client exists for the company (code SELF, numbering untouched)", selfc.is_self and selfc.client_code == "SELF"
          and Client.objects.filter(organization=org, is_self=True).count() == 1, made)
    check("second call returns the same one", ensure_self_client(org)[0].pk == selfc.pk and not ensure_self_client(org)[1])
    s, b = post(C, "projects/create/", {"project_name": "Internal tool", "total_cost": "0"})
    check("project without client -> Self client", s in (200, 201) and Project.objects.filter(
        organization=org, project_name="Internal tool", client=selfc).exists(), b)
    s, b = post(C, "clients/deactivate/", {"client_id": selfc.id})
    check("Self client can't be deactivated", s == 400, b)
    s, b = post(C, "clients/list/", {})
    rows = b.get("data") or []
    rows = rows.get("results", rows) if isinstance(rows, dict) else rows
    check("client list shows is_self", any(r.get("is_self") for r in rows), rows[:2])
    from io import StringIO
    from django.core.management import call_command
    out = StringIO()
    call_command("set_self_client", org=org.id, stdout=out)
    check("set_self_client preview says it already has one", "already has Self client" in out.getvalue(), out.getvalue())

    # ---------------------------------------------------------------- 4. asset documents
    cat = AssetCategory.objects.create(organization=org, name=f"Laptop {tag}")
    asset = Asset.objects.create(organization=org, asset_code=f"AS-{tag}", category=cat, name="ThinkPad")
    with mock.patch("common.s3_utils.upload_to_s3", return_value=f"assets/documents/{org.id}/inv.pdf"):
        f = SimpleUploadedFile("inv.pdf", b"%PDF-1.4 test", content_type="application/pdf")
        s, b = post(C, "assets/asset/document/upload/", {"asset_id": asset.id, "file": f, "doc_type": "warranty",
                                                         "title": "Warranty card",
                                                         "expiry_date": str(today + timedelta(days=20))}, "multipart")
        check("upload asset document", s == 201 and b["data"]["doc_type"] == "WARRANTY"
              and b["data"]["expiry_status"] == "EXPIRING_SOON", b)
        bad = SimpleUploadedFile("x.exe", b"MZ", content_type="application/octet-stream")
        s, b2 = post(C, "assets/asset/document/upload/", {"asset_id": asset.id, "file": bad}, "multipart")
        check("bad file type refused", s == 400, b2)
    s, b = post(C, "assets/asset/detail/", {"asset_id": asset.id})
    check("asset detail lists its documents", s == 200 and len(b["data"]["documents"]) == 1, b.get("data"))
    s, b = post(C, "assets/asset/document/list/", {})
    check("expiring-soon list across assets", s == 200 and any(r["asset_code"] == asset.asset_code for r in b["data"]), b)
    from app.assets.documents import send_expiry_reminders
    sent = []
    with mock.patch("app.communications.notification_service.notify", side_effect=lambda **k: sent.append(k)):
        first = send_expiry_reminders(today=today)
        again = send_expiry_reminders(today=today)
    doc = AssetDocument.objects.get(asset=asset)
    check("expiry reminder goes to asset managers once", first >= 1 and again == 0 and doc.expiry_reminder_sent_for
          == doc.expiry_date and any(owner in k["users"] for k in sent), (first, again, len(sent)))
    with mock.patch("common.s3_utils.delete_from_s3"):
        s, b = post(C, "assets/asset/document/delete/", {"document_id": doc.id})
    check("delete asset document", s == 200 and not AssetDocument.objects.filter(pk=doc.pk).exists(), b)

    # ---------------------------------------------------------------- 5. payments
    client = Client.objects.create(organization=org, client_code=f"CL-{tag}", client_name="Acme",
                                   email=f"acme_{tag}@x.test")
    proj = Project.objects.create(organization=org, project_code=f"PR-{tag}", project_name="Website",
                                  client=client, total_cost=D("100000"))
    first_due = today + timedelta(days=3)
    body = {"project": proj.id, "advance_amount": "20000", "advance_due_date": str(today),
            "installment_count": 3, "first_due_date": str(first_due), "frequency": "MONTHLY"}
    s, b = post(C, "payments/project/payment-plan/", {**body, "preview": True})
    amts = [r["amount"] for r in b.get("data", {}).get("new", [])]
    check("plan preview: advance + 3 installments, rounding on the last, adds up to total",
          s == 200 and amts == ["20000.00", "26666.00", "26666.00", "26668.00"]
          and b["data"]["planned_total"] == "100000.00" and not ProjectPayment.objects.filter(project=proj).exists(), b)
    s, b = post(C, "payments/project/payment-plan/", body)
    rows = list(ProjectPayment.objects.filter(project=proj, is_active=True).order_by("payment_type", "installment_number"))
    from dateutil.relativedelta import relativedelta
    check("plan saved: 4 rows, monthly due dates", s == 200 and len(rows) == 4 and rows[1].due_date == first_due
          and rows[2].due_date == first_due + relativedelta(months=1), [(r.payment_type, r.due_date) for r in rows])
    s, b = post(C, "payments/project/payment-plan/", {"project": proj.id, "rows": [
        {"amount": "50000", "due_date": str(first_due)}], "preview": True})
    check("rows that don't add up are refused", s == 400 and "add up" in b["message"], b)

    rcv = {"project": proj.id, "amount": "30000", "payment_method": "UPI", "utr_number": "UTR1",
           "transaction_date": str(today)}
    s, b = post(C, "payments/project/receive-payment/", {**rcv, "preview": True})
    check("receive preview: advance first, then installment 1",
          s == 200 and [x["amount_applied"] for x in b["data"]["split"]] == ["20000.00", "10000.00"], b)
    s, b = post(C, "payments/project/receive-payment/", rcv)
    adv = ProjectPayment.objects.get(project=proj, payment_type="ADVANCE", is_active=True)
    i1 = ProjectPayment.objects.get(project=proj, installment_number=1, is_active=True)
    grp = set(ProjectPaymentTransaction.objects.filter(payment__project=proj).values_list("receipt_group", flat=True))
    check("receive: advance PAID, installment 1 part paid, one receipt number",
          s == 200 and adv.status == "PAID" and i1.paid_amount == D("10000") and len(grp) == 1
          and b["data"]["project_outstanding"] == "70000.00", b)
    s, b = post(C, "payments/project/receive-payment/", {**rcv, "amount": "70000.01", "utr_number": "UTR2"})
    check("more than the outstanding is refused", s == 400 and "70000" in b["message"], b)
    s, b = post(C, "payments/project/receive-payment/", {**rcv, "amount": "100", "payment_method": "UPI",
                                                         "utr_number": ""})
    check("method fields still checked (UPI needs UTR), nothing saved", s == 400 and ProjectPaymentTransaction.objects
          .filter(payment__project=proj).count() == 2, b)

    s, b = post(C, "payments/project/payment-plan/", {"project": proj.id, "installment_count": 2,
                                                      "first_due_date": str(first_due), "frequency": "DAYS",
                                                      "interval_days": 15})
    live = list(ProjectPayment.objects.filter(project=proj, is_active=True).exclude(status="CANCELLED"))
    total_live = sum((p.amount for p in live), D("0"))
    check("re-plan keeps rows with money, replaces the rest, still adds up to total",
          s == 200 and len(b["data"]["kept"]) == 2 and len(b["data"]["cancel"]) == 2 and total_live == D("100000")
          and [r["amount"] for r in b["data"]["new"]] == ["26667.00", "26667.00"]
          and [r["installment_number"] for r in b["data"]["new"]] == [2, 3], b.get("data"))

    i1.refresh_from_db()
    ProjectPayment.objects.filter(pk=i1.pk).update(due_date=today - timedelta(days=7), status="PARTIALLY_PAID")
    n = plans.mark_overdue(today, org)
    i1.refresh_from_db()
    check("nightly: past due with money left -> OVERDUE", n >= 1 and i1.status == "OVERDUE", i1.status)

    s, b = post(C, "payments/reminder-settings/", {})
    check("reminders off by default", s == 200 and b["data"]["auto_reminders"] is False, b)
    s, b = post(C, "payments/reminder-settings/", {"auto_reminders": True, "days_before": 3})
    check("turn automatic reminders on", s == 200 and b["data"]["auto_reminders"] is True, b)
    calls = []

    def fake_send(projects, include_transaction_history=False):
        calls.append([p.id for p in projects])
        return {"total_emails_sent": 1, "failed_clients": []}

    noemail = Client.objects.create(organization=org, client_code=f"CN-{tag}", client_name="NoMail")
    p2 = Project.objects.create(organization=org, project_code=f"PN-{tag}", project_name="NoMail proj",
                                client=noemail, total_cost=D("1000"))
    ProjectPayment.objects.create(project=p2, organization=org, payment_type="INSTALLMENT", installment_number=1,
                                  amount=D("1000"), outstanding_amount=D("1000"), due_date=first_due)
    p3 = Project.objects.create(organization=org, project_code=f"PS-{tag}", project_name="Inhouse",
                                client=selfc, total_cost=D("1000"))
    ProjectPayment.objects.create(project=p3, organization=org, payment_type="INSTALLMENT", installment_number=1,
                                  amount=D("1000"), outstanding_amount=D("1000"), due_date=first_due)
    r = plans.run_reminders(org, today, send=fake_send)
    logs = PaymentReminderLog.objects.filter(organization=org)
    check("reminders: 'due in 3 days' + overdue sent once for the project (one email)",
          proj.id in [x for c in calls for x in c] and len(calls) == 1
          and set(logs.filter(project=proj).values_list("trigger", flat=True)) >= {"BEFORE_DUE", "OVERDUE"}, (calls, r))
    check("client without email -> SKIPPED logged; Self client project never touched",
          logs.filter(project=p2, status="SKIPPED").exists() and not logs.filter(project=p3).exists(), r)
    plans.run_reminders(org, today, send=fake_send)
    check("same day again -> no second email", len(calls) == 1, calls)
    s, b = post(C, "payments/project/reminders-switch/", {"project": proj.id, "enabled": False})
    calls.clear()
    plans.run_reminders(org, today + timedelta(days=7), send=fake_send)
    check("project switched off -> no reminder", s == 200 and proj.id not in [x for c in calls for x in c], calls)
    s, b = post(C, "payments/reminder-log/", {"project": proj.id})
    check("reminder log lists them", s == 200 and len(b["data"]) >= 2, b)

    # ---------------------------------------------------------------- 6/7. overtime next to late, register totals
    d1, d2 = today - timedelta(days=2), today - timedelta(days=1)
    AttendanceRecord.objects.create(organization=org, employee=emp, work_date=d1, status="PRESENT", late_minutes=20,
                                    overtime_minutes=0, check_in=timezone.now())
    AttendanceRecord.objects.create(organization=org, employee=emp, work_date=d2, status="HALF_DAY", late_minutes=95,
                                    overtime_minutes=45, check_in=timezone.now())
    reg = build_attendance_register(org, Employee.objects.filter(pk=emp.pk), d1, d2)
    t = reg["employees"][0]["totals"]
    check("register row totals: P / HD counts + late and overtime for the range",
          t["PRESENT"] == 1 and t["HALF_DAY"] == 1 and t["late_days"] == 2 and t["late_minutes"] == 115
          and t["overtime_days"] == 1 and t["overtime_minutes"] == 45 and t["late_time"] == "1 h 55 min", t)
    check("day cells unchanged (no late / OT inside)", "late_minutes" not in reg["employees"][0]["days"][str(d1)],
          reg["employees"][0]["days"][str(d1)])
    sm = reg.get("summary") or {}
    check("summary block at the end for everyone", sm.get("late_minutes") == 115 and sm.get("overtime_minutes") == 45
          and sm.get("PRESENT") == 1 and sm.get("employees") == 1, sm)
    rep = register_to_report(reg)
    keys = [c["key"] for c in rep["columns"]]
    check("register export has late / OT columns and totals", "late_minutes" in keys and "overtime_minutes" in keys
          and rep["totals"]["late_minutes"] == 115, keys[-6:])
    from app.attendance.views import late_summary
    ls = late_summary(emp, org, today)
    check("my-late always shows overtime too", "overtime_minutes" in ls, list(ls))
    from app.reports.services.dashboard import Ctx, w_my_today
    rq = RequestFactory().post("/")
    rq.user = owner
    AttendanceRecord.objects.create(organization=org, employee=emp, work_date=today, status="PRESENT",
                                    late_minutes=5, overtime_minutes=30, check_in=timezone.now())
    w = w_my_today(Ctx(rq, org, today, today.replace(day=1), today))
    check("dashboard 'today' card shows overtime next to late", w.get("overtime_minutes") == 30
          and w.get("late_minutes") == 5, w)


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
print(f"\nBatch 64: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
