from decimal import Decimal

from django.conf import settings
from django.db import models


ZERO = Decimal("0.00")


# =========================================================
# PAYROLL SETTINGS
# =========================================================

class PayrollSettings(models.Model):

    SALARY_BASIS_CHOICES = [
        ("CALENDAR_DAYS", "Calendar days in period"),
        ("FIXED_30", "Fixed 30 days"),
        ("WORKING_DAYS", "Working days in period"),
    ]

    MISSING_ATTENDANCE_CHOICES = [
        ("REVIEW", "Hold for review (no deduction)"),
        ("ABSENT", "Treat as absent (deduct)"),
        ("SKIP", "Skip (no deduction)"),
    ]

    PAYSLIP_MODE_CHOICES = [
        ("SIMPLE", "Simple (gross, deductions, net only)"),
        ("FULL", "Full (components + statutory breakdown)"),
    ]

    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE, related_name="payroll_settings")

    # Cycle
    cycle_start_day = models.PositiveSmallIntegerField(default=1)
    default_pay_day = models.PositiveSmallIntegerField(default=15)
    currency = models.CharField(max_length=3, default="INR")

    # Salary basis (per-day rate formula)
    salary_basis = models.CharField(max_length=20, choices=SALARY_BASIS_CHOICES, default="CALENDAR_DAYS")

    # Deduction multipliers
    absent_deduction_multiplier = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("1.00"))
    half_day_deduction_multiplier = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("0.50"))
    unpaid_leave_multiplier = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("1.00"))

    # Overtime
    overtime_enabled = models.BooleanField(default=True)
    overtime_rate_multiplier = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("1.50"))
    # Batch 67: most overtime counted in one pay period (0 = no limit). Applied before late offset and pay;
    # the rest is shown as capped. (Factories Act: 2x ordinary wage for factory workers; ~50 h a quarter.)
    overtime_max_minutes_per_period = models.PositiveIntegerField(default=0)

    # Batch 63: late rule (replaces late_deduction_enabled + adjust_late_with_overtime).
    #   NONE        late minutes are only recorded
    #   PER_MINUTE  late minutes x per-minute rate x late_deduction_multiplier (per-minute rate = per-day rate /
    #               (standard_work_hours_per_day x 60), the same base as overtime)
    #   COUNT_RULE  the first late_free_count late days of each payroll period are free; every late day after
    #               that counts as late_penalty (HALF_DAY or FULL_DAY absent)
    # overtime_covers_late: NONE / PER_MINUTE -> late and overtime minutes offset each other for the period
    # (as before); COUNT_RULE -> a late day with at least as many overtime minutes the same day is not counted.
    LATE_MODE_CHOICES = [("NONE", "Record only"), ("PER_MINUTE", "Deduct per late minute"),
                         ("COUNT_RULE", "Free late days, then half / full day")]
    LATE_PENALTY_CHOICES = [("HALF_DAY", "Half day"), ("FULL_DAY", "Full day absent")]
    late_penalty_mode = models.CharField(max_length=12, choices=LATE_MODE_CHOICES, default="NONE")
    late_deduction_multiplier = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("1.00"))
    late_free_count = models.PositiveSmallIntegerField(default=3)
    late_penalty = models.CharField(max_length=10, choices=LATE_PENALTY_CHOICES, default="HALF_DAY")
    overtime_covers_late = models.BooleanField(default=False)
    # Batch 63c: how overtime cancels late (any late rule; works whether overtime pay is on or off — when it is on,
    # the overtime used is not paid again):
    #   SAME_DAY  a day's overtime against that day's late minutes / late day
    #   PERIOD    the pay period's overtime against the period's late minutes / late days (earliest first)
    LATE_OT_BASIS_CHOICES = [("SAME_DAY", "Same day"), ("PERIOD", "Whole pay period")]
    late_ot_basis = models.CharField(max_length=10, choices=LATE_OT_BASIS_CHOICES, default="PERIOD")

    # Work on a weekly off (PRESENT = 1, HALF_DAY = 0.5) offsets ABSENT days
    # of the same period. Attendance records are never changed.
    weekly_off_work_adjustment_enabled = models.BooleanField(default=False)
    # Batch 44: extra pay for approved work on a weekly off / paid holiday (off-day work claims, the same
    # request as comp-off). Pay = days x per-day rate x multiplier. Only one of comp-off (attendance settings),
    # weekly_off_work_adjustment_enabled and off_day_extra_pay_enabled can be on.
    off_day_extra_pay_enabled = models.BooleanField(default=False)
    off_day_weekly_off_multiplier = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("1.00"))
    off_day_holiday_multiplier = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("1.00"))
    # Batch 30: AUTO = TDS worked out by the tax engine each month; MANUAL = typed on the record (as before).
    # A TDS amount typed on a record always wins.
    tds_mode = models.CharField(max_length=10, choices=[("MANUAL", "Manual"), ("AUTO", "Automatic")],
                                default="MANUAL")

    standard_work_hours_per_day = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("8.00"))

    # Missing attendance policy
    missing_attendance_action = models.CharField(max_length=20, choices=MISSING_ATTENDANCE_CHOICES, default="ABSENT")

    # Payslip detail level
    payslip_mode = models.CharField(
        max_length=10,
        choices=PAYSLIP_MODE_CHOICES,
        default="FULL",
        help_text=(
            "SIMPLE: one gross line, loss of pay, overtime / extra pay and adjustments; PF, ESI, PT, LWF and VPF "
            "are NOT computed or deducted at all. "
            "FULL: every salary component plus PF / ESI / PT / LWF / VPF as set in company statutory settings."
        ),
    )

    payroll_enabled = models.BooleanField(default=True)

    # CTC rule (batch 3): annual CTC = 12 x (monthly gross + employer PF,
    # EDLI, ESI, LWF) when True; 12 x monthly gross when False.
    ctc_includes_employer_contributions = models.BooleanField(default=True)

    # Audit
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="payroll_settings_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="payroll_settings_updated")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # ---- Batch 63: old names kept as properties (API and old scripts) ----
    @property
    def late_deduction_enabled(self):
        return self.late_penalty_mode == "PER_MINUTE"

    @late_deduction_enabled.setter
    def late_deduction_enabled(self, value):
        if value:
            self.late_penalty_mode = "PER_MINUTE"
        elif self.late_penalty_mode == "PER_MINUTE":
            self.late_penalty_mode = "NONE"

    @property
    def adjust_late_with_overtime(self):
        """Old switch = whole-period offset of late minutes against overtime."""
        return (bool(self.overtime_covers_late) and self.late_penalty_mode != "COUNT_RULE"
                and self.late_ot_basis == "PERIOD")

    @adjust_late_with_overtime.setter
    def adjust_late_with_overtime(self, value):
        self.overtime_covers_late = bool(value)
        if value:
            self.late_ot_basis = "PERIOD"

    class Meta:
        db_table = "payroll_settings"

    def __str__(self):
        return f"Payroll Settings - {self.organization}"


