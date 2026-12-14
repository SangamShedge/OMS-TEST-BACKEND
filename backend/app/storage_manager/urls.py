from django.urls import path

from .views import (
    SuCleanupPreviewAPIView, SuCleanupRunAPIView, SuLogsAPIView, SuOrphansAPIView, SuOrphansDeleteAPIView,
    SuPoliciesAPIView, SuUsageAPIView, SuUsageRefreshAPIView,
)

# ---------------------------------------------------------------------------
# Storage management (batch 48). Super admin only (user.is_superuser); companies never see this.
# ---------------------------------------------------------------------------
urlpatterns = [
    path("su/usage/", SuUsageAPIView.as_view()),                    #SU latest scan + history
    path("su/usage/refresh/", SuUsageRefreshAPIView.as_view()),     #SU start a scan (background)
    path("su/policies/", SuPoliciesAPIView.as_view()),              #SU get / save auto-delete rules
    path("su/cleanup/preview/", SuCleanupPreviewAPIView.as_view()), #SU what clean-now would delete
    path("su/cleanup/run/", SuCleanupRunAPIView.as_view()),         #SU clean now (confirm: true, background)
    path("su/orphans/", SuOrphansAPIView.as_view()),                #SU orphan files from the last scan
    path("su/orphans/delete/", SuOrphansDeleteAPIView.as_view()),   #SU delete orphans (confirm: true, background)
    path("su/logs/", SuLogsAPIView.as_view()),                      #SU cleanup history
]
