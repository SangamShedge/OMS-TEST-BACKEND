"""
Batch 54: plans, company subscriptions, per-company overrides and history.

A company with no Subscription row has no limits (companies from before plans existed keep working).
"""
from decimal import Decimal

from django.conf import settings
from django.db import models


def default_disabled_modules():
    """Batch 58b: modules not offered on the platform (hidden for every company, whatever the plan)."""
    return ["social_media"]


class PlatformSubscriptionSettings(models.Model):
    """One row: platform-wide defaults for new companies."""
    default_plan = models.ForeignKey("subscriptions.Plan", on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    new_company_trial = models.BooleanField(default=True)       # new companies start a trial of default_plan
    trial_days = models.PositiveIntegerField(default=14)
    grace_days = models.PositiveIntegerField(default=7)         # after the period end, before read-only
    trial_reminder_days = models.PositiveIntegerField(default=3)
    # Batch 56: public sign-up and data rights
    public_signup_enabled = models.BooleanField(default=False)
    # Batch 57: CLOSED (no sign-up) | REQUEST (demo / trial request = a lead only) | OPEN (self sign-up)
    signup_mode = models.CharField(max_length=10, choices=[("CLOSED", "Closed"), ("REQUEST", "Request a demo / trial"),
                                                           ("OPEN", "Open sign-up")], default="CLOSED")
    data_retention_days = models.PositiveIntegerField(default=90)      # closed company -> data deleted after
    deletion_warning_days = models.CharField(max_length=40, default="30,7")
    export_expiry_days = models.PositiveIntegerField(default=7)
    disabled_modules = models.JSONField(default=default_disabled_modules, blank=True)  # batch 58b
    # Batch 62: block other APIs (428) until required legal documents are accepted. Off until the apps / admin
    # panel show the accept screen; while off, documents are still listed in login / my-profile (legal).
    enforce_legal_acceptance = models.BooleanField(default=False)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "platform_subscription_settings"

    @classmethod
    def get(cls):
        obj = cls.objects.order_by("id").first()
        return obj or cls.objects.create()


class Plan(models.Model):
    CYCLE_CHOICES = [("MONTHLY", "Monthly"), ("QUARTERLY", "Quarterly"), ("HALF_YEARLY", "Half-yearly"),
                     ("YEARLY", "Yearly")]                                   # batch 62: quarterly, half-yearly

    code = models.CharField(max_length=30, unique=True)
    name = models.CharField(max_length=60)
    description = models.TextField(blank=True)
    modules = models.JSONField(default=list, blank=True)                 # module codes (see modules.py)
    employee_limit = models.PositiveIntegerField(null=True, blank=True)  # null = unlimited
    storage_quota_mb = models.PositiveIntegerField(null=True, blank=True)  # null = unlimited
    base_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    price_per_employee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    billing_cycle = models.CharField(max_length=12, choices=CYCLE_CHOICES, default="MONTHLY")
    is_public = models.BooleanField(default=True)       # shown on compare / pricing
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")

    class Meta:
        db_table = "subscription_plans"
        ordering = ["sort_order", "id"]

    def __str__(self):
        return self.name


class Subscription(models.Model):
    STATUS_CHOICES = [
        ("TRIAL", "Trial"),
        ("ACTIVE", "Active"),
        ("PAST_DUE", "Payment overdue"),
        ("EXPIRED", "Expired"),
        ("CANCELLED", "Cancelled"),
        ("UNPAID", "Waiting for the first payment"),     # batch 57: no trial; read-only until paid
    ]

    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="subscription")
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="subscriptions")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="TRIAL", db_index=True)
    trial_ends_on = models.DateField(null=True, blank=True)
    current_period_end = models.DateField(null=True, blank=True)   # renewal date (ACTIVE)
    started_on = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    # Batch 55: billing
    scheduled_plan = models.ForeignKey(Plan, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    cancel_at_period_end = models.BooleanField(default=False)
    suspended_for_nonpayment = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")

    class Meta:
        db_table = "company_subscriptions"


class SubscriptionOverride(models.Model):
    KIND_CHOICES = [
        ("MODULE_GRANT", "Module added"),
        ("MODULE_REMOVE", "Module removed"),
        ("EMPLOYEE_LIMIT", "Employee limit"),
        ("STORAGE_QUOTA", "Storage quota (MB)"),
        ("PRICE", "Custom price (per billing cycle)"),
    ]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                     related_name="subscription_overrides")
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, db_index=True)
    module = models.CharField(max_length=30, blank=True)
    value = models.CharField(max_length=30, blank=True)        # number, or UNLIMITED for limits
    ends_on = models.DateField(null=True, blank=True)          # last day it applies; null = until removed
    reason = models.TextField()
    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    removed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_reason = models.TextField(blank=True)

    class Meta:
        db_table = "company_subscription_overrides"
        ordering = ["-created_at", "-id"]


