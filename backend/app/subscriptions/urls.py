from django.urls import path

from .views import (
    SuMaintenanceEndAPIView, SuMaintenanceListAPIView, SuMaintenanceSaveAPIView, SystemStatusAPIView,  # batch 68
    # Plans and access
    MyAccessAPIView, MyPlanAPIView, PlanChangeRequestAPIView, PlanCompareAPIView, PlanHistoryAPIView,
    SuAssignPlanAPIView, SuCompanyDetailAPIView, SuCompanyListAPIView, SuDashboardAPIView, SuExtendTrialAPIView,
    SuModulesAPIView, SuOverrideAddAPIView, SuOverrideRemoveAPIView, SuPlanListAPIView, SuPlanSaveAPIView,
    SuPlanSetActiveAPIView, SuSetStatusAPIView, SuSettingsAPIView, SuNoPlanAssignAPIView, SuNoPlanListAPIView,
    # Storage
    StorageBreakdownAPIView, StorageHistoryAPIView, StorageLargestFilesAPIView, StorageSummaryAPIView,
    SuCompanyStorageAPIView, StorageRequestCleanupAPIView,
    # Billing
    BillingCancelAPIView, BillingCancelDowngradeAPIView, BillingCheckoutAPIView, BillingDetailsAPIView,
    BillingFailedAPIView, BillingInvoiceDetailAPIView, BillingInvoiceListAPIView, BillingInvoicePdfAPIView,
    BillingPayInvoiceAPIView, BillingPaymentListAPIView, BillingQuoteAPIView, BillingResumeAPIView,
    BillingVerifyAPIView, RazorpayWebhookAPIView, SuBillingProfileAPIView, SuInvoiceCreateAPIView,
    SuInvoiceDetailAPIView, SuInvoiceListAPIView, SuInvoicePdfAPIView, SuInvoiceRecordPaymentAPIView,
    SuInvoiceReminderAPIView, SuInvoiceVoidAPIView, SuPaymentRefundAPIView, SuRevenueAPIView,
    # Sign-up and legal
    LegalAcceptAPIView, PublicLegalAPIView, PublicPlansAPIView, SignupResendAPIView, SignupStartAPIView,
    SignupVerifyAPIView, SignupGoogleAPIView, SuLegalListAPIView, SuLegalReportAPIView, MyLegalAPIView, SuLegalPublishAPIView, SuSignupListAPIView,
    # Demo / trial requests (leads)
    LeadResendAPIView, LeadSubmitAPIView, LeadVerifyAPIView, SuLeadApproveAPIView, SuLeadDetailAPIView,
    SuLeadLinkAPIView, SuLeadListAPIView, SuLeadRejectAPIView, SuLeadUpdateAPIView,
    # Data privacy
    DataExportDeleteAPIView, DataExportDownloadAPIView, DataExportListAPIView, DataExportRequestAPIView,
    SuDataExportDeleteAPIView, SuDataExportDownloadAPIView,
    SuDataExportListAPIView, SuDataExportRequestAPIView, SuDeletionListAPIView, SuDeletionPreviewAPIView,
    SuDeletionRunAPIView,
)

