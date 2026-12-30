"""
Data import (batch 51). One ImportJob per uploaded file: preview (checked, nothing saved) -> confirm -> run in
the background row by row (a failed row saves nothing; other rows go on) -> results.
"""
from django.conf import settings
from django.db import models


class ImportJob(models.Model):
    KIND_CHOICES = [("EMPLOYEES", "Employees"), ("LEAVE_BALANCES", "Opening leave balances"),
                    ("SALARY", "Salary assignments"), ("ATTENDANCE", "Attendance (device / register)"),
                    ("EXPENSES", "Company expenses")]                                       # batch 66
    STATUS_CHOICES = [("PREVIEW", "Checked, waiting for confirm"), ("QUEUED", "Queued"), ("RUNNING", "Running"),
                      ("DONE", "Done"), ("FAILED", "Failed"), ("CANCELLED", "Cancelled"),
                      ("UNDONE", "Undone")]                                                  # batch 63

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="import_jobs")
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, db_index=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PREVIEW", db_index=True)
    file_name = models.CharField(max_length=255, blank=True)
    options = models.JSONField(default=dict, blank=True)          # {"create_logins": true}
    rows = models.JSONField(default=list, blank=True)             # [{row, data, errors: {column: [..]}}]
    total_rows = models.PositiveIntegerField(default=0)
    valid_rows = models.PositiveIntegerField(default=0)
    error_rows = models.PositiveIntegerField(default=0)
    results = models.JSONField(default=list, blank=True)          # [{row, status DONE|FAILED|SKIPPED, ref, message}]
    done_rows = models.PositiveIntegerField(default=0)
    failed_rows = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "import_jobs"
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["organization", "kind", "created_at"])]
