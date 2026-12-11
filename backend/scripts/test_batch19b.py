"""
Batch 19 v2 checks: Direct Pay with or without Redis / Celery, finance review
resolve, payout list, throttle exemptions.

Run after migrate; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch19b.py').read())"
"""
import io
import sys
import traceback
from datetime import date, timedelta
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from django.core.management import call_command
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.disbursements.dispatcher import process_disbursement, reconcile_due
from app.disbursements.models import DisbursementAttempt
from app.disbursements.tasks import submit_disbursement
from app.employees.models import Employee
from app.expenses.models import EmployeeReimbursement, Expense
from app.payroll.models import PayrollRecord, PayrollRun
from app.vendors.models import Vendor

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def processed(attempt, beneficiary=None, status="processed"):
    return {"id": f"pout_{attempt.pk.hex[:10]}", "reference_id": attempt.pk.hex,
            "amount": int(attempt.amount * 100), "currency": "INR", "status": status, "utr": "UTR-B19B"}


def run():
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    owner = User.objects.create(username=f"b19b_o_{tag}", email=f"o_{tag}@x.test", mobile="1919000001", role=role)
    org = Organization.objects.create(organization_name=f"B19b {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    member = User.objects.create(username=f"b19b_m_{tag}", email=f"m_{tag}@x.test", mobile="1919000002",
                                 role=emp_role)
    OrganizationMembership.objects.create(organization=org, user=member, is_active=True)
    C = APIClient()
    C.force_authenticate(owner)
    M = APIClient()
    M.force_authenticate(member)

    def post(client, url, data=None, key=None):
        kw = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
        r = client.post("/" + url, data or {}, format="json", **kw)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, {}

    s, b = post(C, "disbursements/config/save/", {
        "provider": "RAZORPAYX", "api_key": "rzp_live_mock", "api_secret": "x", "webhook_secret": "w",
        "account_number": "123", "sandbox": False})
    check("setup: live config", s == 200, b)
    from app.disbursements.models import DirectPaySettings  # batch 33: direct pay is off for new organizations
    DirectPaySettings.objects.update_or_create(organization=org, defaults=dict(
        salary=True, reimbursement=True, expense=True, recurring_expense=True, settlement=True))

    vendor = Vendor.objects.create(organization=org, vendor_name="V", upi_id="v@mock",
                                   bank_account_holder_name="V", bank_account_number="123456789",
                                   bank_ifsc="SBIN0000001")

    def expense(n):
        return Expense.objects.create(organization=org, vendor=vendor, expense_number=f"B19B-{tag}-{n}",
                                      title=f"E{n}", expense_type="office", expense_date=date(2026, 11, 1),
                                      amount="100.00")

    def initiate(source_type, source_id, mode="UPI"):
        return post(C, "disbursements/initiate/", {"source_type": source_type, "source_id": source_id,
                                                   "payment_mode": mode}, key=str(uuid4()))

    RZ = "app.disbursements.providers.razorpayx.RazorpayX"
    DP = "app.disbursements.dispatcher"

    # ================= 1. Redis down -> submitted inline in the request
    e1 = expense(1)
    with patch(f"{DP}.broker_available", return_value=False), \
            patch(f"{RZ}.submit", side_effect=processed) as submit:
        s, b = initiate("EXPENSE", e1.pk)
    e1.refresh_from_db()
    check("Redis down: payout submitted inline, SUCCEEDED, expense paid",
          s == 202 and submit.call_count == 1 and b["data"]["status"] == "SUCCEEDED"
          and e1.payment_status == "paid" and b["data"]["provider_reference"] == "UTR-B19B", (s, b))
    with patch(f"{RZ}.submit", side_effect=processed) as submit:
        submit_disbursement(b["data"]["payout_id"])          # a late Celery delivery
    check("late worker delivery does not submit again", submit.call_count == 0)

    # ================= 2. Redis up, worker down -> self-healing
    e2 = expense(2)
    with patch(f"{DP}.broker_available", return_value=True), patch(f"{DP}._queue") as queue:
        s, b = initiate("EXPENSE", e2.pk)
    pid = b["data"]["payout_id"]
    check("Redis up: queued for Celery, still RESERVED", s == 202 and queue.call_count == 1
          and b["data"]["status"] == "RESERVED", b)
    with patch(f"{RZ}.submit", side_effect=lambda a, ben: processed(a, status="processing")) as submit:
        s, b = post(C, "disbursements/status/", {"payout_id": pid})
        check("status within grace: not submitted yet", s == 200 and b["data"]["status"] == "RESERVED"
              and submit.call_count == 0, b)
        DisbursementAttempt.objects.filter(pk=pid).update(created_at=timezone.now() - timedelta(minutes=2))
        s, b = post(C, "disbursements/status/", {"payout_id": pid})
        check("worker down: status call submits it after grace -> PENDING", s == 200
              and b["data"]["status"] == "PENDING" and submit.call_count == 1, b)
        process_disbursement(pid)
        submit_disbursement(pid)
        check("worker / sweep racing later never resubmit", submit.call_count == 1)
    DisbursementAttempt.objects.filter(pk=pid).update(updated_at=timezone.now() - timedelta(minutes=5))
    with patch(f"{RZ}.fetch", side_effect=lambda a, pid_: processed(a)):
        out = io.StringIO()
        call_command("reconcile_disbursements", "--organization", str(org.id), stdout=out)
    e2.refresh_from_db()
    check("management command (no Celery Beat) reconciles PENDING -> SUCCEEDED",
          DisbursementAttempt.objects.get(pk=pid).status == "SUCCEEDED" and e2.payment_status == "paid",
          out.getvalue())

    # ================= 3. Crash after claim: UNKNOWN unknown to provider -> REVIEW_REQUIRED
    e3 = expense(3)
    with patch(f"{DP}.broker_available", return_value=False), \
            patch(f"{RZ}.submit", side_effect=Exception("crash before send")):
        try:
            initiate("EXPENSE", e3.pk)
        except Exception:
            pass
    a3 = DisbursementAttempt.objects.get(source_type="EXPENSE", source_id=e3.pk)
    check("submit crash leaves UNKNOWN (claimed, never re-submitted)", a3.status == "UNKNOWN", a3.status)
    with patch(f"{RZ}.fetch", return_value=None), patch(f"{RZ}.submit") as submit:
        reconcile_due(organization_id=org.id, force=True)
        check("UNKNOWN younger than 30 min stays UNKNOWN", DisbursementAttempt.objects.get(pk=a3.pk).status
              == "UNKNOWN" and submit.call_count == 0)
        DisbursementAttempt.objects.filter(pk=a3.pk).update(created_at=timezone.now() - timedelta(minutes=31))
        reconcile_due(organization_id=org.id, force=True)
    check("provider has no record after 30 min -> REVIEW_REQUIRED (no auto re-submit)",
          DisbursementAttempt.objects.get(pk=a3.pk).status == "REVIEW_REQUIRED" and submit.call_count == 0)

    # ================= 4. Review resolve
    s, b = post(C, "disbursements/review/resolve/", {"payout_id": str(a3.pk), "outcome": "SUCCEEDED",
                                                    "reason": "Bank statement"})
    check("resolve SUCCEEDED without UTR -> 400", s == 400, b)
    s, b = post(M, "disbursements/review/resolve/", {"payout_id": str(a3.pk), "outcome": "FAILED",
                                                    "reason": "x"})
    check("member without permission -> 403", s == 403, b)
    s, b = post(C, "disbursements/review/resolve/", {"payout_id": str(a3.pk), "outcome": "SUCCEEDED",
                                                    "reason": "Seen in bank statement", "reference": "UTR-MANUAL"})
    e3.refresh_from_db()
    check("resolve SUCCEEDED with UTR -> expense marked paid", s == 200 and b["data"]["status"] == "SUCCEEDED"
          and b["data"]["erp_change"] == "payment recorded" and e3.payment_status == "paid"
          and e3.reference_number == "UTR-MANUAL", b)
    s, b = post(C, "disbursements/review/resolve/", {"payout_id": str(a3.pk), "outcome": "FAILED", "reason": "x"})
    check("resolve a non-review payout -> 400", s == 400, b)

    # salary: paid, then reversed by the bank -> review -> FAILED removes the payment
    emp = Employee.objects.create(organization=org, employee_code=f"B19B-{tag}", first_name="Sal", last_name="T",
                                  joining_date=date(2026, 1, 1), upi_id="sal@mock")
    run_ = PayrollRun.objects.create(organization=org, period_start=date(2026, 10, 1), period_end=date(2026, 10, 31),
                                     status="FINALIZED")
    rec = PayrollRecord.objects.create(organization=org, payroll_run=run_, employee=emp, net=100)
    with patch(f"{DP}.broker_available", return_value=False), patch(f"{RZ}.submit", side_effect=processed):
        s, b = initiate("SALARY", rec.pk)
    sal = DisbursementAttempt.objects.get(pk=b["data"]["payout_id"])
    check("salary paid inline -> payment recorded", sal.status == "SUCCEEDED" and rec.payments.count() == 1, b)
    with patch(f"{RZ}.fetch", side_effect=lambda a, p: processed(a, status="reversed")):
        from app.disbursements.providers import get_provider
        from app.disbursements.services import apply_provider_response
        apply_provider_response(sal, get_provider(sal.configuration), processed(sal, status="reversed"))
    sal.refresh_from_db()
    check("bank reversal -> REVIEW_REQUIRED", sal.status == "REVIEW_REQUIRED", sal.status)
    s, b = post(C, "payroll/runs/reopen/", {"payroll_run_id": run_.pk, "reason": "x"})
    check("review blocks reopening the run (409)", s == 409, b)
    s, b = post(C, "disbursements/review/resolve/", {"payout_id": str(sal.pk), "outcome": "FAILED",
                                                    "reason": "Reversed by bank"})
    rec.refresh_from_db()
    check("resolve FAILED -> payroll payment removed, record UNPAID", s == 200
          and b["data"]["erp_change"] == "payment removed" and rec.payments.count() == 0
          and rec.payment_status == "UNPAID", (b, rec.payment_status))
    s, b = post(C, "payroll/payments/record/", {"payroll_record_id": rec.pk, "amount": 100,
                                               "payment_date": "2026-11-29", "payment_mode": "CASH"})
    check("record can be paid again (manual)", s in (200, 201), b)

    # reimbursement paid then reversed -> FAILED puts it back to APPROVED
    emp.bank_account_number, emp.bank_ifsc = "123456789", "SBIN0000001"
    emp.save(update_fields=["bank_account_number", "bank_ifsc"])
    reimb = EmployeeReimbursement.objects.create(organization=org, employee=emp, reimbursement_number=f"R-{tag}",
                                                 title="Cab", expense_type="travel", expense_date=date(2026, 11, 1),
                                                 amount=100, status="APPROVED")
    with patch(f"{DP}.broker_available", return_value=False), patch(f"{RZ}.submit", side_effect=processed):
        s, b = initiate("REIMBURSEMENT", reimb.pk)
    ra = DisbursementAttempt.objects.get(pk=b["data"]["payout_id"])
    DisbursementAttempt.objects.filter(pk=ra.pk).update(status="REVIEW_REQUIRED")
    s, b = post(C, "disbursements/review/resolve/", {"payout_id": str(ra.pk), "outcome": "FAILED", "reason": "x"})
    reimb.refresh_from_db()
    check("reimbursement FAILED -> back to APPROVED, payment fields cleared",
          s == 200 and reimb.status == "APPROVED" and not reimb.payment_reference, (b, reimb.status))

    # ================= 5. Bulk with Redis down: inline up to the limit, rest swept
    recs = []
    for i in range(2):
        e = Employee.objects.create(organization=org, employee_code=f"B19B-{tag}-{i}", first_name="B", last_name=str(i),
                                    joining_date=date(2026, 1, 1), upi_id=f"b{i}@mock")
        recs.append(PayrollRecord.objects.create(organization=org, payroll_run=run_, employee=e, net=50))
    with override_settings(DISBURSEMENTS_INLINE_BULK_LIMIT=1), \
            patch(f"{DP}.broker_available", return_value=False), \
            patch(f"{RZ}.submit", side_effect=processed) as submit:
        s, b = post(C, "disbursements/bulk-initiate/", {"items": [
            {"source_id": r.pk, "payment_mode": "UPI", "idempotency_key": str(uuid4())} for r in recs]})
    states = [x["status"] for x in b["data"]["items"]]
    check("bulk, Redis down: first inline (SUCCEEDED), second left RESERVED for the sweep",
          s == 202 and states == ["SUCCEEDED", "RESERVED"] and submit.call_count == 1, b)
    with patch(f"{RZ}.submit", side_effect=processed):
        reconcile_due(organization_id=org.id, force=True)
    check("sweep submits the rest", recs[1].payments.count() == 1)

    # ================= 6. List
    s, b = post(C, "disbursements/list/")
    check("list: all payouts, newest first, paginated", s == 200 and b["data"]["pagination"]["total"] >= 7
          and b["data"]["items"][0]["created_at"] >= b["data"]["items"][-1]["created_at"], b.get("data", {}).get("pagination"))
    s, b = post(C, "disbursements/list/", {"source_type": "SALARY", "source_id": rec.pk})
    check("list filter by source", s == 200 and [i["status"] for i in b["data"]["items"]] == ["FAILED"], b)
    s, b = post(C, "disbursements/list/", {"status": ["SUCCEEDED"], "source_type": "EXPENSE"})
    check("list filter by status", s == 200 and len(b["data"]["items"]) == 3
          and all(i["status"] == "SUCCEEDED" for i in b["data"]["items"]), b)
    today = str(timezone.localdate())
    s, b = post(C, "disbursements/list/", {"from_date": today, "to_date": today, "page_size": 2})
    check("list date range + page_size", s == 200 and len(b["data"]["items"]) == 2, b)
    s, b = post(C, "disbursements/list/", {"status": "BAD"})
    check("bad status -> 400", s == 400, b)
    s, b = post(M, "disbursements/list/")
    check("member without any source permission -> 403", s == 403, b)

    # ================= 6b. One unreadable payout does not stop the sweep
    e9 = expense(9)
    with patch(f"{DP}.broker_available", return_value=True), patch(f"{DP}._queue"):
        s, b = initiate("EXPENSE", e9.pk)
    bad = DisbursementAttempt.objects.get(pk=b["data"]["payout_id"])
    from app.disbursements.models import OrganizationPaymentConfiguration
    other_cfg = OrganizationPaymentConfiguration.objects.create(
        organization=org, provider="RAZORPAYX", encrypted_credentials="not-a-valid-token", sandbox=False)
    DisbursementAttempt.objects.filter(pk=bad.pk).update(configuration=other_cfg)
    e10 = expense(10)
    with patch(f"{DP}.broker_available", return_value=True), patch(f"{DP}._queue"):
        s, b = initiate("EXPENSE", e10.pk)
    good_id = b["data"]["payout_id"]
    with patch(f"{RZ}.submit", side_effect=processed):
        res = reconcile_due(organization_id=org.id, force=True)
    check("unreadable credentials on one payout: reported, others still processed",
          str(res.get(str(bad.pk), "")).startswith("ERROR") and
          DisbursementAttempt.objects.get(pk=good_id).status == "SUCCEEDED", res)

    # ================= 7. Throttles
    from app.attendance.views import KioskLoginAPIView, KioskPunchAPIView
    from app.disbursements.views import DisbursementWebhookAPIView
    check("kiosk punch + webhook not rate limited; kiosk login 30/minute",
          KioskPunchAPIView.throttle_classes == [] and DisbursementWebhookAPIView.throttle_classes == []
          and KioskLoginAPIView.throttle_classes[0].rate == "30/minute")


with override_settings(DISBURSEMENTS_ENCRYPTION_KEY=Fernet.generate_key().decode(), DISBURSEMENTS_LIVE_ENABLED=True):
    try:
        with transaction.atomic():
            run()
            raise Rollback()
    except Rollback:
        pass
    except Exception:
        traceback.print_exc()
        RESULTS.append(("crashed", False))

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\nBatch 19b: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
