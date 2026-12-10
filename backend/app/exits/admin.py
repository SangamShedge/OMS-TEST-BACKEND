from django.contrib import admin

from .models import ExitChecklistItem, ExitRequest, ExitSettings, FnFLine, FnFSettlement


class ChecklistInline(admin.TabularInline):
    model = ExitChecklistItem
    extra = 0


@admin.register(ExitRequest)
class ExitRequestAdmin(admin.ModelAdmin):
    list_display = ("employee", "exit_type", "status", "submitted_on", "last_working_day")
    list_filter = ("status", "exit_type")
    inlines = [ChecklistInline]


class LineInline(admin.TabularInline):
    model = FnFLine
    extra = 0


@admin.register(FnFSettlement)
class FnFSettlementAdmin(admin.ModelAdmin):
    list_display = ("employee", "status", "net_payable", "due_date", "paid_on")
    list_filter = ("status",)
    inlines = [LineInline]


admin.site.register(ExitSettings)
