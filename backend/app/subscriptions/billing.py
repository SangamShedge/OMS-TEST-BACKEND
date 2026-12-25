"""
Batch 55: billing — quotes, invoices (GST), Razorpay checkout, payments, refunds, renewals, reminders,
suspension for non-payment.

Periods: period_end is the LAST day covered. Subscription.current_period_end = last paid day.
An unpaid invoice has no number ("proforma"); the tax-invoice number is given when it is paid, so cancelled
invoices never leave gaps in the numbering.
"""
import logging
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from dateutil.relativedelta import relativedelta
from django.db import transaction
from django.utils import timezone

from . import gateway
from .models import (BillingProfile, CompanyBillingDetails, Invoice, InvoiceCounter, Payment, Plan, Subscription,
                     SubscriptionOverride)
from .services import SubscriptionError, active_employees, event, today

logger = logging.getLogger(__name__)
ZERO = Decimal("0")


def q2(v):
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


CYCLE_MONTHS = {"MONTHLY": 1, "QUARTERLY": 3, "HALF_YEARLY": 6, "YEARLY": 12}          # batch 62
CYCLE_WORDS = {"MONTHLY": "month", "QUARTERLY": "quarter", "HALF_YEARLY": "half-year", "YEARLY": "year"}


def cycle_delta(cycle):
    return relativedelta(months=CYCLE_MONTHS.get(cycle, 1))


def period_after(start, cycle):
    """(start, last day) of one billing cycle beginning on `start`."""
    end = start + cycle_delta(cycle) - timedelta(days=1)
    return start, end


def financial_year(d):
    y = d.year if d.month >= 4 else d.year - 1
    return f"{y}-{(y + 1) % 100:02d}"


# ---------------------------------------------------------------- parties
def seller_snapshot():
    p = BillingProfile.get()
    return {"legal_name": p.legal_name, "trade_name": p.trade_name, "address": p.address, "state": p.state_name,
            "gstin": p.gstin, "pan": p.pan, "email": p.email, "phone": p.phone, "sac_code": p.sac_code,
            "bank_details": p.bank_details, "footer_note": p.footer_note}


def buyer_details(org):
    d = CompanyBillingDetails.objects.filter(organization=org).first()
    address = ", ".join(x for x in [org.address_line_1, org.address_line_2, org.city, org.district, org.state,
                                    org.pincode] if x)
    return {
        "billing_name": (d.billing_name if d and d.billing_name else (org.legal_name or org.organization_name)),
        "gstin": (d.gstin if d and d.gstin else (org.gst_number or "")),
        "address": (d.address if d and d.address else address),
        "state": (d.state_name if d and d.state_name else (org.state or "")),
        "email": (d.email if d and d.email else (org.email or "")),
        "phone": (d.phone if d and d.phone else ""),
        "organization_code": org.organization_code,
    }


def tax_for(subtotal, seller, buyer, rate):
    """GST split. No seller GSTIN = no GST. Same state (GSTIN prefix or state name) = CGST + SGST, else IGST."""
    out = {"cgst": ZERO, "sgst": ZERO, "igst": ZERO, "place_of_supply": buyer.get("state") or seller.get("state")}
    if not seller.get("gstin") or subtotal <= 0:
        out["total"] = q2(subtotal)
        return out
    s_code, b_code = seller["gstin"][:2], (buyer.get("gstin") or "")[:2]
    if b_code:
        same = s_code == b_code
    elif buyer.get("state"):
        same = buyer["state"].strip().lower() == (seller.get("state") or "").strip().lower()
    else:
        same = True       # buyer state unknown: place of supply = supplier's state
    if same:
        half = q2(subtotal * rate / 200)
        out["cgst"], out["sgst"] = half, half
    else:
        out["igst"] = q2(subtotal * rate / 100)
    out["total"] = q2(subtotal + out["cgst"] + out["sgst"] + out["igst"])
    return out


# ---------------------------------------------------------------- prices
def custom_price(org):
    o = SubscriptionOverride.objects.filter(organization=org, kind="PRICE", is_active=True).order_by("-created_at") \
        .first()
    if o is None or (o.ends_on and o.ends_on < today()):
        return None
    try:
        return q2(o.value)
    except Exception:
        return None


