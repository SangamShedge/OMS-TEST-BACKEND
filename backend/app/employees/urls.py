from django.urls import path

from .views import (
    EmployeeBulkTransferAPIView, ManagerHandoverAPIView, EmployeeBulkCreateLoginsAPIView,  # batch 53
    EmployeeBulkResendLoginAPIView, EmployeeExportAPIView,  # batch 53
    EmployeeResendLoginAPIView,
    ProbationListAPIView, ProbationConfirmAPIView, ProbationExtendAPIView,
    EmployeeCreateAPIView,
    EmployeeUserCreateAPIView,
    EmployeeListAPIView,
    EmployeeDetailAPIView,
    EmployeeUpdateAPIView,
    EmployeeDeactivateAPIView,
    EmployeeReactivateAPIView,
    EmployeeDocumentUploadAPIView,
    EmployeeDocumentDeleteAPIView,
    MyEmployeeProfileAPIView,
    MyTeamAPIView,
    ColleagueSearchAPIView,
)
from .views import (
    DepartmentListAPIView, DepartmentCreateAPIView, DepartmentUpdateAPIView, DepartmentDeactivateAPIView,
    DesignationListAPIView, DesignationCreateAPIView, DesignationUpdateAPIView, DesignationDeactivateAPIView,
)
from .views import (  # batch 46
    JobChangeAPIView, JobHistoryAPIView, MyJobHistoryAPIView, EndingSoonAPIView, CertificateAPIView,
)
from .views import (  # batch 45
    MyPhotoSetAPIView, EmployeePhotoResetAPIView, ChangeFieldsAPIView, ChangeCreateAPIView, MyChangeListAPIView,
    MyChangeCancelAPIView, ChangeListAPIView, ChangeReviewAPIView, DocumentTypesAPIView,
    EmployeeDocumentUpdateAPIView, DocumentExpiringAPIView, MyDocumentListAPIView, MyDocumentAcknowledgeAPIView,
)

# ---------------------------------------------------------------------------
# Who calls what:
#   #SU  super admin (platform)        #A  organization admin side
#   #E   employee self-service         #PUB public (no token)   #DEV debug only
#   perm: <code>  enforced permission code (organization owner always passes;
#                 others need an access role that has the code)
# ---------------------------------------------------------------------------
from .views import OrgChartAPIView, OrgChartChildrenAPIView, OrgChartCardAPIView, ReportingChainAPIView  # batch 62

