"""
Loans and salary advances (batch 39).

  LoanPolicy        what employees may ask for: ADVANCE (part of salary early, recovered in a few runs,
                    no interest) or LOAN (EMIs, optional interest), limits and eligibility
  EmployeeLoan      one request: PENDING -> APPROVED -> ACTIVE (disbursed) -> CLOSED
                    (or REJECTED / CANCELLED)
  LoanInstallment   the repayment schedule; each pending installment is a payroll one-time deduction
                    (payroll.PayrollAdjustment, source LOAN) recovered in that month's run
  LoanRepayment     money repaid outside payroll (prepayment, full & final settlement)
"""
from django.conf import settings
from django.db import models


class LoanPolicy(models.Model):
    TYPE_CHOICES = [("ADVANCE", "Salary advance"), ("LOAN", "Loan")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="loan_policies")
    name = models.CharField(max_length=100)
    loan_type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    description = models.TextField(blank=True, default="")
    max_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    max_salary_multiple = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)  # x monthly gross
    max_installments = models.PositiveSmallIntegerField(default=1)
    interest_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)   # % a year, reducing balance
    min_service_months = models.PositiveSmallIntegerField(default=0)
    max_active = models.PositiveSmallIntegerField(default=1)                           # open requests / loans per employee
    allow_employee_request = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "loan_policies"
        ordering = ["loan_type", "name"]

    def __str__(self):
        return f"{self.name} ({self.loan_type})"


class EmployeeLoan(models.Model):
    STATUS_CHOICES = [
        ("PENDING", "Pending approval"), ("APPROVED", "Approved, not paid out"), ("REJECTED", "Rejected"),
        ("CANCELLED", "Cancelled"), ("ACTIVE", "Paid out, being recovered"), ("CLOSED", "Closed"),
    ]
    CLOSED_REASONS = [("REPAID", "Repaid"), ("PREPAID", "Prepaid"), ("FNF", "Recovered in final settlement"),
                      ("WAIVED", "Waived")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="employee_loans")
    employee = models.ForeignKey("employees.Employee", on_delete=models.PROTECT, related_name="loans")
    policy = models.ForeignKey(LoanPolicy, on_delete=models.PROTECT, related_name="loans")
    loan_type = models.CharField(max_length=10, choices=LoanPolicy.TYPE_CHOICES)
    number = models.CharField(max_length=20, null=True, blank=True, db_index=True)  # batch 51: unique per company     # LN-2026-00001 / ADV-2026-00001
    amount_requested = models.DecimalField(max_digits=12, decimal_places=2)
    installments_requested = models.PositiveSmallIntegerField(default=1)
    amount = models.DecimalField(max_digits=12, decimal_places=2)                    # approved principal
    installments = models.PositiveSmallIntegerField(default=1)
    interest_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    emi = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    first_due_on = models.DateField(null=True, blank=True)                           # first recovery month
    reason = models.TextField(blank=True, default="")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True, default="")
    disbursed_on = models.DateField(null=True, blank=True)
    disbursement_mode = models.CharField(max_length=20, blank=True, default="")      # BANK_TRANSFER / UPI / CASH / CHEQUE / DIRECT
    disbursement_reference = models.CharField(max_length=100, blank=True, default="")
    disbursed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    outstanding = models.DecimalField(max_digits=12, decimal_places=2, default=0)    # principal still to recover
    closed_on = models.DateField(null=True, blank=True)
    closed_reason = models.CharField(max_length=10, choices=CLOSED_REASONS, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "employee_loans"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["organization", "status"], name="loan_org_status_idx"),
                   models.Index(fields=["employee", "status"], name="loan_emp_status_idx")]
        constraints = [models.UniqueConstraint(fields=["organization", "number"], name="uniq_employeeloan_number_org")]

    def __str__(self):
        return self.number or f"Loan {self.pk}"


class LoanInstallment(models.Model):
    STATUS_CHOICES = [("PENDING", "Pending"), ("PAID", "Recovered"), ("SKIPPED", "Skipped"), ("CANCELLED", "Cancelled")]

    loan = models.ForeignKey(EmployeeLoan, on_delete=models.CASCADE, related_name="schedule")
    sequence = models.PositiveSmallIntegerField()
    due_on = models.DateField()
    principal = models.DecimalField(max_digits=12, decimal_places=2)
    interest = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING")
    paid_via = models.CharField(max_length=10, blank=True, default="")            # PAYROLL / FNF
    paid_on = models.DateField(null=True, blank=True)
    adjustment = models.OneToOneField("payroll.PayrollAdjustment", on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name="loan_installment")
    note = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        db_table = "loan_installments"
        ordering = ["loan_id", "sequence"]


class LoanRepayment(models.Model):
    KIND_CHOICES = [("PREPAYMENT", "Prepayment"), ("FNF", "Full & final settlement")]

    loan = models.ForeignKey(EmployeeLoan, on_delete=models.CASCADE, related_name="repayments")
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    paid_on = models.DateField()
    mode = models.CharField(max_length=20, blank=True, default="")
    reference = models.CharField(max_length=100, blank=True, default="")
    note = models.CharField(max_length=255, blank=True, default="")
    is_reversed = models.BooleanField(default=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "loan_repayments"
        ordering = ["loan_id", "paid_on", "id"]