def price_lines(org, plan, employees=None):
    """[(description, quantity, rate, amount)] for one full cycle of `plan`."""
    custom = custom_price(org)
    cycle = CYCLE_WORDS.get(plan.billing_cycle, "month")
    if custom is not None:
        return [(f"{plan.name} plan — agreed price per {cycle}", 1, custom, custom)]
    employees = active_employees(org) if employees is None else employees
    lines = []
    if plan.base_price:
        lines.append((f"{plan.name} plan — base price per {cycle}", 1, q2(plan.base_price), q2(plan.base_price)))
    if plan.price_per_employee:
        n = max(employees, 1)
        lines.append((f"{plan.name} plan — {n} active employees × ₹{plan.price_per_employee} per {cycle}", n,
                      q2(plan.price_per_employee), q2(plan.price_per_employee * n)))
    return lines


def cycle_price(org, plan):
    return q2(sum((l[3] for l in price_lines(org, plan)), ZERO))


# ---------------------------------------------------------------- quote
def quote(org, plan):
    """What choosing `plan` now means: NEW (start paying), RENEW (same plan, next period), UPGRADE (pro-rated now),
    DOWNGRADE (at renewal, no charge)."""
    if not plan.is_active:
        raise SubscriptionError("Validation failed.", {"plan_id": ["This plan is not available."]})
    from .services import entitlement
    sub = Subscription.objects.select_related("plan").filter(organization=org).first()
    ent = entitlement(org)
    t = today()
    cycle = plan.billing_cycle
    if sub is None or ent["effective_status"] in ("TRIAL", "EXPIRED", "CANCELLED", "UNPAID") or not sub.current_period_end:
        start, end = period_after(t, cycle)
        lines = price_lines(org, plan)
        return _q("NEW", plan, lines, start, end, f"{plan.name} from {start:%d %b %Y} to {end:%d %b %Y}.")
    if plan.id == sub.plan_id:
        start, end = period_after(sub.current_period_end + timedelta(days=1), cycle)
        return _q("RENEW", plan, price_lines(org, plan), start, end,
                  f"Renew {plan.name} from {start:%d %b %Y} to {end:%d %b %Y}.")
    if sub.current_period_end < t:
        raise SubscriptionError("Your renewal is overdue. Pay the due invoice first, then change the plan.")
    new_price, old_price = cycle_price(org, plan), cycle_price(org, sub.plan)
    if new_price <= old_price:
        return {"type": "DOWNGRADE", "plan": {"id": plan.id, "name": plan.name}, "lines": [], "subtotal": "0.00",
                "cgst": "0.00", "sgst": "0.00", "igst": "0.00", "total": "0.00",
                "takes_effect_on": sub.current_period_end + timedelta(days=1),
                "message": f"You move to {plan.name} on {sub.current_period_end + timedelta(days=1):%d %b %Y}, at "
                           f"your next renewal. Modules not in {plan.name} will be hidden then (data is kept)."}
    period_start = sub.current_period_end + timedelta(days=1) - cycle_delta(sub.plan.billing_cycle)
    total_days = (sub.current_period_end - period_start).days + 1
    left = (sub.current_period_end - t).days + 1
    diff = q2((new_price - old_price) * left / total_days)
    lines = [(f"Upgrade {sub.plan.name} → {plan.name} for the remaining {left} of {total_days} days "
              f"(₹{new_price} − ₹{old_price} per cycle)", 1, diff, diff)]
    return _q("UPGRADE", plan, lines, t, sub.current_period_end,
              f"{plan.name} starts now. You pay the difference for the {left} days left; from "
              f"{sub.current_period_end + timedelta(days=1):%d %b %Y} the renewal is at the {plan.name} price.")


