"""
Income tax on salary (batch 30).

  TaxRule            platform rules per tax year + regime (super admin): standard deduction,
                     rebate, cess, surcharge, deduction limits. Slab bands stay in
                     payroll StatutorySlab (TDS_OLD_REGIME / TDS_NEW_REGIME).
  TaxSettings        organization windows: regime choice, declarations, proofs.
  TaxDeclaration     one per employee per tax year: regime, rent / previous employer details.
  TaxDeclarationItem one investment / expense line, with its proof and review.

Tax year 2026 = 1 April 2026 to 31 March 2027 ("2026-27"), Income-tax Act, 2025.
"""
from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

ZERO = Decimal("0")
REGIME_CHOICES = [("OLD", "Old regime"), ("NEW", "New regime")]


def default_surcharge():
    return []


def default_limits():
    return {}


class TaxRule(models.Model):
    tax_year = models.PositiveSmallIntegerField(validators=[MinValueValidator(2020), MaxValueValidator(2100)])
    regime = models.CharField(max_length=3, choices=REGIME_CHOICES)
    standard_deduction = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    # Rebate (section 156, old 87A): full tax up to rebate_max when taxable income <= the limit.
    rebate_income_limit = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    rebate_max = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    # Tax just above the limit never exceeds the income above the limit (new regime).
    rebate_marginal_relief = models.BooleanField(default=False)
    cess_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("4"))
    # [{"above": 5000000, "rate": 10}, ...] ascending; marginal relief applied at each step.
    surcharge_slabs = models.JSONField(default=default_surcharge, blank=True)
    # Old regime: higher nil band for senior (60+) / super senior (80+) residents. Empty = same for all.
    senior_exemption_limit = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    super_senior_exemption_limit = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    # {"SEC_123": 150000, "SEC_124": 50000, "SEC_126_SELF": 25000, "SEC_126_SELF_SENIOR": 50000,
    #  "SEC_126_PARENTS": 25000, "SEC_126_PARENTS_SENIOR": 50000, "HOME_LOAN_INTEREST": 200000}
    deduction_limits = models.JSONField(default=default_limits, blank=True)
    allow_chapter_deductions = models.BooleanField(default=False)   # sections 123 / 124 / 126 / other
    allow_hra_exemption = models.BooleanField(default=False)
    allow_home_loan_interest = models.BooleanField(default=False)
    allow_professional_tax = models.BooleanField(default=False)
    notes = models.TextField(blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tax_rules"
        ordering = ["-tax_year", "regime"]
        constraints = [models.UniqueConstraint(fields=["tax_year", "regime"], name="uniq_tax_rule_year_regime")]

    def __str__(self):
        return f"{self.tax_year}-{(self.tax_year + 1) % 100:02d} {self.regime}"


class TaxSettings(models.Model):
    organization = models.OneToOneField("accounts.Organization", on_delete=models.CASCADE,
                                        related_name="tax_settings")
    # Empty dates = always open / no deadline.
    regime_window_start = models.DateField(null=True, blank=True)
    regime_window_end = models.DateField(null=True, blank=True)
    declaration_window_start = models.DateField(null=True, blank=True)
    declaration_window_end = models.DateField(null=True, blank=True)
    proof_window_start = models.DateField(null=True, blank=True)
    # After this date only approved proof amounts count for TDS.
    proof_window_end = models.DateField(null=True, blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tax_settings"


class TaxDeclaration(models.Model):
    STATUS_CHOICES = [("DRAFT", "Draft"), ("SUBMITTED", "Submitted")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                     related_name="tax_declarations")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="tax_declarations")
    tax_year = models.PositiveSmallIntegerField()
    regime = models.CharField(max_length=3, choices=REGIME_CHOICES, default="NEW")
    regime_chosen_at = models.DateTimeField(null=True, blank=True)
    # HR lock / unlock of the regime choice regardless of the window (null = follow the window).
    regime_locked = models.BooleanField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="DRAFT")
    submitted_at = models.DateTimeField(null=True, blank=True)

    # Rent (HRA exemption, old regime)
    metro_city = models.BooleanField(default=False)
    landlord_name = models.CharField(max_length=150, blank=True)
    landlord_pan = models.CharField(max_length=10, blank=True)

    # Previous employment in the same tax year
    prev_employer_name = models.CharField(max_length=200, blank=True)
    prev_taxable_salary = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO,
                                              validators=[MinValueValidator(0)])
    prev_tds = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO, validators=[MinValueValidator(0)])
    prev_professional_tax = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO,
                                                validators=[MinValueValidator(0)])
    prev_pf = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO, validators=[MinValueValidator(0)])

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tax_declarations"
        ordering = ["-tax_year", "employee_id"]
        constraints = [models.UniqueConstraint(fields=["employee", "tax_year"], name="uniq_tax_decl_emp_year")]
        indexes = [models.Index(fields=["organization", "tax_year", "status"], name="tax_decl_org_year_idx")]


