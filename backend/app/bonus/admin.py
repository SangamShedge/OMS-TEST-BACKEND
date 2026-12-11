from django.contrib import admin

from .models import BonusLedger, BonusPayout, BonusPayoutLine, BonusPlan, BonusPlanMember


@admin.register(BonusPlan)
class BonusPlanAdmin(admin.ModelAdmin):
    list_display = ("name", "organization", "bonus_type", "accrual_value", "rate_percent", "is_active")
    list_filter = ("bonus_type", "is_active")


class LineInline(admin.TabularInline):
    model = BonusPayoutLine
    extra = 0


@admin.register(BonusPayout)
class BonusPayoutAdmin(admin.ModelAdmin):
    list_display = ("number", "title", "plan", "due_on", "total", "status")
    list_filter = ("status",)
    inlines = [LineInline]


admin.site.register(BonusPlanMember)
admin.site.register(BonusLedger)