def _q(kind, plan, lines, start, end, message):
    seller, profile = seller_snapshot(), BillingProfile.get()
    subtotal = q2(sum((l[3] for l in lines), ZERO))
    return {"type": kind, "plan": {"id": plan.id, "name": plan.name}, "period_start": start, "period_end": end,
            "lines": [{"description": d, "quantity": qn, "rate": str(r), "amount": str(a)} for d, qn, r, a in lines],
            "subtotal": str(subtotal), "gst_rate": str(profile.gst_rate), "message": message,
            **{k: str(v) for k, v in tax_for(subtotal, seller, {}, profile.gst_rate).items()
               if k in ("cgst", "sgst", "igst", "total")}}


# ---------------------------------------------------------------- invoices
@transaction.atomic
def create_invoice(org, kind, lines, user=None, plan=None, period_start=None, period_end=None, due_on=None,
                   notes=""):
    profile = BillingProfile.get()
    seller, buyer = seller_snapshot(), buyer_details(org)
    subtotal = q2(sum((Decimal(str(l["amount"])) for l in lines), ZERO))
    tax = tax_for(subtotal, seller, buyer, profile.gst_rate)
    inv = Invoice.objects.create(
        organization=org, kind=kind, plan=plan, period_start=period_start, period_end=period_end, lines=lines,
        subtotal=subtotal, cgst=tax["cgst"], sgst=tax["sgst"], igst=tax["igst"], total=tax["total"],
        gst_rate=profile.gst_rate, place_of_supply=tax["place_of_supply"] or "", seller=seller, buyer=buyer,
        issued_on=today(), due_on=due_on or today(), notes=notes, created_by=user)
    event(org, "INVOICE_CREATED", f"Invoice for ₹{inv.total} ({inv.get_kind_display()}) — due {inv.due_on:%d %b %Y}.",
          user, {"invoice_id": inv.id})
    return inv


def _number(on):
    fy = financial_year(on)
    counter, _ = InvoiceCounter.objects.select_for_update().get_or_create(financial_year=fy)
    counter.last_number += 1
    counter.save(update_fields=["last_number"])
    prefix = (BillingProfile.get().invoice_prefix or "INV").strip("/")
    return f"{prefix}/{fy}/{counter.last_number:04d}"


def void_other_checkouts(org, user, keep_id=None):
    for old in Invoice.objects.filter(organization=org, status="DUE", kind__in=("NEW", "UPGRADE")) \
            .exclude(id=keep_id):
        old.status, old.void_reason = "VOID", "Replaced by a newer checkout."
        old.save(update_fields=["status", "void_reason", "updated_at"])


def void_invoice(inv, reason, user):
    if inv.status != "DUE":
        raise SubscriptionError("Only an unpaid invoice can be cancelled.")
    if not (reason or "").strip():
        raise SubscriptionError("Validation failed.", {"reason": ["Say why."]})
    inv.status, inv.void_reason = "VOID", reason.strip()
    inv.save(update_fields=["status", "void_reason", "updated_at"])
    Payment.objects.filter(invoice=inv, status="CREATED").update(status="FAILED", failure_reason="Invoice cancelled.")
    event(inv.organization, "INVOICE_CREATED", f"Invoice for ₹{inv.total} cancelled: {reason.strip()}", user,
          {"invoice_id": inv.id})
    return inv


# ---------------------------------------------------------------- checkout
def _order_for(inv, user):
    """Start an online payment for an unpaid invoice -> (payment, checkout payload for Razorpay Checkout)."""
    if inv.status != "DUE":
        raise SubscriptionError("This invoice is not waiting for payment.")
    try:
        order = gateway.create_order(int(inv.total * 100), receipt=f"inv-{inv.id}",
                                     notes={"invoice_id": str(inv.id), "organization_id": str(inv.organization_id)})
    except gateway.GatewayError as exc:
        raise SubscriptionError(str(exc), http_status=503)
    pay = Payment.objects.create(organization=inv.organization, invoice=inv, method="RAZORPAY", amount=inv.total,
                                 gateway_order_id=order["id"], raw={"order": order}, recorded_by=user)
    b = inv.buyer or {}
    return pay, {"key_id": gateway.key_id(), "order_id": order["id"], "amount": int(inv.total * 100),
                 "currency": "INR", "name": (inv.seller or {}).get("trade_name") or (inv.seller or {}).get("legal_name")
                 or "Subscription", "description": inv.get_kind_display() + (f" — {inv.plan.name}" if inv.plan else ""),
                 "prefill": {"name": b.get("billing_name"), "email": b.get("email"), "contact": b.get("phone")},
                 "notes": {"invoice_id": inv.id}, "invoice_id": inv.id, "mode": gateway.mode()}


