"""
Batch 55 checks: billing — seller profile, buyer GST details, quotes (new / renew / upgrade / downgrade), GST split,
Razorpay checkout + verify + webhook (gateway mocked), invoice numbers, renewal invoices, reminders, suspension for
non-payment and offline payment, refunds, cancel / resume, PDF, super admin invoices and revenue.
Everything is rolled back; nothing is sent to Razorpay.

    python manage.py shell -c "exec(open('scripts/test_batch55.py').read())"
"""
import json
import sys
import traceback
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock
from uuid import uuid4

from dateutil.relativedelta import relativedelta
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

D = Decimal
RESULTS = []
TODAY = timezone.localdate()


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None):
    r = c.post("/" + url, data or {}, format="json")
    if r.get("Content-Type", "").startswith("application/pdf"):
        return r.status_code, {"pdf": r.content}
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from app.subscriptions import billing, gateway
    from app.subscriptions.billing import financial_year
    from app.subscriptions.models import (BillingProfile, Invoice, Payment, PlatformSubscriptionSettings, Plan,
                                          Subscription, SubscriptionEvent)
    from app.subscriptions.services import seed_default_plans

    seed_default_plans()
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]

    def user(name, role=emp_role, su=False):
        n[0] += 1
        return User.objects.create(username=f"b55_{name}_{tag}", email=f"b55_{name}_{tag}@x.test",
                                   mobile=f"55{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(),
                                   last_name="T", is_superuser=su)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    sup = user("su", admin_role, su=True)
    CS = client(sup)
    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B55 {tag}", owner=owner, state="Maharashtra")
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    for i in range(3):
        n[0] += 1
        Employee.objects.create(organization=org, first_name=f"E{i}", last_name="T", employee_code=f"B55-{i}-{tag}",
                                employment_status="ACTIVE", joining_date=date(2024, 1, 1),
                                mobile=f"65{dg}{n[0]:05d}"[:10])
    hr_user = user("hr")
    OrganizationMembership.objects.create(organization=org, user=hr_user, is_active=True)
    CO, CH = client(owner), client(hr_user)

    # plans with prices (their own codes, so real plans stay untouched)
    def plan(code, base, per, mods):
        return Plan.objects.create(code=f"{code}{tag}".upper(), name=f"{code} {tag}", base_price=D(base),
                                   price_per_employee=D(per), modules=mods)
    p_small = plan("Small", "0", "50", ["attendance", "leave", "payroll"])
    p_mid = plan("Mid", "500", "80", ["attendance", "leave", "payroll", "assets"])
    p_big = plan("Big", "1000", "100", ["attendance", "leave", "payroll", "assets", "recruitment"])
    p_free = plan("Free", "0", "0", ["attendance"])
    Subscription.objects.create(organization=org, plan=p_small, status="TRIAL", trial_ends_on=TODAY + timedelta(days=5))

    # ================= 1. seller profile
    s, body = post(CS, "subscriptions/su/billing/profile/", {"gstin": "27ABCDE1234"})
    check("seller GSTIN format checked", s == 400 and "gstin" in body.get("errors", {}), body)
    s, body = post(CS, "subscriptions/su/billing/profile/", {
        "legal_name": "Quivonex Tech Pvt Ltd", "address": "Pune", "state_name": "Maharashtra",
        "gstin": "27ABCDE1234F1Z5", "invoice_prefix": "QX", "gst_rate": "18", "reminder_days": "0,1,3",
        "suspend_after_days": 30, "invoice_days_before": 3})
    check("seller profile saved + gateway status (no secrets)",
          s == 200 and body["data"]["gstin"] == "27ABCDE1234F1Z5" and "configured" in body["data"]["gateway"]
          and "key_secret" not in json.dumps(body), body)
    s, body = post(CO, "subscriptions/su/billing/profile/")
    check("company owner cannot open the seller profile", s == 403, s)

    # ================= 2. quote while on trial -> NEW, same state -> CGST + SGST
    s, body = post(CO, "subscriptions/billing/quote/", {"plan_id": p_mid.id})
    q = body.get("data") or {}
    check("quote: NEW, base 500 + 3 × 80 = 740, CGST 66.60 + SGST 66.60, total 873.20",
          s == 200 and q["type"] == "NEW" and q["subtotal"] == "740.00" and q["cgst"] == "66.60"
          and q["sgst"] == "66.60" and q["total"] == "873.20", q)

    # ================= 3. buyer GST details in another state -> IGST on the invoice
    s, body = post(CO, "subscriptions/billing/details/", {"gstin": "29abcde1234f1z5", "state_name": "Karnataka",
                                                          "billing_name": "B55 Pvt Ltd"})
    check("buyer details saved (GSTIN upper-cased)", s == 200 and body["data"]["saved"]["gstin"] == "29ABCDE1234F1Z5",
          body)
    orders = []

    def fake_order(amount_paise, receipt, notes=None):
        orders.append(amount_paise)
        return {"id": f"order_{tag}_{len(orders)}", "amount": amount_paise, "currency": "INR"}

    with mock.patch.object(gateway, "create_order", side_effect=fake_order), \
            mock.patch.object(gateway, "key_id", return_value="rzp_test_x"):
        s, body = post(CO, "subscriptions/billing/checkout/", {"plan_id": p_mid.id})
        first = body.get("data") or {}
        s2, body2 = post(CO, "subscriptions/billing/checkout/", {"plan_id": p_mid.id})
        co = body2.get("data") or {}
    inv = Invoice.objects.get(id=co["invoice"]["id"])
    check("checkout: invoice due (no number yet), IGST 133.20, Razorpay order in paise",
          s2 == 200 and inv.status == "DUE" and inv.number is None and inv.igst == D("133.20") and inv.cgst == 0
          and co["checkout"]["amount"] == 87320 and co["checkout"]["key_id"] == "rzp_test_x", co)
    check("a second checkout cancels the first unpaid one",
          Invoice.objects.get(id=first["invoice"]["id"]).status == "VOID", first)

    # ================= 4. verify
    order_id = co["checkout"]["order_id"]
    with mock.patch.object(gateway, "verify_payment", return_value=False):
        s, body = post(CO, "subscriptions/billing/verify/", {"razorpay_order_id": order_id,
                                                             "razorpay_payment_id": "pay_1", "razorpay_signature": "x"})
    check("verify: bad signature refused, invoice stays due", s == 400 and Invoice.objects.get(id=inv.id).status == "DUE",
          body)
    with mock.patch.object(gateway, "verify_payment", return_value=True):
        s, body = post(CO, "subscriptions/billing/verify/", {"razorpay_order_id": order_id,
                                                             "razorpay_payment_id": "pay_1", "razorpay_signature": "ok"})
        s2, body2 = post(CO, "subscriptions/billing/verify/", {"razorpay_order_id": order_id,
                                                               "razorpay_payment_id": "pay_1", "razorpay_signature": "ok"})
    inv.refresh_from_db()
    sub = Subscription.objects.get(organization=org)
    fy = financial_year(TODAY)
    check("verify: paid, numbered QX/<FY>/n, plan Mid ACTIVE for one month",
          s == 200 and inv.status == "PAID" and inv.number.startswith(f"QX/{fy}/") and sub.status == "ACTIVE"
          and sub.plan_id == p_mid.id and sub.current_period_end == TODAY + relativedelta(months=1) - timedelta(days=1),
          (body, inv.number, sub.status, sub.current_period_end))
    check("verify twice: no second number, one captured payment",
          s2 == 200 and Invoice.objects.get(id=inv.id).number == inv.number
          and Payment.objects.filter(invoice=inv, status="CAPTURED").count() == 1, body2)

    # ================= 5. upgrade (pro-rated), paid by webhook
    period_start = sub.current_period_end + timedelta(days=1) - relativedelta(months=1)
    total_days = (sub.current_period_end - period_start).days + 1
    left = (sub.current_period_end - TODAY).days + 1
    expect = billing.q2((D("1300") - D("740")) * left / total_days)
    s, body = post(CO, "subscriptions/billing/quote/", {"plan_id": p_big.id})
    check("quote upgrade: pro-rated difference for the days left",
          s == 200 and body["data"]["type"] == "UPGRADE" and body["data"]["subtotal"] == str(expect), (body, expect))
    with mock.patch.object(gateway, "create_order", side_effect=fake_order), \
            mock.patch.object(gateway, "key_id", return_value="rzp_test_x"):
        s, body = post(CO, "subscriptions/billing/checkout/", {"plan_id": p_big.id})
    up = body["data"]
    hook = {"event": "payment.captured", "payload": {"payment": {"entity": {
        "id": "pay_2", "order_id": up["checkout"]["order_id"], "amount": up["checkout"]["amount"]}}}}
    anon = APIClient()
    with mock.patch.object(gateway, "verify_webhook", return_value=False):
        r = anon.post("/subscriptions/billing/webhook/", data=json.dumps(hook), content_type="application/json",
                      HTTP_X_RAZORPAY_SIGNATURE="bad")
    check("webhook: bad signature refused", r.status_code == 400, r.status_code)
    with mock.patch.object(gateway, "verify_webhook", return_value=True):
        r = anon.post("/subscriptions/billing/webhook/", data=json.dumps(hook), content_type="application/json",
                      HTTP_X_RAZORPAY_SIGNATURE="ok")
    sub.refresh_from_db()
    check("webhook payment.captured: upgrade paid, plan Big now, period end unchanged",
          r.status_code == 200 and sub.plan_id == p_big.id and sub.current_period_end == period_start
          + relativedelta(months=1) - timedelta(days=1), (r.content[:200], sub.plan_id))
    s, _b = post(CO, "recruitment/applicant/list/")
    check("the upgraded plan's modules work at once (recruitment)", s == 200, s)

    # ================= 6. downgrade scheduled / cancelled
    s, body = post(CO, "subscriptions/billing/checkout/", {"plan_id": p_mid.id})
    sub.refresh_from_db()
    check("downgrade: scheduled for renewal, no invoice", s == 200 and body["data"]["type"] == "DOWNGRADE"
          and sub.scheduled_plan_id == p_mid.id and body["data"]["invoice"] is None, body)
    s, body = post(CO, "subscriptions/my-plan/")
    check("my-plan shows the scheduled plan", body["data"]["scheduled_plan"] == p_mid.name, body["data"].get("scheduled_plan"))
    s, body = post(CO, "subscriptions/billing/downgrade/cancel/")
    sub.refresh_from_db()
    check("cancel the scheduled downgrade", s == 200 and sub.scheduled_plan_id is None, body)

    # ================= 7. renewal invoice, reminders, failed payment
    Subscription.objects.filter(id=sub.id).update(current_period_end=TODAY + timedelta(days=2))
    with mock.patch("app.communications.notification_service.notify"):
        out = billing.run_billing_daily()
        out2 = billing.run_billing_daily()
    ren = Invoice.objects.filter(organization=org, kind="RENEW", status="DUE").first()
    check("daily: one renewal invoice, due the day after the period ends, at the Big price",
          ren and ren.due_on == TODAY + timedelta(days=3) and ren.subtotal == D("1300.00")
          and Invoice.objects.filter(organization=org, kind="RENEW").count() == 1, (out, out2))
    s, body = post(CO, "subscriptions/my-access/")
    check("plan_access.payment_due for the banner", body["data"]["payment_due"]["invoice_id"] == ren.id, body["data"])
    Invoice.objects.filter(id=ren.id).update(due_on=TODAY - timedelta(days=3))
    with mock.patch("app.communications.notification_service.notify"):
        billing.run_billing_daily()
        billing.run_billing_daily()
    ren.refresh_from_db()
    check("daily: reminders 0, 1, 3 recorded once", ren.reminders_sent == [0, 1, 3]
          and SubscriptionEvent.objects.filter(organization=org, event_type="PAYMENT_REMINDER").count() == 1,
          ren.reminders_sent)
    with mock.patch.object(gateway, "create_order", side_effect=fake_order), \
            mock.patch.object(gateway, "key_id", return_value="rzp_test_x"):
        s, body = post(CO, "subscriptions/billing/pay-invoice/", {"invoice_id": ren.id})
    oid = body["data"]["checkout"]["order_id"]
    fail = {"event": "payment.failed", "payload": {"payment": {"entity": {
        "id": "pay_3", "order_id": oid, "error_description": "Card declined"}}}}
    with mock.patch.object(gateway, "verify_webhook", return_value=True), \
            mock.patch("app.communications.notification_service.notify"):
        anon.post("/subscriptions/billing/webhook/", data=json.dumps(fail), content_type="application/json",
                  HTTP_X_RAZORPAY_SIGNATURE="ok")
    p3 = Payment.objects.get(gateway_order_id=oid)
    check("webhook payment.failed: recorded with the reason, invoice still due",
          p3.status == "FAILED" and "declined" in p3.failure_reason and Invoice.objects.get(id=ren.id).status == "DUE",
          p3.failure_reason)
    s, body = post(CO, "subscriptions/billing/payments/list/")
    check("payments list shows the failed attempt", any(p["status"] == "FAILED" for p in body["data"]), body)

    # ================= 8. suspension for non-payment, lifted by an offline payment
    Subscription.objects.filter(id=sub.id).update(current_period_end=TODAY - timedelta(days=31))
    Invoice.objects.filter(id=ren.id).update(due_on=TODAY - timedelta(days=30))
    with mock.patch("app.communications.notification_service.notify"):
        out = billing.run_billing_daily()
    org.refresh_from_db()
    sub.refresh_from_db()
    check("30 days unpaid: company suspended for non-payment", org.status == "SUSPENDED"
          and sub.suspended_for_nonpayment, (out, org.status))
    s, body = post(CS, "subscriptions/su/invoices/record-payment/", {"invoice_id": ren.id})
    check("offline payment needs a reference", s == 400, body)
    with mock.patch("app.communications.notification_service.notify"):
        s, body = post(CS, "subscriptions/su/invoices/record-payment/", {"invoice_id": ren.id,
                                                                         "reference": "UTR123", "note": "NEFT"})
    org.refresh_from_db()
    sub.refresh_from_db()
    check("offline payment: invoice paid, company active again, period renewed",
          s == 200 and org.status == "ACTIVE" and not sub.suspended_for_nonpayment
          and sub.current_period_end == Invoice.objects.get(id=ren.id).period_end and sub.status == "ACTIVE",
          (body.get("message"), org.status, sub.current_period_end))

    # ================= 9. refunds
    p1 = Payment.objects.get(gateway_payment_id="pay_1")
    with mock.patch.object(gateway, "refund", return_value={"id": "rfnd_1"}) as rf:
        s, body = post(CS, "subscriptions/su/payments/refund/", {"payment_id": p1.id, "amount": "100",
                                                                 "reason": "Goodwill"})
        called = rf.call_args
        s2, body2 = post(CS, "subscriptions/su/payments/refund/", {"payment_id": p1.id, "reason": "Rest"})
    p1.refresh_from_db()
    check("refund: partial through Razorpay (paise), then the rest -> REFUNDED, invoice REFUNDED",
          s == 200 and called[0][1] == 10000 and s2 == 200 and p1.status == "REFUNDED"
          and Invoice.objects.get(id=inv.id).status == "REFUNDED", (body, body2))

    # ================= 10. cancel at period end / resume
    s, body = post(CH, "subscriptions/billing/cancel/")
    check("a plain employee cannot cancel", s == 403, s)
    s, body = post(CO, "subscriptions/billing/cancel/", {"reason": "Closing"})
    s2, b2 = post(CO, "subscriptions/billing/resume/")
    check("owner cancels at period end, then resumes", s == 200 and body["data"]["cancel_at_period_end"]
          and s2 == 200 and not b2["data"]["cancel_at_period_end"], (body, b2))
    post(CO, "subscriptions/billing/cancel/")
    Subscription.objects.filter(id=sub.id).update(current_period_end=TODAY - timedelta(days=1))
    with mock.patch("app.communications.notification_service.notify"):
        billing.run_billing_daily()
    check("after the period: CANCELLED (read-only), no renewal invoice",
          Subscription.objects.get(id=sub.id).status == "CANCELLED"
          and not Invoice.objects.filter(organization=org, kind="RENEW", status="DUE").exists())

    # ================= 11. PDF, lists, manual invoice, revenue
    s, body = post(CO, "subscriptions/billing/invoices/pdf/", {"invoice_id": inv.id})
    check("invoice PDF", s == 200 and body.get("pdf", b"")[:4] == b"%PDF", s)
    s, body = post(CO, "subscriptions/billing/invoices/list/")
    check("company invoice list", s == 200 and len(body["data"]) >= 4, len(body.get("data") or []))
    s, body = post(CS, "subscriptions/su/invoices/create/", {"organization_id": org.id, "description": "Setup",
                                                             "amount": "2000"})
    man = (body.get("data") or {}).get("id")
    s2, b2 = post(CS, "subscriptions/su/invoices/void/", {"invoice_id": man, "reason": "Waived"})
    check("SU manual invoice with GST, then cancelled", s == 201 and body["data"]["total"] == "2360.00"
          and s2 == 200 and b2["data"]["status"] == "VOID", (body, b2))
    s, body = post(CS, "subscriptions/su/invoices/list/", {"organization_id": org.id, "status": "PAID"})
    check("SU invoice list filtered", s == 200 and all(r["status"] == "PAID" for r in body["data"]) and body["data"],
          body)
    s, body = post(CS, "subscriptions/su/revenue/")
    check("SU revenue: collected and refunds this month", s == 200 and D(body["data"]["collected"]) > 0
          and D(body["data"]["refunded"]) >= D("873.20"), body.get("data"))

    # ================= 12. free plan applies at once
    org2 = Organization.objects.create(organization_name=f"B55 Free {tag}", owner=owner)
    with mock.patch.object(gateway, "create_order") as co_mock:
        s, body = post(CO, "subscriptions/billing/checkout/", {"plan_id": p_free.id, "organization_id": org2.id})
    check("membership required for another company", s in (403, 404), s)
    OrganizationMembership.objects.create(organization=org2, user=owner, is_active=True)
    with mock.patch.object(gateway, "create_order") as co_mock:
        s, body = post(CO, "subscriptions/billing/checkout/", {"plan_id": p_free.id, "organization_id": org2.id})
    check("free plan: applied at once, no invoice, no gateway call",
          s == 200 and body["data"].get("applied") and not co_mock.called
          and Subscription.objects.get(organization=org2).status == "ACTIVE", body)
    with mock.patch.object(gateway, "is_configured", return_value=False):
        s, body = post(CO, "subscriptions/billing/checkout/", {"plan_id": p_mid.id, "organization_id": org2.id})
    check("keys missing: clear 503 message (pay by bank transfer)", s == 503 and "not set up" in body["message"], body)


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
print(f"\nBatch 55: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
