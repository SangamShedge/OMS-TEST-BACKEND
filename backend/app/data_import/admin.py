from django.contrib import admin

from .models import ImportJob


@admin.register(ImportJob)
class ImportJobAdmin(admin.ModelAdmin):
    list_display = ("id", "organization", "kind", "status", "total_rows", "valid_rows", "done_rows", "failed_rows",
                    "created_at")
    list_filter = ("kind", "status")
    exclude = ("rows", "results")
