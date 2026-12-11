# =========================================================
# FILE: urls.py
# =========================================================
from django.urls import path

from .views import (
    CompOffRequestAPIView, MyCompOffListAPIView, CompOffCancelAPIView, CompOffListAPIView, CompOffReviewAPIView,
    LeaveTypeListAPIView,
    LeaveTypeCreateAPIView,
    LeaveTypeUpdateAPIView,
    LeaveTypeDeactivateAPIView,

    MyLeaveBalanceListAPIView,
    OrganizationLeaveBalanceListAPIView,
    LeaveBalanceInitializeAPIView,
    LeaveBalanceAdjustAPIView,
    LeaveBalanceCarryForwardAPIView,

    LeaveApplicationCreateAPIView, LeaveApplicationCreateForAPIView,
    MyLeaveApplicationListAPIView,
    OrganizationLeaveApplicationListAPIView,
    LeaveApplicationReviewAPIView,
    MyLeaveApplicationCancelAPIView,
    OrganizationLeaveApplicationCancelAPIView,

    OrganizationLeaveTransactionListAPIView,
)


# ---------------------------------------------------------------------------
# Who calls what:
#   #SU  super admin (platform)        #A  organization admin side
#   #E   employee self-service         #PUB public (no token)   #DEV debug only
#   perm: <code>  enforced permission code (organization owner always passes;
#                 others need an access role that has the code)
# ---------------------------------------------------------------------------
urlpatterns = [

    # Leave Types
    path("types/list/", LeaveTypeListAPIView.as_view()),                                               #E #A
    path("types/create/", LeaveTypeCreateAPIView.as_view()),                                           #A  perm: settings.manage
    path("types/update/", LeaveTypeUpdateAPIView.as_view()),                                           #A  perm: settings.manage
    path("types/deactivate/", LeaveTypeDeactivateAPIView.as_view()),                                   #A  perm: settings.manage

    # Leave Balances
    path("balances/my/", MyLeaveBalanceListAPIView.as_view()),                                         #E
    path("balances/list/", OrganizationLeaveBalanceListAPIView.as_view()),                             #A  scope: self|team|all (leave.view_*)
    path("balances/initialize/", LeaveBalanceInitializeAPIView.as_view()),                             #A  perm: settings.manage
    path("balances/adjust/", LeaveBalanceAdjustAPIView.as_view()),                                     #A  perm: settings.manage
    path("balances/carry-forward/", LeaveBalanceCarryForwardAPIView.as_view()),                        #A  perm: settings.manage  year end, dry_run preview

    # Leave Applications
    path("applications/create/", LeaveApplicationCreateAPIView.as_view()),                             #E
    path("applications/create-for/", LeaveApplicationCreateForAPIView.as_view()),                      #A  perm: leave.approve + in caller's scope  (batch 42) HR applies for an employee; past dates allowed (not into finalised payroll)
    path("applications/my/", MyLeaveApplicationListAPIView.as_view()),                                 #E
    path("applications/list/", OrganizationLeaveApplicationListAPIView.as_view()),                     #A #RM  scope: self|team|all (leave.view_*)  | reporting manager: own team (batch 32)
    path("applications/review/", LeaveApplicationReviewAPIView.as_view()),                             #A #RM  perm: leave.approve  + in caller's scope, not own  | reporting manager: own team (batch 32)
    path("applications/cancel/my/", MyLeaveApplicationCancelAPIView.as_view()),                        #E
    path("applications/cancel/organization/", OrganizationLeaveApplicationCancelAPIView.as_view()),    #A  perm: leave.approve  + in caller's scope, not own

    # Leave Transactions
    path("transactions/list/", OrganizationLeaveTransactionListAPIView.as_view()),                     #A  perm: leave.view_all, settings.manage (any)

    # Comp-off (batch 29)
    path("comp-off/request/", CompOffRequestAPIView.as_view()),                                         #E  work on weekly off / holiday
    path("comp-off/my/", MyCompOffListAPIView.as_view()),                                               #E  + summary (available, expiring soon)
    path("comp-off/cancel/", CompOffCancelAPIView.as_view()),                                           #E  PENDING only
    path("comp-off/list/", CompOffListAPIView.as_view()),                                               #A #RM  scope: leave.view_team | leave.view_all  | reporting manager: own team (batch 32)
    path("comp-off/review/", CompOffReviewAPIView.as_view()),                                           #A #RM  perm: leave.approve | leave.approve_final (approval engine COMP_OFF) + scope, not own  | reporting manager: own team (batch 32)
]