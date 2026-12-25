from django.urls import path

from .views import (
    CancelAPIView, DetailAPIView, InboxAPIView, ManagerSettingsAPIView, ReviewAPIView, TeamPendingAPIView,
    TeamSummaryAPIView, WorkflowAPIView,
)
from .views import FlowsAPIView, FlowPreviewAPIView  # batch 62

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
    path("team/pending/", TeamPendingAPIView.as_view()),  #RM #A  first-step items waiting for me (9 team flows)
    path("team/summary/", TeamSummaryAPIView.as_view()),  #RM #A  counts per flow (badge)
    path("flows/", FlowsAPIView.as_view()),  #A  perm: settings.manage | access.manage | employee.view_all  who approves what (read only)
    path("flows/preview/", FlowPreviewAPIView.as_view()),  #A #E  {module, employee_id?}  the actual approvers; no employee_id = my own request
    path("manager-settings/", ManagerSettingsAPIView.as_view()),  #A  perm: settings.manage  enabled, reach DIRECT | ALL_LEVELS
]