@transaction.atomic
def checkout(org, plan, user):
    q = quote(org, plan)
    sub = Subscription.objects.select_for_update().filter(organization=org).first()
    if q["type"] == "DOWNGRADE":
        sub.scheduled_plan, sub.updated_by = plan, user
        sub.save(update_fields=["scheduled_plan", "updated_by", "updated_at"])
        event(org, "DOWNGRADE_SCHEDULED", f"Move to {plan.name} scheduled for {q['takes_effect_on']:%d %b %Y}.", user,
              {"plan_id": plan.id})
        return {"type": "DOWNGRADE", "quote": q, "invoice": None, "checkout": None}
    lines = q["lines"]
    if Decimal(q["total"]) <= 0:
        # free plan / zero difference: apply at once, no invoice
        _apply(org, q["type"], plan, q.get("period_end"), user)
        return {"type": q["type"], "quote": q, "invoice": None, "checkout": None, "applied": True}
    if q["type"] == "RENEW":
        due = Invoice.objects.filter(organization=org, status="DUE", kind="RENEW").first()
        if due:
            pay, payload = _order_for(due, user)
            return {"type": "RENEW", "quote": q, "invoice": invoice_row(due), "checkout": payload}
    void_other_checkouts(org, user)
    inv = create_invoice(org, q["type"], lines, user, plan=plan, period_start=q["period_start"],
                         period_end=q["period_end"], due_on=today())
    pay, payload = _order_for(inv, user)
    return {"type": q["type"], "quote": q, "invoice": invoice_row(inv), "checkout": payload}


def pay_invoice(inv, user):
    with transaction.atomic():
        pay, payload = _order_for(inv, user)
    return payload


# ---------------------------------------------------------------- paid / failed
def _apply(org, kind, plan, period_end, user):
    sub = Subscription.objects.select_for_update().filter(organization=org).first()
    if kind == "MANUAL":
        return sub
    if sub is None:
        sub = Subscription(organization=org, plan=plan, started_on=today())
    if kind == "NEW":
        sub.plan, sub.status, sub.trial_ends_on = plan, "ACTIVE", None
        sub.current_period_end, sub.scheduled_plan, sub.cancel_at_period_end = period_end, None, False
    elif kind == "RENEW":
        sub.plan, sub.status, sub.current_period_end, sub.scheduled_plan = plan, "ACTIVE", period_end, None
    elif kind == "UPGRADE":
        sub.plan, sub.scheduled_plan = plan, None
    sub.updated_by = user
    sub.save()
    return sub


@transaction.atomic
def mark_paid(inv, payment, user=None):
    """Idempotent: the invoice gets its number, the plan / period is applied, a suspension for non-payment ends."""
    inv = Invoice.objects.select_for_update().get(pk=inv.pk)
    if payment.status != "CAPTURED":
        payment.status, payment.paid_at = "CAPTURED", payment.paid_at or timezone.now()
        payment.save(update_fields=["status", "paid_at"])
    if inv.status == "PAID":
        return inv
    if inv.status != "DUE":
        logger.warning("Payment %s captured for invoice %s in status %s", payment.id, inv.id, inv.status)
        return inv
    inv.status, inv.paid_at, inv.number = "PAID", timezone.now(), _number(today())
    inv.save(update_fields=["status", "paid_at", "number", "updated_at"])
    org = inv.organization
    sub = _apply(org, inv.kind, inv.plan, inv.period_end, user)
    event(org, "PAYMENT_RECEIVED", f"Payment of ₹{payment.amount} received — invoice {inv.number}.", user,
          {"invoice_id": inv.id, "payment_id": payment.id, "method": payment.method})
    if sub is not None and sub.suspended_for_nonpayment:
        from app.accounts import org_status
        try:
            org_status.apply(org, "ACTIVE", "Payment received.", user=user)
        except org_status.StatusError:
            pass
        sub.suspended_for_nonpayment = False
        sub.save(update_fields=["suspended_for_nonpayment", "updated_at"])
    _tell_company(org, "PAYMENT_RECEIVED", "Payment received",
                  f"₹{payment.amount} received. Invoice {inv.number} is ready to download.")
    _platform(  # batch 59
        "PAYMENT_RECEIVED", f"Payment received: {org.organization_name}",
        f"₹{payment.amount} — invoice {inv.number} ({payment.get_method_display()}).", org.id)
    return inv


