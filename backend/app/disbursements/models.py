import uuid

from django.conf import settings
from django.db import models


class OrganizationPaymentConfiguration(models.Model):
    class Provider(models.TextChoices):
        RAZORPAYX = "RAZORPAYX", "RazorpayX"
        CASHFREE = "CASHFREE", "Cashfree Payouts"

    organization = models.ForeignKey("accounts.Organization", on_delete=models.PROTECT)
    provider = models.CharField(max_length=20, choices=Provider.choices)
    encrypted_credentials = models.TextField()
    sandbox = models.BooleanField(default=True)
    webhook_key = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    is_active = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    # Batch 33: last successful config/test; switching direct pay on needs it.
    verified_at = models.DateTimeField(null=True, blank=True)


class DirectPaySettings(models.Model):
    """
    Batch 33: where direct pay (provider payout) may be used. Manual pay is always available.
    Everything is off for a new organization. An organization that already had an active
    provider before batch 33 starts with the four existing types on (see services.direct_pay_flags).
    """
    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="direct_pay_settings")
    salary = models.BooleanField(default=False)
    reimbursement = models.BooleanField(default=False)
    expense = models.BooleanField(default=False)
    recurring_expense = models.BooleanField(default=False)
    settlement = models.BooleanField(default=False)
    loan = models.BooleanField(default=False)            # batch 39: loan / salary advance payouts
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "disbursement_direct_pay_settings"


class DisbursementAttempt(models.Model):
    class Source(models.TextChoices):
        SALARY = "SALARY"
        EXPENSE = "EXPENSE"
        REIMBURSEMENT = "REIMBURSEMENT"
        RECURRING_EXPENSE = "RECURRING_EXPENSE"
        SETTLEMENT = "SETTLEMENT"          # batch 33: full & final settlement (exits)
        LOAN = "LOAN"                      # batch 39: loan / salary advance payout

    class Status(models.TextChoices):
        RESERVED = "RESERVED"
        PENDING = "PENDING"
        UNKNOWN = "UNKNOWN"
        SUCCEEDED = "SUCCEEDED"
        FAILED = "FAILED"
        REVIEW_REQUIRED = "REVIEW_REQUIRED"
        # Batch 28 maker-checker: reserved but not sent until a second person approves.
        AWAITING_APPROVAL = "AWAITING_APPROVAL"
        CANCELLED = "CANCELLED"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey("accounts.Organization", on_delete=models.PROTECT)
    configuration = models.ForeignKey(OrganizationPaymentConfiguration, on_delete=models.PROTECT)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    encrypted_beneficiary = models.TextField()
    source_type = models.CharField(max_length=20, choices=Source.choices)
    source_id = models.PositiveBigIntegerField()
    amount = models.DecimalField(max_digits=15, decimal_places=2)
    payment_mode = models.CharField(max_length=20)
    idempotency_key = models.UUIDField()
    requested_amount = models.DecimalField(max_digits=15, decimal_places=2, null=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.RESERVED)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"], name="unique_disbursement_org_key",
            ),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="disbursement_amount_positive"),
        ]
        indexes = [
            models.Index(fields=["organization", "source_type", "source_id", "status"], name="disbursement_source_status"),
        ]


class DisbursementTransaction(models.Model):
    attempt = models.OneToOneField(DisbursementAttempt, on_delete=models.PROTECT)
    provider_transaction_id = models.CharField(max_length=120)
    provider_reference = models.CharField(max_length=100, blank=True)
    provider_status = models.CharField(max_length=48)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    payroll_payment = models.OneToOneField(
        "payroll.PayrollPayment", null=True, blank=True, on_delete=models.PROTECT,
    )
    updated_at = models.DateTimeField(auto_now=True)
