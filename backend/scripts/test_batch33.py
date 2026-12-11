"""
Batch 33 checks: direct pay switches per payment type (manual always), payment options for
the UI, refusal when a type is off, legacy organizations keep paying, settlement as a
direct-pay source (success marks it paid; reversal puts it back), manual pay blocked while a
payout is open. Provider calls are mocked (RazorpayX, live config).

Run after makemigrations disbursements (+ attendance for the break default), migrate;
any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch33.py').read())"
"""
import sys
import traceback
from datetime import date
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from django.db import transaction
from django.test import override_settings
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

D = Decimal
RESULTS = []
RZ = "app.disbursements.providers.razorpayx.RazorpayX"
DP = "app.disbursements.dispatcher"


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def processed(attempt, beneficiary=None, status="processed"):
    return {"id": f"pout_{attempt.pk.hex[:10]}", "reference_id": attempt.pk.hex,
            "amount": int(attempt.amount * 100), "currency": "INR", "status": status, "utr": "UTR-B33"}


def run():
    from app.disbursements.models import DirectPaySettings, DisbursementAttempt, OrganizationPaymentConfiguration
    from app.disbursements.services import direct_pay_flags
    from app.exits.models import ExitRequest, FnFLine, FnFSettlement
    from app.expenses.models import EmployeeReimbursement, Expense
    from app.vendors.models import Vendor

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b33_{name}_{tag}", email=f"b33_{name}_{tag}@x.test",
                                   mobile=f"33{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title())

    def make_org(label):
        owner = user(f"owner{label}", admin_role)
        org = Organization.objects.create(organization_name=f"B33{label} {tag}", owner=owner)
        OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
        seed_organization_defaults(org)
        return org, owner

    org, owner = make_org("a")
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B33-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2022, 1, 1), **kw)

    from app.accounts.models import AccessRolePermission, Permission
    payout_role = AccessRole.objects.create(organization=org, name=f"Payout officer {tag}")
    for code in ("payroll.finalize", "fnf.manage", "fnf.approve", "disbursement.initiate"):
        AccessRolePermission.objects.create(access_role=payout_role, permission=Permission.objects.get(code=code))
    pm = employee("pm", payout_role)
    leaver = employee("leaver", bank_account_number="123456789012", bank_ifsc="SBIN0000001", upi_id="leaver@upi")
    leaver2 = employee("leaver2", bank_account_number="223456789012", bank_ifsc="SBIN0000001")
    plain = employee("plain")

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CO, CP, CE = client(owner), client(pm.user), client(plain.user)

    def post(c, url, data=None, key=None):
        kw = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
        r = c.post("/" + url, data or {}, format="json", **kw)
        try:
            return r.status_code, r.json()
        except Exception:
            return r.status_code, {}

    def initiate(c, kind, sid, mode="BANK_TRANSFER"):
        return post(c, "disbursements/initiate/", {"source_type": kind, "source_id": sid, "payment_mode": mode},
                    key=str(uuid4()))

    # ================= before any provider
    s, body = post(CE, "disbursements/options/")
    check("options need a payment permission", s == 403, s)
    s, body = post(CO, "disbursements/options/")
    src = {r["source_type"]: r for r in body["data"]["sources"]}
    check("no provider: manual everywhere, direct pay nowhere (6 types incl. LOAN, batch 39)",
          s == 200 and len(src) == 6 and all(r["manual"] and not r["direct_pay"] for r in src.values())
          and body["data"]["provider"]["configured"] is False, body)

    s, body = post(CO, "disbursements/config/save/", {
        "provider": "RAZORPAYX", "api_key": "rzp_live_mock", "api_secret": "x", "webhook_secret": "w",
        "account_number": "123", "sandbox": False})
    check("new organization saves a provider: every switch stays off",
          s == 200 and not any(direct_pay_flags(org).values()) and DirectPaySettings.objects.filter(organization=org).exists(),
          direct_pay_flags(org))
    s, body = post(CO, "disbursements/settings/", {"salary": True})
    check("switch on refused before the connection test", s == 400 and "salary" in body.get("errors", {}), body)
    s, body = post(CE, "disbursements/settings/", {})
    check("employee cannot open direct pay settings", s == 403, s)
    with patch(f"{RZ}.test"):
        s, body = post(CO, "disbursements/config/test/")
    check("connection test stores verified_at", s == 200 and body["data"]["verified_at"], body)
    s, body = post(CO, "disbursements/settings/", {"settlement": True, "reimbursement": True, "expense": "yes"})
    check("non-boolean refused", s == 400 and "expense" in body["errors"], body)
    s, body = post(CO, "disbursements/settings/", {"settlement": True, "reimbursement": True})
    check("settlement + reimbursements on; salary / expenses off", s == 200 and body["data"]["settlement"]
          and body["data"]["reimbursement"] and not body["data"]["salary"] and not body["data"]["expense"], body)

    s, body = post(CP, "disbursements/options/")
    src = {r["source_type"]: r for r in body["data"]["sources"]}
    check("options for the payroll manager: settlement direct; salary manual with a reason",
          src["SETTLEMENT"]["direct_pay"] is True and src["SALARY"]["direct_pay"] is False
          and "not enabled" in src["SALARY"]["reason"] and src["SALARY"]["manual"] is True, src)
    check("reimbursements switched on but the payroll manager may not pay them -> reason says so",
          src["REIMBURSEMENT"]["direct_pay"] is False and "permission" in (src["REIMBURSEMENT"]["reason"] or ""),
          src["REIMBURSEMENT"])

    # ================= a switched-off type is refused
    vendor = Vendor.objects.create(organization=org, vendor_name="V", upi_id="v@mock", bank_account_holder_name="V",
                                   bank_account_number="123456789", bank_ifsc="SBIN0000001")
    ex = Expense.objects.create(organization=org, vendor=vendor, expense_number=f"B33-{tag}", title="E",
                                expense_type="office", expense_date=date(2026, 11, 1), amount="100.00")
    with patch(f"{RZ}.submit", side_effect=processed) as submit:
        s, body = initiate(CO, "EXPENSE", ex.pk, "UPI")
    check("expense payout refused: direct pay off for vendor expenses (readable message, nothing sent)",
          s == 400 and "not enabled for vendor expenses" in body.get("message", "") and submit.call_count == 0, body)

    # ================= settlement payout
    def settlement(emp, net, reimb=None):
        exr = ExitRequest.objects.create(organization=org, employee=emp, submitted_on=date(2026, 11, 1),
                                         last_working_day=date(2026, 11, 30), status="APPROVED")
        st = FnFSettlement.objects.create(exit=exr, organization=org, employee=emp, status="APPROVED",
                                          total_earnings=net, net_payable=net, calculated_by=owner)
        FnFLine.objects.create(settlement=st, code="SALARY", name="Salary", line_type="EARNING",
                               amount=net - (reimb.amount if reimb else 0), details={"period_start": "2026-11-01"})
        if reimb:
            FnFLine.objects.create(settlement=st, code="REIMB", name="Reimb", line_type="EARNING", amount=reimb.amount,
                                   details={"reimbursement_ids": [reimb.id]})
        return st

    reimb = EmployeeReimbursement.objects.create(organization=org, employee=leaver, reimbursement_number=f"R33-{tag}",
                                                 title="Cab", expense_type="travel", amount=D("500"),
                                                 expense_date=date(2026, 11, 2), status="APPROVED")
    st1 = settlement(leaver, D("5000"), reimb)
    s, body = post(CP, "exits/fnf/detail/", {"exit_id": st1.exit_id})
    check("settlement row says can_direct_pay", s == 200 and body["data"]["can_direct_pay"] is True, body)
    with patch(f"{DP}.broker_available", return_value=False), patch(f"{RZ}.submit", side_effect=processed) as submit:
        s, body = initiate(CP, "SETTLEMENT", st1.pk)
    st1.refresh_from_db()
    reimb.refresh_from_db()
    check("settlement paid directly: payout SUCCEEDED, settlement PAID with UTR, reimbursement settled",
          s == 202 and body["data"]["status"] == "SUCCEEDED" and submit.call_count == 1 and st1.status == "PAID"
          and st1.payment_reference == "UTR-B33" and reimb.status == "PAID", (s, body, st1.status, reimb.status))
    s, body = initiate(CP, "SETTLEMENT", st1.pk)
    check("paid settlement cannot be paid again", s in (400, 409), (s, body))

    # reversal -> finance marks it failed -> settlement back to APPROVED, reimbursement unpaid
    attempt = DisbursementAttempt.objects.get(source_type="SETTLEMENT", source_id=st1.pk)
    from app.disbursements.providers import get_provider
    from app.disbursements.services import apply_provider_response
    apply_provider_response(attempt, get_provider(attempt.configuration), processed(attempt, status="reversed"))
    attempt.refresh_from_db()
    s, body = post(CP, "disbursements/review/resolve/", {"payout_id": str(attempt.pk), "outcome": "FAILED",
                                                         "reason": "Bank returned it"})
    st1.refresh_from_db()
    reimb.refresh_from_db()
    check("reversed payout resolved FAILED: settlement APPROVED again, reimbursement APPROVED",
          attempt.status == "REVIEW_REQUIRED" and s == 200 and st1.status == "APPROVED" and st1.paid_on is None
          and reimb.status == "APPROVED", (attempt.status, s, body, st1.status, reimb.status))

    # open payout blocks manual pay / reopen
    st2 = settlement(leaver2, D("3000"))
    with patch(f"{DP}.broker_available", return_value=False), \
            patch(f"{RZ}.submit", side_effect=lambda a, b: processed(a, status="processing")):
        s, body = initiate(CP, "SETTLEMENT", st2.pk)
    check("payout in progress -> PENDING", s == 202 and body["data"]["status"] == "PENDING", body)
    s1, b1 = post(CP, "exits/fnf/mark-paid/", {"exit_id": st2.exit_id, "payment_reference": "X"})
    s2, b2 = post(CP, "exits/fnf/reopen/", {"exit_id": st2.exit_id})
    check("manual mark-paid and reopen blocked while the payout is open (409)", s1 == 409 and s2 == 409, (b1, b2))

    st3 = settlement(plain, D("0"))
    st3.net_payable = D("-200")
    st3.save()
    s, body = initiate(CP, "SETTLEMENT", st3.pk)
    check("recovery settlement (net below zero) cannot be paid directly", s == 400, body)

    # switch off while a payout waits for the checker
    post(CO, "approvals/workflows/", {"module": "PAYOUT", "levels": 2})
    st4 = settlement(employee("leaver3", bank_account_number="323456789012", bank_ifsc="SBIN0000001"), D("1000"))
    s, body = initiate(CP, "SETTLEMENT", st4.pk)
    held = body.get("data", {}).get("payout_id")
    check("2 levels: settlement payout held for a checker", s == 202 and body["data"]["status"] == "AWAITING_APPROVAL",
          body)
    post(CO, "disbursements/settings/", {"settlement": False})
    from app.approvals.models import ApprovalRequest
    req = ApprovalRequest.objects.filter(organization=org, module="PAYOUT", object_key=str(held)).first()
    s, body = post(CO, "approvals/review/", {"request_id": req.id, "approve": True})
    check("checker approval refused after direct pay was switched off", s == 400
          and DisbursementAttempt.objects.get(pk=held).status == "AWAITING_APPROVAL", (s, body))
    post(CO, "approvals/workflows/", {"module": "PAYOUT", "levels": 1})

    # ================= legacy organization (provider before batch 33)
    org2, owner2 = make_org("b")
    from app.disbursements.providers import encrypt
    OrganizationPaymentConfiguration.objects.create(organization=org2, provider="RAZORPAYX", sandbox=False,
                                                    is_active=True, encrypted_credentials=encrypt({"api_key": "k"}))
    flags = direct_pay_flags(org2)
    check("legacy organization: the four existing types stay on, settlement off",
          flags == {"SALARY": True, "REIMBURSEMENT": True, "EXPENSE": True, "RECURRING_EXPENSE": True,
                    "SETTLEMENT": False, "LOAN": False}, flags)
    C2 = client(owner2)
    s, body = post(C2, "disbursements/config/save/", {
        "provider": "RAZORPAYX", "api_key": "rzp_live_mock2", "api_secret": "x", "webhook_secret": "w",
        "account_number": "123", "sandbox": False})
    check("legacy organization saving a new provider keeps its switches", s == 200 and direct_pay_flags(org2) == flags,
          direct_pay_flags(org2))

    # ================= ShiftBreak default (batch 33 delivery)
    from app.attendance.models import Shift, ShiftBreak
    from datetime import time
    sh = Shift.objects.create(organization=org, name="G", start_time=time(9), end_time=time(18))
    br = ShiftBreak.objects.create(shift=sh, name="Lunch", start_time=time(13), end_time=time(13, 30))
    check("a break saved without is_paid is paid", br.is_paid is True)


def main():
    try:
        with override_settings(DISBURSEMENTS_ENCRYPTION_KEY=Fernet.generate_key().decode(),
                               DISBURSEMENTS_LIVE_ENABLED=True), \
                patch("django.db.transaction.on_commit", side_effect=lambda fn, *a, **k: fn()):
            with transaction.atomic():
                run()
                raise Rollback()
    except Rollback:
        pass
    except Exception:
        traceback.print_exc()
        RESULTS.append(("unexpected exception", False))
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\nBatch 33: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
