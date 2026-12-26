from django.urls import path
from .views import (
    LoginVerifyTwoFactorAPIView, LoginResendTwoFactorAPIView, CompanySecuritySettingsAPIView,  # batch 57
    MySecurityAPIView, MyTwoFactorAPIView, MyDevicesRevokeAPIView, SecurityUnlockAPIView, SuSecuritySettingsAPIView,
    LoginGoogleAPIView, SecurityTwoFactorResetAPIView, MyAppTwoFactorSetupAPIView, MyAppTwoFactorConfirmAPIView,
    MyAppTwoFactorDisableAPIView, MyRecoveryCodesAPIView, MyGoogleUnlinkAPIView,  # batch 61
    AppVersionCheckAPIView, SuAppVersionsAPIView,  # batch 62
    UserLookupAPIView, SuOwnerLoginHelpAPIView,  # batch 53
    RegisterAPIView, LoginAPIView, RefreshTokenAPIView, ChangePasswordAPIView, ForgotPasswordAPIView,
    LogoutAPIView, LogoutAllAPIView,
    MyProfileAPIView,MyProfileUpdateAPIView,
    SendOTPAPIView, VerifyOTPAPIView,
    UserListAPIView, UserDetailAPIView, UserUpdateAPIView, UserDeactivateAPIView, UserReactivateAPIView,
    RoleCreateAPIView, RoleListAPIView, RoleDetailAPIView, RoleUpdateAPIView, RoleDeleteAPIView,
    OrganizationCreateAPIView, OrganizationListAPIView, OrganizationDetailAPIView,
    OrganizationUpdateAPIView, OrganizationDeactivateAPIView,
    OrganizationStatusAPIView, OrganizationStatusRequestAPIView, OrganizationStatusRequestCancelAPIView,
    SuOrganizationStatusRequestListAPIView, SuOrganizationStatusRequestReviewAPIView, SuOrganizationSetStatusAPIView,
    SuOrganizationStatusHistoryAPIView,
    SuCompanyCodeCheckAPIView, SuCompanyCodeSetAPIView, SuRenumberEmployeesAPIView, SetPasswordPublicView,
    SuApplyDefaultsAPIView, PlatformSetupStatusAPIView, PlatformSetupRunAPIView, PlatformRenumberAPIView,
    OrganizationAssignOwnerAPIView, OrganizationAssignUserAPIView, MyOrganizationsAPIView,
    DatabaseBackupCreateAPIView, DatabaseBackupListAPIView, DatabaseBackupDownloadAPIView, DatabaseBackupRestoreAPIView,
)
from .views import (
    BranchListAPIView, BranchCreateAPIView, BranchUpdateAPIView, BranchDeactivateAPIView,
    PermissionListAPIView,
    AccessRoleListAPIView, AccessRoleCreateAPIView, AccessRoleUpdateAPIView, AccessRoleDeactivateAPIView,
    HealthPingAPIView, SuHealthAPIView,  # batch 58
    DatabaseBackupSettingsAPIView,  # batch 60
)

