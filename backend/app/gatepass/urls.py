from django.urls import path

from .views import (
    DeskListAPIView, DeskMarkInAPIView, DeskMarkOutAPIView, GatePassCancelAPIView, GatePassCreateAPIView,
    GatePassDetailAPIView, GatePassIssueAPIView, GatePassListAPIView, GatePassReviewAPIView,
    GatePassRevokeAPIView, GatePassSettingsAPIView, MyGatePassListAPIView, MyMarkInAPIView, MyMarkOutAPIView,
)

# ---------------------------------------------------------------------------
# Gate Pass (batch 27). #A admin side, #E employee self-service.
# scope: gatepass.view_team | gatepass.view_all. Never your own pass for review / issue / revoke.
# ---------------------------------------------------------------------------
urlpatterns = [
    # Employee
    path("create/", GatePassCreateAPIView.as_view()),                          #E
    path("my/list/", MyGatePassListAPIView.as_view()),                         #E  + rules
    path("cancel/", GatePassCancelAPIView.as_view()),                          #E  PENDING / APPROVED (not used)
    path("my/mark-out/", MyMarkOutAPIView.as_view()),                          #E  exit_tracking SELF
    path("my/mark-in/", MyMarkInAPIView.as_view()),                            #E  exit_tracking SELF
    path("detail/", GatePassDetailAPIView.as_view()),                          #E #A #RM  own | scope | gatepass.desk  | reporting manager: own team (batch 32)

    # Admin
    path("list/", GatePassListAPIView.as_view()),                              #A #RM  scope; awaiting_me; format json | xlsx  | reporting manager: own team (batch 32)
    path("review/", GatePassReviewAPIView.as_view()),                          #A #RM  stage 1 perm: gatepass.approve | stage 2 perm: gatepass.approve_final (+ scope, not own)  | reporting manager: own team (batch 32)
    path("issue/", GatePassIssueAPIView.as_view()),                            #A  perm: gatepass.issue (+ scope, not own)
    path("revoke/", GatePassRevokeAPIView.as_view()),                          #A  perm: gatepass.issue | gatepass.approve | gatepass.approve_final (+ scope, not own)
    path("settings/", GatePassSettingsAPIView.as_view()),                      #A  perm: gatepass.manage

    # Security / reception
    path("desk/list/", DeskListAPIView.as_view()),                             #A  perm: gatepass.desk
    path("desk/mark-out/", DeskMarkOutAPIView.as_view()),                      #A  perm: gatepass.desk  (exit_tracking DESK)
    path("desk/mark-in/", DeskMarkInAPIView.as_view()),                        #A  perm: gatepass.desk  (exit_tracking DESK)
]
