from django.conf import settings
from django.db import models
from app.projects.models import Project
from app.vendors.models import Vendor


# =========================================================
# EXPENSE MODEL
# =========================================================
class Expense(models.Model):
    EXPENSE_TYPE_CHOICES = [
        ("food", "Food"),
        ("travel", "Travel"),
        ("utilities", "Utilities"),
        ("rent", "Rent"),
        ("software", "Software"),
        ("cloud", "Cloud"),
        ("equipment", "Equipment"),
        ("office", "Office"),
        ("maintenance", "Maintenance"),
        ("telephone", "Telephone"),
        ("marketing", "Marketing"),
        ("professional_services", "Professional Services"),
        ("other", "Other"),
    ]

    PAYMENT_STATUS_CHOICES = [
        ("paid", "Paid"),
        ("unpaid", "Unpaid")
    ]

    PAYMENT_METHOD_CHOICES = [
        ("cash", "Cash"),
        ("bank_transfer", "Bank Transfer"),
        ("upi", "UPI"),
        ("card", "Card"),
        ("cheque", "Cheque"),
        ("other", "Other"),
    ]

    expense_number = models.CharField(max_length=30, db_index=True)  # batch 51: unique per company
    title = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    expense_type = models.CharField(max_length=50, choices=EXPENSE_TYPE_CHOICES, db_index=True)
    amount = models.DecimalField(max_digits=15, decimal_places=2)
    expense_date = models.DateField()
    due_date = models.DateField(blank=True, null=True)

    vendor = models.ForeignKey(Vendor, on_delete=models.PROTECT, related_name="expenses", blank=True, null=True)
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="expenses", blank=True, null=True)

    payment_status = models.CharField(max_length=20, choices=PAYMENT_STATUS_CHOICES, default="unpaid", db_index=True)
    payment_date = models.DateField(blank=True, null=True)
    payment_method = models.CharField(max_length=30, choices=PAYMENT_METHOD_CHOICES, blank=True, null=True)
    reference_number = models.CharField(max_length=100, blank=True, null=True)
    notes = models.TextField(blank=True, null=True)

    is_active = models.BooleanField(default=True, db_index=True)

    organization = models.ForeignKey("accounts.Organization", on_delete=models.PROTECT, related_name="expenses", db_index=True, null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="expenses_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="expenses_updated")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "expenses"
        ordering = ["-expense_date", "-created_at"]
        constraints = [models.UniqueConstraint(fields=["organization", "expense_number"], name="uniq_expense_expense_numb_org")]

    def __str__(self):
        return f"{self.expense_number} - {self.title}"


# =========================================================
# EXPENSE DOCUMENT MODEL
# =========================================================
class ExpenseDocument(models.Model):
    expense = models.ForeignKey(Expense, on_delete=models.CASCADE, related_name="documents")
    title = models.CharField(max_length=200, blank=True, null=True)
    file = models.FileField(upload_to="expenses/documents/", null=True, blank=True)
    description = models.TextField(blank=True, null=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="expense_documents_uploaded")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "expense_documents"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.expense.expense_number} - {self.title or 'Document'}"


# =========================================================
# RECURRING EXPENSE MODEL
# =========================================================
class RecurringExpense(models.Model):
    EXPENSE_TYPE_CHOICES = [
        ("electricity", "Electricity"),
        ("rent", "Office Rent"),
        ("cloud", "Cloud / AWS"),
        ("internet", "Internet"),
        ("software", "Software Subscription"),
        ("telephone", "Telephone"),
        ("other", "Other"),
    ]

    FREQUENCY_CHOICES = [
        ("monthly", "Monthly"),
        ("bimonthly", "Every 2 months"),       # batch 62
        ("quarterly", "Quarterly"),
        ("half_yearly", "Half-yearly"),        # batch 62
        ("yearly", "Yearly")
    ]
    FREQUENCY_MONTHS = {"monthly": 1, "bimonthly": 2, "quarterly": 3, "half_yearly": 6, "yearly": 12}

    title = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    expense_type = models.CharField(max_length=50, choices=EXPENSE_TYPE_CHOICES, db_index=True)
    vendor = models.ForeignKey(Vendor, on_delete=models.PROTECT, related_name="recurring_expenses", blank=True, null=True)
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="recurring_expenses", blank=True, null=True)
    frequency = models.CharField(max_length=20, choices=FREQUENCY_CHOICES, default="monthly")
    start_date = models.DateField()
    end_date = models.DateField(blank=True, null=True)
    is_active = models.BooleanField(default=True, db_index=True)
    notes = models.TextField(blank=True, null=True)

    # Batch 62: automatic entries. A nightly job creates each period's entry (unpaid) remind_days_before days before
    # its due date: with default_amount filled in, or "amount needed" when amount_varies (bills like electricity).
    default_amount = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)
    amount_varies = models.BooleanField(default=False)
    due_day = models.PositiveSmallIntegerField(null=True, blank=True)        # 1-31 (month end when shorter); blank = start date's day
    remind_days_before = models.PositiveSmallIntegerField(default=3)
    auto_create_entries = models.BooleanField(default=True)
    auto_debit = models.BooleanField(default=False)                          # mark paid on the due date (fixed amount only)
    auto_debit_method = models.CharField(max_length=30, blank=True, default="bank_transfer")

    organization = models.ForeignKey("accounts.Organization", on_delete=models.PROTECT, related_name="recurring_expenses", db_index=True, null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="recurring_expenses_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="recurring_expenses_updated")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "recurring_expenses"
        ordering = ["-created_at"]

    def __str__(self):
        return self.title


# =========================================================
# RECURRING EXPENSE ENTRY MODEL
# =========================================================
class RecurringExpenseEntry(models.Model):
    PAYMENT_STATUS_CHOICES = [
        ("paid", "Paid"),
        ("unpaid", "Unpaid")
    ]

    PAYMENT_METHOD_CHOICES = [
        ("cash", "Cash"),
        ("bank_transfer", "Bank Transfer"),
        ("upi", "UPI"),
        ("card", "Card"),
        ("cheque", "Cheque"),
        ("other", "Other"),
    ]

    recurring_expense = models.ForeignKey(RecurringExpense, on_delete=models.CASCADE, related_name="entries")
    year = models.PositiveIntegerField()
    month = models.PositiveSmallIntegerField()
    amount = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)   # batch 62: blank = amount needed
    due_date = models.DateField(blank=True, null=True)
    auto_created = models.BooleanField(default=False)                       # batch 62: made by the nightly job
    due_notified_at = models.DateTimeField(null=True, blank=True)
    overdue_notified_at = models.DateTimeField(null=True, blank=True)

    payment_status = models.CharField(max_length=20, choices=PAYMENT_STATUS_CHOICES, default="unpaid", db_index=True)
    payment_date = models.DateField(blank=True, null=True)
    payment_method = models.CharField(max_length=30, choices=PAYMENT_METHOD_CHOICES, blank=True, null=True)
    reference_number = models.CharField(max_length=100, blank=True, null=True)
    notes = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True, db_index=True)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="recurring_expense_entries_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="recurring_expense_entries_updated")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "recurring_expense_entries"
        ordering = ["-year", "-month", "-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["recurring_expense", "year", "month"], name="unique_recurring_expense_month")
        ]

    def __str__(self):
        return f"{self.recurring_expense.title} - {self.month}/{self.year}"