# =========================================================
# COMPANY STATUTORY SETTINGS
# =========================================================

class CompanyStatutorySettings(models.Model):

    PF_CONTRIBUTION_TYPE_CHOICES = [
        ("STATUTORY", "Statutory 12%"),
        ("VPF", "Voluntary PF"),
        ("COMPANY_SPECIFIC", "Company specific"),
    ]

    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE, related_name="statutory_settings")

    # PF
    is_pf_applicable = models.BooleanField(default=False)
    pf_establishment_code = models.CharField(max_length=50, blank=True, null=True)
    pf_org_name = models.CharField(max_length=200, blank=True, null=True)
    # STATUTORY: standard (default) PF rates only.
    # COMPANY_SPECIFIC: this organization's own PF rate configs (set by the
    #   super admin) are used first, standard rates where none exist.
    # VPF: standard rates + each employee's vpf_percentage as extra employee PF.
    pf_contribution_type = models.CharField(max_length=20, choices=PF_CONTRIBUTION_TYPE_CHOICES, default="STATUTORY")

    # ESI
    is_esi_applicable = models.BooleanField(default=False)
    esi_employer_code = models.CharField(max_length=50, blank=True, null=True)
    esi_org_name = models.CharField(max_length=200, blank=True, null=True)

    # PT — org default state (used as fallback if employee.work_state is null)
    is_pt_applicable = models.BooleanField(default=False)
    pt_state = models.ForeignKey("location_master.StateMaster", on_delete=models.SET_NULL, null=True, blank=True, related_name="orgs_with_pt")
    pt_registration_number = models.CharField(max_length=50, blank=True, null=True)

    # TDS
    is_tds_applicable = models.BooleanField(default=False)
    tan_number = models.CharField(max_length=20, blank=True, null=True)
    tds_deductor_name = models.CharField(max_length=200, blank=True, null=True)
    tds_deductor_address = models.TextField(blank=True, null=True)

    # LWF
    is_lwf_applicable = models.BooleanField(default=False)
    lwf_state = models.ForeignKey("location_master.StateMaster", on_delete=models.SET_NULL, null=True, blank=True, related_name="orgs_with_lwf")
    lwf_registration_number = models.CharField(max_length=50, blank=True, null=True)

    # Audit
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="statutory_settings_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="statutory_settings_updated")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "company_statutory_settings"

    def __str__(self):
        return f"Statutory Settings - {self.organization}"


