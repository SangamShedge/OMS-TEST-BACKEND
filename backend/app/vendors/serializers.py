from rest_framework import serializers

from common.masking import IgnoreMaskedInputMixin, MaskSensitiveFieldsMixin
from .models import Vendor

# Batch 22: same rule as employees (common/masking.py).
VENDOR_MASKED_FIELDS = ("bank_account_number", "upi_id")


class VendorBeneficiarySerializer(serializers.ModelSerializer):
    bank_account_number = serializers.RegexField(r"\A[0-9]{6,34}\Z", required=False, allow_blank=True)
    bank_ifsc = serializers.RegexField(r"\A[A-Za-z]{4}0[A-Za-z0-9]{6}\Z", required=False, allow_blank=True)
    upi_id = serializers.RegexField(
        r"\A[A-Za-z0-9._-]+@[A-Za-z0-9]+\Z",
        max_length=100,
        required=False,
        allow_blank=True,
    )

    def validate_bank_ifsc(self, value):
        return value.upper()


BENEFICIARY_FIELDS = [
    "bank_account_holder_name", "bank_account_number", "bank_ifsc", "upi_id",
]


# =========================================================
# VENDOR CREATE SERIALIZER
# =========================================================
class VendorCreateSerializer(VendorBeneficiarySerializer):
    class Meta:
        model = Vendor
        fields = [
            "vendor_name",
            "company_name",
            "email",
            "phone",
            "address_line",
            "state",
            "district",
            "taluka",
            "pincode",
            "tax_number",
            "notes",
        ] + BENEFICIARY_FIELDS

    def validate_pincode(self, value):
        if value:
            value = value.strip()

            if not value.isdigit():
                raise serializers.ValidationError(
                    "Pincode must contain only digits."
                )

            if len(value) != 6:
                raise serializers.ValidationError(
                    "Pincode must be 6 digits."
                )

        return value


# =========================================================
# VENDOR LIST SERIALIZER
# =========================================================
class VendorListSerializer(serializers.ModelSerializer):
    class Meta:
        model = Vendor
        fields = [
            "id",
            "vendor_code",
            "vendor_name",
            "company_name",
            "email",
            "phone",
            "state",
            "district",
            "taluka",
            "pincode",
            "tax_number",
            "is_active",
            "created_at",
        ]


# =========================================================
# VENDOR DETAIL SERIALIZER
# =========================================================
class VendorDetailSerializer(MaskSensitiveFieldsMixin, serializers.ModelSerializer):
    """
    Batch 22: bank / UPI details are returned so they can be checked:
    full for vendor.manage (who can edit them), masked for others
    (expense.manage only). payout_beneficiary is unchanged.
    """
    masked_fields = VENDOR_MASKED_FIELDS
    payout_beneficiary = serializers.SerializerMethodField()

    def full_access(self, instance, request):
        from common.permissions import has_perm

        return has_perm(request, instance.organization, "vendor.manage")

    def get_payout_beneficiary(self, vendor):
        account = vendor.bank_account_number
        upi_id = vendor.upi_id
        return {
            "bank_transfer_configured": bool(
                vendor.bank_account_holder_name and account and vendor.bank_ifsc
            ),
            "bank_account_last_four": account[-4:] if account else "",
            "upi_configured": bool(upi_id),
        }

    class Meta:
        model = Vendor
        fields = [
            "id",
            "vendor_code",
            "vendor_name",
            "company_name",
            "email",
            "phone",
            "address_line",
            "state",
            "district",
            "taluka",
            "pincode",
            "tax_number",
            "notes",
            "is_active",
            "created_at",
            "updated_at",
            "payout_beneficiary",
        ] + BENEFICIARY_FIELDS


# =========================================================
# VENDOR UPDATE SERIALIZER
# =========================================================
class VendorUpdateSerializer(IgnoreMaskedInputMixin, VendorBeneficiarySerializer):
    masked_fields = VENDOR_MASKED_FIELDS

    class Meta:
        model = Vendor
        fields = [
            "vendor_name",
            "company_name",
            "email",
            "phone",
            "address_line",
            "state",
            "district",
            "taluka",
            "pincode",
            "tax_number",
            "notes",
        ] + BENEFICIARY_FIELDS
        extra_kwargs = {
            "vendor_name": {"required": False},
        }

    def validate_pincode(self, value):
        if value:
            value = value.strip()

            if not value.isdigit():
                raise serializers.ValidationError(
                    "Pincode must contain only digits."
                )

            if len(value) != 6:
                raise serializers.ValidationError(
                    "Pincode must be 6 digits."
                )

        return value