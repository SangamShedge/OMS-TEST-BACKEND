from django.urls import path

from .views import (
    MyAccessAPIView, MyPlanAPIView, PlanChangeRequestAPIView, PlanCompareAPIView, PlanHistoryAPIView,
    StorageBreakdownAPIView, StorageHistoryAPIView, StorageLargestFilesAPIView, StorageSummaryAPIView,
    SuAssignPlanAPIView, SuCompanyDetailAPIView, SuCompanyListAPIView, SuCompanyStorageAPIView, SuDashboardAPIView,
    SuExtendTrialAPIView, SuModulesAPIView, SuOverrideAddAPIView, SuOverrideRemoveAPIView, SuPlanListAPIView,
    SuPlanSaveAPIView, SuPlanSetActiveAPIView, SuSetStatusAPIView, SuSettingsAPIView,
)

# Batch 54: plans and subscriptions. All POST.
urlpatterns = [
    # Super admin
    path("su/modules/", SuModulesAPIView.as_view()),                    #SU module catalogue
    path("su/plans/list/", SuPlanListAPIView.as_view()),                #SU {include_inactive?}
    path("su/plans/save/", SuPlanSaveAPIView.as_view()),                #SU create / update {plan_id?, code, name, modules, limits, prices}
    path("su/plans/set-active/", SuPlanSetActiveAPIView.as_view()),     #SU {plan_id, is_active}
    path("su/settings/", SuSettingsAPIView.as_view()),                  #SU get / save default plan, trial, grace, reminder days
    path("su/dashboard/", SuDashboardAPIView.as_view()),                #SU counts by status / plan, trials ending, over limits
    path("su/companies/list/", SuCompanyListAPIView.as_view()),         #SU {status?, plan_id?, search?, trial_ending_days?}
    path("su/company/detail/", SuCompanyDetailAPIView.as_view()),       #SU {organization_id} plan, overrides, history, storage
    path("su/company/assign-plan/", SuAssignPlanAPIView.as_view()),     #SU {organization_id, plan_id, status?, trial_days?, period_end?, reason?}
    path("su/company/extend-trial/", SuExtendTrialAPIView.as_view()),   #SU {organization_id, days | until, reason?}
    path("su/company/set-status/", SuSetStatusAPIView.as_view()),       #SU {organization_id, status, period_end?, reason?}
    path("su/company/storage/", SuCompanyStorageAPIView.as_view()),     #SU {organization_id}
    path("su/overrides/add/", SuOverrideAddAPIView.as_view()),          #SU {organization_id, kind, module?, value?, ends_on?, reason}
    path("su/overrides/remove/", SuOverrideRemoveAPIView.as_view()),    #SU {override_id, reason}
    # Company admin
    path("my-plan/", MyPlanAPIView.as_view()),                          #A  perm: settings.manage
    path("plans/compare/", PlanCompareAPIView.as_view()),               #A  perm: settings.manage
    path("history/", PlanHistoryAPIView.as_view()),                     #A  perm: settings.manage
    path("request-change/", PlanChangeRequestAPIView.as_view()),        #A  perm: settings.manage {plan_id?, modules?, employee_limit?, note?}
    path("storage/summary/", StorageSummaryAPIView.as_view()),          #A  perm: settings.manage
    path("storage/breakdown/", StorageBreakdownAPIView.as_view()),      #A  perm: settings.manage
    path("storage/largest-files/", StorageLargestFilesAPIView.as_view()),  #A  perm: settings.manage {category?}
    path("storage/history/", StorageHistoryAPIView.as_view()),          #A  perm: settings.manage
    # Everyone
    path("my-access/", MyAccessAPIView.as_view()),                      #E #A  modules on + read-only flag
]