# ---------------------------------------------------------------------------
# Plans, subscriptions, billing, sign-up and data privacy (batches 54-57). All POST except where noted.
# Who calls what:
#   #SU  super admin (platform)        #A  organization admin side
#   #E   employee self-service         #PUB public (no token)
#   perm: <code>  enforced permission code (organization owner always passes;
#                 others need an access role that has the code)
#   owner         the organization owner only
# Batch 58: regrouped by feature; no path changed.
# ---------------------------------------------------------------------------
urlpatterns = [
    # ---------------------------------------------------------------- Plans and access
    path("my-access/", MyAccessAPIView.as_view()),                           #E #A  modules on + read-only flag
    path("my-plan/", MyPlanAPIView.as_view()),                               #A  perm: settings.manage
    path("plans/compare/", PlanCompareAPIView.as_view()),                    #A  perm: settings.manage
    path("history/", PlanHistoryAPIView.as_view()),                          #A  perm: settings.manage
    path("request-change/", PlanChangeRequestAPIView.as_view()),             #A  perm: settings.manage {plan_id?, modules?, employee_limit?, note?}
    # super admin
    path("su/dashboard/", SuDashboardAPIView.as_view()),                     #SU counts by status / plan, trials ending, over limits
    path("su/settings/", SuSettingsAPIView.as_view()),                       #SU get / save default plan, trial, grace, reminders, signup_mode
    path("su/maintenance/list/", SuMaintenanceListAPIView.as_view()),        #SU batch 68 {state?}
    path("su/maintenance/save/", SuMaintenanceSaveAPIView.as_view()),        #SU batch 68 {notice_id?, title, message?, modules, apps?, organization_ids?, starts_at?, ends_at?, banner_hours_before?}
    path("su/maintenance/end/", SuMaintenanceEndAPIView.as_view()),          #SU batch 68 {notice_id}
    path("su/modules/", SuModulesAPIView.as_view()),                         #SU module catalogue
    path("su/plans/list/", SuPlanListAPIView.as_view()),                     #SU {include_inactive?}
    path("su/plans/save/", SuPlanSaveAPIView.as_view()),                     #SU create / update {plan_id?, code, name, modules, limits, prices}
    path("su/plans/set-active/", SuPlanSetActiveAPIView.as_view()),          #SU {plan_id, is_active}
    path("su/companies/list/", SuCompanyListAPIView.as_view()),              #SU {status?, plan_id?, search?, trial_ending_days?}
    path("su/company/detail/", SuCompanyDetailAPIView.as_view()),            #SU {organization_id} plan, overrides, history, storage
    path("su/company/assign-plan/", SuAssignPlanAPIView.as_view()),          #SU {organization_id, plan_id, status?, trial_days?, period_end?, reason?}
    path("su/company/extend-trial/", SuExtendTrialAPIView.as_view()),        #SU {organization_id, days | until, reason?}
    path("su/company/set-status/", SuSetStatusAPIView.as_view()),            #SU {organization_id, status (incl. UNPAID), period_end?, reason?}
    path("su/overrides/add/", SuOverrideAddAPIView.as_view()),               #SU {organization_id, kind, module?, value?, ends_on?, reason}
    path("su/overrides/remove/", SuOverrideRemoveAPIView.as_view()),         #SU {override_id, reason}
    path("su/no-plan/list/", SuNoPlanListAPIView.as_view()),                 #SU companies without a plan {search?, include_inactive?} (batch 59)
    path("su/no-plan/assign/", SuNoPlanAssignAPIView.as_view()),             #SU {organization_ids, plan_id, start TRIAL|ACTIVE|UNPAID, trial_days?, period_end?, reason?} (batch 59)

    # ---------------------------------------------------------------- Storage
    path("storage/summary/", StorageSummaryAPIView.as_view()),               #A  perm: settings.manage
    path("storage/breakdown/", StorageBreakdownAPIView.as_view()),           #A  perm: settings.manage
    path("storage/largest-files/", StorageLargestFilesAPIView.as_view()),    #A  perm: settings.manage {category?}
    path("storage/history/", StorageHistoryAPIView.as_view()),               #A  perm: settings.manage
    path("storage/request-cleanup/", StorageRequestCleanupAPIView.as_view()),  #A  perm: settings.manage  {} -> options | {types, older_than_days, note?} -> platform support ticket (batch 59)
    # super admin
    path("su/company/storage/", SuCompanyStorageAPIView.as_view()),          #SU {organization_id}

    # ---------------------------------------------------------------- Billing
    path("billing/details/", BillingDetailsAPIView.as_view()),               #A  perm: settings.manage  get / save invoice details (GSTIN ...)
    path("billing/quote/", BillingQuoteAPIView.as_view()),                   #A  perm: settings.manage  {plan_id} NEW | RENEW | UPGRADE | DOWNGRADE
    path("billing/checkout/", BillingCheckoutAPIView.as_view()),             #A  perm: settings.manage  {plan_id} -> invoice + Razorpay order
    path("billing/pay-invoice/", BillingPayInvoiceAPIView.as_view()),        #A  perm: settings.manage  {invoice_id} -> Razorpay order
    path("billing/verify/", BillingVerifyAPIView.as_view()),                 #A  perm: settings.manage  {razorpay_order_id, razorpay_payment_id, razorpay_signature}
    path("billing/failed/", BillingFailedAPIView.as_view()),                 #A  perm: settings.manage  {razorpay_order_id, reason?}
    path("billing/invoices/list/", BillingInvoiceListAPIView.as_view()),     #A  perm: settings.manage  {status?}
    path("billing/invoices/detail/", BillingInvoiceDetailAPIView.as_view()), #A  perm: settings.manage  {invoice_id}
    path("billing/invoices/pdf/", BillingInvoicePdfAPIView.as_view()),       #A  perm: settings.manage  {invoice_id} -> PDF
    path("billing/payments/list/", BillingPaymentListAPIView.as_view()),     #A  perm: settings.manage
    path("billing/downgrade/cancel/", BillingCancelDowngradeAPIView.as_view()),  #A  perm: settings.manage
    path("billing/cancel/", BillingCancelAPIView.as_view()),                 #A  owner {reason?} end at period end
    path("billing/resume/", BillingResumeAPIView.as_view()),                 #A  perm: settings.manage  undo cancel
    path("billing/webhook/", RazorpayWebhookAPIView.as_view()),              #PUB Razorpay webhook (signature checked)
    # super admin
    path("su/billing/profile/", SuBillingProfileAPIView.as_view()),          #SU seller details, GST, reminders, gateway status
    path("su/revenue/", SuRevenueAPIView.as_view()),                         #SU {from?, to?}
    path("su/invoices/list/", SuInvoiceListAPIView.as_view()),               #SU {organization_id?, status?, kind?, from?, to?, overdue?}
    path("su/invoices/detail/", SuInvoiceDetailAPIView.as_view()),           #SU {invoice_id}
    path("su/invoices/pdf/", SuInvoicePdfAPIView.as_view()),                 #SU {invoice_id}
    path("su/invoices/create/", SuInvoiceCreateAPIView.as_view()),           #SU {organization_id, lines | description + amount, due_on?, notes?}
    path("su/invoices/void/", SuInvoiceVoidAPIView.as_view()),               #SU {invoice_id, reason}
    path("su/invoices/record-payment/", SuInvoiceRecordPaymentAPIView.as_view()),  #SU {invoice_id, reference, paid_on?, note?}
    path("su/invoices/send-reminder/", SuInvoiceReminderAPIView.as_view()),  #SU {invoice_id}
    path("su/payments/refund/", SuPaymentRefundAPIView.as_view()),           #SU {payment_id, amount?, reason}

    # ---------------------------------------------------------------- Sign-up and legal
    path("public/plans/", PublicPlansAPIView.as_view()),                     #PUB pricing page + signup_mode, signup_open, request_open
    path("system-status/", SystemStatusAPIView.as_view()),                  #PUB batch 68 (token optional) {app?} maintenance now + upcoming
    path("public/legal/", PublicLegalAPIView.as_view()),                     #PUB {kind?} current Terms / Privacy
    path("signup/start/", SignupStartAPIView.as_view()),                     #PUB signup_mode OPEN {organization_name, first_name, last_name?, email, mobile, password, accept_terms}
    path("signup/resend/", SignupResendAPIView.as_view()),                   #PUB {signup_token}
    path("signup/verify/", SignupVerifyAPIView.as_view()),                   #PUB {signup_token, code} -> tokens
    path("signup/google/", SignupGoogleAPIView.as_view()),                   #PUB batch 61 {id_token, organization_name, mobile, first_name?, last_name?, accept_terms} -> tokens
    path("legal/accept/", LegalAcceptAPIView.as_view()),                     #A #E {kinds?}
    # super admin
    path("su/legal/list/", SuLegalListAPIView.as_view()),                    #SU {kind?}
    path("su/legal/publish/", SuLegalPublishAPIView.as_view()),              #SU {kind, version, title, content? | url?}
    path("su/legal/report/", SuLegalReportAPIView.as_view()),                #SU batch 62 {document_id? | kind?} acceptance per company
    path("legal/my/", MyLegalAPIView.as_view()),                             #E #A batch 62 documents I must accept (+ text, blocking)
    path("su/signups/list/", SuSignupListAPIView.as_view()),                 #SU {status?, search?}

    # ---------------------------------------------------------------- Demo / trial requests (signup_mode REQUEST)
    path("lead/submit/", LeadSubmitAPIView.as_view()),                       #PUB {company_name, contact_name, email, mobile, employee_count?, city?, preferred_time?, message?, source?}
    path("lead/verify/", LeadVerifyAPIView.as_view()),                       #PUB {request_token, code}
    path("lead/resend/", LeadResendAPIView.as_view()),                       #PUB {request_token}
    # super admin
    path("su/leads/list/", SuLeadListAPIView.as_view()),                     #SU {status?, search?, follow_up_due?, include_unverified?}
    path("su/leads/detail/", SuLeadDetailAPIView.as_view()),                 #SU {lead_id}
    path("su/leads/update/", SuLeadUpdateAPIView.as_view()),                 #SU {lead_id, status?, follow_up_on?, note?}
    path("su/leads/approve/", SuLeadApproveAPIView.as_view()),               #SU {lead_id, plan_id, trial_days?, period_end?, organization_name?}
    path("su/leads/reject/", SuLeadRejectAPIView.as_view()),                 #SU {lead_id, reason, send_email?}
    path("su/leads/link/", SuLeadLinkAPIView.as_view()),                     #SU {lead_id, organization_id}

    # ---------------------------------------------------------------- Data privacy (export, deletion)
    path("data-export/request/", DataExportRequestAPIView.as_view()),        #A  owner
    path("data-export/list/", DataExportListAPIView.as_view()),              #A  owner
    path("data-export/download/", DataExportDownloadAPIView.as_view()),      #A  owner {export_id} -> ZIP
    path("data-export/delete/", DataExportDeleteAPIView.as_view()),          #A  owner {export_id} delete the ZIP now (batch 59)
    # super admin
    path("su/data-export/request/", SuDataExportRequestAPIView.as_view()),   #SU {organization_id}
    path("su/data-export/list/", SuDataExportListAPIView.as_view()),         #SU {organization_id}
    path("su/data-export/download/", SuDataExportDownloadAPIView.as_view()), #SU {export_id}
    path("su/data-export/delete/", SuDataExportDeleteAPIView.as_view()),     #SU {export_id} (batch 59)
    path("su/deletion/list/", SuDeletionListAPIView.as_view()),              #SU closed companies + history
    path("su/deletion/preview/", SuDeletionPreviewAPIView.as_view()),        #SU {organization_id}
    path("su/deletion/run/", SuDeletionRunAPIView.as_view()),                #SU {organization_id, confirm_name, reason, before_retention?}
]
