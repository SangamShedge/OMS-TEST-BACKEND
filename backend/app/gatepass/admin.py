from django.contrib import admin

from .models import GatePass, GatePassHistory, GatePassSettings


@admin.register(GatePass)
class GatePassAdmin(admin.ModelAdmin):
    list_display = ("pass_number", "pass_date", "employee", "pass_type", "status", "organization")
    list_filter = ("status", "pass_type", "organization")
    search_fields = ("pass_number", "employee__employee_code", "employee__first_name")


admin.site.register(GatePassSettings)
admin.site.register(GatePassHistory)
