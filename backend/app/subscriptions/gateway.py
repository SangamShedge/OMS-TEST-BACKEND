"""
Batch 55: Razorpay (Orders API + Checkout). Keys come from settings / .env:
  RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, RAZORPAY_WEBHOOK_SECRET
Test keys start with rzp_test_. Nothing here is called in tests (they mock these functions).
"""
import hashlib
import hmac
import logging

from django.conf import settings

logger = logging.getLogger(__name__)
API = "https://api.razorpay.com/v1"


class GatewayError(Exception):
    pass


def _cfg(name):
    value = getattr(settings, name, None)
    if value:
        return value
    try:
        from decouple import config
        return config(name, default="")
    except Exception:
        return ""


def key_id():
    return _cfg("RAZORPAY_KEY_ID")


def is_configured():
    return bool(_cfg("RAZORPAY_KEY_ID") and _cfg("RAZORPAY_KEY_SECRET"))


def mode():
    k = key_id() or ""
    return "TEST" if k.startswith("rzp_test_") else ("LIVE" if k.startswith("rzp_live_") else "NOT_SET")


def _post(path, payload):
    import requests
    if not is_configured():
        raise GatewayError("Online payments are not set up yet (Razorpay keys missing). Pay by bank transfer and "
                           "ask the platform team to record it.")
    try:
        r = requests.post(f"{API}{path}", json=payload, timeout=20,
                          auth=(_cfg("RAZORPAY_KEY_ID"), _cfg("RAZORPAY_KEY_SECRET")))
    except requests.RequestException as exc:
        logger.exception("Razorpay call failed")
        raise GatewayError("Could not reach the payment gateway. Try again in a minute.") from exc
    if r.status_code >= 400:
        try:
            msg = r.json().get("error", {}).get("description") or r.text
        except ValueError:
            msg = r.text
        raise GatewayError(f"Payment gateway: {msg}"[:300])
    return r.json()


def create_order(amount_paise, receipt, notes=None):
    """-> {"id": "order_...", "amount": ..., "currency": "INR", ...}"""
    return _post("/orders", {"amount": int(amount_paise), "currency": "INR", "receipt": receipt[:40],
                             "notes": notes or {}})


def refund(payment_id, amount_paise=None, notes=None):
    payload = {"notes": notes or {}}
    if amount_paise:
        payload["amount"] = int(amount_paise)
    return _post(f"/payments/{payment_id}/refund", payload)


def verify_payment(order_id, payment_id, signature):
    secret = _cfg("RAZORPAY_KEY_SECRET")
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature))


def verify_webhook(body, signature):
    secret = _cfg("RAZORPAY_WEBHOOK_SECRET")
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature))