# =========================================================
# SALARY COMPONENT
# Global (super admin) or org-specific reusable earning /
# deduction definitions.
# =========================================================

class SalaryComponent(models.Model):

    COMPONENT_TYPE_CHOICES = [
        ("EARNING", "Earning"),
        ("DEDUCTION", "Deduction"),
    ]

    CALCULATION_TYPE_CHOICES = [
        ("FIXED", "Fixed amount"),
        ("PERCENTAGE", "Percentage of another component"),
    ]

    COMPONENT_ROLE_CHOICES = [
        ("BASIC", "Basic"),
        ("DA", "Dearness Allowance"),
        ("HRA", "House Rent Allowance"),
        ("ALLOWANCE", "Allowance"),
        ("BONUS", "Bonus"),
        ("OT", "Overtime"),
        ("PF_EMPLOYEE", "PF - Employee"),
        ("PF_EMPLOYER", "PF - Employer"),
        ("ESI_EMPLOYEE", "ESI - Employee"),
        ("ESI_EMPLOYER", "ESI - Employer"),
        ("PT", "Professional Tax"),
        ("TDS", "TDS"),
        ("LWF", "Labour Welfare Fund"),
        ("OTHER", "Other"),
    ]

    # NULL = global component (super admin). Non-NULL = org-specific.
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, null=True, blank=True, related_name="salary_components")

    name = models.CharField(max_length=100)
    code = models.CharField(max_length=20)
    description = models.TextField(blank=True, null=True)

    component_type = models.CharField(max_length=20, choices=COMPONENT_TYPE_CHOICES)
    calculation_type = models.CharField(max_length=20, choices=CALCULATION_TYPE_CHOICES, default="FIXED")
    component_role = models.CharField(max_length=20, choices=COMPONENT_ROLE_CHOICES, default="OTHER")

    percentage_of_component = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, blank=True, related_name="percentage_dependents")

    is_taxable = models.BooleanField(default=True)
    is_pf_eligible = models.BooleanField(default=False)
    is_esi_eligible = models.BooleanField(default=False)

    is_active = models.BooleanField(default=True)
    display_order = models.PositiveSmallIntegerField(default=0)

    # Audit
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="salary_components_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="salary_components_updated")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "salary_components"
        ordering = ["display_order", "name"]

    def __str__(self):
        org_tag = self.organization.organization_name if self.organization else "GLOBAL"
        return f"{self.name} ({self.code}) - {org_tag}"


# =========================================================
# SALARY STRUCTURE
# =========================================================

class SalaryStructure(models.Model):

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="salary_structures")

    name = models.CharField(max_length=100)
    code = models.CharField(max_length=30)
    description = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True)

    # Audit
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="salary_structures_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="salary_structures_updated")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Batch 46: statutory deductions for people paid on this structure (e.g. an intern stipend may switch
    # them off). Confirm with your CA; nothing is assumed by type.
    apply_pf = models.BooleanField(default=True)
    apply_esi = models.BooleanField(default=True)
    apply_pt = models.BooleanField(default=True)
    apply_lwf = models.BooleanField(default=True)

    class Meta:
        db_table = "salary_structures"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.code}) - {self.organization}"


