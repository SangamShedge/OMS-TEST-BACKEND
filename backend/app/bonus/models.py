"""
Bonus (batch 40).

  BonusPlan         ACCRUAL   (set aside every month from payroll, paid later, e.g. Rs 1,000 a month -> Diwali)
                    STATUTORY (Payment of Bonus Act: % of capped basic + DA over a financial year)
                    ONE_TIME  (performance / spot / joining bonus)
  BonusPlanMember   who is in a plan (accrual plans need members; statutory without members = everyone eligible)
  BonusLedger       accrual plans only: ACCRUAL (+, from finalised payroll), PAYOUT (-), FORFEIT (-), ADJUST (+/-)
  BonusPayout       one payout (e.g. "Diwali bonus 2026"), approved through the approval engine (module BONUS);
                    each line becomes a taxable payroll one-time earning (payroll.PayrollAdjustment, source BONUS)
"""
from django.conf import settings
from django.db import models


class BonusPlan(models.Model):
    TYPE_CHOICES = [("ACCRUAL", "Accrued (monthly set-aside)"), ("STATUTORY", "Statutory bonus"),
                    ("ONE_TIME", "One-time bonus")]
    ACCRUAL_MODES = [("FIXED", "Fixed amount a month"), ("PERCENT_BASIC", "% of earned basic + DA")]
    EXIT_RULES = [("PAY", "Pay the balance in the final settlement"), ("FORFEIT", "Forfeit the balance")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="bonus_plans")
    name = models.CharField(max_length=100)
    bonus_type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    description = models.TextField(blank=True, default="")
    # ACCRUAL
    accrual_mode = models.CharField(max_length=15, choices=ACCRUAL_MODES, default="FIXED")
    accrual_value = models.DecimalField(max_digits=12, decimal_places=2, default=0)   # Rs a month, or %
    prorate = models.BooleanField(default=True)            # by paid days in the month
    # STATUTORY
    rate_percent = models.DecimalField(max_digits=5, decimal_places=2, default=8.33)   # 8.33 - 20
    wage_ceiling = models.DecimalField(max_digits=12, decimal_places=2, default=21000)  # eligible if basic + DA <= this
    calculation_ceiling = models.DecimalField(max_digits=12, decimal_places=2, default=7000)  # bonus on at most this
    min_working_days = models.PositiveSmallIntegerField(default=30)
    # all
    payout_month = models.PositiveSmallIntegerField(null=True, blank=True)    # usual month, e.g. 10 / 11 (Diwali)
    on_exit = models.CharField(max_length=10, choices=EXIT_RULES, default="PAY")
    min_service_months = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "bonus_plans"
        ordering = ["bonus_type", "name"]

    def __str__(self):
        return self.name


class BonusPlanMember(models.Model):
    plan = models.ForeignKey(BonusPlan, on_delete=models.CASCADE, related_name="members")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="bonus_memberships")
    accrual_value = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)   # override
    joined_on = models.DateField()
    left_on = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "bonus_plan_members"
        constraints = [models.UniqueConstraint(fields=["plan", "employee"], name="unique_bonus_plan_member")]


class BonusPayout(models.Model):
    STATUS_CHOICES = [("PENDING", "Pending approval"), ("APPROVED", "Approved, in payroll"), ("PAID", "Paid"),
                      ("REJECTED", "Rejected"), ("CANCELLED", "Cancelled")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="bonus_payouts")
    plan = models.ForeignKey(BonusPlan, on_delete=models.PROTECT, related_name="payouts")
    number = models.CharField(max_length=20, null=True, blank=True, db_index=True)  # batch 51: unique per company      # BON-2026-00001
    title = models.CharField(max_length=150)
    due_on = models.DateField()                       # payroll month it is paid in
    financial_year = models.PositiveSmallIntegerField(null=True, blank=True)   # statutory: 2025 = Apr 2025 - Mar 2026
    basis = models.JSONField(default=dict, blank=True)        # how the amounts were worked out
    total = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    note = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "bonus_payouts"
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["organization", "number"], name="uniq_bonuspayout_number_org")]

    def __str__(self):
        return self.number or self.title


class BonusPayoutLine(models.Model):
    STATUS_CHOICES = [("PENDING", "Pending"), ("APPROVED", "In payroll"), ("PAID", "Paid"), ("CANCELLED", "Cancelled")]

    payout = models.ForeignKey(BonusPayout, on_delete=models.CASCADE, related_name="lines")
    employee = models.ForeignKey("employees.Employee", on_delete=models.PROTECT, related_name="bonus_payout_lines")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    details = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING")
    paid_via = models.CharField(max_length=10, blank=True, default="")          # PAYROLL / FNF
    paid_on = models.DateField(null=True, blank=True)
    adjustment = models.OneToOneField("payroll.PayrollAdjustment", on_delete=models.SET_NULL, null=True, blank=True,
                                      related_name="bonus_line")

    class Meta:
        db_table = "bonus_payout_lines"
        ordering = ["payout_id", "employee_id"]


class BonusLedger(models.Model):
    TYPE_CHOICES = [("ACCRUAL", "Accrued"), ("PAYOUT", "Paid out"), ("FORFEIT", "Forfeited"), ("ADJUST", "Adjustment")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="bonus_ledger")
    plan = models.ForeignKey(BonusPlan, on_delete=models.CASCADE, related_name="ledger")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="bonus_ledger")
    entry_type = models.CharField(max_length=10, choices=TYPE_CHOICES)
    amount = models.DecimalField(max_digits=12, decimal_places=2)          # signed: + adds to the balance
    entry_date = models.DateField()
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    payroll_run = models.ForeignKey("payroll.PayrollRun", on_delete=models.CASCADE, null=True, blank=True,
                                    related_name="bonus_accruals")
    payout_line = models.ForeignKey(BonusPayoutLine, on_delete=models.CASCADE, null=True, blank=True,
                                    related_name="ledger_entries")
    fnf_settlement_id = models.PositiveBigIntegerField(null=True, blank=True)
    note = models.CharField(max_length=255, blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "bonus_ledger"
        ordering = ["employee_id", "entry_date", "id"]
        indexes = [models.Index(fields=["plan", "employee"], name="bonus_ledger_plan_emp_idx")]
