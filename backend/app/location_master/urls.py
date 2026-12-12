from django.urls import path
from .views import (
    StateCreateAPIView, StateDeactivateAPIView, StateListAPIView,
    DistrictCreateAPIView, DistrictDeactivateAPIView, DistrictListAPIView,
    TalukaCreateAPIView, TalukaDeactivateAPIView, TalukaListAPIView,
    PincodeLookupAPIView, PincodeSearchAPIView, PincodeStatusAPIView,
    StateUpdateAPIView, DistrictUpdateAPIView, TalukaUpdateAPIView,
    PincodeOfficeListAPIView, PincodeOfficeDetailAPIView, PincodeOfficeCreateAPIView,
    PincodeOfficeUpdateAPIView, PincodeOfficeDeleteAPIView, LocationExportAPIView, LocationImportAPIView,
)

# ---------------------------------------------------------------------------
# Who calls what:
#   #SU  super admin (platform)        #A  organization admin side
#   #E   employee self-service         #PUB public (no token)   #DEV debug only
#   perm: <code>  enforced permission code (organization owner always passes;
#                 others need an access role that has the code)
# ---------------------------------------------------------------------------
urlpatterns = [
    # State
    path('states/create/', StateCreateAPIView.as_view(), name='state-create'),                         #SU  perm: super admin only
    path('states/deactivate/', StateDeactivateAPIView.as_view(), name='state-deactivate'),             #SU  perm: super admin only
    path('states/update/', StateUpdateAPIView.as_view(), name='state-update'),                         #SU  perm: super admin only  (batch 42) rename / code / move / re-activate
    path('states/list/', StateListAPIView.as_view(), name='state-list'),                               #E #A #SU

    # District
    path('districts/create/', DistrictCreateAPIView.as_view(), name='district-create'),                #SU  perm: super admin only
    path('districts/deactivate/', DistrictDeactivateAPIView.as_view(), name='district-deactivate'),    #SU  perm: super admin only
    path('districts/update/', DistrictUpdateAPIView.as_view(), name='district-update'),                   #SU  perm: super admin only  (batch 42) rename / code / move / re-activate
    path('districts/list/', DistrictListAPIView.as_view(), name='district-list'),                      #E #A #SU

    # Taluka
    path('talukas/create/', TalukaCreateAPIView.as_view(), name='taluka-create'),                      #SU  perm: super admin only
    path('talukas/deactivate/', TalukaDeactivateAPIView.as_view(), name='taluka-deactivate'),          #SU  perm: super admin only
    path('talukas/update/', TalukaUpdateAPIView.as_view(), name='taluka-update'),                       #SU  perm: super admin only  (batch 42) rename / code / move / re-activate
    path('talukas/list/', TalukaListAPIView.as_view(), name='taluka-list'),                            #E #A #SU

    # Pincode directory (batch 35) — loaded with: manage.py import_pincodes
    path('pincode/lookup/', PincodeLookupAPIView.as_view(), name='pincode-lookup'),                    #E #A #SU  auto-fill state / district / taluka / city from a pincode
    path('pincode/search/', PincodeSearchAPIView.as_view(), name='pincode-search'),                    #E #A #SU  type-ahead by pincode prefix or area name
    path('pincode/status/', PincodeStatusAPIView.as_view(), name='pincode-status'),                    #SU  perm: super admin only  is the directory loaded

    # Batch 43: post offices (localities), export, correction import — super admin
    path('pincode/list/', PincodeOfficeListAPIView.as_view(), name='pincode-office-list'),             #SU  perm: super admin only  paged; filters state / district / taluka / pincode / search / type / unlinked
    path('pincode/detail/', PincodeOfficeDetailAPIView.as_view(), name='pincode-office-detail'),       #SU  perm: super admin only
    path('pincode/create/', PincodeOfficeCreateAPIView.as_view(), name='pincode-office-create'),       #SU  perm: super admin only  add a missing village / post office
    path('pincode/update/', PincodeOfficeUpdateAPIView.as_view(), name='pincode-office-update'),       #SU  perm: super admin only  name / locality / taluka link / lat-long ...
    path('pincode/delete/', PincodeOfficeDeleteAPIView.as_view(), name='pincode-office-delete'),       #SU  perm: super admin only
    path('export/', LocationExportAPIView.as_view(), name='location-export'),                          #SU  perm: super admin only  file download xlsx (filtered / <=50k offices) or csv stream
    path('import/', LocationImportAPIView.as_view(), name='location-import'),                          #SU  perm: super admin only  multipart file; preview, confirm=true saves; never deletes
]