class TaxDeclarationItem(models.Model):
    SECTION_CHOICES = [
        ("SEC_123", "Section 123 (old 80C): PF, PPF, ELSS, life insurance, tuition fees, home loan principal"),
        ("SEC_124", "Section 124 (old 80CCD(1B)): additional NPS contribution"),
        ("SEC_126_SELF", "Section 126 (old 80D): health insurance, self and family"),
        ("SEC_126_PARENTS", "Section 126 (old 80D): health insurance, parents"),
        ("HOME_LOAN_INTEREST", "Interest on home loan, self-occupied house (old 24(b))"),
        ("RENT", "Rent paid in the year (HRA exemption)"),
        ("OTHER", "Other deduction (education loan interest, donations, ...)"),
    ]
    PROOF_CHOICES = [("NOT_SUBMITTED", "Not submitted"), ("PENDING", "Proof under review"),
                     ("APPROVED", "Approved"), ("REJECTED", "Rejected")]

    declaration = models.ForeignKey(TaxDeclaration, on_delete=models.CASCADE, related_name="items")
    section = models.CharField(max_length=20, choices=SECTION_CHOICES)
    description = models.CharField(max_length=200, blank=True)
    declared_amount = models.DecimalField(max_digits=12, decimal_places=2, validators=[MinValueValidator(0)])
    # Section 126: the insured person (self / parent) is 60 or older.
    is_senior_citizen = models.BooleanField(default=False)

    proof_file = models.FileField(upload_to="tax/proofs/%Y/", max_length=500, null=True, blank=True)
    proof_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    proof_status = models.CharField(max_length=15, choices=PROOF_CHOICES, default="NOT_SUBMITTED", db_index=True)
    proof_submitted_at = models.DateTimeField(null=True, blank=True)
    approved_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tax_declaration_items"
        ordering = ["declaration_id", "id"]


class TdsChallan(models.Model):
    """
    Batch 58: TDS on salary deposited with the government (challan / ITNS 281), per month.
    Used by the quarterly return (Form 138, earlier 24Q): the deductee rows of a month are linked to that
    month's challan(s).
    """
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="tds_challans")
    tax_year = models.PositiveIntegerField(db_index=True)
    month = models.DateField(help_text="Any day of the salary month the tax was deducted in (stored as the 1st).")
    bsr_code = models.CharField(max_length=7)
    deposit_date = models.DateField()
    challan_serial = models.CharField(max_length=5)
    tax_amount = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    surcharge = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    cess = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    interest = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    fee = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    other = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    minor_head = models.CharField(max_length=3, default="200")
    is_book_entry = models.BooleanField(default=False)
    note = models.CharField(max_length=255, blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "tax_tds_challans"
        ordering = ["month", "deposit_date", "id"]
        indexes = [models.Index(fields=["organization", "tax_year", "month"])]

    def __str__(self):
        return f"{self.bsr_code}/{self.deposit_date}/{self.challan_serial}"

    @property
    def total(self):
        return (self.tax_amount + self.surcharge + self.cess + self.interest + self.fee + self.other)