# =========================================================
# SALARY STRUCTURE COMPONENT
# =========================================================

class SalaryStructureComponent(models.Model):

    salary_structure = models.ForeignKey(SalaryStructure, on_delete=models.CASCADE, related_name="components")
    salary_component = models.ForeignKey(SalaryComponent, on_delete=models.PROTECT, related_name="structure_entries")

    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    percentage = models.DecimalField(max_digits=6, decimal_places=4, null=True, blank=True)

    # Batch 3: when the assignment carries a monthly gross, this earning
    # receives "monthly gross minus every other earning" (one per structure).
    is_balancing = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "salary_structure_components"
        ordering = ["salary_component__display_order"]

    def __str__(self):
        return f"{self.salary_structure.name} - {self.salary_component.name}"


# =========================================================
# EMPLOYEE SALARY ASSIGNMENT
# =========================================================

class EmployeeSalaryAssignment(models.Model):

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="salary_assignments")
    employee = models.ForeignKey("employees.Employee", on_delete=models.PROTECT, related_name="salary_assignments")
    salary_structure = models.ForeignKey(SalaryStructure, on_delete=models.PROTECT, related_name="employee_assignments")

    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)

    # Batch 3: agreed package. Empty = amounts come from the structure as before.
    annual_ctc = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    monthly_gross = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    reason = models.TextField(blank=True, null=True)

    assigned_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="salary_assignments_made")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "employee_salary_assignments"
        ordering = ["-effective_from"]
        indexes = [models.Index(fields=["organization", "employee", "effective_from"])]

    def __str__(self):
        return f"{self.employee} - {self.salary_structure.name} - {self.effective_from}"


# =========================================================
# STATUTORY RATE CONFIG
# Super-admin managed, versioned rates.
# NULL organization = federal default.
# =========================================================

class StatutoryRateConfig(models.Model):

    COMPONENT_CODE_CHOICES = [
        ("PF_EMPLOYEE", "PF - Employee"),
        ("PF_EMPLOYER", "PF - Employer"),
        ("EPS", "EPS Pension"),
        ("EDLI", "EDLI"),
        ("PF_ADMIN", "PF Admin Charges"),
        ("ESI_EMPLOYEE", "ESI - Employee"),
        ("ESI_EMPLOYER", "ESI - Employer"),
        ("PT", "Professional Tax"),
        ("TDS", "TDS"),
        ("LWF_EMPLOYEE", "LWF - Employee"),
        ("LWF_EMPLOYER", "LWF - Employer"),
    ]

    CALCULATION_BASE_CHOICES = [
        ("BASIC", "Basic"),
        ("BASIC_DA", "Basic + DA"),
        ("PF_ELIGIBLE", "Sum of PF-eligible earnings"),
        ("ESI_ELIGIBLE", "Sum of ESI-eligible earnings"),
        ("GROSS", "Gross earnings"),
    ]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, null=True, blank=True, related_name="statutory_rate_configs")

    component_code = models.CharField(max_length=30, choices=COMPONENT_CODE_CHOICES)
    rate_percentage = models.DecimalField(max_digits=6, decimal_places=4)
    wage_ceiling = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    calculation_base = models.CharField(max_length=20, choices=CALCULATION_BASE_CHOICES)

    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)

    notification_reference = models.CharField(max_length=200, blank=True, null=True)
    notes = models.TextField(blank=True, null=True)

    # Audit
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="statutory_rate_configs_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="statutory_rate_configs_updated")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "statutory_rate_configs"
        ordering = ["-effective_from", "component_code"]
        indexes = [models.Index(fields=["component_code", "effective_from"])]

    def __str__(self):
        return f"{self.component_code} = {self.rate_percentage}% (from {self.effective_from})"


# =========================================================
# STATUTORY SLAB
# Super-admin managed, versioned state slabs.
# =========================================================

