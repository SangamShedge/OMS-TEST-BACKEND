"""
My Work Diary (batch 26): employees log the work they did (time, description,
files, optional location, optional project / task); a manager or the project
head verifies it.

    DRAFT --submit--> SUBMITTED --approve--> APPROVED (verified, locked)
    SUBMITTED --return--> RETURNED --edit + submit--> SUBMITTED
    SUBMITTED --withdraw--> DRAFT
"""
from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models


class WorkLogSettings(models.Model):
    organization = models.OneToOneField(
        "accounts.Organization", on_delete=models.CASCADE, related_name="worklog_settings",
    )
    # Days in the past an entry may be dated (0 = today only).
    backdate_days = models.PositiveSmallIntegerField(default=7, validators=[MaxValueValidator(90)])
    max_attachments = models.PositiveSmallIntegerField(default=5, validators=[MinValueValidator(0), MaxValueValidator(10)])
    max_file_mb = models.PositiveSmallIntegerField(default=10, validators=[MinValueValidator(1), MaxValueValidator(25)])
    # Entries on weekly offs / holidays / ABSENT days: allowed (flagged) or refused.
    allow_off_day_entries = models.BooleanField(default=True)
    # The head of an entry's project may verify it too (besides worklog.approve).
    project_head_can_approve = models.BooleanField(default=True)

    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "worklog_settings"

    def __str__(self):
        return f"Work diary settings ({self.organization_id})"


class WorkCategory(models.Model):
    """The organization's work catalog (Development, Site visit, Meeting ...)."""
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                     related_name="work_categories")
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=30)
    description = models.TextField(blank=True)
    requires_attachment = models.BooleanField(default=False)
    requires_location = models.BooleanField(default=False)
    requires_project = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True, db_index=True)

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "worklog_categories"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "name"], name="unique_work_category_name_per_org"),
            models.UniqueConstraint(fields=["organization", "code"], name="unique_work_category_code_per_org"),
        ]

    def __str__(self):
        return self.name


class WorkEntry(models.Model):
    STATUS_CHOICES = [
        ("DRAFT", "Draft"),
        ("SUBMITTED", "Submitted"),
        ("APPROVED", "Verified"),
        ("RETURNED", "Returned"),
    ]
    EDITABLE_STATUSES = ("DRAFT", "RETURNED")

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="work_entries")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="work_entries")
    work_date = models.DateField()
    category = models.ForeignKey(WorkCategory, on_delete=models.PROTECT, null=True, blank=True,
                                 related_name="entries")
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)

    # end_time <= start_time means the work ran past midnight.
    start_time = models.TimeField()
    end_time = models.TimeField()
    duration_minutes = models.PositiveIntegerField(default=0)

    project = models.ForeignKey("projects.Project", on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="work_entries")
    task = models.ForeignKey("projects.Task", on_delete=models.SET_NULL, null=True, blank=True,
                             related_name="work_entries")

    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    location_address = models.CharField(max_length=255, blank=True)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="DRAFT", db_index=True)

    # Snapshot taken on every save / submit: what the day was for this employee.
    day_type = models.CharField(max_length=20, blank=True)          # WORKING_DAY / WEEKLY_OFF / HOLIDAY / NO_SHIFT_ASSIGNED
    attendance_status = models.CharField(max_length=20, blank=True)  # record status that day, "" = none
    on_leave = models.BooleanField(default=False)

    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="work_entries_reviewed")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_comment = models.TextField(blank=True)
    reviewer_role = models.CharField(max_length=20, blank=True)     # APPROVER / PROJECT_HEAD

    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "worklog_entries"
        ordering = ["-work_date", "start_time", "id"]
        indexes = [
            models.Index(fields=["organization", "employee", "work_date"], name="worklog_org_emp_date_idx"),
            models.Index(fields=["organization", "status", "work_date"], name="worklog_org_status_date_idx"),
            models.Index(fields=["project", "status"], name="worklog_project_status_idx"),
        ]

    def __str__(self):
        return f"{self.work_date} {self.employee_id}: {self.title} ({self.status})"

    @property
    def off_day(self):
        return self.day_type in ("WEEKLY_OFF", "HOLIDAY") or self.attendance_status == "ABSENT"


class WorkEntryAttachment(models.Model):
    entry = models.ForeignKey(WorkEntry, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(upload_to="worklog/attachments/", max_length=500)
    original_name = models.CharField(max_length=255)
    size_bytes = models.PositiveIntegerField(default=0)
    content_type = models.CharField(max_length=100, blank=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "worklog_attachments"
        ordering = ["id"]


class WorkEntryHistory(models.Model):
    entry = models.ForeignKey(WorkEntry, on_delete=models.CASCADE, related_name="history")
    action = models.CharField(max_length=20)       # CREATED UPDATED SUBMITTED WITHDRAWN APPROVED RETURNED
    from_status = models.CharField(max_length=20, blank=True)
    to_status = models.CharField(max_length=20, blank=True)
    comment = models.TextField(blank=True)
    by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                           related_name="+")
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "worklog_entry_history"
        ordering = ["at", "id"]
