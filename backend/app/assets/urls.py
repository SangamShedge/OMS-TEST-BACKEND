from django.urls import path

from .views import (
    AssetBulkAssignAPIView, AssetBulkReturnAPIView,  # batch 53
    AssetAssignAPIView,
    AssetCategoryCreateAPIView,
    AssetCategoryDeactivateAPIView,
    AssetCategoryListAPIView,
    AssetCategoryUpdateAPIView,
    AssetCreateAPIView,
    AssetDeactivateAPIView,
    AssetDetailAPIView,
    AssetListAPIView,
    AssetReturnAPIView,
    AssetUpdateAPIView,
    MyAssetListAPIView,
    AssetDocumentUploadAPIView, AssetDocumentListAPIView, AssetDocumentDeleteAPIView,  # batch 64
)


# ---------------------------------------------------------------------------
# Who calls what:
#   #SU  super admin (platform)        #A  organization admin side
#   #E   employee self-service         #PUB public (no token)   #DEV debug only
#   perm: <code>  enforced permission code (organization owner always passes;
#                 others need an access role that has the code)
# ---------------------------------------------------------------------------
urlpatterns = [
    # Categories
    path("category/create/", AssetCategoryCreateAPIView.as_view(), name="asset-category-create"),              #A  perm: asset.manage
    path("category/list/", AssetCategoryListAPIView.as_view(), name="asset-category-list"),                    #A  perm: asset.manage, asset.view (any)
    path("category/update/", AssetCategoryUpdateAPIView.as_view(), name="asset-category-update"),              #A  perm: asset.manage
    path("category/deactivate/", AssetCategoryDeactivateAPIView.as_view(), name="asset-category-deactivate"),  #A  perm: asset.manage

    # Assets
    path("asset/create/", AssetCreateAPIView.as_view(), name="asset-create"),                                  #A  perm: asset.manage
    path("asset/list/", AssetListAPIView.as_view(), name="asset-list"),                                        #A  perm: asset.manage, asset.view (any)
    path("asset/detail/", AssetDetailAPIView.as_view(), name="asset-detail"),                                  #A  perm: asset.manage, asset.view (any)
    path("asset/update/", AssetUpdateAPIView.as_view(), name="asset-update"),                                  #A  perm: asset.manage
    path("asset/assign/", AssetAssignAPIView.as_view(), name="asset-assign"),                                  #A  perm: asset.manage
    path("asset/return/", AssetReturnAPIView.as_view(), name="asset-return"),                                  #A  perm: asset.manage
    path("asset/bulk-assign/", AssetBulkAssignAPIView.as_view(), name="asset-bulk-assign"),                    #A  perm: asset.manage  JSON items [{asset_id, employee_id}] (batch 53)
    path("asset/bulk-return/", AssetBulkReturnAPIView.as_view(), name="asset-bulk-return"),                    #A  perm: asset.manage  asset_ids | employee_id (batch 53)
    path("asset/deactivate/", AssetDeactivateAPIView.as_view(), name="asset-deactivate"),                      #A  perm: asset.manage
    path("asset/my-assets/", MyAssetListAPIView.as_view(), name="asset-my-assets"),                            #E  any employee
    # batch 64: asset documents
    path("asset/document/upload/", AssetDocumentUploadAPIView.as_view(), name="asset-document-upload"),        #A  perm: asset.manage  multipart asset_id, file, title?, doc_type, expiry_date?, notes?
    path("asset/document/list/", AssetDocumentListAPIView.as_view(), name="asset-document-list"),              #A  perm: asset.manage, asset.view (any)  {asset_id} | {expiring_within_days?}
    path("asset/document/delete/", AssetDocumentDeleteAPIView.as_view(), name="asset-document-delete"),        #A  perm: asset.manage  {document_id}
]