class StatutorySlab(models.Model):

    SLAB_TYPE_CHOICES = [
        ("PT", "Professional Tax"),
        ("TDS_OLD_REGIME", "TDS - Old Regime"),
        ("TDS_NEW_REGIME", "TDS - New Regime"),
        ("LWF", "Labour Welfare Fund"),
    ]

    FREQUENCY_CHOICES = [
        ("MONTHLY", "Monthly"),
        ("HALF_YEARLY", "Half-Yearly"),
        ("ANNUAL", "Annual"),
    ]

    slab_type = models.CharField(max_length=20, choices=SLAB_TYPE_CHOICES)
    state = models.ForeignKey("location_master.StateMaster", on_delete=models.SET_NULL, null=True, blank=True, related_name="statutory_slabs")

    income_from = models.DecimalField(max_digits=12, decimal_places=2)
    income_to = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    fixed_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    rate_percentage = models.DecimalField(max_digits=6, decimal_places=4, null=True, blank=True)

    is_february_override = models.BooleanField(default=False)
    additional_amount = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO)

    # Batch 52: PT slabs that apply to one gender only (Maharashtra: women exempt up to 25,000).
    # Blank = everyone. An employee uses the slabs of their own gender when the state has any, else the blank ones.
    GENDER_CHOICES = [("", "Everyone"), ("MALE", "Male"), ("FEMALE", "Female")]
    gender = models.CharField(max_length=10, choices=GENDER_CHOICES, blank=True, default="")

    frequency = models.CharField(max_length=20, choices=FREQUENCY_CHOICES, default="MONTHLY")

    # Batch 58: fixed half-yearly / yearly amounts.
    #   deduct_in_months  comma list of months the amount is deducted in, e.g. "6,12" (June, December).
    #                     Blank = every month for MONTHLY, "9,3" for HALF_YEARLY, "3" for ANNUAL.
    #                     For HALF_YEARLY / ANNUAL PT the income band is matched on the income of the 6 / 12 months
    #                     ending with the deduction month (earlier payslips of that period + this month).
    #   employer_amount   LWF only: employer share (fixed_amount = employee share).
    deduct_in_months = models.CharField(max_length=40, blank=True, default="")
    employer_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)

    notes = models.TextField(blank=True, null=True)

    # Audit
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="statutory_slabs_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="statutory_slabs_updated")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "statutory_slabs"
        ordering = ["slab_type", "state", "income_from"]
        indexes = [models.Index(fields=["slab_type", "state", "income_from"])]

    def __str__(self):
        return f"{self.slab_type} - {self.state} - {self.income_from} to {self.income_to or '∞'}"


# =========================================================
# PAYROLL RUN
# =========================================================

class PayrollRun(models.Model):

    STATUS_CHOICES = [
        ("DRAFT", "Draft"),
        ("GENERATED", "Generated"),
        ("FINALIZED", "Finalized"),
    ]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="payroll_runs")

    period_start = models.DateField()
    period_end = models.DateField()

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="DRAFT")

    total_employees = models.PositiveIntegerField(default=0)
    total_gross = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    total_deductions = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    total_net = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)

    # Audit
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="payroll_runs_created")
    finalized_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="payroll_runs_finalized")
    finalized_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "payroll_runs"
        ordering = ["-period_start"]
        indexes = [models.Index(fields=["organization", "period_start", "period_end"])]

    def __str__(self):
        return f"{self.organization} - {self.period_start} to {self.period_end} - {self.status}"


# =========================================================
# PAYROLL RECORD
# =========================================================