def payment_failed(payment, reason):
    if payment.status in ("CAPTURED", "REFUNDED", "PARTIALLY_REFUNDED"):
        return payment
    payment.status, payment.failure_reason = "FAILED", (reason or "Payment failed.")[:300]
    payment.save(update_fields=["status", "failure_reason"])
    event(payment.organization, "PAYMENT_FAILED", f"Payment of ₹{payment.amount} failed: {payment.failure_reason}",
          details={"invoice_id": payment.invoice_id, "payment_id": payment.id})
    _tell_company(payment.organization, "PAYMENT_FAILED", "Payment failed",
                  f"Your payment of ₹{payment.amount} failed ({payment.failure_reason}). Please try again from "
                  f"Plan & billing.")
    _platform("PAYMENT_FAILED", f"Payment failed: {payment.organization.organization_name}",  # batch 59
              f"₹{payment.amount}: {payment.failure_reason}", payment.organization_id)
    return payment


def _platform(event_code, title, body, org_id):
    """Batch 59: tell the platform team (never breaks billing)."""
    try:
        from app.platform_support.alerts import platform_alert
        platform_alert(event_code, title, body, reference_type="organization", reference_id=org_id)
    except Exception:
        logger.exception("Platform alert failed (%s)", event_code)


def verify_checkout(org, order_id, payment_id, signature, user):
    pay = Payment.objects.select_related("invoice").filter(organization=org, gateway_order_id=order_id).first()
    if pay is None:
        raise SubscriptionError("Payment not found.", http_status=404)
    if not gateway.verify_payment(order_id, payment_id, signature):
        raise SubscriptionError("The payment could not be verified. If money was taken, it is confirmed "
                                "automatically within a few minutes.")
    pay.gateway_payment_id = payment_id
    pay.save(update_fields=["gateway_payment_id"])
    return mark_paid(pay.invoice, pay, user)


def handle_webhook(payload):
    """payment.captured / order.paid -> paid; payment.failed -> failed. Returns a short text for the log."""
    ev = payload.get("event")
    ent = (payload.get("payload") or {}).get("payment", {}).get("entity") or {}
    order_id = ent.get("order_id") or ((payload.get("payload") or {}).get("order", {}).get("entity") or {}).get("id")
    if not order_id:
        return "ignored: no order"
    pay = Payment.objects.select_related("invoice").filter(gateway_order_id=order_id).first()
    if pay is None:
        return "ignored: unknown order"
    if ev in ("payment.captured", "order.paid"):
        amount = ent.get("amount")
        if amount is not None and int(amount) != int(pay.amount * 100):
            logger.error("Webhook amount mismatch for payment %s", pay.id)
            return "ignored: amount mismatch"
        if ent.get("id"):
            pay.gateway_payment_id = ent["id"]
            pay.save(update_fields=["gateway_payment_id"])
        mark_paid(pay.invoice, pay)
        return "paid"
    if ev == "payment.failed":
        payment_failed(pay, ent.get("error_description") or ent.get("error_reason") or "Payment failed.")
        return "failed"
    return f"ignored: {ev}"


