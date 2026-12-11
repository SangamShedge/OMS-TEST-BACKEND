from django.urls import path

from .views import (
    AuditDetailAPIView, AuditExportAPIView, AuditListAPIView, AuditSummaryAPIView, LoginHistoryAPIView,
    MyActivityAPIView, RecordHistoryAPIView, SuAuditListAPIView,
)

# Audit log (batch 41). Base: /audit/   Read-only; sensitive values masked.
urlpatterns = [
    path("list/", AuditListAPIView.as_view()),                  #A  perm: audit.view  filters + paging
    path("detail/", AuditDetailAPIView.as_view()),              #A  perm: audit.view  {log_id} before / after + changed fields
    path("record-history/", RecordHistoryAPIView.as_view()),    #A  perm: audit.view  {object_type, object_id} History tab
    path("summary/", AuditSummaryAPIView.as_view()),            #A  perm: audit.view  last 7 days by default
    path("logins/", LoginHistoryAPIView.as_view()),             #A  perm: audit.view  sign-ins / failed sign-ins
    path("export/", AuditExportAPIView.as_view()),              #A  perm: audit.export  CSV, at most 93 days
    path("my/activity/", MyActivityAPIView.as_view()),          #E  my last 30 sign-ins ("Was this you?")
    path("su/list/", SuAuditListAPIView.as_view()),             #SU every company; organization_id or "none"
]