class PayrollRecord(models.Model):

    GENERATION_STATUS_CHOICES = [
        ("GENERATED", "Generated"),
        ("SKIPPED", "Skipped"),
        ("ERROR", "Error"),
    ]

    PAYMENT_STATUS_CHOICES = [
        ("UNPAID", "Unpaid"),
        ("PARTIALLY_PAID", "Partially Paid"),
        ("PAID", "Paid"),
    ]

    payroll_run = models.ForeignKey(PayrollRun, on_delete=models.CASCADE, related_name="records")
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="payroll_records")
    employee = models.ForeignKey("employees.Employee", on_delete=models.PROTECT, related_name="payroll_records")

    # ---- Attendance snapshot ----
    present_days = models.DecimalField(max_digits=6, decimal_places=2, default=ZERO)
    half_days = models.DecimalField(max_digits=6, decimal_places=2, default=ZERO)
    absent_days = models.DecimalField(max_digits=6, decimal_places=2, default=ZERO)
    paid_leave_days = models.DecimalField(max_digits=6, decimal_places=2, default=ZERO)
    unpaid_leave_days = models.DecimalField(max_digits=6, decimal_places=2, default=ZERO)
    holiday_days = models.DecimalField(max_digits=6, decimal_places=2, default=ZERO)
    weekly_off_days = models.DecimalField(max_digits=6, decimal_places=2, default=ZERO)
    overtime_hours = models.DecimalField(max_digits=8, decimal_places=2, default=ZERO)
    late_minutes = models.PositiveIntegerField(default=0)

    # ---- Salary snapshot ----
    monthly_salary = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    per_day_rate = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO)

    # ---- Statutory snapshot ----
    pf_employee = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    vpf_employee = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    pf_employer = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    eps = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    edli = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    esi_employee = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    esi_employer = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    pt = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    tds = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    lwf_employee = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    lwf_employer = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    other_deductions = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)

    # ---- Totals ----
    gross_earnings = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    total_deductions = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    net = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)

    # ---- Payment ----
    payment_status = models.CharField(max_length=20, choices=PAYMENT_STATUS_CHOICES, default="UNPAID")
    paid_amount = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)

    # ---- Generation state ----
    generation_status = models.CharField(max_length=20, choices=GENERATION_STATUS_CHOICES, default="GENERATED")
    generation_notes = models.TextField(blank=True, null=True)
    requires_review = models.BooleanField(default=False)
    review_notes = models.TextField(blank=True, null=True)

    # ---- Audit snapshot ----
    breakdown = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "payroll_records"
        ordering = ["-payroll_run__period_start", "employee"]
        indexes = [
            models.Index(fields=["payroll_run", "employee"]),
            models.Index(fields=["organization", "employee"]),
            models.Index(fields=["payment_status"]),
            models.Index(fields=["generation_status"]),
        ]

    def __str__(self):
        return f"{self.employee} - {self.payroll_run} - Net: {self.net}"


# =========================================================
# PAYROLL LINE ITEM
# Per-component breakdown for payslip & compliance returns.
# =========================================================

class PayrollLineItem(models.Model):

    LINE_TYPE_CHOICES = [
        ("EARNING", "Earning"),
        ("DEDUCTION", "Deduction"),
        ("LOP", "Loss of Pay"),
    ]

    payroll_record = models.ForeignKey(PayrollRecord, on_delete=models.CASCADE, related_name="line_items")

    component_code = models.CharField(max_length=20)
    component_name = models.CharField(max_length=100)
    component_type = models.CharField(max_length=20, choices=LINE_TYPE_CHOICES)

    amount = models.DecimalField(max_digits=14, decimal_places=2)
    calculation_details = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "payroll_line_items"
        ordering = ["payroll_record", "component_type", "-amount"]
        indexes = [models.Index(fields=["payroll_record", "component_type"])]

    def __str__(self):
        return f"Record {self.payroll_record_id} - {self.component_code} - {self.amount}"


# =========================================================
# PAYROLL PAYMENT
# =========================================================

class PayrollPayment(models.Model):

    PAYMENT_MODE_CHOICES = [
        ("BANK_TRANSFER", "Bank Transfer"),
        ("CASH", "Cash"),
        ("UPI", "UPI"),
        ("CHEQUE", "Cheque"),
    ]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="payroll_payments")
    payroll_record = models.ForeignKey(PayrollRecord, on_delete=models.CASCADE, related_name="payments")

    amount = models.DecimalField(max_digits=14, decimal_places=2)
    payment_date = models.DateField()
    payment_mode = models.CharField(max_length=20, choices=PAYMENT_MODE_CHOICES, default="BANK_TRANSFER")
    transaction_reference = models.CharField(max_length=100, blank=True, null=True)
    notes = models.TextField(blank=True, null=True)

    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="payroll_payments_recorded")

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "payroll_payments"
        ordering = ["-payment_date", "-created_at"]
        indexes = [
            models.Index(fields=["organization", "payment_date"]),
            models.Index(fields=["payroll_record"]),
        ]

    def __str__(self):
        return f"{self.payroll_record_id} - ₹{self.amount} on {self.payment_date}"