@transaction.atomic
def record_offline(inv, user, reference, paid_on=None, note=""):
    if inv.status != "DUE":
        raise SubscriptionError("This invoice is not waiting for payment.")
    if not (reference or "").strip():
        raise SubscriptionError("Validation failed.", {"reference": ["UTR / cheque number / reference."]})
    pay = Payment.objects.create(organization=inv.organization, invoice=inv, method="OFFLINE", amount=inv.total,
                                 reference=reference.strip()[:100], note=note or "", recorded_by=user,
                                 status="CAPTURED",
                                 paid_at=timezone.make_aware(timezone.datetime.combine(paid_on, timezone.datetime.min.time()))
                                 if paid_on else timezone.now())
    return mark_paid(inv, pay, user), pay


@transaction.atomic
def refund_payment(pay, amount, reason, user):
    pay = Payment.objects.select_for_update().select_related("invoice").get(pk=pay.pk)
    if pay.status not in ("CAPTURED", "PARTIALLY_REFUNDED"):
        raise SubscriptionError("Only a received payment can be refunded.")
    if not (reason or "").strip():
        raise SubscriptionError("Validation failed.", {"reason": ["Say why."]})
    left = pay.amount - pay.refunded_amount
    amount = q2(amount) if amount not in (None, "") else left
    if amount <= 0 or amount > left:
        raise SubscriptionError("Validation failed.", {"amount": [f"Between 0.01 and {left}."]})
    if pay.method == "RAZORPAY":
        if not pay.gateway_payment_id:
            raise SubscriptionError("This online payment has no gateway payment id; refund it from the Razorpay "
                                    "dashboard.")
        try:
            gateway.refund(pay.gateway_payment_id, int(amount * 100), {"reason": reason[:200]})
        except gateway.GatewayError as exc:
            raise SubscriptionError(str(exc), http_status=503)
    pay.refunded_amount += amount
    pay.status = "REFUNDED" if pay.refunded_amount >= pay.amount else "PARTIALLY_REFUNDED"
    pay.save(update_fields=["refunded_amount", "status"])
    inv = pay.invoice
    inv.refunded_amount += amount
    if inv.refunded_amount >= inv.total:
        inv.status = "REFUNDED"
    inv.save(update_fields=["refunded_amount", "status", "updated_at"])
    event(pay.organization, "REFUND", f"₹{amount} refunded for invoice {inv.number or inv.id}: {reason.strip()}",
          user, {"payment_id": pay.id, "invoice_id": inv.id})
    return pay


# ---------------------------------------------------------------- schedule / cancel
@transaction.atomic
def cancel_downgrade(org, user):
    sub = Subscription.objects.select_for_update().filter(organization=org).first()
    if sub is None or sub.scheduled_plan_id is None:
        raise SubscriptionError("No plan change is scheduled.")
    name = sub.scheduled_plan.name
    sub.scheduled_plan = None
    sub.save(update_fields=["scheduled_plan", "updated_at"])
    for inv in Invoice.objects.filter(organization=org, status="DUE", kind="RENEW"):
        void_invoice(inv, "Plan change cancelled; a new renewal invoice will be made.", user)
    event(org, "DOWNGRADE_SCHEDULED", f"Scheduled move to {name} cancelled.", user)
    return sub


@transaction.atomic
def cancel_at_end(org, user, reason=""):
    sub = Subscription.objects.select_for_update().filter(organization=org).first()
    if sub is None or sub.status not in ("ACTIVE", "PAST_DUE") or not sub.current_period_end:
        raise SubscriptionError("Only a paid plan can be cancelled.")
    sub.cancel_at_period_end, sub.updated_by = True, user
    sub.save(update_fields=["cancel_at_period_end", "updated_by", "updated_at"])
    for inv in Invoice.objects.filter(organization=org, status="DUE", kind="RENEW"):
        void_invoice(inv, "Subscription cancelled at the end of the period.", user)
    event(org, "CANCEL_SCHEDULED", f"Subscription ends on {sub.current_period_end:%d %b %Y} (no renewal)."
          + (f" Reason: {reason}" if reason else ""), user)
    return sub


