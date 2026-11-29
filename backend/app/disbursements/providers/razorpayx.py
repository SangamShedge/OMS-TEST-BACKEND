import hashlib
import hmac

from .base import request_json


class RazorpayX:
    def __init__(self, credentials):
        self.credentials = credentials

    def request(self, method, path, **kwargs):
        return request_json(
            method, "https://api.razorpay.com/v1/" + path,
            auth=(self.credentials["api_key"], self.credentials["api_secret"]), **kwargs,
        )

    def test(self):
        self.request("GET", "payouts", params={
            "account_number": self.credentials["account_number"], "count": 1,
        })

    def submit(self, attempt, beneficiary):
        upi = attempt.payment_mode == "UPI"
        account = {"account_type": "vpa", "vpa": {"address": beneficiary["upi_id"]}} if upi else {
            "account_type": "bank_account",
            "bank_account": {
                "name": beneficiary["name"],
                "ifsc": beneficiary["ifsc"],
                "account_number": beneficiary["account"],
            },
        }
        account["contact"] = {"name": beneficiary["name"], "type": "employee" if beneficiary["employee"] else "vendor"}
        return self.request("POST", "payouts", headers={"X-Payout-Idempotency": str(attempt.id)}, json={
            "account_number": self.credentials["account_number"],
            "fund_account": account,
            "amount": int(attempt.amount * 100),
            "currency": "INR",
            "mode": "UPI" if upi else "IMPS",
            "purpose": "salary" if attempt.source_type == "SALARY" else "payout",
            "reference_id": attempt.id.hex,
            "queue_if_low_balance": False,
        })

    def fetch(self, attempt, provider_id):
        if provider_id:
            return self.request("GET", "payouts/" + provider_id)
        for skip in range(0, 300, 100):
            items = self.request("GET", "payouts", params={
                "account_number": self.credentials["account_number"],
                "from": int(attempt.created_at.timestamp()) - 60,
                "count": 100, "skip": skip,
            }).get("items", [])
            for item in items:
                if item.get("reference_id") == attempt.id.hex:
                    return item
            if len(items) < 100:
                break
        return None

    def verify(self, body, headers):
        signature = hmac.new(self.credentials["webhook_secret"].encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature, headers.get("X-Razorpay-Signature", ""))

    def event(self, payload):
        return payload.get("payload", {}).get("payout", {}).get("entity")

    def event_identity(self, event):
        return event["reference_id"], event["id"]

    def normalize(self, payload):
        from decimal import Decimal

        state = payload["status"]
        outcome = {
            "processed": "SUCCEEDED", "failed": "FAILED", "cancelled": "FAILED",
            "rejected": "FAILED", "reversed": "REVERSED",
        }.get(state, "PENDING")
        return (
            payload["reference_id"], payload["id"], state, outcome, payload.get("utr") or "",
            Decimal(payload["amount"]) / 100, payload["currency"],
        )
