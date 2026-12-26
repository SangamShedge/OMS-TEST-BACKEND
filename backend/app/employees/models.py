from django.conf import settings
from django.db import models

from common.document_types import DOCUMENT_TYPE_CHOICES
from common.fields import EncryptedCharField  # batch 57

# =========================================================
# DEPARTMENT  (per organization)
# =========================================================
class Department(models.Model):
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="departments")
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=30, blank=True, null=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="departments_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="departments_updated")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "departments"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "name"], name="unique_department_name_per_org"),
        ]

    def __str__(self):
        return self.name


# =========================================================
# DESIGNATION  (per organization)
# =========================================================
class Designation(models.Model):
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="designations")
    name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="designations_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="designations_updated")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "designations"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "name"], name="unique_designation_name_per_org"),
        ]

    def __str__(self):
        return self.name


# =========================================================
# EMPLOYEE MODEL
# =========================================================
class Employee(models.Model):

    # Employment status
    STATUS_CHOICES = [
        ("ACTIVE", "Active"),
        ("INACTIVE", "Inactive"),
        ("ON_LEAVE", "On Leave"),
        ("RESIGNED", "Resigned"),
        ("TERMINATED", "Terminated"),
    ]

    # Gender
    GENDER_CHOICES = [
        ("MALE", "Male"),
        ("FEMALE", "Female"),
        ("OTHER", "Other"),
    ]

    employee_code = models.CharField(max_length=20, unique=True, db_index=True)
    # Batch 51: the company's own earlier staff number (e.g. ST-045), optional, unique per company (checked in
    # code), searchable; never used for login / payroll.
    old_staff_number = models.CharField(max_length=30, blank=True, default="", db_index=True)

    # ---- Personal Information ----
    first_name = models.CharField(max_length=100)
    middle_name = models.CharField(max_length=100, blank=True, null=True)
    last_name = models.CharField(max_length=100)
    date_of_birth = models.DateField(blank=True, null=True)
    gender = models.CharField(max_length=20, choices=GENDER_CHOICES, blank=True, null=True)

    # ---- Contact ----
    mobile = models.CharField(max_length=20, blank=True, null=True)
    alternate_mobile = models.CharField(max_length=20, blank=True, null=True)
    personal_email = models.EmailField(blank=True, null=True)
    # Batch 62: company email; the login can use it instead of the personal email (e.g. the personal email
    # already belongs to another login on the platform).
    work_email = models.EmailField(blank=True, null=True)
    LOGIN_EMAIL_CHOICES = [("PERSONAL", "Personal email"), ("WORK", "Work email")]
    login_email_source = models.CharField(max_length=8, choices=LOGIN_EMAIL_CHOICES, default="PERSONAL")
    # Batch 63: the person's number in the attendance device (fingerprint / face / card); unique per company.
    biometric_id = models.CharField(max_length=30, blank=True, null=True, db_index=True)

    # ---- Address ----
    address = models.TextField(blank=True, null=True)
    state = models.CharField(max_length=100, blank=True, null=True)
    district = models.CharField(max_length=100, blank=True, null=True)
    taluka = models.CharField(max_length=100, blank=True, null=True)
    pincode = models.CharField(max_length=10, blank=True, null=True)

    # ---- Employment ----
    designation = models.CharField(max_length=100, blank=True, null=True)
    department = models.CharField(max_length=100, blank=True, null=True)
    joining_date = models.DateField(blank=True, null=True)
    employment_status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="ACTIVE", db_index=True)
    # Batch 46: kind of engagement; interns / contract staff / consultants have an end date.
    EMPLOYMENT_TYPE_CHOICES = [
        ("FULL_TIME", "Full time"),
        ("PART_TIME", "Part time"),
        ("CONTRACT", "Contract"),
        ("INTERN", "Intern"),
        ("CONSULTANT", "Consultant"),
    ]
    employment_type = models.CharField(max_length=20, choices=EMPLOYMENT_TYPE_CHOICES, default="FULL_TIME",
                                       db_index=True)
    employment_end_date = models.DateField(blank=True, null=True)        # internship / contract end
    end_reminder_sent_for = models.DateField(blank=True, null=True)      # end date last reminded about
    resignation_date = models.DateField(blank=True, null=True)

    # ---- Probation (batch 29) ----
    CONFIRMATION_CHOICES = [
        ("NOT_APPLICABLE", "Not applicable"),
        ("ON_PROBATION", "On probation"),
        ("CONFIRMED", "Confirmed"),
    ]
    confirmation_status = models.CharField(max_length=20, choices=CONFIRMATION_CHOICES, default="NOT_APPLICABLE")
    probation_end_date = models.DateField(blank=True, null=True)
    confirmed_on = models.DateField(blank=True, null=True)
    probation_reminder_sent_for = models.DateField(blank=True, null=True)

    # ---- Emergency Contact ----
    emergency_contact_name = models.CharField(max_length=150, blank=True, null=True)
    emergency_contact_number = models.CharField(max_length=20, blank=True, null=True)
    emergency_contact_relation = models.CharField(max_length=50, blank=True, null=True)

    # ---- Profile Photo ----
    profile_photo = models.FileField(upload_to="employees/profile/", blank=True, null=True)
    # Batch 45: set when the employee uploaded their own (first) photo; cleared when HR allows it again.
    photo_self_set_at = models.DateTimeField(blank=True, null=True)

    # ---- Payroll/Statutory (used by payroll app) ----
    pf_uan = models.CharField(max_length=12, blank=True, null=True)
    # Voluntary PF: extra employee PF % (on the PF wage), used only when the
    # organization's PF contribution type is VPF. 0 = no VPF.
    vpf_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    esi_ip_number = models.CharField(max_length=17, blank=True, null=True)
    pan_number = EncryptedCharField(max_length=10, storage_length=255, blank=True, null=True)   # batch 57: encrypted

    work_state = models.ForeignKey("location_master.StateMaster", on_delete=models.SET_NULL, null=True, blank=True, related_name="employees_working_here")

    # Remote / work from home: punches are accepted from any location
    # (the GPS position is still recorded when the device sends it).
    attendance_location_exempt = models.BooleanField(default=False)

    tax_regime = models.CharField(max_length=10, choices=[("OLD", "Old Regime"), ("NEW", "New Regime")], default="NEW", blank=True, null=True)

    bank_account_number = EncryptedCharField(max_length=30, storage_length=255, blank=True, null=True)  # batch 57: encrypted
    bank_ifsc = models.CharField(max_length=11, blank=True, null=True)
    bank_name = models.CharField(max_length=100, blank=True, null=True)
    bank_branch = models.CharField(max_length=100, blank=True, null=True)
    upi_id = models.CharField(max_length=100, blank=True, null=True)

    # ---- User ----
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="employee_profile")

    # ---- Organization ----
    organization = models.ForeignKey("accounts.Organization", on_delete=models.PROTECT, related_name="employees", db_index=True, null=True, blank=True)

    # ---- Organization structure (batch 1) ----
    # Text fields `department` / `designation` above are kept and filled
    # from these masters, so existing API clients keep working.
    branch = models.ForeignKey("accounts.Branch", on_delete=models.SET_NULL, null=True, blank=True, related_name="employees")
    department_ref = models.ForeignKey("employees.Department", on_delete=models.SET_NULL, null=True, blank=True, related_name="employees")
    designation_ref = models.ForeignKey("employees.Designation", on_delete=models.SET_NULL, null=True, blank=True, related_name="employees")
    access_role = models.ForeignKey("accounts.AccessRole", on_delete=models.SET_NULL, null=True, blank=True, related_name="employees")
    reports_to = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, blank=True, related_name="direct_reports")

    # ---- Audit ----
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="employees_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="employees_updated")

    # ---- Timestamps ----
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # ---- Soft delete ----
    is_active = models.BooleanField(default=True, db_index=True)

    class Meta:
        db_table = "employees"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.employee_code} - {self.first_name} {self.last_name}"


