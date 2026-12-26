"""
Approval engine (batch 28): one place that decides how many people must
approve, per organization and per module.

  levels 1 (default)  one approver, exactly as before
  levels 2            stage 1 (the module's usual approver) then stage 2
                      (the module's final approver); a different person
  Maker-checker modules (PAYROLL_FINALIZE, PAYOUT): levels 2 = the person who
  asks and the person who confirms must differ.

An ApprovalRequest is opened at the first decision on a record (or when a
maker asks) and keeps the number of levels it started with, so changing the
workflow later never changes a request already in progress.
"""
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


class ApprovalWorkflow(models.Model):
    MODULE_CHOICES = [
        ("LEAVE", "Leave applications"),
        ("REIMBURSEMENT", "Reimbursements"),
        ("ATTENDANCE_REQUEST", "Attendance corrections / missed days"),
        ("SHIFT_SWAP", "Shift swaps"),
        ("WORKLOG", "Work diary"),
        ("PAYROLL_FINALIZE", "Payroll finalisation (maker-checker)"),
        ("PAYOUT", "Payouts (maker-checker)"),
        # Batch 29
        ("GATEPASS", "Gate passes"),
        ("COMP_OFF", "Comp-off credit requests"),
        ("OPTIONAL_HOLIDAY", "Optional holiday requests"),
        # Batch 31
        ("EXIT", "Resignations / exits"),
        # Batch 39
        ("LOAN", "Loans / salary advances"),
        # Batch 40
        ("BONUS", "Bonus payouts"),
        # Batch 45
        ("PROFILE_CHANGE", "Profile correction requests"),
    ]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                      related_name="approval_workflows")
    module = models.CharField(max_length=30, choices=MODULE_CHOICES)
    # 0 only for GATEPASS (approved on request); others 1 or 2.
    levels = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(0), MaxValueValidator(2)])
    # Batch 29: may the organization owner act as both people (stage 1 + 2, maker + checker)?
    owner_override = models.BooleanField(default=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "approval_workflows"
        constraints = [
            models.UniqueConstraint(fields=["organization", "module"], name="unique_approval_workflow_module"),
        ]

    def __str__(self):
        return f"{self.module}: {self.levels} level(s)"


class ApprovalRequest(models.Model):
    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("APPROVED", "Approved"),
        ("REJECTED", "Rejected"),
        ("CANCELLED", "Cancelled"),
    ]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                     related_name="approval_requests")
    module = models.CharField(max_length=30, choices=ApprovalWorkflow.MODULE_CHOICES)
    object_key = models.CharField(max_length=64)          # record id (uuid for payouts)
    employee = models.ForeignKey("employees.Employee", on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="+")
    summary = models.CharField(max_length=255, blank=True)
    levels = models.PositiveSmallIntegerField(default=2)
    current_stage = models.PositiveSmallIntegerField(default=1)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    payload = models.JSONField(default=dict, blank=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "approval_requests"
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["organization", "module", "object_key", "status"], name="approval_req_lookup_idx"),
            models.Index(fields=["organization", "status", "current_stage"], name="approval_req_inbox_idx"),
        ]

    def __str__(self):
        return f"{self.module} {self.object_key} ({self.status}, stage {self.current_stage}/{self.levels})"


class ApprovalAction(models.Model):
    request = models.ForeignKey(ApprovalRequest, on_delete=models.CASCADE, related_name="actions")
    stage = models.PositiveSmallIntegerField()
    action = models.CharField(max_length=12)        # REQUESTED APPROVED REJECTED CANCELLED
    note = models.TextField(blank=True)
    by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                           related_name="+")
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "approval_actions"
        ordering = ["at", "id"]


class ReportingManagerSettings(models.Model):
    """
    Batch 32: reporting managers approve their team without an access role.
    Applies only on endpoints marked #RM (first-step approval of the 8 team flows
    and their lists / details). Roles keep working as before; the two add up.
    """
    REACH_CHOICES = [("DIRECT", "Direct reports only"), ("ALL_LEVELS", "Everyone below them")]

    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="reporting_manager_settings")
    enabled = models.BooleanField(default=True)
    reach = models.CharField(max_length=12, choices=REACH_CHOICES, default="DIRECT")
    # Batch 63d: who normal employees see in the org chart (admins and own teams are never reduced)
    ORG_CHART_VIEW_CHOICES = [("COMPANY", "Whole company"), ("BRANCH", "Their branch"),
                              ("DEPARTMENT", "Their department"), ("LINE_AND_PEERS", "Reporting line and peers"),
                              ("MY_LINE", "Only their reporting line")]
    org_chart_employee_view = models.CharField(max_length=15, choices=ORG_CHART_VIEW_CHOICES, default="COMPANY")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "approval_reporting_manager_settings"