# =========================================================
# RECURRING EXPENSE ENTRY DOCUMENT MODEL
# =========================================================
class RecurringExpenseEntryDocument(models.Model):
    recurring_expense_entry = models.ForeignKey(RecurringExpenseEntry, on_delete=models.CASCADE, related_name="documents")
    title = models.CharField(max_length=200, blank=True, null=True)
    file = models.FileField(upload_to="expenses/recurring_entries/documents/", null=True, blank=True)
    description = models.TextField(blank=True, null=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="recurring_expense_entry_documents_uploaded")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "recurring_expense_entry_documents"
        ordering = ["-created_at"]

    def __str__(self):
        re = self.recurring_expense_entry
        return f"{re.recurring_expense.title} - {re.month}/{re.year} - {self.title or 'Document'}"


# =========================================================
# EMPLOYEE REIMBURSEMENT MODEL
# =========================================================
class EmployeeReimbursement(models.Model):

    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("APPROVED", "Approved"),
        ("REJECTED", "Rejected"),
        ("PAID", "Paid"),
        ("CANCELLED", "Cancelled"),
    ]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.PROTECT, related_name="employee_reimbursements", db_index=True)
    employee = models.ForeignKey("employees.Employee", on_delete=models.PROTECT, related_name="employee_reimbursements")
    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="employee_reimbursements", blank=True, null=True)

    reimbursement_number = models.CharField(max_length=30, db_index=True)  # batch 51: unique per company

    title = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    expense_type = models.CharField(max_length=50, choices=Expense.EXPENSE_TYPE_CHOICES, db_index=True)
    amount = models.DecimalField(max_digits=15, decimal_places=2)
    expense_date = models.DateField()

    payee_upi_id = models.CharField(max_length=100, blank=True, null=True)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING", db_index=True)

    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="employee_reimbursements_reviewed")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(blank=True, null=True)
    rejection_reason = models.TextField(blank=True, null=True)

    payment_date = models.DateField(null=True, blank=True)
    payment_method = models.CharField(max_length=30, choices=Expense.PAYMENT_METHOD_CHOICES, null=True, blank=True)
    payment_reference = models.CharField(max_length=100, null=True, blank=True)
    paid_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="employee_reimbursements_paid")

    is_active = models.BooleanField(default=True, db_index=True)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="employee_reimbursements_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="employee_reimbursements_updated")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "employee_reimbursements"
        ordering = ["-expense_date", "-created_at"]
        indexes = [
            models.Index(fields=["organization", "status", "created_at"]),
            models.Index(fields=["employee", "status"]),
        ]
        constraints = [models.UniqueConstraint(fields=["organization", "reimbursement_number"], name="uniq_employeereimbu_reimbursemen_org")]

    def __str__(self):
        return f"{self.reimbursement_number} - {self.title}"


# =========================================================
# EMPLOYEE REIMBURSEMENT DOCUMENT MODEL
# =========================================================
class EmployeeReimbursementDocument(models.Model):
    reimbursement = models.ForeignKey(EmployeeReimbursement, on_delete=models.CASCADE, related_name="documents")
    title = models.CharField(max_length=200, blank=True, null=True)
    file = models.FileField(upload_to="expenses/reimbursements/documents/", null=True, blank=True)
    description = models.TextField(blank=True, null=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="reimbursement_documents_uploaded")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "employee_reimbursement_documents"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.reimbursement.reimbursement_number} - {self.title or 'Document'}"

