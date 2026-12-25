"""
Exits and full & final settlement (batch 31).

  ExitRequest      resignation (employee) or exit started by HR -> approval (engine EXIT, 1 or 2
                   levels) -> APPROVED (last working day fixed, employee.resignation_date set,
                   checklist made) -> COMPLETED (checklist done, settlement paid; employee
                   status RESIGNED / TERMINATED). PENDING can be WITHDRAWN.
  ExitChecklistItem clearance tasks (template from settings + one per asset still with the employee).
  FnFSettlement    one per exit: lines worked out by the calculator + manual lines;
                   DRAFT -> APPROVED -> PAID. Due within ExitSettings.fnf_due_working_days of the
                   last working day (Code on Wages, 2019: two working days).
"""
from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

ZERO = Decimal("0")


def default_checklist():
    return [
        {"title": "Return laptop, ID card and other company assets", "owner": "IT / Admin"},
        {"title": "Knowledge transfer and handover", "owner": "Reporting manager"},
        {"title": "Revoke email and system access", "owner": "IT"},
        {"title": "Exit interview", "owner": "HR"},
        {"title": "Clear dues and advances", "owner": "Finance"},
    ]


def default_leave_types():
    return []


class ExitSettings(models.Model):
    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="exit_settings")
    allow_employee_resignation = models.BooleanField(default=True)
    default_notice_days = models.PositiveSmallIntegerField(default=30, validators=[MaxValueValidator(365)])
    probation_notice_days = models.PositiveSmallIntegerField(default=15, validators=[MaxValueValidator(365)])
    recover_notice_shortfall = models.BooleanField(default=True)   # employee leaves before notice ends
    pay_notice_in_lieu = models.BooleanField(default=True)         # organization ends employment early
    gratuity_enabled = models.BooleanField(default=True)
    gratuity_min_years = models.PositiveSmallIntegerField(default=5)
    gratuity_min_years_fixed_term = models.PositiveSmallIntegerField(default=1)
    gratuity_cap = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("2000000"))
    leave_encashment_enabled = models.BooleanField(default=True)
    # Leave type ids paid out on exit. Empty = no leave encashment.
    encashable_leave_type_ids = models.JSONField(default=default_leave_types, blank=True)
    encashment_basis = models.CharField(max_length=10, choices=[("BASIC", "Basic + DA"), ("GROSS", "Monthly gross")],
                                        default="BASIC")
    encashment_divisor = models.PositiveSmallIntegerField(default=30, validators=[MinValueValidator(1),
                                                                                  MaxValueValidator(31)])
    fnf_due_working_days = models.PositiveSmallIntegerField(default=2, validators=[MaxValueValidator(90)])
    checklist_template = models.JSONField(default=default_checklist, blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "exit_settings"


class ExitRequest(models.Model):
    TYPE_CHOICES = [("RESIGNATION", "Resignation"), ("TERMINATION", "Termination"),
                    ("RETIREMENT", "Retirement"), ("END_OF_CONTRACT", "End of contract"),
                    ("ABSCONDING", "Absconding"), ("DECEASED", "Deceased")]   # batch 62: was DEATH
    INITIATED_CHOICES = [("EMPLOYEE", "Employee"), ("ORGANIZATION", "Organization")]
    REASON_CHOICES = [("BETTER_OPPORTUNITY", "Better opportunity"), ("HIGHER_STUDIES", "Higher studies"),
                      ("PERSONAL", "Personal reasons"), ("RELOCATION", "Relocation"), ("HEALTH", "Health"),
                      ("COMPENSATION", "Compensation"), ("WORK_ENVIRONMENT", "Work environment"),
                      ("PERFORMANCE", "Performance"), ("MISCONDUCT", "Misconduct"), ("OTHER", "Other")]
    STATUS_CHOICES = [("PENDING", "Pending approval"), ("APPROVED", "Approved, serving notice"),
                      ("REJECTED", "Rejected"), ("WITHDRAWN", "Withdrawn"), ("COMPLETED", "Exit completed")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="exit_requests")
    employee = models.ForeignKey("employees.Employee", on_delete=models.PROTECT, related_name="exit_requests")
    exit_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default="RESIGNATION")
    initiated_by = models.CharField(max_length=15, choices=INITIATED_CHOICES, default="EMPLOYEE")
    reason_category = models.CharField(max_length=20, choices=REASON_CHOICES, default="OTHER")
    reason = models.TextField(blank=True)
    submitted_on = models.DateField()
    notice_days = models.PositiveSmallIntegerField(default=30)
    requested_last_day = models.DateField(null=True, blank=True)
    last_working_day = models.DateField(null=True, blank=True)
    notice_recovery_waived = models.BooleanField(default=False)
    is_fixed_term = models.BooleanField(default=False)
    is_rehire_eligible = models.BooleanField(null=True, blank=True)
    exit_interview_notes = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)
    previous_resignation_date = models.DateField(null=True, blank=True)   # restored on withdrawal
    completed_on = models.DateField(null=True, blank=True)
    completed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "exit_requests"
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["organization", "status"], name="exit_org_status_idx")]

    def __str__(self):
        return f"{self.employee_id} {self.exit_type} ({self.status})"


class ExitChecklistItem(models.Model):
    STATUS_CHOICES = [("PENDING", "Pending"), ("DONE", "Done"), ("NOT_APPLICABLE", "Not applicable")]

    exit = models.ForeignKey(ExitRequest, on_delete=models.CASCADE, related_name="checklist")
    title = models.CharField(max_length=200)
    owner = models.CharField(max_length=60, blank=True)
    asset_assignment = models.ForeignKey("assets.AssetAssignment", on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name="+")
    status = models.CharField(max_length=15, choices=STATUS_CHOICES, default="PENDING")
    note = models.CharField(max_length=255, blank=True)
    done_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="+")
    done_at = models.DateTimeField(null=True, blank=True)
    sort = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = "exit_checklist_items"
        ordering = ["exit_id", "sort", "id"]


class FnFSettlement(models.Model):
    STATUS_CHOICES = [("DRAFT", "Draft"), ("APPROVED", "Approved"), ("PAID", "Paid")]

    exit = models.OneToOneField(ExitRequest, on_delete=models.CASCADE, related_name="settlement")
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="settlements")
    employee = models.ForeignKey("employees.Employee", on_delete=models.PROTECT, related_name="settlements")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="DRAFT", db_index=True)
    total_earnings = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    total_deductions = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    net_payable = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)   # < 0 = employee owes
    due_date = models.DateField(null=True, blank=True)
    warnings = models.JSONField(default=list, blank=True)
    calculated_at = models.DateTimeField(null=True, blank=True)
    calculated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name="+")
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    paid_on = models.DateField(null=True, blank=True)
    payment_mode = models.CharField(max_length=30, blank=True)
    payment_reference = models.CharField(max_length=100, blank=True)
    paid_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="+")
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "fnf_settlements"
        ordering = ["-created_at"]


class FnFLine(models.Model):
    TYPE_CHOICES = [("EARNING", "Earning"), ("DEDUCTION", "Deduction")]

    settlement = models.ForeignKey(FnFSettlement, on_delete=models.CASCADE, related_name="lines")
    code = models.CharField(max_length=30)
    name = models.CharField(max_length=150)
    line_type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    amount = models.DecimalField(max_digits=14, decimal_places=2, validators=[MinValueValidator(0)])
    details = models.JSONField(default=dict, blank=True)
    is_manual = models.BooleanField(default=False)
    sort = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = "fnf_lines"
        ordering = ["settlement_id", "sort", "id"]
