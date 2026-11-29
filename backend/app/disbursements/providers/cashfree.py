import base64
import hashlib
import hmac
from decimal import Decimal

from .base import request_json


class Cashfree:
    def __init__(self, credentials):
        self.credentials = credentials
        self.base_url = "https://sandbox.cashfree.com/payout" if credentials["sandbox"] else "https://api.cashfree.com/payout"

    def request(self, method, path, **kwargs):
        return request_json(method, self.base_url + path, headers={
            "x-client-id": self.credentials["api_key"],
            "x-client-secret": self.credentials["api_secret"],
            "x-api-version": "2024-01-01",
        }, **kwargs)

    def test(self):
        self.request("GET", "/beneficiary", params={
            "beneficiary_id": self.credentials["connection_test_beneficiary_id"],
        })

    def submit(self, attempt, beneficiary):
        upi = attempt.payment_mode == "UPI"
        instrument = {"vpa": beneficiary["upi_id"]} if upi else {
            "bank_account_number": beneficiary["account"], "bank_ifsc": beneficiary["ifsc"],
        }
        return self.request("POST", "/transfers", json={
            "transfer_id": attempt.id.hex,
            "transfer_amount": float(attempt.amount),
            "transfer_currency": "INR",
            "transfer_mode": "upi" if upi else "imps",
            "fundsource_id": self.credentials["account_number"],
            "beneficiary_details": {
                "beneficiary_name": beneficiary["name"],
                "beneficiary_instrument_details": instrument,
            },
        })

    def fetch(self, attempt, provider_id):
        return self.request("GET", "/transfers", params={"transfer_id": attempt.id.hex})

    def verify(self, body, headers):
        timestamp = headers.get("x-webhook-timestamp", "")
        if not timestamp:
            return False
        signature = base64.b64encode(hmac.new(
            self.credentials["webhook_secret"].encode(), timestamp.encode() + body, hashlib.sha256,
        ).digest()).decode()
        return hmac.compare_digest(signature, headers.get("x-webhook-signature", ""))

    def event(self, payload):
        return payload.get("data")

    def event_identity(self, event):
        return event["transfer_id"], event["cf_transfer_id"]

    def normalize(self, payload):
        state = payload["status"]
        outcome = {
            "SUCCESS": "SUCCEEDED", "FAILED": "FAILED", "REJECTED": "FAILED", "MANUALLY_REJECTED": "FAILED",
            "REVERSED": "REVERSED",
        }.get(state, "PENDING")
        if outcome == "SUCCEEDED" and payload.get("status_code") != "COMPLETED":
            outcome = "PENDING"
        return (
            payload["transfer_id"], payload["cf_transfer_id"], state, outcome,
            payload.get("transfer_utr") or "", Decimal(str(payload["transfer_amount"])),
            payload.get("transfer_currency", "INR"),
        )
