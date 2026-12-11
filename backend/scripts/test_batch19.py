"""
Batch 19 payout checks. Run after migrate; fixtures are rolled back.
    python manage.py shell -c "exec(open('scripts/test_batch19.py').read())"
"""
import hashlib
import hmac
import json
from datetime import date
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from django.db import transaction
from django.test import override_settings
from rest_framework.test import APIClient

from app.accounts.models import Organization, OrganizationMembership, Permission, Role, User
from app.disbursements.models import DisbursementAttempt, OrganizationPaymentConfiguration
from app.disbursements.providers.cashfree import Cashfree
from app.disbursements.providers.base import ProviderError
from app.disbursements.providers import decrypt, get_provider
from app.disbursements.services import apply_provider_response
from app.disbursements.tasks import submit_disbursement
from app.employees.models import Employee
from app.expenses.models import EmployeeReimbursement, Expense, RecurringExpense, RecurringExpenseEntry
from app.payroll.models import PayrollRecord, PayrollRun
from app.vendors.models import Vendor


class Rollback(Exception):
    pass


def run():
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    tag = uuid4().hex[:8]

    def create_org(label, mobile):
        user = User.objects.create(
            username=f"b19_{label}_{tag}", email=f"{label}_{tag}@example.test",
            mobile=mobile, role=role,
        )
        org = Organization.objects.create(organization_name=f"B19 {label} {tag}", owner=user)
        OrganizationMembership.objects.create(organization=org, user=user, is_active=True)
        client = APIClient()
        client.force_authenticate(user)
        return user, org, client

    owner, org, client = create_org("owner", "1900000001")
    _, _, outsider = create_org("outsider", "1900000002")
    member = User.objects.create(
        username=f"b19_member_{tag}", email=f"member_{tag}@example.test",
        mobile="1900000003", role=role,
    )
    OrganizationMembership.objects.create(organization=org, user=member, is_active=True)
    member_client = APIClient()
    member_client.force_authenticate(member)

    def expect(response, code, label):
        assert response.status_code == code, (label, response.status_code, response.data)
        print(f"PASS {label}")
        return response.data.get("data", {})

    assert Permission.objects.filter(code__in=("disbursement.configure", "disbursement.initiate")).count() == 2
    config = {
        "provider": "RAZORPAYX", "api_key": "rzp_test_local_only", "api_secret": "mock-api-secret",
        "webhook_secret": "mock-signing-secret", "account_number": "12345678", "sandbox": True,
    }
    expect(member_client.post("/disbursements/config/save/", config, format="json"), 403, "provider permission")
    detail_url = "/disbursements/config/detail/"
    empty = expect(client.post(detail_url, {}, format="json"), 200, "configuration detail before setup")
    assert empty == {"organization_id": org.pk, "configured": False}
    expect(member_client.post(detail_url, {}, format="json"), 403, "configuration detail permission")
    config_data = expect(client.post("/disbursements/config/save/", config, format="json"), 200, "save sandbox configuration")
    saved = OrganizationPaymentConfiguration.objects.get(organization=org, is_active=True)
    assert config["api_secret"] not in saved.encrypted_credentials
    with patch("app.disbursements.providers.razorpayx.RazorpayX.test"):
        expect(client.post("/disbursements/config/test/", {}, format="json"), 200, "configuration connection test")

    detail = expect(client.post(detail_url, {}, format="json"), 200, "configuration detail resolves single organization")
    # batch 33: verified_at is set by config/test after the save answered.
    assert detail.pop("verified_at") is not None and config_data.pop("verified_at") is None
    assert detail == {"organization_id": org.pk, "configured": True, **config_data}
    from app.disbursements.models import DirectPaySettings  # batch 33: direct pay is off for new organizations
    DirectPaySettings.objects.update_or_create(organization=org, defaults=dict(
        salary=True, reimbursement=True, expense=True, recurring_expense=True, settlement=True))

    expect(outsider.post(detail_url, {"organization_id": org.pk}, format="json"), 404, "configuration detail organization isolation")

    vendor_data = expect(client.post("/vendors/create/", {
        "vendor_name": "Batch 19 vendor", "bank_account_number": "123456789",
        "bank_account_holder_name": "Test Vendor", "bank_ifsc": "sbin0000001",
        "upi_id": "vendor@mock",
    }, format="json"), 201, "vendor beneficiary create")
    assert vendor_data["payout_beneficiary"]["bank_account_last_four"] == "6789"
    # Batch 22: vendor.manage now sees the full details to verify them
    # (masked for others, see test_batch22.py).
    assert vendor_data["bank_account_number"] == "123456789"
    vendor = Vendor.objects.get(pk=vendor_data["id"])
    assert vendor.bank_ifsc == "SBIN0000001"

    expense = Expense.objects.create(
        organization=org, vendor=vendor, expense_number=f"B19-{tag}", title="Supplies",
        expense_type="office", expense_date=date(2026, 11, 1), amount="100.00",
    )
    payload = {"source_type": "EXPENSE", "source_id": expense.pk, "payment_mode": "UPI"}
    key = str(uuid4())

    def initiate(data, expected, label, request_key=key):
        return expect(client.post(
            "/disbursements/initiate/", data, format="json", HTTP_IDEMPOTENCY_KEY=request_key,
        ), expected, label)

    expect(member_client.post("/disbursements/initiate/", payload, format="json",
                              HTTP_IDEMPOTENCY_KEY=key), 403, "payout initiation permission")
    payout = initiate(payload, 202, "shared initiation endpoint")
    same = initiate(payload, 200, "identical retry")
    assert payout["payout_id"] == same["payout_id"]
    initiate({**payload, "payment_mode": "BANK_TRANSFER"}, 409, "idempotency payload conflict")
    initiate(payload, 409, "pending expense reserves full amount", str(uuid4()))
    expense.vendor = None
    expense.save(update_fields=["vendor"])
    initiate(payload, 400, "expense without vendor has no payable beneficiary", str(uuid4()))
    expense.vendor = vendor
    expense.save(update_fields=["vendor"])
    status_data = {"payout_id": payout["payout_id"]}
    expect(outsider.post("/disbursements/status/", status_data, format="json"), 404, "organization isolation")

    def confirm(payout_data, amount, webhook_path, provider_id, label):
        attempt = DisbursementAttempt.objects.get(pk=payout_data["payout_id"])
        event = {
            "id": provider_id, "reference_id": attempt.pk.hex, "amount": amount,
            "currency": "INR", "status": "processed", "utr": "MOCK-UTR",
        }
        body = json.dumps({"payload": {"payout": {"entity": event}}}).encode()
        signature = hmac.new(config["webhook_secret"].encode(), body, hashlib.sha256).hexdigest()
        expect(client.post(webhook_path, body, content_type="application/json"), 403, "invalid signature rejected")
        with patch("app.disbursements.providers.razorpayx.RazorpayX.fetch", return_value=event):
            for iteration in range(2):
                expect(client.post(webhook_path, body, content_type="application/json",
                                   HTTP_X_RAZORPAY_SIGNATURE=signature), 200, f"{label} callback {iteration + 1}")
        attempt.refresh_from_db()
        assert attempt.status == "SUCCEEDED"

    with patch("app.disbursements.providers.razorpayx.RazorpayX.submit", side_effect=ProviderError("Test timeout")) as submit:
        submit_disbursement(payout["payout_id"])
        submit_disbursement(payout["payout_id"])
        assert submit.call_count == 1
    assert DisbursementAttempt.objects.get(pk=payout["payout_id"]).status == "UNKNOWN"
    print("PASS uncertain provider submission is never dispatched twice")

    confirm(payout, 10000, config_data["webhook_path"], "pout_sandbox", "sandbox")
    expense.refresh_from_db()
    assert expense.payment_status == "unpaid"

    config_data = expect(client.post("/disbursements/config/save/", {
        **config, "api_key": "rzp_live_mock_only", "sandbox": False,
    }, format="json"), 200, "select separate live configuration")
    employee = Employee.objects.create(
        organization=org, employee_code=f"B19-{tag}", first_name="Test", last_name="Employee",
        joining_date=date(2026, 10, 1), upi_id="employee@mock",
    )
    payroll = PayrollRun.objects.create(
        organization=org, period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), status="FINALIZED",
    )
    record = PayrollRecord.objects.create(
        organization=org, payroll_run=payroll, employee=employee, net=100,
    )
    payout = initiate({
        "source_type": "SALARY", "source_id": record.pk, "payment_mode": "UPI",
    }, 202, "reserve salary UPI payout without bank details", str(uuid4()))
    salary_attempt = DisbursementAttempt.objects.get(pk=payout["payout_id"])
    assert decrypt(salary_attempt.encrypted_beneficiary)["upi_id"] == "employee@mock"
    mismatched = {
        "id": "pout_salary", "reference_id": salary_attempt.pk.hex, "amount": 10001,
        "currency": "INR", "status": "processed",
    }
    try:
        apply_provider_response(salary_attempt, get_provider(salary_attempt.configuration), mismatched)
    except ProviderError:
        assert record.payments.count() == 0
        print("PASS provider amount mismatch cannot settle a payout")
    else:
        raise AssertionError("Accepted an incorrect provider amount")
    expect(client.post("/payroll/payments/record/", {
        "payroll_record_id": record.pk, "amount": 100, "payment_date": "2026-11-29",
        "payment_mode": "CASH",
    }, format="json"), 409, "pending direct payout blocks duplicate manual pay")
    confirm(payout, 10000, config_data["webhook_path"], "pout_salary", "salary")
    assert record.payments.count() == 1
    expect(client.post("/payroll/payments/void/", {
        "payment_id": record.payments.get().pk, "reason": "Test",
    }, format="json"), 409, "provider-backed salary payment cannot be manually voided")

    employee.bank_account_number = "123456789"
    employee.bank_ifsc = "SBIN0000001"
    employee.save(update_fields=["bank_account_number", "bank_ifsc"])
    reimbursement = EmployeeReimbursement.objects.create(
        organization=org, employee=employee, reimbursement_number=f"B19-R-{tag}",
        title="Test claim", expense_type="travel", expense_date=date(2026, 11, 1),
        amount=100, status="APPROVED",
    )
    recurring = RecurringExpense.objects.create(
        organization=org, vendor=vendor, title="Test rent", expense_type="rent",
        frequency="monthly", start_date=date(2026, 11, 1),
    )
    entry = RecurringExpenseEntry.objects.create(
        recurring_expense=recurring, year=2026, month=11, amount=100,
    )
    for kind, source in (
        ("EXPENSE", expense), ("REIMBURSEMENT", reimbursement), ("RECURRING_EXPENSE", entry),
    ):
        payout = initiate({
            "source_type": kind, "source_id": source.pk, "payment_mode": "BANK_TRANSFER",
        }, 202, f"reserve {kind}", str(uuid4()))
        confirm(payout, 10000, config_data["webhook_path"], f"pout_{kind}", kind)
        source.refresh_from_db()
        if kind == "REIMBURSEMENT":
            assert source.status == "PAID" and source.payment_reference == "MOCK-UTR"
        else:
            assert source.payment_status == "paid" and source.reference_number == "MOCK-UTR"

    cashfree = Cashfree({"sandbox": True})
    result = cashfree.normalize({
        "transfer_id": uuid4().hex, "cf_transfer_id": "999", "status": "SUCCESS",
        "status_code": "COMPLETED", "transfer_amount": 100, "transfer_utr": "MOCK",
    })
    assert result[3] == "SUCCEEDED" and result[-1] == "INR"
    print("PASS Cashfree v2 response normalization")


    second_org = Organization.objects.create(organization_name=f"B19 second {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=second_org, user=owner, is_active=True)
    expect(client.post(detail_url, {}, format="json"), 400, "configuration detail requires organization for multi-org admin")
    second = expect(client.post("/disbursements/config/save/", {
        **config, "organization_id": second_org.pk,
    }, format="json"), 200, "save configuration for second organization")
    for selected, expected in ((org, config_data), (second_org, second)):
        detail = expect(client.post(detail_url, {
            "organization_id": selected.pk,
        }, format="json"), 200, "configuration detail uses selected organization")
        assert detail == {"organization_id": selected.pk, "configured": True, **expected}
    assert second["webhook_path"] != config_data["webhook_path"]


with override_settings(
    DISBURSEMENTS_ENCRYPTION_KEY=Fernet.generate_key().decode(),
    DISBURSEMENTS_LIVE_ENABLED=True,
), patch("app.disbursements.views.enqueue"):
    try:
        with transaction.atomic():
            run()
            raise Rollback()
    except Rollback:
        print("Batch 19 passed. Test data rolled back.")