# =========================================================
# EMPLOYEE DOCUMENT MODEL
# =========================================================
class EmployeeDocument(models.Model):
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="documents")
    title = models.CharField(max_length=200, blank=True, null=True)
    file = models.FileField(upload_to="employees/documents/", null=True, blank=True)
    description = models.TextField(blank=True, null=True)
    # Batch 45: same types as applicant documents; optional expiry and employee acknowledgement.
    document_type = models.CharField(max_length=20, choices=DOCUMENT_TYPE_CHOICES, default="OTHER")
    expiry_date = models.DateField(null=True, blank=True)
    expiry_reminder_sent_for = models.DateField(null=True, blank=True)   # the expiry_date last reminded about
    requires_acknowledgement = models.BooleanField(default=False)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True, 
        related_name="employee_documents_uploaded"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "employee_documents"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.employee.employee_code} - {self.title or 'Document'}"

class ProbationEvent(models.Model):
    """Batch 29: history of probation start / extension / confirmation."""
    ACTION_CHOICES = [("STARTED", "Started"), ("EXTENDED", "Extended"), ("CONFIRMED", "Confirmed")]

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="probation_events")
    action = models.CharField(max_length=10, choices=ACTION_CHOICES)
    old_end_date = models.DateField(null=True, blank=True)
    new_end_date = models.DateField(null=True, blank=True)
    note = models.TextField(blank=True)
    by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "employee_probation_events"
        ordering = ["at", "id"]


