from django.urls import path

from .views import (
    BalanceListAPIView, LedgerAdjustAPIView, LedgerAPIView, MemberAssignAPIView, MemberListAPIView, MemberRemoveAPIView,
    MyBonusAPIView, PayoutCancelAPIView, PayoutDetailAPIView, PayoutListAPIView, PayoutPrepareAPIView,
    PayoutReviewAPIView, PlanCreateAPIView, PlanDetailAPIView, PlanListAPIView, PlanUpdateAPIView,
    StatutoryPreviewAPIView, SummaryAPIView,
)

# Bonus (batch 40). Base: /bonus/
urlpatterns = [
    path("my/", MyBonusAPIView.as_view()),                               #E  my accrued balances + bonus payouts

    path("plans/list/", PlanListAPIView.as_view()),                      #A  perm: bonus.view_all, bonus.manage, bonus.approve, bonus.approve_final (any)
    path("plans/create/", PlanCreateAPIView.as_view()),                  #A  perm: bonus.manage
    path("plans/update/", PlanUpdateAPIView.as_view()),                  #A  perm: bonus.manage  (is_active false stops accrual)
    path("plans/detail/", PlanDetailAPIView.as_view()),                  #A  perm: bonus.view_all, bonus.manage, bonus.approve, bonus.approve_final (any)

    path("members/list/", MemberListAPIView.as_view()),                  #A  perm: bonus.view_all, bonus.manage, bonus.approve, bonus.approve_final (any)
    path("members/assign/", MemberAssignAPIView.as_view()),              #A  perm: bonus.manage  employee_ids | department_id | branch_id | all_active
    path("members/remove/", MemberRemoveAPIView.as_view()),              #A  perm: bonus.manage

    path("balances/", BalanceListAPIView.as_view()),                     #A  perm: bonus.view_all, bonus.manage, bonus.approve, bonus.approve_final (any)  accrual plans
    path("ledger/", LedgerAPIView.as_view()),                            #A  perm: bonus.view_all, bonus.manage, bonus.approve, bonus.approve_final (any)
    path("ledger/adjust/", LedgerAdjustAPIView.as_view()),               #A  perm: bonus.manage  opening balance / correction
    path("statutory/preview/", StatutoryPreviewAPIView.as_view()),       #A  perm: bonus.view_all, bonus.manage, bonus.approve, bonus.approve_final (any)

    path("payouts/prepare/", PayoutPrepareAPIView.as_view()),            #A  perm: bonus.manage  dry_run for a preview
    path("payouts/list/", PayoutListAPIView.as_view()),                  #A  perm: bonus.view_all, bonus.manage, bonus.approve, bonus.approve_final (any)
    path("payouts/detail/", PayoutDetailAPIView.as_view()),              #A  perm: bonus.view_all, bonus.manage, bonus.approve, bonus.approve_final (any)
    path("payouts/review/", PayoutReviewAPIView.as_view()),              #A  perm: bonus.approve, bonus.approve_final  (approval engine BONUS)
    path("payouts/cancel/", PayoutCancelAPIView.as_view()),              #A  perm: bonus.manage

    path("summary/", SummaryAPIView.as_view()),                          #A  perm: bonus.view_all, bonus.manage, bonus.approve, bonus.approve_final (any)
]
