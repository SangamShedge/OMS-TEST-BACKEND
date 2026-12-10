from django.urls import path

from .views import (
    CancelAPIView, DetailAPIView, InboxAPIView, ManagerSettingsAPIView, ReviewAPIView, TeamPendingAPIView,
    TeamSummaryAPIView, WorkflowAPIView,
)

# ---------------------------------------------------------------------------
# Approval workflows (batch 28). #A admin side.
# ---------------------------------------------------------------------------
urlpatterns = [
    path("workflows/", WorkflowAPIView.as_view()),        #A  perm: settings.manage  get / set levels per module
    path("inbox/", InboxAPIView.as_view()),               #A  requests waiting for MY final / checker decision
    path("detail/", DetailAPIView.as_view()),             #A  requester | approver of the module
    path("review/", ReviewAPIView.as_view()),             #A  checker: payroll finalisation (payroll.finalize) / payout (disbursement.approve); not the maker
    path("cancel/", CancelAPIView.as_view()),             #A  the maker (or owner) withdraws
    # Batch 32
    path("team/pending/", TeamPendingAPIView.as_view()),  #RM #A  first-step items waiting for me (8 team flows)
    path("team/summary/", TeamSummaryAPIView.as_view()),  #RM #A  counts per flow (badge)
    path("manager-settings/", ManagerSettingsAPIView.as_view()),  #A  perm: settings.manage  enabled, reach DIRECT | ALL_LEVELS
]