class SubscriptionEvent(models.Model):
    TYPE_CHOICES = [
        ("TRIAL_STARTED", "Trial started"),
        ("PLAN_ASSIGNED", "Plan changed"),
        ("TRIAL_EXTENDED", "Trial extended"),
        ("STATUS_CHANGED", "Status changed"),
        ("OVERRIDE_ADDED", "Override added"),
        ("OVERRIDE_REMOVED", "Override removed"),
        ("CHANGE_REQUESTED", "Plan change requested"),
        ("TRIAL_REMINDER", "Trial ending reminder"),
        ("LIMIT_REACHED", "Limit reached"),
        ("INVOICE_CREATED", "Invoice created"),
        ("PAYMENT_RECEIVED", "Payment received"),
        ("PAYMENT_FAILED", "Payment failed"),
        ("PAYMENT_REMINDER", "Payment reminder"),
        ("REFUND", "Refund"),
        ("DOWNGRADE_SCHEDULED", "Downgrade scheduled"),
        ("CANCEL_SCHEDULED", "Cancellation scheduled"),
        ("SUSPENDED", "Suspended for non-payment"),
        ("SIGNED_UP", "Signed up"),
        ("DELETION_WARNING", "Data deletion warning"),
        ("DELETION_DUE", "Data deletion due"),
        ("DATA_EXPORTED", "Data exported"),
        ("LEAD_CONVERTED", "Created from a demo request"),
    ]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                     related_name="subscription_events")
    event_type = models.CharField(max_length=20, choices=TYPE_CHOICES, db_index=True)
    message = models.CharField(max_length=300)
    details = models.JSONField(default=dict, blank=True)
    visible_to_company = models.BooleanField(default=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "company_subscription_events"
        ordering = ["-created_at", "-id"]


# =========================================================
# BATCH 55: BILLING
# =========================================================
class BillingProfile(models.Model):
    """One row: the platform's (seller's) details printed on every invoice."""
    legal_name = models.CharField(max_length=200, blank=True)
    trade_name = models.CharField(max_length=200, blank=True)
    address = models.TextField(blank=True)
    state_name = models.CharField(max_length=100, blank=True)
    gstin = models.CharField(max_length=15, blank=True)
    pan = models.CharField(max_length=10, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    sac_code = models.CharField(max_length=10, blank=True)
    invoice_prefix = models.CharField(max_length=20, default="INV")
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("18.00"))
    invoice_days_before = models.PositiveIntegerField(default=3)     # renewal invoice N days before the end
    reminder_days = models.CharField(max_length=40, default="0,1,3,5")  # days after the due date
    suspend_after_days = models.PositiveIntegerField(default=30)     # days after the due date, then suspended
    bank_details = models.TextField(blank=True)
    footer_note = models.TextField(blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "billing_profile"

    @classmethod
    def get(cls):
        obj = cls.objects.order_by("id").first()
        return obj or cls.objects.create()


class InvoiceCounter(models.Model):
    financial_year = models.CharField(max_length=9, unique=True)     # e.g. 2026-27
    last_number = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "billing_invoice_counters"


class CompanyBillingDetails(models.Model):
    """The company's (buyer's) details for its invoices."""
    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="billing_details")
    billing_name = models.CharField(max_length=200, blank=True)
    gstin = models.CharField(max_length=15, blank=True)
    address = models.TextField(blank=True)
    state_name = models.CharField(max_length=100, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "company_billing_details"


class Invoice(models.Model):
    KIND_CHOICES = [("NEW", "New plan"), ("RENEW", "Renewal"), ("UPGRADE", "Upgrade (pro-rated)"),
                    ("MANUAL", "Other charge")]
    STATUS_CHOICES = [("DUE", "Payment due"), ("PAID", "Paid"), ("VOID", "Cancelled"), ("REFUNDED", "Refunded")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.PROTECT, related_name="invoices")
    number = models.CharField(max_length=40, unique=True, null=True, blank=True)   # given when paid
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="DUE", db_index=True)
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)      # last day covered
    lines = models.JSONField(default=list)                    # [{description, quantity, rate, amount}]
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    cgst = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    sgst = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    igst = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    refunded_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("18.00"))
    place_of_supply = models.CharField(max_length=100, blank=True)
    seller = models.JSONField(default=dict)     # snapshot of BillingProfile
    buyer = models.JSONField(default=dict)      # snapshot of CompanyBillingDetails
    issued_on = models.DateField()
    due_on = models.DateField()
    paid_at = models.DateTimeField(null=True, blank=True)
    void_reason = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    reminders_sent = models.JSONField(default=list, blank=True)  # day offsets already sent
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "billing_invoices"
        ordering = ["-created_at", "-id"]


