from django.contrib import admin

from .models import EmployeeLoan, LoanInstallment, LoanPolicy, LoanRepayment


@admin.register(LoanPolicy)
class LoanPolicyAdmin(admin.ModelAdmin):
    list_display = ("name", "organization", "loan_type", "max_amount", "max_installments", "interest_rate", "is_active")
    list_filter = ("loan_type", "is_active")


class InstallmentInline(admin.TabularInline):
    model = LoanInstallment
    extra = 0


@admin.register(EmployeeLoan)
class EmployeeLoanAdmin(admin.ModelAdmin):
    list_display = ("number", "employee", "loan_type", "amount", "outstanding", "status")
    list_filter = ("loan_type", "status")
    search_fields = ("number", "employee__employee_code")
    inlines = [InstallmentInline]


admin.site.register(LoanRepayment)
