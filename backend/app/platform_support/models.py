"""
Platform support (batch 34): customer organizations raise tickets to the product team
(super admins). Separate from app.helpdesk, which is each organization's internal helpdesk.

  PlatformTicket            one issue from one organization
  PlatformTicketMessage     the conversation; is_internal = super admin note, never shown to the customer
  PlatformTicketAttachment  files on the ticket / a message (S3 key)
  PlatformSupportSettings   one row: response / resolution targets per priority, auto-close days
"""
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


def default_first_response_hours():
    return {"URGENT": 2, "HIGH": 8, "NORMAL": 24, "LOW": 48}


def default_resolution_hours():
    return {"URGENT": 24, "HIGH": 72, "NORMAL": 120, "LOW": 240}


def default_alert_email_events():
    """Batch 59: platform alerts that also go by email (to alert_emails)."""
    return ["TICKET_URGENT", "TICKET_OVERDUE", "LEAD_NEW", "LEAD_FOLLOW_UP", "PAYMENT_FAILED"]


class PlatformSupportSettings(models.Model):
    first_response_hours = models.JSONField(default=default_first_response_hours)
    resolution_hours = models.JSONField(default=default_resolution_hours)
    auto_close_days = models.PositiveSmallIntegerField(default=7, validators=[MinValueValidator(1),
                                                                               MaxValueValidator(90)])
    # Batch 59: super admin alerts
    alert_emails = models.JSONField(default=list, blank=True)              # ["support@yourdomain.com", ...]
    alert_email_events = models.JSONField(default=default_alert_email_events, blank=True)
    daily_digest = models.BooleanField(default=False)                     # 09:00-ish summary email
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "platform_support_settings"


class PlatformTicket(models.Model):
    CATEGORY_CHOICES = [("BILLING", "Billing / subscription"), ("BUG", "Something is not working"),
                        ("FEATURE_REQUEST", "Feature request"), ("DATA_CORRECTION", "Data correction"),
                        ("ACCESS", "Access / login"), ("COMPANY_SETTINGS", "Company settings"),   # batch 51
                        ("STORAGE", "Storage / file clean-up"),                                  # batch 59
                        ("OTHER", "Other")]
    PRIORITY_CHOICES = [("LOW", "Low"), ("NORMAL", "Normal"), ("HIGH", "High"), ("URGENT", "Urgent")]
    STATUS_CHOICES = [("OPEN", "Open"), ("IN_PROGRESS", "In progress"),
                      ("WAITING_ON_CUSTOMER", "Waiting on customer"), ("RESOLVED", "Resolved"), ("CLOSED", "Closed")]
    SOURCE_CHOICES = [("WEB", "Admin website"), ("MOBILE", "Mobile app"), ("OTHER", "Other")]

    number = models.CharField(max_length=20, unique=True, null=True, blank=True)
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="platform_tickets")
    raised_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                  related_name="platform_tickets_raised")
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default="OTHER")
    priority = models.CharField(max_length=10, choices=PRIORITY_CHOICES, default="NORMAL")
    subject = models.CharField(max_length=200)
    description = models.TextField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="OPEN", db_index=True)
    assigned_to = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="platform_tickets_assigned")
    module = models.CharField(max_length=60, blank=True)          # where it happened (Payroll, Leave ...)
    page_url = models.CharField(max_length=300, blank=True)
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default="WEB")
    app_version = models.CharField(max_length=30, blank=True)
    first_response_due = models.DateTimeField(null=True, blank=True)
    resolution_due = models.DateTimeField(null=True, blank=True)
    first_responded_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    waiting_since = models.DateTimeField(null=True, blank=True)
    closed_reason = models.CharField(max_length=30, blank=True)   # CUSTOMER | SUPPORT | AUTO
    rating = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MinValueValidator(1),
                                                                                 MaxValueValidator(5)])
    rating_feedback = models.TextField(blank=True)
    request_details = models.JSONField(default=dict, blank=True)   # batch 59: e.g. storage clean-up {types, older_than_days}
    overdue_alerts = models.JSONField(default=list, blank=True)    # batch 59: ["FIRST_RESPONSE", "RESOLUTION"] already alerted
    last_activity_at = models.DateTimeField(auto_now_add=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "platform_tickets"
        ordering = ["-last_activity_at", "-id"]
        indexes = [models.Index(fields=["organization", "status"], name="pt_org_status_idx"),
                   models.Index(fields=["status", "priority"], name="pt_status_priority_idx")]

    def __str__(self):
        return self.number or f"PT #{self.pk}"


class PlatformTicketMessage(models.Model):
    ticket = models.ForeignKey(PlatformTicket, on_delete=models.CASCADE, related_name="messages")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    from_support = models.BooleanField(default=False)
    is_internal = models.BooleanField(default=False)
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "platform_ticket_messages"
        ordering = ["created_at", "id"]


class PlatformTicketAttachment(models.Model):
    ticket = models.ForeignKey(PlatformTicket, on_delete=models.CASCADE, related_name="attachments")
    message = models.ForeignKey(PlatformTicketMessage, on_delete=models.CASCADE, null=True, blank=True,
                                related_name="attachments")
    file_key = models.CharField(max_length=500)
    file_name = models.CharField(max_length=255)
    file_size = models.PositiveIntegerField(default=0)
    content_type = models.CharField(max_length=100, blank=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "platform_ticket_attachments"
        ordering = ["created_at", "id"]