@transaction.atomic
def resume(org, user):
    sub = Subscription.objects.select_for_update().filter(organization=org).first()
    if sub is None or not sub.cancel_at_period_end:
        raise SubscriptionError("The subscription is not set to end.")
    if sub.current_period_end and sub.current_period_end < today():
        raise SubscriptionError("The period has already ended. Choose a plan to start again.")
    sub.cancel_at_period_end = False
    sub.save(update_fields=["cancel_at_period_end", "updated_at"])
    event(org, "CANCEL_SCHEDULED", "Cancellation undone: the subscription renews as usual.", user)
    return sub


# ---------------------------------------------------------------- rows
def invoice_row(inv, full=False):
    row = {"id": inv.id, "number": inv.number, "display_number": inv.number or f"PROFORMA-{inv.id}",
           "kind": inv.kind, "kind_label": inv.get_kind_display(), "status": inv.status,
           "status_label": inv.get_status_display(), "plan": inv.plan.name if inv.plan_id else None,
           "period_start": inv.period_start, "period_end": inv.period_end, "subtotal": str(inv.subtotal),
           "cgst": str(inv.cgst), "sgst": str(inv.sgst), "igst": str(inv.igst), "total": str(inv.total),
           "refunded_amount": str(inv.refunded_amount), "issued_on": inv.issued_on, "due_on": inv.due_on,
           "paid_at": inv.paid_at, "overdue_days": max((today() - inv.due_on).days, 0) if inv.status == "DUE" else 0}
    if full:
        row.update({"lines": inv.lines, "gst_rate": str(inv.gst_rate), "place_of_supply": inv.place_of_supply,
                    "seller": inv.seller, "buyer": inv.buyer, "void_reason": inv.void_reason or None,
                    "notes": inv.notes or None,
                    "payments": [payment_row(p) for p in inv.payments.all()]})
    return row


def payment_row(p, su=False):
    row = {"id": p.id, "invoice_id": p.invoice_id, "invoice_number": p.invoice.number if p.invoice_id else None,
           "method": p.method, "method_label": p.get_method_display(), "status": p.status,
           "status_label": p.get_status_display(), "amount": str(p.amount), "refunded_amount": str(p.refunded_amount),
           "reference": p.reference or p.gateway_payment_id or None, "failure_reason": p.failure_reason or None,
           "created_at": p.created_at, "paid_at": p.paid_at}
    if su:
        row.update({"gateway_order_id": p.gateway_order_id or None, "gateway_payment_id": p.gateway_payment_id or None,
                    "note": p.note or None, "recorded_by": (p.recorded_by.get_full_name() or p.recorded_by.username)
                    if p.recorded_by_id else None})
    return row


def due_summary(org):
    inv = Invoice.objects.filter(organization=org, status="DUE").order_by("due_on", "id").first()
    if inv is None:
        return None
    return {"invoice_id": inv.id, "kind": inv.kind, "total": str(inv.total), "due_on": inv.due_on,
            "overdue_days": max((today() - inv.due_on).days, 0)}


# ---------------------------------------------------------------- PDF
def invoice_pdf(inv):
    from io import BytesIO

    from django.template.loader import render_to_string
    from xhtml2pdf import pisa

    from app.payroll.services.payslip import amount_to_words
    html = render_to_string("subscription_invoice.html", {
        "inv": inv, "row": invoice_row(inv, full=True), "seller": inv.seller or {}, "buyer": inv.buyer or {},
        "words": amount_to_words(inv.total), "tax_invoice": inv.status in ("PAID", "REFUNDED") and bool(
            (inv.seller or {}).get("gstin")),
        "paid": inv.status in ("PAID", "REFUNDED")})
    # The PDF fonts have no ₹ glyph (it would print as a box): write "Rs." in the PDF only.
    html = html.replace("₹ ", "Rs. ").replace("₹", "Rs. ")
    buf = BytesIO()
    result = pisa.CreatePDF(html, dest=buf, encoding="utf-8")
    if result.err:
        raise SubscriptionError("Could not build the PDF.", http_status=500)
    return buf.getvalue()


# ---------------------------------------------------------------- daily
def _tell_company(org, code, title, body):
    from .daily import _tell
    transaction.on_commit(lambda: _tell(org, code, title, body))


