from django.urls import path

from .views import (
    BulkInitiateDisbursementAPIView,
    ConfigurationDetailAPIView,
    ConfigurationSaveAPIView,
    ConfigurationTestAPIView,
    DisbursementStatusAPIView,
    DisbursementWebhookAPIView,
    InitiateDisbursementAPIView,
    DisbursementListAPIView,
    DisbursementReviewResolveAPIView,
)


urlpatterns = [
    path("config/save/", ConfigurationSaveAPIView.as_view(), name="disbursement-config-save"),  #A  perm: disbursement.configure
    path("config/detail/", ConfigurationDetailAPIView.as_view(), name="disbursement-config-detail"),  #A  perm: disbursement.configure
    path("config/test/", ConfigurationTestAPIView.as_view(), name="disbursement-config-test"),  #A  perm: disbursement.configure
    path("initiate/", InitiateDisbursementAPIView.as_view(), name="disbursement-initiate"),  #A  perm: disbursement.initiate + source permission
    path("bulk-initiate/", BulkInitiateDisbursementAPIView.as_view(), name="disbursement-bulk-initiate"),  #A  perm: disbursement.initiate + payroll.finalize
    path("status/", DisbursementStatusAPIView.as_view(), name="disbursement-status"),  #A  perm: source permission
    path("list/", DisbursementListAPIView.as_view(), name="disbursement-list"),  #A  perm: any source permission (only those source types listed)
    path("review/resolve/", DisbursementReviewResolveAPIView.as_view(), name="disbursement-review-resolve"),  #A  perm: disbursement.initiate + source permission
    path("webhook/", DisbursementWebhookAPIView.as_view(), name="disbursement-webhook"),  #PUB  provider signature required
]
