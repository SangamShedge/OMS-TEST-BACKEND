from rest_framework import serializers

from .models import DisbursementAttempt, OrganizationPaymentConfiguration


class ConfigurationSerializer(serializers.Serializer):
    provider = serializers.ChoiceField(choices=OrganizationPaymentConfiguration.Provider.choices)
    api_key = serializers.CharField(max_length=255, write_only=True)
    api_secret = serializers.CharField(max_length=255, write_only=True)
    webhook_secret = serializers.CharField(max_length=255, write_only=True)
    account_number = serializers.CharField(max_length=100)
    sandbox = serializers.BooleanField(default=True)
    connection_test_beneficiary_id = serializers.CharField(max_length=100, required=False)

    def validate(self, data):
        if data["provider"] == "RAZORPAYX":
            prefix = "rzp_test_" if data["sandbox"] else "rzp_live_"
            if not data["api_key"].startswith(prefix):
                raise serializers.ValidationError({"api_key": "The key must match the selected RazorpayX environment."})
        elif not data.get("connection_test_beneficiary_id"):
            raise serializers.ValidationError({"connection_test_beneficiary_id": "Supply a known Cashfree beneficiary ID for the read-only connection test."})
        return data


class InitiateDisbursementSerializer(serializers.Serializer):
    source_type = serializers.ChoiceField(choices=DisbursementAttempt.Source.choices)
    source_id = serializers.IntegerField(min_value=1)
    payment_mode = serializers.ChoiceField(choices=("BANK_TRANSFER", "UPI"))
    amount = serializers.DecimalField(max_digits=15, decimal_places=2, required=False)


class BulkItemSerializer(InitiateDisbursementSerializer):
    source_type = serializers.ChoiceField(choices=("SALARY",), default="SALARY")
    idempotency_key = serializers.UUIDField()


class BulkDisbursementSerializer(serializers.Serializer):
    items = BulkItemSerializer(many=True, allow_empty=False, max_length=100)


class DisbursementStatusSerializer(serializers.Serializer):
    payout_id = serializers.UUIDField()
