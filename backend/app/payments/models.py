from django.conf import settings
from django.db import models

from app.projects.models import Project


# =========================================================
# PROJECT PAYMENT MODEL
# =========================================================

class ProjectPayment(models.Model):

    # Payment type
    PAYMENT_TYPE_CHOICES = [
        ("ADVANCE", "Advance"),
        ("INSTALLMENT", "Installment"),
    ]

    # Payment status
    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("PARTIALLY_PAID", "Partially Paid"),
        ("PAID", "Paid"),
        ("OVERDUE", "Overdue"),
        ("CANCELLED", "Cancelled"),
    ]

    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="payments")
    payment_type = models.CharField(max_length=20, choices=PAYMENT_TYPE_CHOICES, db_index=True)
    installment_number = models.PositiveIntegerField(null=True, blank=True)
    title = models.CharField(max_length=200, blank=True, null=True)

    # Expected amount for this payment/installment
    amount = models.DecimalField(max_digits=15, decimal_places=2)

    # Total amount actually received
    paid_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)

    # Amount still remaining
    outstanding_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)

    due_date = models.DateField(null=True, blank=True)

    # Date the payment became fully paid
    # Actual transaction dates are stored in ProjectPaymentTransaction
    paid_date = models.DateField(null=True, blank=True)

    # Legacy / summary fields (kept for backward compatibility)
    payment_method = models.CharField(max_length=30, null=True, blank=True, editable=False)
    reference_number = models.CharField(max_length=100, null=True, blank=True, editable=False)

    notes = models.TextField(null=True, blank=True)

    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="PENDING", db_index=True)

    organization = models.ForeignKey(
        "accounts.Organization", on_delete=models.PROTECT,
        related_name="project_payments", db_index=True, null=True, blank=True
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="project_payments_created"
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="project_payments_updated"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        db_table = "project_payments"
        ordering = ["payment_type", "installment_number", "-created_at"]

    def __str__(self):
        if self.payment_type == "ADVANCE":
            return f"{self.project.project_name} - Advance"
        return f"{self.project.project_name} - Installment {self.installment_number}"


# =========================================================
# PROJECT PAYMENT TRANSACTION MODEL
# =========================================================
#
# This represents the ACTUAL MONEY RECEIVED.
# Example:
#   ProjectPayment (Amount = 100000)
#     Transaction 1: UPI, Amount = 40000, UTR = ABC123
#     Transaction 2: Bank Transfer, Amount = 60000, UTR = XYZ789
#   Then: paid_amount = 100000, outstanding_amount = 0, status = PAID
# =========================================================

class ProjectPaymentTransaction(models.Model):

    PAYMENT_METHOD_CHOICES = [
        ("CASH", "Cash"),
        ("BANK_TRANSFER", "Bank Transfer"),
        ("UPI", "UPI"),
        ("CHEQUE", "Cheque"),
        ("CARD", "Card"),
        ("ONLINE", "Online"),
        ("OTHER", "Other"),
    ]

    STATUS_CHOICES = [
        ("SUCCESS", "Success"),
        ("PENDING", "Pending"),
        ("FAILED", "Failed"),
        ("CANCELLED", "Cancelled"),
        ("REFUNDED", "Refunded"),
    ]

    payment = models.ForeignKey(ProjectPayment, on_delete=models.PROTECT, related_name="transactions")
    amount = models.DecimalField(max_digits=15, decimal_places=2)
    payment_method = models.CharField(max_length=30, choices=PAYMENT_METHOD_CHOICES)
    transaction_date = models.DateField()
    reference_number = models.CharField(max_length=150, null=True, blank=True)
    utr_number = models.CharField(max_length=100, null=True, blank=True, db_index=True)
    bank_name = models.CharField(max_length=150, null=True, blank=True)
    cheque_number = models.CharField(max_length=50, null=True, blank=True)
    cheque_date = models.DateField(null=True, blank=True)
    gateway_transaction_id = models.CharField(max_length=150, null=True, blank=True, db_index=True)
    gateway_order_id = models.CharField(max_length=150, null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="SUCCESS", db_index=True)
    notes = models.TextField(null=True, blank=True)
    # Batch 64: one "receive payment" split over several installments shares this receipt number
    receipt_group = models.CharField(max_length=32, blank=True, default="", db_index=True)

    received_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="project_payment_transactions_received"
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "project_payment_transactions"
        ordering = ["-transaction_date", "-created_at"]

    def __str__(self):
        return (
            f"{self.payment.project.project_name} - "
            f"{self.payment.payment_type} - "
            f"{self.amount} - {self.payment_method}"
        )


# =========================================================
# PROJECT PAYMENT DOCUMENT MODEL
# =========================================================

class ProjectPaymentDocument(models.Model):

    payment = models.ForeignKey(ProjectPayment, on_delete=models.CASCADE, related_name="documents")
    title = models.CharField(max_length=200, blank=True, null=True)
    file = models.FileField(upload_to="projects/payments/documents/", null=True, blank=True)
    description = models.TextField(blank=True, null=True)

    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="project_payment_documents_uploaded"
    )

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "project_payment_documents"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.payment.project.project_name} - {self.title or 'Payment Document'}"


# =========================================================
# BATCH 64: AUTOMATIC CLIENT PAYMENT REMINDERS
# =========================================================
class PaymentReminderSettings(models.Model):
    """One per company. Off by default. Projects can be switched off one by one (Project.payment_reminders)."""
    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="payment_reminder_settings")
    auto_reminders = models.BooleanField(default=False)
    days_before = models.PositiveSmallIntegerField(default=3)          # 0 = no "coming up" reminder
    on_due_date = models.BooleanField(default=True)
    overdue_every_days = models.PositiveSmallIntegerField(default=7)   # 0 = no overdue reminders
    include_transaction_history = models.BooleanField(default=False)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "payment_reminder_settings"


class PaymentReminderLog(models.Model):
    TRIGGER_CHOICES = [("BEFORE_DUE", "Before due date"), ("DUE_TODAY", "Due today"),
                       ("OVERDUE", "Overdue"), ("MANUAL", "Sent by hand")]
    STATUS_CHOICES = [("SENT", "Sent"), ("FAILED", "Failed"), ("SKIPPED", "Skipped")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                     related_name="payment_reminder_logs", db_index=True)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="payment_reminder_logs")
    payment = models.ForeignKey(ProjectPayment, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="reminder_logs")
    trigger = models.CharField(max_length=20, choices=TRIGGER_CHOICES)
    run_date = models.DateField(db_index=True)
    email = models.CharField(max_length=254, blank=True, default="")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES)
    reason = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "payment_reminder_logs"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["project", "run_date"])]
