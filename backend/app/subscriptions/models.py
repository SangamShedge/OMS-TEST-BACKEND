"""
Batch 54: plans, company subscriptions, per-company overrides and history.

A company with no Subscription row has no limits (companies from before plans existed keep working).
"""
from decimal import Decimal

from django.conf import settings
from django.db import models


class PlatformSubscriptionSettings(models.Model):
    """One row: platform-wide defaults for new companies."""
    default_plan = models.ForeignKey("subscriptions.Plan", on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    new_company_trial = models.BooleanField(default=True)       # new companies start a trial of default_plan
    trial_days = models.PositiveIntegerField(default=14)
    grace_days = models.PositiveIntegerField(default=7)         # after the period end, before read-only
    trial_reminder_days = models.PositiveIntegerField(default=3)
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
    CYCLE_CHOICES = [("MONTHLY", "Monthly"), ("YEARLY", "Yearly")]

    code = models.CharField(max_length=30, unique=True)
    name = models.CharField(max_length=60)
    description = models.TextField(blank=True)
    modules = models.JSONField(default=list, blank=True)                 # module codes (see modules.py)
    employee_limit = models.PositiveIntegerField(null=True, blank=True)  # null = unlimited
    storage_quota_mb = models.PositiveIntegerField(null=True, blank=True)  # null = unlimited
    base_price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    price_per_employee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0"))
    billing_cycle = models.CharField(max_length=10, choices=CYCLE_CHOICES, default="MONTHLY")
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
    ]

    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="subscription")
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="subscriptions")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="TRIAL", db_index=True)
    trial_ends_on = models.DateField(null=True, blank=True)
    current_period_end = models.DateField(null=True, blank=True)   # renewal date (ACTIVE)
    started_on = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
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
