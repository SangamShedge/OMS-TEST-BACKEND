from django.contrib import admin

from .models import StorageCleanupLog, StoragePolicy, StorageUsageSnapshot


@admin.register(StoragePolicy)
class StoragePolicyAdmin(admin.ModelAdmin):
    list_display = ("category", "enabled", "retention_days", "keep_last", "last_run_at", "last_run_files")


@admin.register(StorageUsageSnapshot)
class StorageUsageSnapshotAdmin(admin.ModelAdmin):
    list_display = ("id", "status", "total_files", "total_bytes", "orphan_files", "started_at", "finished_at")


@admin.register(StorageCleanupLog)
class StorageCleanupLogAdmin(admin.ModelAdmin):
    list_display = ("id", "run_type", "category", "organization", "status", "files_deleted", "bytes_freed",
                    "started_at")
    list_filter = ("run_type", "status", "category")
