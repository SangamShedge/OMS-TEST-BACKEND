from django.conf import settings
from django.db import models


# =========================================================
# CLIENT MODEL
# =========================================================
class Client(models.Model):
    client_code = models.CharField(max_length=20, db_index=True)  # batch 51: unique per company
    client_name = models.CharField(max_length=150)
    company_name = models.CharField(max_length=200, blank=True, null=True)
    mobile = models.CharField(max_length=20, blank=True, null=True)
    email = models.EmailField(blank=True, null=True)
    gst_number = models.CharField(max_length=15, blank=True, null=True)
    address = models.TextField(blank=True, null=True)
    state = models.CharField(max_length=100, blank=True, null=True)
    district = models.CharField(max_length=100, blank=True, null=True)
    taluka = models.CharField(max_length=100, blank=True, null=True)
    pincode = models.CharField(max_length=10, blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True, db_index=True)
    # Batch 64: the company itself, for in-house projects. One per company, can't be deactivated,
    # skipped by payment reminders and client reports.
    is_self = models.BooleanField(default=False, db_index=True)
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.PROTECT,
        related_name="clients",
        db_index=True,
        null=True,
        blank=True,
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='clients_created'
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='clients_updated'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'clients'
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=["organization", "client_code"], name="uniq_client_client_code_org")]

    def __str__(self):
        return f"{self.client_code} - {self.client_name}"


# =========================================================
# CLIENT DOCUMENT MODEL
# =========================================================
class ClientDocument(models.Model):
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name='documents')
    title = models.CharField(max_length=200, blank=True, null=True)
    file = models.FileField(upload_to='clients/documents/', null=True, blank=True)
    description = models.TextField(blank=True, null=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='client_documents_uploaded'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'client_documents'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.client.client_code} - {self.title or 'Document'}"