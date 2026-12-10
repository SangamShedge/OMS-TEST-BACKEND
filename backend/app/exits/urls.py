from django.urls import path

from .views import (
    ChecklistAddAPIView, ChecklistUpdateAPIView, ExitCompleteAPIView, ExitDetailAPIView, ExitInitiateAPIView,
    ExitListAPIView, ExitReviewAPIView, ExitSettingsAPIView, ExitUpdateAPIView, ExitWithdrawAPIView,
    FnFApproveAPIView, FnFCalculateAPIView, FnFDetailAPIView, FnFLineAddAPIView, FnFLineRemoveAPIView,
    FnFMarkPaidAPIView, FnFReopenAPIView, FnFStatementAPIView, MyResignAPIView, MySettlementAPIView,
    MyStatusAPIView, MyWithdrawAPIView,
)

# ---------------------------------------------------------------------------
# Exits and full & final settlement (batch 31).
# Admin scope: exit.manage / fnf.* = everyone; exit.approve* = employee.view_team | view_all.
# ---------------------------------------------------------------------------
urlpatterns = [
    path("my/resign/", MyResignAPIView.as_view()),              #E
    path("my/status/", MyStatusAPIView.as_view()),              #E  latest exit + checklist + settlement + rules
    path("my/withdraw/", MyWithdrawAPIView.as_view()),          #E  PENDING only
    path("my/settlement/", MySettlementAPIView.as_view()),      #E  PDF, once approved

    path("list/", ExitListAPIView.as_view()),                   #A #RM  perm: exit.approve, exit.approve_final, exit.manage, fnf.manage, fnf.approve (any) + scope  | reporting manager: own team (batch 32)
    path("detail/", ExitDetailAPIView.as_view()),               #A #RM  same  | reporting manager: own team (batch 32)
    path("initiate/", ExitInitiateAPIView.as_view()),           #A  perm: exit.manage  (approve_now optional)
    path("review/", ExitReviewAPIView.as_view()),               #A #RM  perm: exit.approve | exit.approve_final (approval engine EXIT) + scope, not own  | reporting manager: own team (batch 32)
    path("update/", ExitUpdateAPIView.as_view()),               #A  perm: exit.manage
    path("withdraw/", ExitWithdrawAPIView.as_view()),           #A  perm: exit.manage  pending, or approved before the last day
    path("complete/", ExitCompleteAPIView.as_view()),           #A  perm: exit.manage
    path("checklist/update/", ChecklistUpdateAPIView.as_view()),  #A  perm: exit.manage
    path("checklist/add/", ChecklistAddAPIView.as_view()),      #A  perm: exit.manage
    path("settings/", ExitSettingsAPIView.as_view()),           #A  perm: exit.manage

    path("fnf/detail/", FnFDetailAPIView.as_view()),            #A  perm: fnf.manage, fnf.approve, exit.manage (any)
    path("fnf/calculate/", FnFCalculateAPIView.as_view()),      #A  perm: fnf.manage  draft only, manual lines kept
    path("fnf/line/add/", FnFLineAddAPIView.as_view()),         #A  perm: fnf.manage
    path("fnf/line/remove/", FnFLineRemoveAPIView.as_view()),   #A  perm: fnf.manage
    path("fnf/approve/", FnFApproveAPIView.as_view()),          #A  perm: fnf.approve  not the calculator (owner may)
    path("fnf/reopen/", FnFReopenAPIView.as_view()),            #A  perm: fnf.approve
    path("fnf/mark-paid/", FnFMarkPaidAPIView.as_view()),       #A  perm: fnf.approve
    path("fnf/statement/", FnFStatementAPIView.as_view()),      #A  perm: fnf.manage, fnf.approve, exit.manage (any)  PDF
]
