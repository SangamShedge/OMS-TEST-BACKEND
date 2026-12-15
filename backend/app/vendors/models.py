from django.conf import settings
from django.db import models


class Vendor(models.Model):
    vendor_code = models.CharField(max_length=20, db_index=True)  # batch 51: unique per company
    vendor_name = models.CharField(max_length=255)
    company_name = models.CharField(max_length=255, blank=True, null=True)
    email = models.EmailField(blank=True, null=True)
    phone = models.CharField(max_length=20, blank=True, null=True)
    address_line = models.TextField(blank=True, null=True)
    state = models.CharField(max_length=100, blank=True, null=True)
    district = models.CharField(max_length=100, blank=True, null=True)
    taluka = models.CharField(max_length=100, blank=True, null=True)
    pincode = models.CharField(max_length=10, blank=True, null=True)
    tax_number = models.CharField(max_length=50, blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    bank_account_holder_name = models.CharField(max_length=150, blank=True, default="")
    bank_account_number = models.CharField(max_length=34, blank=True, default="")
    bank_ifsc = models.CharField(max_length=11, blank=True, default="")
    upi_id = models.CharField(max_length=100, blank=True, default="")

    is_active = models.BooleanField(default=True, db_index=True)

    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.PROTECT,
        related_name="vendors",
        db_index=True,
        null=True,
        blank=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="vendors_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="vendors_updated",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "vendors"
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["organization", "vendor_code"], name="uniq_vendor_vendor_code_org")]

    def __str__(self):
        return f"{self.vendor_code} - {self.vendor_name}"