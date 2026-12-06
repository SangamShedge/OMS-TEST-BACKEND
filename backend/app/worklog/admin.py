from django.contrib import admin

from .models import WorkCategory, WorkEntry, WorkEntryAttachment, WorkEntryHistory, WorkLogSettings


@admin.register(WorkEntry)
class WorkEntryAdmin(admin.ModelAdmin):
    list_display = ("id", "work_date", "employee", "title", "duration_minutes", "status", "organization")
    list_filter = ("status", "organization")
    search_fields = ("title", "employee__employee_code", "employee__first_name")


admin.site.register(WorkCategory)
admin.site.register(WorkLogSettings)
admin.site.register(WorkEntryAttachment)
admin.site.register(WorkEntryHistory)
