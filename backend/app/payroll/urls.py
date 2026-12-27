from django.urls import path

from .views import (
    MySalaryStatementAPIView, SalaryStatementAPIView, SalaryStatementBulkAPIView,  # batch 65
    ArrearCalculateAPIView, ArrearListAPIView, ArrearCancelAPIView,
    AdjustmentCreateAPIView, AdjustmentListAPIView, AdjustmentCancelAPIView,
    StatutoryEffectiveAPIView, PfEcrReportAPIView, EsiReportAPIView, PtReportAPIView, LwfReportAPIView,
    PayrollVarianceReportAPIView, PayrollJournalExportAPIView, PayrollAccountingSettingsAPIView,
    # Super Admin — Statutory Rate Configs
    StatutoryRateConfigListAPIView,
    StatutoryRateConfigCreateAPIView,
    StatutoryRateConfigUpdateAPIView,

    # Super Admin — Statutory Slabs
    StatutorySlabListAPIView,
    StatutorySlabCreateAPIView,
    StatutorySlabUpdateAPIView,

    # Org Admin — Settings
    PayrollSettingsAPIView,
    CompanyStatutorySettingsAPIView,

    # Org Admin — Salary Components
    SalaryComponentListAPIView,
    SalaryComponentCreateAPIView,
    SalaryComponentDetailAPIView,
    SalaryComponentUpdateAPIView,
    SalaryComponentDeactivateAPIView,
    PayrollRunReopenAPIView,
    PayrollPaymentVoidAPIView,

    # Org Admin — Salary Structures
    SalaryStructureListAPIView,
    SalaryStructureCreateAPIView,
    SalaryStructureDetailAPIView,
    SalaryStructureUpdateAPIView,
    SalaryStructureDeactivateAPIView,

    # Org Admin — Salary Assignments
    SalaryAssignmentListAPIView,
    SalaryAssignmentCreateAPIView,
    SalaryAssignmentUpdateAPIView,
    SalaryAssignmentBulkAssignAPIView,
    SalaryAssignmentBulkCloseAPIView,

    # Org Admin — Payroll Runs
    PayrollRunPreviewAPIView,
    PayrollRunCreateAPIView,
    PayrollRunListAPIView,
    PayrollRunDetailAPIView,
    PayrollRunGenerateAPIView,
    PayrollRunFinalizeAPIView,

    # Org Admin — Payroll Records
    PayrollRecordListAPIView,
    PayrollRecordUpdateDeductionsAPIView,

    # Org Admin — Payments
    PaymentRecordAPIView,
    PaymentBulkRecordForRunAPIView,
    PaymentListAPIView,

    # Org Admin — Payslip Download
    PayrollPayslipDownloadAPIView,

    PayrollCalculatorAPIView,

    # Employee
    MyPayslipListAPIView,
    MyPayslipDetailAPIView,
    MySalaryAssignmentAPIView,
    MyPayslipDownloadAPIView,
)