# ---------------------------------------------------------------------------
# Who calls what:
#   #SU  super admin (platform)        #A  organization admin side
#   #E   employee self-service         #PUB public (no token)   #DEV debug only
#   perm: <code>  enforced permission code (organization owner always passes;
#                 others need an access role that has the code)
# ---------------------------------------------------------------------------
urlpatterns = [
    # Authentication
    path("register/", RegisterAPIView.as_view()),                                    #SU
    path("login/", LoginAPIView.as_view()),                                          #E #A #SU
    path("login/verify-2fa/", LoginVerifyTwoFactorAPIView.as_view()),               #PUB batch 57 {challenge_token, code, method? RECOVERY (b61), trust_device?} -> tokens
    path("login/resend-2fa/", LoginResendTwoFactorAPIView.as_view()),               #PUB batch 57 {challenge_token, method? EMAIL (b61: app sign-in -> code by email)}
    path("app-version/check/", AppVersionCheckAPIView.as_view()),                    #PUB batch 62 {platform, version} -> NONE|OPTIONAL|REQUIRED
    path("su/app-versions/", SuAppVersionsAPIView.as_view()),                        #SU batch 62 get / save {platform, latest_version?, min_supported_version?, ...}
    path("login/google/", LoginGoogleAPIView.as_view()),                            #PUB batch 61 {id_token, trusted_device_token?} -> tokens | 2-step challenge
    path("security/settings/", CompanySecuritySettingsAPIView.as_view()),           #A   batch 57 perm: settings.manage (64b: reset_requires_app_code)
    path("security/my/", MySecurityAPIView.as_view()),                              #E #A #SU batch 57
    path("security/my/two-factor/", MyTwoFactorAPIView.as_view()),                  #E #A #SU batch 57 {enable, password}
    path("security/my/devices/revoke/", MyDevicesRevokeAPIView.as_view()),          #E #A #SU batch 57 {device_id | all}
    path("security/unlock/", SecurityUnlockAPIView.as_view()),                      #A #SU batch 57 perm: employee.update {employee_id} | SU {user_id}
    path("security/two-factor/reset/", SecurityTwoFactorResetAPIView.as_view()),    #A #SU batch 61 perm: employee.update {employee_id, allow_skip?} | SU {user_id, allow_skip?}
    path("security/my/app-2fa/setup/", MyAppTwoFactorSetupAPIView.as_view()),       #E #A #SU batch 61 {password} -> otpauth_uri + secret
    path("security/my/app-2fa/confirm/", MyAppTwoFactorConfirmAPIView.as_view()),   #E #A #SU batch 61 {code} -> recovery_codes (once)
    path("security/my/app-2fa/disable/", MyAppTwoFactorDisableAPIView.as_view()),   #E #A #SU batch 61 {password, code}
    path("security/my/recovery-codes/", MyRecoveryCodesAPIView.as_view()),          #E #A #SU batch 61 {password} new 10 codes
    path("security/my/google/unlink/", MyGoogleUnlinkAPIView.as_view()),            #E #A #SU batch 61 {password}
    path("su/security/settings/", SuSecuritySettingsAPIView.as_view()),             #SU  batch 57 (64b: superadmin_reset_app_code)

    # Health (batch 58)
    path("health/", HealthPingAPIView.as_view()),                                    #PUB GET / POST: 200 ok | 503 (database), no data
    path("database/backup/settings/", DatabaseBackupSettingsAPIView.as_view()),     #SU  batch 60 {auto_backup_enabled?, keep_auto_backups?, keep_manual_days?, run_now?}
    path("su/health/", SuHealthAPIView.as_view()),                                   #SU  {skip?} database, migrations, Celery, cache, storage, disk, email, Sentry, keys, debug

    path("refresh-token/", RefreshTokenAPIView.as_view()),                           #E #A #SU
    path("change-password/", ChangePasswordAPIView.as_view()),                       #E #A #SU
    path("forgot-password/", ForgotPasswordAPIView.as_view()),                       #E #A #SU
    path("logout/", LogoutAPIView.as_view()),                                        #E #A #SU  refresh (+ device_token) -> blacklisted
    path("logout-all/", LogoutAllAPIView.as_view()),                                 #E #A #SU  every session of the logged-in user

    path("my-profile/", MyProfileAPIView.as_view()),                                 #E #A #SU
    path("my-profile/update/", MyProfileUpdateAPIView.as_view()),                    #E #A #SU

    # OTP               
    path("send-otp/", SendOTPAPIView.as_view()),                                     #E #A #SU
    path("verify-otp/", VerifyOTPAPIView.as_view()),                                 #E #A #SU

    # Users             
    path("user/list/", UserListAPIView.as_view()),                                   #SU
    path("user/detail/", UserDetailAPIView.as_view()),                               #SU
    path("user/update/", UserUpdateAPIView.as_view()),                               #SU
    path("user/deactivate/", UserDeactivateAPIView.as_view()),                       #SU  batch 52d: not yourself / not the last super admin; signs the account out
    path("user/reactivate/", UserReactivateAPIView.as_view()),                       #SU  batch 52d {id, reason?}
    path("user/lookup/", UserLookupAPIView.as_view()),                               #SU  batch 53 {email | mobile | username} exact; companies + employee records

    # Roles             
    path("role/create/", RoleCreateAPIView.as_view()),                               #SU
    path("role/list/", RoleListAPIView.as_view()),                                   #SU
    path("role/detail/", RoleDetailAPIView.as_view()),                               #SU
    path("role/update/", RoleUpdateAPIView.as_view()),                               #SU
    path("role/delete/", RoleDeleteAPIView.as_view()),                               #SU

    # Organizations
    path("organization/create/", OrganizationCreateAPIView.as_view()),               #SU
    path("organization/list/", OrganizationListAPIView.as_view()),                   #E #A #SU
    path("organization/detail/", OrganizationDetailAPIView.as_view()),               #E #A #SU
    path("organization/update/", OrganizationUpdateAPIView.as_view()),               #A
    path("organization/deactivate/", OrganizationDeactivateAPIView.as_view()),       #A  batch 50: sends a DEACTIVATE request (reason)
    # Batch 50: company status (suspend / close / reactivate)
    path("organization/status/", OrganizationStatusAPIView.as_view()),                          #A  owner (works while suspended)
    path("organization/status-request/", OrganizationStatusRequestAPIView.as_view()),           #A  owner
    path("organization/status-request/cancel/", OrganizationStatusRequestCancelAPIView.as_view()),  #A  owner
    path("organization/su/status-requests/", SuOrganizationStatusRequestListAPIView.as_view()),         #SU
    path("organization/su/status-requests/review/", SuOrganizationStatusRequestReviewAPIView.as_view()),  #SU
    path("organization/su/set-status/", SuOrganizationSetStatusAPIView.as_view()),                     #SU
    path("organization/su/status-history/", SuOrganizationStatusHistoryAPIView.as_view()),             #SU
    # Batch 51: company letters / codes
    path("organization/su/code-check/", SuCompanyCodeCheckAPIView.as_view()),                          #SU
    path("organization/su/set-code/", SuCompanyCodeSetAPIView.as_view()),                              #SU  preview / confirm
    path("organization/su/renumber-employees/", SuRenumberEmployeesAPIView.as_view()),                 #SU  before first finalised payroll
    path("organization/su/apply-defaults/", SuApplyDefaultsAPIView.as_view()),                         #SU  missing settings + optional starter data; preview / confirm
    path("organization/su/owner-login/", SuOwnerLoginHelpAPIView.as_view()),                           #SU  batch 53 {organization_id} new temporary password + link emailed to the owner
    path("platform/setup/status/", PlatformSetupStatusAPIView.as_view()),                              #SU  checklist, changes nothing
    path("platform/setup/run/", PlatformSetupRunAPIView.as_view()),                                    #SU  fill missing platform data; preview / confirm
    path("platform/renumber/", PlatformRenumberAPIView.as_view()),                                     #DEV #SU  ids 1, 2, 3 ... of the 7 SQL-export tables only; confirm only while DEBUG
    path("set-password/<str:token>/", SetPasswordPublicView.as_view(), name="set-password-public"),   #PUB  page from the welcome email

    path("organization/assign-owner/", OrganizationAssignOwnerAPIView.as_view()),    #SU
    path("organization/assign-user/", OrganizationAssignUserAPIView.as_view()),      #A #SU  owner or super admin; {organization_id, user_id | email | mobile, role_id? (Employee)} (batch 53)
    path("organization/my-organizations/", MyOrganizationsAPIView.as_view()),        #E #A #SU

    # DATABASE BACKUP
    path("database/backup/create/", DatabaseBackupCreateAPIView.as_view()),          #SU
    path("database/backup/list/", DatabaseBackupListAPIView.as_view()),              #SU
    path("database/backup/download/", DatabaseBackupDownloadAPIView.as_view()),      #SU
    path("database/backup/restore/", DatabaseBackupRestoreAPIView.as_view()),        #SU

    # Branches (organization level)
    path("branch/list/", BranchListAPIView.as_view()),                               #E #A
    path("branch/create/", BranchCreateAPIView.as_view()),                           #A  perm: org.manage
    path("branch/update/", BranchUpdateAPIView.as_view()),                           #A  perm: org.manage
    path("branch/deactivate/", BranchDeactivateAPIView.as_view()),                   #A  perm: org.manage

    # Access roles + permission catalog (organization level)
    path("permission/list/", PermissionListAPIView.as_view()),                       #A  perm: access.manage
    path("access-role/list/", AccessRoleListAPIView.as_view()),                      #A  perm: access.manage
    path("access-role/create/", AccessRoleCreateAPIView.as_view()),                  #A  perm: access.manage
    path("access-role/update/", AccessRoleUpdateAPIView.as_view()),                  #A  perm: access.manage
    path("access-role/deactivate/", AccessRoleDeactivateAPIView.as_view()),          #A  perm: access.manage
]