class Payment(models.Model):
    METHOD_CHOICES = [("RAZORPAY", "Online (Razorpay)"), ("OFFLINE", "Bank transfer / cheque / other")]
    STATUS_CHOICES = [("CREATED", "Started"), ("CAPTURED", "Paid"), ("FAILED", "Failed"),
                      ("REFUNDED", "Refunded"), ("PARTIALLY_REFUNDED", "Partly refunded")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.PROTECT, related_name="payments")
    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="payments")
    method = models.CharField(max_length=10, choices=METHOD_CHOICES)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="CREATED", db_index=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    refunded_amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))
    gateway_order_id = models.CharField(max_length=60, blank=True, db_index=True)
    gateway_payment_id = models.CharField(max_length=60, blank=True, db_index=True)
    reference = models.CharField(max_length=100, blank=True)     # UTR / cheque no. for offline
    failure_reason = models.CharField(max_length=300, blank=True)
    raw = models.JSONField(default=dict, blank=True)
    note = models.TextField(blank=True)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "billing_payments"
        ordering = ["-created_at", "-id"]


# =========================================================
# BATCH 56: SIGN-UP, TERMS, DATA EXPORT, DATA DELETION
# =========================================================
class SignupRequest(models.Model):
    STATUS_CHOICES = [("PENDING", "Waiting for the code"), ("DONE", "Company created"), ("EXPIRED", "Expired")]

    token = models.CharField(max_length=64, unique=True)
    organization_name = models.CharField(max_length=200)
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150, blank=True)
    email = models.EmailField(db_index=True)
    mobile = models.CharField(max_length=15)
    password_hash = models.CharField(max_length=200)
    otp_hash = models.CharField(max_length=200)
    otp_expires_at = models.DateTimeField()
    attempts = models.PositiveIntegerField(default=0)
    resends = models.PositiveIntegerField(default=0)
    last_sent_at = models.DateTimeField()
    accepted = models.JSONField(default=dict, blank=True)      # {"TERMS": version, "PRIVACY": version}
    ip = models.CharField(max_length=45, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    organization = models.ForeignKey("accounts.Organization", on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                             related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "signup_requests"
        ordering = ["-created_at", "-id"]


class LegalDocument(models.Model):
    KIND_CHOICES = [("TERMS", "Terms of Service"), ("PRIVACY", "Privacy Policy"),
                    # batch 62
                    ("BILLING", "Subscription & Billing Terms"), ("DPA", "Data Processing Agreement"),
                    ("USER_TERMS", "User Terms / Acceptable Use"), ("BIOMETRIC", "Biometric Attendance Notice")]
    AUDIENCE_CHOICES = [("OWNER", "Company owner"), ("ADMINS", "Owner and company admins"), ("ALL", "Every login")]
    DEFAULT_AUDIENCE = {"TERMS": "OWNER", "BILLING": "OWNER", "DPA": "OWNER", "PRIVACY": "ALL", "USER_TERMS": "ALL",
                        "BIOMETRIC": "ALL"}

    kind = models.CharField(max_length=10, choices=KIND_CHOICES, db_index=True)
    version = models.CharField(max_length=20)
    title = models.CharField(max_length=200)
    content = models.TextField(blank=True)
    url = models.URLField(blank=True)
    is_current = models.BooleanField(default=False, db_index=True)       # latest published (may start later)
    # Batch 62: who accepts, from when, and whether it needs a new acceptance
    audience = models.CharField(max_length=8, choices=AUDIENCE_CHOICES, default="OWNER")
    requires_acceptance = models.BooleanField(default=True)
    effective_from = models.DateTimeField(null=True, blank=True)          # blank = at once
    grace_days = models.PositiveSmallIntegerField(default=0)              # reminder only for these days, then required
    major_change = models.BooleanField(default=True)                      # False = earlier acceptance still counts
    change_summary = models.TextField(blank=True)
    published_at = models.DateTimeField(auto_now_add=True)
    published_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")

    class Meta:
        db_table = "legal_documents"
        ordering = ["kind", "-published_at", "-id"]
        unique_together = [("kind", "version")]


class LegalAcceptance(models.Model):
    document = models.ForeignKey(LegalDocument, on_delete=models.PROTECT, related_name="acceptances")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                             related_name="+")
    organization = models.ForeignKey("accounts.Organization", on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    accepted_at = models.DateTimeField(auto_now_add=True)
    ip = models.CharField(max_length=45, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)

    class Meta:
        db_table = "legal_acceptances"
        ordering = ["-accepted_at", "-id"]


class DataExport(models.Model):
    STATUS_CHOICES = [("QUEUED", "Queued"), ("RUNNING", "Building"), ("DONE", "Ready"), ("FAILED", "Failed"),
                      ("EXPIRED", "Expired"), ("DELETED", "Deleted")]           # batch 59: DELETED = removed by hand

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="data_exports")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="QUEUED", db_index=True)
    file_key = models.CharField(max_length=300, blank=True)
    size_bytes = models.BigIntegerField(default=0)
    summary = models.JSONField(default=dict, blank=True)      # {tables: {name: rows}, files: n}
    error = models.TextField(blank=True)
    downloads = models.PositiveIntegerField(default=0)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "company_data_exports"
        ordering = ["-created_at", "-id"]