# ---------------------------------------------------------------------------
# Who calls what:
#   #SU  super admin (platform)        #A  organization admin side
#   #E   employee self-service         #PUB public (no token)   #DEV debug only
#   perm: <code>  enforced permission code (organization owner always passes;
#                 others need an access role that has the code)
# ---------------------------------------------------------------------------
urlpatterns = [
    # =========================================================
    # SUPER ADMIN — STATUTORY RATE CONFIGS
    # =========================================================
    path("statutory-rate-configs/list/", StatutoryRateConfigListAPIView.as_view()),        #SU
    path("statutory-rate-configs/create/", StatutoryRateConfigCreateAPIView.as_view()),    #SU
    path("statutory-rate-configs/update/", StatutoryRateConfigUpdateAPIView.as_view()),    #SU

    # =========================================================
    # SUPER ADMIN — STATUTORY SLABS
    # =========================================================
    path("statutory-slabs/list/", StatutorySlabListAPIView.as_view()),                     #SU
    path("statutory-slabs/create/", StatutorySlabCreateAPIView.as_view()),                 #SU
    path("statutory-slabs/update/", StatutorySlabUpdateAPIView.as_view()),                 #SU

    # =========================================================
    # ORG ADMIN — SETTINGS
    # =========================================================
    path("settings/", PayrollSettingsAPIView.as_view()),                                   #A  perm: settings.manage, payroll.generate (any)
    path("statutory/effective/", StatutoryEffectiveAPIView.as_view()),                    #A  perm: payroll.view_all, payroll.generate, payroll.finalize, settings.manage (any)  read-only rates in effect
    path("statutory/reports/pf-ecr/", PfEcrReportAPIView.as_view()),                      #A  perm: payroll.view_all, payroll.finalize (any)  {run_id, format json|xlsx|txt}
    path("statutory/reports/esi/", EsiReportAPIView.as_view()),                            #A  perm: payroll.view_all, payroll.finalize (any)  {run_id, format json|xlsx}
    path("statutory/reports/pt/", PtReportAPIView.as_view()),                              #A  perm: payroll.view_all, payroll.finalize (any)  {run_id, format json|xlsx}
    path("statutory/reports/lwf/", LwfReportAPIView.as_view()),                            #A  perm: payroll.view_all, payroll.finalize (any)  {run_id, format json|xlsx}
    # Batch 49
    path("reports/variance/", PayrollVarianceReportAPIView.as_view()),                    #A  perm: payroll.view_all, payroll.generate, payroll.finalize (any)  {run_id, compare_run_id?, threshold_percent?, only_changes?, format json|xlsx}
    path("accounting/journal/", PayrollJournalExportAPIView.as_view()),                   #A  perm: payroll.view_all, payroll.finalize (any)  {run_id, group_by?, format json|xlsx|csv|tally}
    path("accounting/settings/", PayrollAccountingSettingsAPIView.as_view()),             #A  perm: payroll.finalize, settings.manage (any)  ledger names
    path("statutory-settings/", CompanyStatutorySettingsAPIView.as_view()),                #A  perm: settings.manage, payroll.generate (any)

    # =========================================================
    # ORG ADMIN — SALARY COMPONENTS
    # =========================================================
    path("components/list/", SalaryComponentListAPIView.as_view()),                        #A  perm: salary.assign, payroll.generate (any)
    path("components/create/", SalaryComponentCreateAPIView.as_view()),                    #A  perm: salary.assign, payroll.generate (any)
    path("components/detail/", SalaryComponentDetailAPIView.as_view()),                    #A  perm: salary.assign, payroll.generate (any)  global too (read-only)
    path("components/update/", SalaryComponentUpdateAPIView.as_view()),                    #A  perm: salary.assign, payroll.generate (any)  own components only
    path("components/deactivate/", SalaryComponentDeactivateAPIView.as_view()),            #A  perm: salary.assign, payroll.generate (any)  own components only

    # =========================================================
    # ORG ADMIN — SALARY STRUCTURES
    # =========================================================
    path("structures/list/", SalaryStructureListAPIView.as_view()),                        #A  perm: salary.assign, payroll.generate (any)
    path("structures/create/", SalaryStructureCreateAPIView.as_view()),                    #A  perm: salary.assign, payroll.generate (any)
    path("structures/detail/", SalaryStructureDetailAPIView.as_view()),                    #A  perm: salary.assign, payroll.generate (any)
    path("structures/update/", SalaryStructureUpdateAPIView.as_view()),                    #A  perm: salary.assign, payroll.generate (any)
    path("structures/deactivate/", SalaryStructureDeactivateAPIView.as_view()),            #A  perm: salary.assign, payroll.generate (any)

    # =========================================================
    # ORG ADMIN — SALARY ASSIGNMENTS
    # =========================================================
    path("assignments/list/", SalaryAssignmentListAPIView.as_view()),                      #A  perm: salary.assign, payroll.view_all (any)
    path("assignments/create/", SalaryAssignmentCreateAPIView.as_view()),                  #A  perm: salary.assign  + annual_ctc / monthly_gross
    path("assignments/update/", SalaryAssignmentUpdateAPIView.as_view()),                  #A  perm: salary.assign  + annual_ctc / monthly_gross
    path("assignments/bulk-assign/", SalaryAssignmentBulkAssignAPIView.as_view()),         #A  perm: salary.assign  + annual_ctc / monthly_gross
    path("assignments/bulk-close/", SalaryAssignmentBulkCloseAPIView.as_view()),           #A  perm: salary.assign

    # =========================================================
    # ORG ADMIN — PAYROLL RUNS
    # =========================================================
    path("runs/preview/", PayrollRunPreviewAPIView.as_view()),                             #A  perm: payroll.generate
    path("runs/create/", PayrollRunCreateAPIView.as_view()),                               #A  perm: payroll.generate
    path("runs/list/", PayrollRunListAPIView.as_view()),                                   #A  perm: payroll.view_all, payroll.generate, payroll.finalize (any)
    path("runs/detail/", PayrollRunDetailAPIView.as_view()),                               #A  perm: payroll.view_all, payroll.generate, payroll.finalize (any)
    path("runs/generate/", PayrollRunGenerateAPIView.as_view()),                           #A  perm: payroll.generate
    path("runs/finalize/", PayrollRunFinalizeAPIView.as_view()),                           #A  perm: payroll.finalize
    path("runs/reopen/", PayrollRunReopenAPIView.as_view()),                               #A  perm: payroll.finalize  FINALIZED -> GENERATED, only with no payments

    # =========================================================
    # ORG ADMIN — PAYROLL RECORDS
    # =========================================================
    path("records/list/", PayrollRecordListAPIView.as_view()),                             #A  perm: payroll.view_all, payroll.generate, payroll.finalize (any)
    path("records/update-deductions/", PayrollRecordUpdateDeductionsAPIView.as_view()),    #A  perm: payroll.generate

    # =========================================================
    # ORG ADMIN — PAYMENTS
    # =========================================================
    path("payments/record/", PaymentRecordAPIView.as_view()),                              #A  perm: payroll.finalize
    path("payments/void/", PayrollPaymentVoidAPIView.as_view()),                           #A  perm: payroll.finalize  remove a wrong payment (reason required)
    path("payments/bulk-record/", PaymentBulkRecordForRunAPIView.as_view()),               #A  perm: payroll.finalize
    path("payments/list/", PaymentListAPIView.as_view()),                                  #A  perm: payroll.view_all, payroll.generate, payroll.finalize (any)

    # =========================================================
    # ORG ADMIN — PAYSLIP DOWNLOAD
    # =========================================================
    path("payslips/download/", PayrollPayslipDownloadAPIView.as_view()),                   #A  perm: payroll.view_all, payroll.generate, payroll.finalize (any)

    # =========================================================
    # ORG ADMIN — Payroll Calculator
    # =========================================================
    path("calculator/", PayrollCalculatorAPIView.as_view()),                               #A  perm: salary.assign, payroll.generate (any)  + monthly_gross / annual_ctc -> ctc_breakup

    # =========================================================
    # EMPLOYEE
    # =========================================================
    path("my/payslips/", MyPayslipListAPIView.as_view()),                                  #E  (batch 65: financial_year? filter)
    path("my/payslips/detail/", MyPayslipDetailAPIView.as_view()),                         #E
    path("my/salary/", MySalaryAssignmentAPIView.as_view()),                               #E
    path("my/payslips/download/", MyPayslipDownloadAPIView.as_view()),                     #E
    path("my/salary-statement/", MySalaryStatementAPIView.as_view()),                      #E  batch 65 {financial_year?, format json | pdf | zip}
    path("salary-statement/", SalaryStatementAPIView.as_view()),                           #A  batch 65 perm: payroll.view_all, payroll.generate, payroll.finalize (any) {employee_id, financial_year?, format}
    path("salary-statement/bulk/", SalaryStatementBulkAPIView.as_view()),                  #A  batch 65 perm: same {financial_year?, employee_ids? max 500} -> ZIP

    # Arrears (batch 29)
    path("arrears/calculate/", ArrearCalculateAPIView.as_view()),                          #A  perm: payroll.generate  {employee_id, from_date, dry_run}
    path("arrears/list/", ArrearListAPIView.as_view()),                                    #A  perm: payroll.view_all, payroll.generate, payroll.finalize (any)
    path("arrears/cancel/", ArrearCancelAPIView.as_view()),                                #A  perm: payroll.generate  PENDING only

    # One-time lines (batch 39): earnings / deductions for one employee in the next run
    path("adjustments/create/", AdjustmentCreateAPIView.as_view()),                        #A  perm: payroll.generate  {employee_id, adjustment_type, name, amount, due_on, is_taxable, code, note}
    path("adjustments/list/", AdjustmentListAPIView.as_view()),                            #A  perm: payroll.view_all, payroll.generate, payroll.finalize (any)
    path("adjustments/cancel/", AdjustmentCancelAPIView.as_view()),                        #A  perm: payroll.generate  pending MANUAL lines only
]
