from django.urls import path

from .views import CancelAPIView, DetailAPIView, InboxAPIView, ReviewAPIView, WorkflowAPIView

# ---------------------------------------------------------------------------
# Approval workflows (batch 28). #A admin side.
# ---------------------------------------------------------------------------
urlpatterns = [
    path("workflows/", WorkflowAPIView.as_view()),        #A  perm: settings.manage  get / set levels per module
    path("inbox/", InboxAPIView.as_view()),               #A  requests waiting for MY final / checker decision
    path("detail/", DetailAPIView.as_view()),             #A  requester | approver of the module
    path("review/", ReviewAPIView.as_view()),             #A  checker: payroll finalisation (payroll.finalize) / payout (disbursement.approve); not the maker
    path("cancel/", CancelAPIView.as_view()),             #A  the maker (or owner) withdraws
]