class OrganizationPurge(models.Model):
    STATUS_CHOICES = [("QUEUED", "Queued"), ("RUNNING", "Deleting"), ("DONE", "Done"), ("FAILED", "Failed")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.PROTECT, related_name="+")
    organization_name = models.CharField(max_length=200)     # name before it was removed
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="QUEUED", db_index=True)
    reason = models.TextField()
    summary = models.JSONField(default=dict, blank=True)     # {deleted: {model: n}, kept: [...], users_anonymized}
    files_deleted = models.PositiveIntegerField(default=0)
    files_failed = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True)
    run_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="+")
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "organization_purges"
        ordering = ["-started_at", "-id"]


# =========================================================
# BATCH 57: DEMO / TRIAL REQUESTS (LEADS)
# =========================================================
class DemoRequest(models.Model):
    STATUS_CHOICES = [("UNVERIFIED", "Email not confirmed"), ("NEW", "New"), ("CONTACTED", "Contacted"),
                      ("DEMO_DONE", "Demo done"), ("APPROVED", "Company created"), ("REJECTED", "Rejected")]

    token = models.CharField(max_length=64, unique=True)
    company_name = models.CharField(max_length=200)
    contact_name = models.CharField(max_length=150)
    email = models.EmailField(db_index=True)
    mobile = models.CharField(max_length=15)
    employee_count = models.CharField(max_length=20, blank=True)
    city = models.CharField(max_length=100, blank=True)
    preferred_time = models.CharField(max_length=100, blank=True)
    message = models.TextField(blank=True)
    source = models.CharField(max_length=100, blank=True)        # utm / page
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="UNVERIFIED", db_index=True)
    otp_hash = models.CharField(max_length=200, blank=True)
    otp_expires_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    resends = models.PositiveIntegerField(default=0)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    notes = models.JSONField(default=list, blank=True)           # [{text, by, at}]
    follow_up_on = models.DateField(null=True, blank=True)
    reject_reason = models.TextField(blank=True)
    organization = models.ForeignKey("accounts.Organization", on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    ip = models.CharField(max_length=45, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")

    class Meta:
        db_table = "demo_requests"
        ordering = ["-created_at", "-id"]


class MaintenanceNotice(models.Model):
    """
    Batch 68: "under maintenance" for one or more modules (or the whole site) — super admin.
    While in force, the module's APIs answer 503 {data.reason: MODULE_MAINTENANCE}; the rest works. Apps read
    subscriptions/system-status/ to show only that section as unavailable, and a banner before it starts.
    modules: module codes (modules.py) or ["ALL"]; apps: EMPLOYEE / ADMIN / KIOSK ([] = all);
    organization_ids: [] = every company. ends_at empty = until ended by hand.
    """
    APPS = ("EMPLOYEE", "ADMIN", "KIOSK")
    title = models.CharField(max_length=120)
    message = models.CharField(max_length=300, blank=True, default="")
    modules = models.JSONField(default=list)
    apps = models.JSONField(default=list, blank=True)
    organization_ids = models.JSONField(default=list, blank=True)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True, blank=True)
    banner_hours_before = models.PositiveSmallIntegerField(default=24)
    is_active = models.BooleanField(default=True)          # False = ended early / cancelled
    ended_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    ended_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "platform_maintenance_notices"
        ordering = ["-starts_at"]