def run_billing_daily(dry_run=False):
    """Renewal invoices, end of cancelled plans, payment reminders, suspension for non-payment."""
    profile = BillingProfile.get()
    t = today()
    out = {"renewal_invoices": 0, "renewed_free": 0, "cancelled": 0, "reminders": 0, "suspended": 0}
    reminder_days = sorted({int(x) for x in (profile.reminder_days or "").split(",") if x.strip().isdigit()})
    for sub in Subscription.objects.select_related("organization", "plan", "scheduled_plan") \
            .filter(organization__is_active=True, status__in=("ACTIVE", "PAST_DUE"), current_period_end__isnull=False):
        org = sub.organization
        if sub.cancel_at_period_end:
            if sub.current_period_end < t:
                out["cancelled"] += 1
                if not dry_run:
                    sub.status = "CANCELLED"
                    sub.save(update_fields=["status", "updated_at"])
                    event(org, "STATUS_CHANGED", "Subscription ended (cancelled): the company is read-only.")
            continue
        if (sub.current_period_end - t).days > profile.invoice_days_before:
            continue
        start = sub.current_period_end + timedelta(days=1)
        if Invoice.objects.filter(organization=org, kind="RENEW", period_start=start,
                                  status__in=("DUE", "PAID")).exists():
            continue
        plan = sub.scheduled_plan or sub.plan
        start, end = period_after(start, plan.billing_cycle)
        lines = [{"description": d, "quantity": qn, "rate": str(r), "amount": str(a)}
                 for d, qn, r, a in price_lines(org, plan)]
        if dry_run:
            out["renewal_invoices"] += 1
            continue
        with transaction.atomic():
            if sum(Decimal(l["amount"]) for l in lines) <= 0:
                _apply(org, "RENEW", plan, end, None)
                event(org, "PLAN_ASSIGNED", f"{plan.name} renewed to {end:%d %b %Y} (no charge).")
                out["renewed_free"] += 1
                continue
            inv = create_invoice(org, "RENEW", lines, plan=plan, period_start=start, period_end=end, due_on=start)
            out["renewal_invoices"] += 1
            _tell_company(org, "INVOICE_CREATED", "Renewal invoice",
                          f"Your {plan.name} renewal of ₹{inv.total} is due on {inv.due_on:%d %b %Y}.")
    for inv in Invoice.objects.select_related("organization").filter(status="DUE", organization__is_active=True):
        offset = (t - inv.due_on).days
        sent = set(inv.reminders_sent or [])
        todo = [d for d in reminder_days if d <= offset and d not in sent]
        if todo:
            out["reminders"] += 1
            if not dry_run:
                inv.reminders_sent = sorted(sent | set(todo))
                inv.save(update_fields=["reminders_sent", "updated_at"])
                event(inv.organization, "PAYMENT_REMINDER",
                      f"Reminder: ₹{inv.total} " + ("due today." if offset == 0 else f"overdue by {offset} days."),
                      details={"invoice_id": inv.id, "offset": offset})
                _tell_company(inv.organization, "PAYMENT_REMINDER", "Payment due",
                              f"₹{inv.total} is " + ("due today" if offset == 0 else f"{offset} days overdue")
                              + ". Pay from Plan & billing to avoid read-only mode.")
        if inv.kind == "RENEW" and offset >= profile.suspend_after_days:
            sub = Subscription.objects.filter(organization=inv.organization).first()
            if sub and not sub.suspended_for_nonpayment and inv.organization.status == "ACTIVE":
                out["suspended"] += 1
                if not dry_run:
                    from app.accounts import org_status
                    try:
                        org_status.apply(inv.organization, "SUSPENDED",
                                         f"Unpaid subscription: ₹{inv.total} due since {inv.due_on:%d %b %Y}.")
                        sub.suspended_for_nonpayment = True
                        sub.save(update_fields=["suspended_for_nonpayment", "updated_at"])
                        event(inv.organization, "SUSPENDED", "Company suspended for non-payment.",
                              details={"invoice_id": inv.id})
                    except Exception:
                        logger.exception("Suspension failed for organization %s", inv.organization_id)
    return out