urlpatterns = [

    # =====================================================
    # EMPLOYEE
    # =====================================================
    path("create/", EmployeeCreateAPIView.as_view(), name="employee-create"),                                  #A  perm: employee.update (+ employee.create_user if create_user)
    path("create-user/", EmployeeUserCreateAPIView.as_view(), name="employee-create-user"),                    #A  perm: employee.create_user
    path("resend-login/", EmployeeResendLoginAPIView.as_view(), name="employee-resend-login"),                 #A  perm: employee.create_user  (batch 51)
    path("list/", EmployeeListAPIView.as_view(), name="employee-list"),                                        #A  scope: self|team|all (employee.view_*)
    path("detail/", EmployeeDetailAPIView.as_view(), name="employee-detail"),                                  #A  own, or in team/all scope
    path("update/", EmployeeUpdateAPIView.as_view(), name="employee-update"),                                  #A  perm: employee.update (access_role_id needs access.manage)
    path("deactivate/", EmployeeDeactivateAPIView.as_view(), name="employee-deactivate"),                      #A  perm: employee.update  closes running shift / salary assignments (last_working_day)
    path("reactivate/", EmployeeReactivateAPIView.as_view(), name="employee-reactivate"),                      #A  perm: employee.update  rehire: employee + membership + login back on (shift / salary assigned again)

    # =====================================================
    # EMPLOYEE DOCUMENTS
    # =====================================================
    path("document/upload/", EmployeeDocumentUploadAPIView.as_view(), name="employee-document-upload"),        #A  perm: employee.update
    path("document/delete/", EmployeeDocumentDeleteAPIView.as_view(), name="employee-document-delete"),        #A  perm: employee.update

    # =====================================================
    # EMPLOYEE SELF-SERVICE
    # =====================================================
    path("my-profile/", MyEmployeeProfileAPIView.as_view(), name="employee-my-profile"),                       #E
    path("my-team/", MyTeamAPIView.as_view(), name="employee-my-team"),                                         #E #RM  people I manage (basic details + today)
    path("colleagues/", ColleagueSearchAPIView.as_view(), name="employee-colleagues"),                     #E  any employee  colleagues of my company (name, code, designation, department, photo)

    # =====================================================
    # ORGANIZATION MASTERS (batch 1)
    # =====================================================
    path("department/list/", DepartmentListAPIView.as_view(), name="department-list"),                         #E #A
    path("department/create/", DepartmentCreateAPIView.as_view(), name="department-create"),                   #A  perm: org.manage
    path("department/update/", DepartmentUpdateAPIView.as_view(), name="department-update"),                   #A  perm: org.manage
    path("department/deactivate/", DepartmentDeactivateAPIView.as_view(), name="department-deactivate"),       #A  perm: org.manage
    path("designation/list/", DesignationListAPIView.as_view(), name="designation-list"),                      #E #A
    path("designation/create/", DesignationCreateAPIView.as_view(), name="designation-create"),                #A  perm: org.manage
    path("designation/update/", DesignationUpdateAPIView.as_view(), name="designation-update"),                #A  perm: org.manage
    path("designation/deactivate/", DesignationDeactivateAPIView.as_view(), name="designation-deactivate"),    #A  perm: org.manage

    # Probation (batch 29)
    path("probation/list/", ProbationListAPIView.as_view(), name="probation-list"),                            #A  scope: employee.view_team | view_all; due_within_days
    path("probation/confirm/", ProbationConfirmAPIView.as_view(), name="probation-confirm"),                   #A  perm: employee.update (+ scope, not own)
    path("probation/extend/", ProbationExtendAPIView.as_view(), name="probation-extend"),                      #A  perm: employee.update (+ scope, not own)

    # Batch 45: one-time own photo, profile correction requests, document types / expiry / acknowledgement
    path("my-photo/set/", MyPhotoSetAPIView.as_view(), name="employee-my-photo-set"),  #E  multipart photo; only when no photo yet, once; one clear face
    path("photo/reset/", EmployeePhotoResetAPIView.as_view(), name="employee-photo-reset"),  #A  perm: employee.update  employee may set it once again
    path("change-requests/fields/", ChangeFieldsAPIView.as_view(), name="employee-change-fields"),  #E  fields, current values, needs_proof, pending
    path("change-requests/create/", ChangeCreateAPIView.as_view(), name="employee-change-create"),  #E  {changes, reason, proof?} JSON or multipart
    path("change-requests/my/", MyChangeListAPIView.as_view(), name="employee-change-my"),  #E
    path("change-requests/cancel/", MyChangeCancelAPIView.as_view(), name="employee-change-cancel"),  #E  PENDING only
    path("change-requests/list/", ChangeListAPIView.as_view(), name="employee-change-list"),  #A  perm: employee.approve_change | approve_change_final | employee.update + scope employee.view_team|view_all
    path("change-requests/review/", ChangeReviewAPIView.as_view(), name="employee-change-review"),  #A  perm: employee.approve_change | employee.approve_change_final (approval engine PROFILE_CHANGE) + scope, not own
    path("document/types/", DocumentTypesAPIView.as_view(), name="employee-document-types"),  #E #A  shared with applicant documents
    path("document/update/", EmployeeDocumentUpdateAPIView.as_view(), name="employee-document-update"),  #A  perm: employee.update  type / expiry / requires_acknowledgement
    path("document/expiring/", DocumentExpiringAPIView.as_view(), name="employee-document-expiring"),  #A  perm: employee.update | view_all | view_team + scope
    path("my-documents/", MyDocumentListAPIView.as_view(), name="employee-my-documents"),  #E
    path("my-documents/acknowledge/", MyDocumentAcknowledgeAPIView.as_view(), name="employee-my-documents-ack"),  #E

    # Batch 46: employment type, job history, end dates, certificates
    path("job-change/", JobChangeAPIView.as_view(), name="employee-job-change"),  #A  perm: employee.update  promotion / transfer / role / manager / type (intern -> full time); one history row
    path("history/", JobHistoryAPIView.as_view(), name="employee-history"),  #A  scope employee.view_team|view_all
    path("my-history/", MyJobHistoryAPIView.as_view(), name="employee-my-history"),  #E
    path("ending-soon/", EndingSoonAPIView.as_view(), name="employee-ending-soon"),  #A  perm: employee.update | view_all | view_team  interns / contracts by end date
    path("certificate/", CertificateAPIView.as_view(), name="employee-certificate"),  #A  perm: employee.update  INTERNSHIP / EXPERIENCE PDF (file); saved to documents
    # Batch 53: bulk tools
    # Batch 62: org chart (read only). Change managers with bulk-transfer/ (reports_to_id, loop-checked) or job-change/
    path("org-chart/", OrgChartAPIView.as_view(), name="employee-org-chart"),  #A #E #RM  scope: employee.view_all (company) | employee.view_team / reporting manager (me and below) | others: me and above
    path("org-chart/children/", OrgChartChildrenAPIView.as_view(), name="employee-org-chart-children"),  #A #E #RM  same scope  open one node
    path("org-chart/card/", OrgChartCardAPIView.as_view(), name="employee-org-chart-card"),  #A #E #RM  same scope  short card (no salary / bank / PAN / documents)
    path("reporting-chain/", ReportingChainAPIView.as_view(), name="employee-reporting-chain"),  #A #E #RM  same scope  people above, nearest first
    path("bulk-transfer/", EmployeeBulkTransferAPIView.as_view(), name="employee-bulk-transfer"),  #A  perm: employee.update (+ access.manage for access_role_id)  preview unless apply
    path("manager-handover/", ManagerHandoverAPIView.as_view(), name="employee-manager-handover"),  #A  perm: employee.update  move direct reports to another manager; preview unless apply
    path("bulk-create-logins/", EmployeeBulkCreateLoginsAPIView.as_view(), name="employee-bulk-create-logins"),  #A  perm: employee.create_user  max 200; preview unless apply
    path("bulk-resend-login/", EmployeeBulkResendLoginAPIView.as_view(), name="employee-bulk-resend-login"),  #A  perm: employee.create_user  employee_ids | not_signed_in
    path("export/", EmployeeExportAPIView.as_view(), name="employee-export"),  #A  perm: employee.update | view_all | view_team  xlsx master; bank / PAN full only with employee.update
]