class ProfileChangeRequest(models.Model):
    """
    Batch 45: an employee asks HR to correct their own details (name, contact, address, bank, IDs ...).
    changes = {field: {"old": ..., "new": ...}}. Approved through the approval engine (module PROFILE_CHANGE);
    the new values are applied on final approval. Kept as the history of profile corrections.
    """
    STATUS_CHOICES = [("PENDING", "Pending"), ("APPROVED", "Approved"), ("REJECTED", "Rejected"),
                      ("CANCELLED", "Cancelled")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                     related_name="profile_change_requests")
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="change_requests")
    changes = models.JSONField(default=dict)
    reason = models.TextField(blank=True)
    proof = models.FileField(upload_to="employees/change_proofs/", null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "employee_profile_change_requests"
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["organization", "status"], name="profchange_org_status_idx")]

    def __str__(self):
        return f"Profile change {self.employee_id} ({self.status})"


class EmploymentEvent(models.Model):
    """
    Batch 46: history of an employee's job — joined, promotion, transfer, designation / department / branch /
    manager change, employment type change (e.g. intern -> full time), confirmation.
    changes = {field: {"old": label, "new": label}}.
    """
    EVENT_CHOICES = [
        ("JOINED", "Joined"),
        ("PROMOTION", "Promotion"),
        ("TRANSFER", "Transfer"),
        ("ROLE_CHANGE", "Designation / department change"),
        ("MANAGER_CHANGE", "Reporting manager change"),
        ("TYPE_CHANGE", "Employment type change"),
        ("CONVERSION", "Intern / contract converted"),
        ("OTHER", "Other"),
    ]
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                     related_name="employment_events")
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="employment_events")
    event_type = models.CharField(max_length=20, choices=EVENT_CHOICES, db_index=True)
    effective_date = models.DateField()
    changes = models.JSONField(default=dict, blank=True)
    note = models.TextField(blank=True)
    letter = models.FileField(upload_to="employees/letters/", null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "employee_employment_events"
        ordering = ["-effective_date", "-id"]
        indexes = [models.Index(fields=["organization", "employee"], name="empevent_org_emp_idx")]

    def __str__(self):
        return f"{self.employee_id} {self.event_type} {self.effective_date}"
