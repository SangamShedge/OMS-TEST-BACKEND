"""
Storage management (batch 48). Super admin only. One S3 bucket for every company.

  StoragePolicy         one row per deletable category: on/off + days (database backups: keep last N).
  StorageUsageSnapshot  result of a bucket scan: totals, per category, per company, orphan files.
  StorageCleanupLog     every delete run (auto, manual, orphans): who, what, how many, bytes freed.
"""
from django.conf import settings
from django.db import models


class StoragePolicy(models.Model):
    category = models.CharField(max_length=40, unique=True)
    enabled = models.BooleanField(default=False)
    retention_days = models.PositiveIntegerField(default=180)
    keep_last = models.PositiveIntegerField(null=True, blank=True)     # database backups only
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_run_files = models.PositiveIntegerField(default=0)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "storage_policies"
        ordering = ["id"]

    def __str__(self):
        return f"{self.category} ({'on' if self.enabled else 'off'})"


class StorageUsageSnapshot(models.Model):
    STATUS_CHOICES = [("RUNNING", "Running"), ("DONE", "Done"), ("FAILED", "Failed")]

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="RUNNING", db_index=True)
    total_bytes = models.BigIntegerField(default=0)
    total_files = models.PositiveIntegerField(default=0)
    by_category = models.JSONField(default=list, blank=True)        # [{category, label, deletable, bytes, files}]
    by_organization = models.JSONField(default=list, blank=True)    # [{organization_id, name, bytes, files}]
    orphan_files = models.PositiveIntegerField(default=0)
    orphan_bytes = models.BigIntegerField(default=0)
    orphan_by_folder = models.JSONField(default=list, blank=True)   # [{folder, files, bytes}]
    orphan_sample = models.JSONField(default=list, blank=True)      # up to 50 keys
    error = models.TextField(blank=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "storage_usage_snapshots"
        ordering = ["-started_at", "-id"]


class StorageCleanupLog(models.Model):
    RUN_CHOICES = [("AUTO", "Automatic (policy)"), ("MANUAL", "Clean now"), ("ORPHAN", "Orphan files")]
    STATUS_CHOICES = [("RUNNING", "Running"), ("DONE", "Done"), ("FAILED", "Failed")]

    run_type = models.CharField(max_length=10, choices=RUN_CHOICES, db_index=True)
    category = models.CharField(max_length=40, blank=True, db_index=True)
    organization = models.ForeignKey("accounts.Organization", on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="+")
    older_than_days = models.PositiveIntegerField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="RUNNING")
    files_deleted = models.PositiveIntegerField(default=0)
    bytes_freed = models.BigIntegerField(default=0)
    files_failed = models.PositiveIntegerField(default=0)
    error = models.TextField(blank=True)
    details = models.JSONField(default=dict, blank=True)
    started_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    started_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "storage_cleanup_logs"
        ordering = ["-started_at", "-id"]
