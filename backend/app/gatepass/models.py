"""
Gate Pass (batch 27): permission to step out of the office during work hours.
A record only: attendance and payroll are never touched.

    request --(approval_levels 0)--> APPROVED
    request --> PENDING (stage 1 manager) --[2 levels: stage 2 HR]--> APPROVED
    issue (HR / manager, for an employee) ---------------------------> APPROVED
    APPROVED --mark out--> OUT --mark in--> CLOSED
    APPROVED --mark out (not returning)--> CLOSED
    exit_tracking NONE: APPROVED closes after the day
    PENDING -> REJECTED | CANCELLED | EXPIRED (day passed)
    APPROVED -> CANCELLED (employee / revoke) | EXPIRED (never went out)
"""
from django.conf import settings
from django.core.validators import MaxValueValidator
from django.db import models


class GatePassSettings(models.Model):
    EXIT_TRACKING_CHOICES = [
        ("NONE", "No exit / return marking"),
        ("SELF", "Employee marks exit / return in the app"),
        ("DESK", "Security / reception marks exit / return"),
    ]

    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="gatepass_settings")
    # 0 = approved on request, 1 = reporting manager, 2 = manager then HR.
    approval_levels = models.PositiveSmallIntegerField(default=1, validators=[MaxValueValidator(2)])
    exit_tracking = models.CharField(max_length=10, choices=EXIT_TRACKING_CHOICES, default="SELF")
    # Personal passes per employee per month (0 = no limit). Official passes are not counted.
    max_passes_per_month = models.PositiveSmallIntegerField(default=0, validators=[MaxValueValidator(31)])
    # Longest planned absence for a returning pass, in minutes (0 = no limit).
    max_minutes_per_pass = models.PositiveIntegerField(default=240, validators=[MaxValueValidator(1440)])
    same_day_only = models.BooleanField(default=True)
    overdue_grace_minutes = models.PositiveSmallIntegerField(default=15, validators=[MaxValueValidator(240)])
    require_location_on_self_mark = models.BooleanField(default=False)

    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "gatepass_settings"

    def __str__(self):
        return f"Gate pass settings ({self.organization_id})"


class GatePass(models.Model):
    TYPE_CHOICES = [("PERSONAL", "Personal"), ("OFFICIAL", "Official")]
    STATUS_CHOICES = [
        ("PENDING", "Pending approval"),
        ("APPROVED", "Approved"),
        ("OUT", "Out"),
        ("CLOSED", "Closed"),
        ("REJECTED", "Rejected"),
        ("CANCELLED", "Cancelled"),
        ("EXPIRED", "Expired"),
    ]
    ACTIVE_STATUSES = ("PENDING", "APPROVED", "OUT")

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="gate_passes")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="gate_passes")
    pass_number = models.CharField(max_length=30, db_index=True)  # batch 51: unique per company
    pass_type = models.CharField(max_length=10, choices=TYPE_CHOICES, default="PERSONAL")
    pass_date = models.DateField()
    out_time = models.TimeField()
    returning = models.BooleanField(default=True)
    expected_return_time = models.TimeField(null=True, blank=True)
    reason = models.TextField()
    destination = models.CharField(max_length=255, blank=True)

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    approval_levels = models.PositiveSmallIntegerField(default=1)      # snapshot at request time
    current_stage = models.PositiveSmallIntegerField(null=True, blank=True)

    stage1_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name="+")
    stage1_at = models.DateTimeField(null=True, blank=True)
    stage1_note = models.TextField(blank=True)
    stage2_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name="+")
    stage2_at = models.DateTimeField(null=True, blank=True)
    stage2_note = models.TextField(blank=True)
    rejected_stage = models.PositiveSmallIntegerField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)

    issued_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                  related_name="gate_passes_issued")

    actual_out_at = models.DateTimeField(null=True, blank=True)
    out_marked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name="+")
    out_method = models.CharField(max_length=10, blank=True)              # SELF / DESK
    out_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    out_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    actual_in_at = models.DateTimeField(null=True, blank=True)
    in_marked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    in_method = models.CharField(max_length=10, blank=True)
    in_latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    in_longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    late_return_minutes = models.PositiveIntegerField(default=0)
    return_not_recorded = models.BooleanField(default=False)

    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.TextField(blank=True)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "gatepass_passes"
        ordering = ["-pass_date", "-out_time", "-id"]
        indexes = [
            models.Index(fields=["organization", "pass_date", "status"], name="gatepass_org_date_status_idx"),
            models.Index(fields=["organization", "employee", "pass_date"], name="gatepass_org_emp_date_idx"),
        ]
        constraints = [models.UniqueConstraint(fields=["organization", "pass_number"], name="uniq_gatepass_pass_number_org")]

    def __str__(self):
        return f"{self.pass_number} ({self.status})"


class GatePassHistory(models.Model):
    gate_pass = models.ForeignKey(GatePass, on_delete=models.CASCADE, related_name="history")
    action = models.CharField(max_length=20)   # REQUESTED ISSUED APPROVED REJECTED CANCELLED REVOKED OUT IN EXPIRED CLOSED
    stage = models.PositiveSmallIntegerField(null=True, blank=True)
    from_status = models.CharField(max_length=10, blank=True)
    to_status = models.CharField(max_length=10, blank=True)
    note = models.TextField(blank=True)
    by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                           related_name="+")
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "gatepass_history"
        ordering = ["at", "id"]
