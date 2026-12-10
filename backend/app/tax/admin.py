from django.contrib import admin

from .models import TaxDeclaration, TaxDeclarationItem, TaxRule, TaxSettings


@admin.register(TaxRule)
class TaxRuleAdmin(admin.ModelAdmin):
    list_display = ("tax_year", "regime", "standard_deduction", "rebate_income_limit", "rebate_max", "cess_percentage")
    list_filter = ("tax_year", "regime")


@admin.register(TaxSettings)
class TaxSettingsAdmin(admin.ModelAdmin):
    list_display = ("organization", "regime_window_end", "declaration_window_end", "proof_window_end")


class ItemInline(admin.TabularInline):
    model = TaxDeclarationItem
    extra = 0


@admin.register(TaxDeclaration)
class TaxDeclarationAdmin(admin.ModelAdmin):
    list_display = ("employee", "tax_year", "regime", "status", "submitted_at")
    list_filter = ("tax_year", "regime", "status")
    inlines = [ItemInline]