# =========================================================
# ARREARS (batch 29)
# =========================================================

class ArrearEntry(models.Model):
    """
    Difference between what was paid in a finalised run and what the employee
    should have got there after a backdated salary change. Added to the next
    payroll run as an "Arrears" earning; PAID when that run is finalised.
    """
    STATUS_CHOICES = [("PENDING", "Pending"), ("PAID", "Paid"), ("CANCELLED", "Cancelled")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="arrear_entries")
    employee = models.ForeignKey("employees.Employee", on_delete=models.PROTECT, related_name="arrear_entries")
    source_run = models.ForeignKey(PayrollRun, on_delete=models.PROTECT, related_name="arrear_entries")
    period_start = models.DateField()
    period_end = models.DateField()
    paid_gross = models.DecimalField(max_digits=12, decimal_places=2)
    revised_gross = models.DecimalField(max_digits=12, decimal_places=2)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    reason = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    paid_in_record = models.ForeignKey(PayrollRecord, on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name="arrears_paid")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "payroll_arrear_entries"
        ordering = ["employee_id", "period_start"]
        indexes = [models.Index(fields=["organization", "employee", "status"], name="arrear_org_emp_status_idx")]


class PayrollAdjustment(models.Model):
    """
    Batch 39: a one-time line for one employee — an earning (incentive, bonus payout) or a deduction
    (loan EMI, advance recovery, fine). Added to the first payroll run whose period ends on / after
    due_on; APPLIED when that run is finalised (back to PENDING if the run is reopened). An exiting
    employee's pending lines go to the full & final settlement instead.
    Deductions never take net pay below zero: one that does not fit waits for the next run.
    """
    TYPE_CHOICES = [("EARNING", "Earning"), ("DEDUCTION", "Deduction")]
    STATUS_CHOICES = [("PENDING", "Pending"), ("APPLIED", "Applied"), ("CANCELLED", "Cancelled")]
    SOURCE_CHOICES = [("MANUAL", "Manual"), ("LOAN", "Loan / advance"), ("BONUS", "Bonus"),
                      ("REFERRAL", "Referral reward")]                       # batch 46

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="payroll_adjustments")
    employee = models.ForeignKey("employees.Employee", on_delete=models.PROTECT, related_name="payroll_adjustments")
    adjustment_type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    code = models.CharField(max_length=20)                 # payslip line code, e.g. ADJ_EARN, LOAN_EMI
    name = models.CharField(max_length=100)                # payslip line name
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    due_on = models.DateField()
    is_taxable = models.BooleanField(default=True)         # earnings only: counted for TDS
    source_type = models.CharField(max_length=10, choices=SOURCE_CHOICES, default="MANUAL")
    source_id = models.PositiveBigIntegerField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    applied_in_record = models.ForeignKey(PayrollRecord, on_delete=models.SET_NULL, null=True, blank=True,
                                          related_name="adjustments_applied")
    applied_via = models.CharField(max_length=10, blank=True, default="")      # PAYROLL | FNF
    applied_at = models.DateTimeField(null=True, blank=True)
    note = models.CharField(max_length=255, blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "payroll_adjustments"
        ordering = ["employee_id", "due_on", "id"]
        indexes = [models.Index(fields=["organization", "employee", "status"], name="adj_org_emp_status_idx"),
                   models.Index(fields=["source_type", "source_id"], name="adj_source_idx")]

    def __str__(self):
        return f"{self.employee_id} {self.code} {self.amount} ({self.status})"


class PayrollAccountingSettings(models.Model):
    """Batch 49: ledger names for the accounting (journal) export of a payroll run. Empty = defaults
    (services/accounting.py DEFAULT_LEDGERS). component_ledgers maps a line code (OT, BONUS, LOAN ...) to its own
    ledger; codes not listed go to the salary expense (earnings) or other deductions ledger."""

    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="payroll_accounting_settings")
    ledgers = models.JSONField(default=dict, blank=True)
    component_ledgers = models.JSONField(default=dict, blank=True)
    voucher_prefix = models.CharField(max_length=20, default="PAY")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "payroll_accounting_settings"

    def __str__(self):
        return f"Accounting settings {self.organization_id}"
