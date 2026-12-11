from django.contrib import admin

from .models import ActivityLog


@admin.register(ActivityLog)
class ActivityLogAdmin(admin.ModelAdmin):
    """Read-only (batch 41)."""
    list_display = ("created_at", "organization", "user", "action", "module", "object_type", "object_id")
    list_filter = ("action", "module")
    search_fields = ("description", "object_id", "user__username")
    readonly_fields = [f.name for f in ActivityLog._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
