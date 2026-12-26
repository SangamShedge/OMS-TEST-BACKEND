from django.db import models
from django.contrib.auth.models import AbstractUser
from django.conf import settings

from common.fields import EncryptedCharField  # batch 61


# ---------- ROLE MODEL ----------
class Role(models.Model):
    name = models.CharField(max_length=50, unique=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


# ---------- USER MODEL ----------
class User(AbstractUser):
    email = models.EmailField(unique=True)
    mobile = models.CharField(max_length=15, unique=True)
    profile_photo = models.ImageField( upload_to="users/profile/", null=True, blank=True)
    role = models.ForeignKey(Role, on_delete=models.PROTECT, related_name='users', null=True, blank=True)
    # Batch 51: login made by the company (temporary password emailed). True until the person sets their own
    # password (set-password link, change-password, forgot-password reset).
    password_is_temporary = models.BooleanField(default=False)
    temp_password_sent_at = models.DateTimeField(null=True, blank=True)
    temp_password_reminded_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.username

    def save(self, *args, **kwargs):
        # Batch 61b: when the login email changes (own change, HR edit, approved change request, super admin),
        # the linked Google account belonged to the old email: disconnect it at once.
        fields = kwargs.get("update_fields")
        old_email = None
        if self.pk and (fields is None or "email" in fields):
            old_email = type(self).objects.filter(pk=self.pk).values_list("email", flat=True).first()
        super().save(*args, **kwargs)
        if old_email and (old_email or "").strip().lower() != (self.email or "").strip().lower():
            from .google_auth import email_changed
            email_changed(self, old_email)


# ---------- EMAIL OTP MODEL ----------
class EmailOTP(models.Model):
    PURPOSE_CHOICES = [
        ("EMAIL_VERIFICATION", "Email Verification"),
        ("FORGOT_PASSWORD", "Forgot Password"),
        ("LOGIN", "Login"),
        ("CHANGE_EMAIL", "Change Email"),
    ]

    email = models.EmailField(db_index=True)
    otp = models.CharField(max_length=128)      # batch 61: a keyed hash of the code ("h1$..."), never the code itself
    purpose = models.CharField(max_length=30, choices=PURPOSE_CHOICES, null=True, blank=True)
    is_verified = models.BooleanField(default=False)
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    verified_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.email} - {self.purpose}"


# ---------- ORGANIZATION MODEL ----------
class Organization(models.Model):
    """The user's own business/employer workspace."""

    # Basic information
    organization_name = models.CharField(max_length=200, unique=True)
    # Batch 51: company letters (2-4 capitals, unique on the platform), set only by the super admin.
    # Company code = letters + creation date (QS261023); employee codes = letters + counter (QS001).
    code_prefix = models.CharField(max_length=4, unique=True, null=True, blank=True)
    legal_name = models.CharField(max_length=250, blank=True, null=True)
    organization_code = models.CharField(max_length=30, unique=True, blank=True, null=True)

    # Business information
    business_type = models.CharField(max_length=100, blank=True, null=True)
    industry = models.CharField(max_length=100, blank=True, null=True)
    description = models.TextField(blank=True, null=True)

    # Registration and tax information
    registration_number = models.CharField(max_length=100, blank=True, null=True)
    gst_number = models.CharField(max_length=15, blank=True, null=True)
    pan_number = models.CharField(max_length=10, blank=True, null=True)
    cin_number = models.CharField(max_length=21, blank=True, null=True)

    # Contact information
    email = models.EmailField(blank=True, null=True)
    phone_number = models.CharField(max_length=20, blank=True, null=True)
    alternate_phone_number = models.CharField(max_length=20, blank=True, null=True)
    website = models.URLField(blank=True, null=True)

    # Address information
    address_line_1 = models.CharField(max_length=255, blank=True, null=True)
    address_line_2 = models.CharField(max_length=255, blank=True, null=True)
    city = models.CharField(max_length=100, blank=True, null=True)
    district = models.CharField(max_length=100, blank=True, null=True)
    state = models.CharField(max_length=100, blank=True, null=True)
    pincode = models.CharField(max_length=10, blank=True, null=True)
    country = models.CharField(max_length=100, default="India")

    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)

    # Branding
    logo = models.ImageField(upload_to="organizations/logos/", blank=True, null=True)

    # Primary owner / administrator
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_organizations",
        blank=True,
        null=True
    )

    # Audit information
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="organizations_created",
        blank=True,
        null=True
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="organizations_updated",
        blank=True,
        null=True
    )

    # Status and timestamps
    is_active = models.BooleanField(default=True)
    # Batch 50: ACTIVE / SUSPENDED / CLOSED (is_active is kept in step: True only when ACTIVE).
    # Changed by the super admin (directly or by approving the owner's request); see org_status.py.
    STATUS_CHOICES = [("ACTIVE", "Active"), ("SUSPENDED", "Suspended"), ("CLOSED", "Closed")]
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="ACTIVE", db_index=True)
    status_reason = models.TextField(blank=True, default="")
    status_changed_at = models.DateTimeField(null=True, blank=True)
    status_changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                          blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "organization"
        ordering = ["organization_name"]
        verbose_name = "Organization"
        verbose_name_plural = "Organizations"

    def __str__(self):
        return self.organization_name


# ---------- ORGANIZATION MEMBERSHIP MODEL ----------
class OrganizationMembership(models.Model):
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="organization_memberships",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "organization_memberships"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "user"],
                name="unique_organization_user_membership",
            )
        ]


# ---------- DATABASE BACKUP MODEL ----------
class DatabaseBackup(models.Model):
    KIND_CHOICES = [("MANUAL", "Manual"), ("AUTO", "Automatic (daily)")]       # batch 60
    file = models.FileField(upload_to="database_backups/full/")
    file_size = models.PositiveBigIntegerField(default=0)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default="MANUAL", db_index=True)   # batch 60
    duration_seconds = models.PositiveIntegerField(null=True, blank=True)                           # batch 60
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="database_backups"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "database_backups"
        ordering = ["-created_at"]

    def __str__(self):
        return self.file.name


class BackupSettings(models.Model):
    """
    Batch 60: automatic daily database backup (super admin). One row.
    Automatic backups: the storage rule "Database backups" keeps the last N (StoragePolicy.keep_last, default 7).
    Manual backups are kept keep_manual_days days and never push out the automatic ones.
    """
    auto_backup_enabled = models.BooleanField(default=False)
    keep_manual_days = models.PositiveIntegerField(default=30)
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=10, blank=True, default="")      # DONE | FAILED
    last_error = models.TextField(blank=True, default="")
    last_backup = models.ForeignKey(DatabaseBackup, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "backup_settings"

    @classmethod
    def get(cls):
        obj = cls.objects.order_by("id").first()
        return obj or cls.objects.create()


# =========================================================
# BRANCH  (an office of the organization; same legal entity)
# =========================================================
class Branch(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="branches")
    name = models.CharField(max_length=150)
    code = models.CharField(max_length=30, blank=True, null=True)
    address = models.TextField(blank=True, null=True)
    city = models.CharField(max_length=100, blank=True, null=True)
    state = models.ForeignKey("location_master.StateMaster", on_delete=models.SET_NULL, null=True, blank=True, related_name="branches")

    # Attendance geofence. Empty = use the organization location / setting.
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    allowed_radius_meters = models.PositiveIntegerField(null=True, blank=True)

    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="branches_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="branches_updated")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "branches"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "name"], name="unique_branch_name_per_org"),
        ]

    def __str__(self):
        return f"{self.organization} - {self.name}"


# =========================================================
# PERMISSION  (fixed catalog, see permission_catalog.py)
# =========================================================
class Permission(models.Model):
    code = models.CharField(max_length=60, unique=True)
    group = models.CharField(max_length=50)
    label = models.CharField(max_length=150)

    class Meta:
        db_table = "permissions"
        ordering = ["group", "code"]

    def __str__(self):
        return self.code


# =========================================================
# ACCESS ROLE  (per organization: HR Manager, Payroll Manager ...)
# Not the same as accounts.Role (Admin / Employee), which is untouched.
# =========================================================
class AccessRole(models.Model):
    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="access_roles")
    name = models.CharField(max_length=100)
    description = models.CharField(max_length=255, blank=True, null=True)
    permissions = models.ManyToManyField(Permission, through="AccessRolePermission", related_name="access_roles")

    is_active = models.BooleanField(default=True, db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="access_roles_created")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="access_roles_updated")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "access_roles"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["organization", "name"], name="unique_access_role_name_per_org"),
        ]

    def __str__(self):
        return f"{self.organization} - {self.name}"


class AccessRolePermission(models.Model):
    access_role = models.ForeignKey(AccessRole, on_delete=models.CASCADE, related_name="role_permissions")
    permission = models.ForeignKey(Permission, on_delete=models.CASCADE, related_name="role_permissions")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "access_role_permissions"
        constraints = [
            models.UniqueConstraint(fields=["access_role", "permission"], name="unique_access_role_permission"),
        ]

    def __str__(self):
        return f"{self.access_role.name} - {self.permission.code}"


class OrganizationStatusRequest(models.Model):
    """Batch 50: the owner asks the super admin to suspend (DEACTIVATE), close (CLOSE) or reopen (REACTIVATE)
    the company. PENDING -> APPROVED (applied now, or on effective_date) | REJECTED | CANCELLED."""

    TYPE_CHOICES = [("DEACTIVATE", "Deactivate (suspend)"), ("CLOSE", "Close"), ("REACTIVATE", "Reactivate")]
    STATUS_CHOICES = [("PENDING", "Pending"), ("APPROVED", "Approved"), ("REJECTED", "Rejected"),
                      ("CANCELLED", "Cancelled")]

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="status_requests")
    request_type = models.CharField(max_length=12, choices=TYPE_CHOICES)
    reason = models.TextField()
    document = models.FileField(upload_to="organizations/status_requests/", max_length=500, null=True, blank=True)
    effective_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING", db_index=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                     related_name="+")
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    review_note = models.TextField(blank=True, default="")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    applied_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "organization_status_requests"
        ordering = ["-created_at", "-id"]


class OrganizationStatusLog(models.Model):
    """Batch 50: every status change of a company (who, from, to, why)."""

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, related_name="status_logs")
    from_status = models.CharField(max_length=10)
    to_status = models.CharField(max_length=10)
    reason = models.TextField(blank=True, default="")
    request = models.ForeignKey(OrganizationStatusRequest, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="+")
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "organization_status_logs"
        ordering = ["-created_at", "-id"]


class CodeSequence(models.Model):
    """Batch 51: running counters for codes. organization null = platform-wide (PT). year 0 = never resets
    (employee codes); otherwise the 2-digit year of document numbers (EXP260001)."""

    organization = models.ForeignKey(Organization, on_delete=models.CASCADE, null=True, blank=True,
                                     related_name="code_sequences")
    key = models.CharField(max_length=10)
    year = models.PositiveSmallIntegerField(default=0)
    last_value = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "code_sequences"
        constraints = [models.UniqueConstraint(fields=["organization", "key", "year"], name="unique_code_sequence")]


class PasswordSetupToken(models.Model):
    """Batch 51: single-use link to choose one's own password (72 hours). Only a hash of the token is kept."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="password_tokens")
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "password_setup_tokens"


# =========================================================
# BATCH 57: SECURITY SETTINGS, 2-STEP SIGN-IN, LOCKOUT
# =========================================================
TWO_FA_CHOICES = [("OFF", "Off"), ("OPTIONAL", "Each person decides"), ("REQUIRED", "Required")]


class CompanySecuritySettings(models.Model):
    organization = models.OneToOneField(Organization, on_delete=models.CASCADE, related_name="security_settings")
    admin_2fa = models.CharField(max_length=10, choices=TWO_FA_CHOICES, default="OPTIONAL")
    employee_2fa = models.CharField(max_length=10, choices=TWO_FA_CHOICES, default="OFF")
    trust_device_days = models.PositiveIntegerField(default=30)      # 0 = ask every time
    password_min_length = models.PositiveIntegerField(default=8)
    password_require_mix = models.BooleanField(default=False)        # upper + lower + digit + symbol
    password_expiry_days = models.PositiveIntegerField(default=0)    # 0 = never
    lockout_attempts = models.PositiveIntegerField(default=5)        # 0 = never lock
    lockout_minutes = models.PositiveIntegerField(default=15)
    idle_timeout_minutes = models.PositiveIntegerField(default=0)    # 0 = off
    max_devices = models.PositiveIntegerField(default=0)             # 0 = no limit
    # Batch 61: which 2-step methods people may use; Google sign-in
    allow_email_2fa = models.BooleanField(default=True)       # code by email (also the fallback for app users)
    allow_app_2fa = models.BooleanField(default=True)         # authenticator app (Google Authenticator etc.)
    allow_google_login = models.BooleanField(default=True)
    # Batch 64b: forgot password also asks the authenticator code (only people whose sign-in uses the app). Off =
    # email code only for everyone.
    reset_requires_app_code = models.BooleanField(default=False)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "company_security_settings"


class PlatformSecuritySettings(models.Model):
    """One row: super admin sign-in rules and platform-wide rules for companies."""
    superadmin_2fa = models.BooleanField(default=False)
    superadmin_trust_device_days = models.PositiveIntegerField(default=7)
    force_admin_2fa = models.BooleanField(default=False)     # every company's admins must use 2-step sign-in
    lockout_attempts = models.PositiveIntegerField(default=5)   # for logins without a company (super admins)
    lockout_minutes = models.PositiveIntegerField(default=15)
    password_min_length = models.PositiveIntegerField(default=8)
    google_login_enabled = models.BooleanField(default=True)      # batch 61: platform switch for "Continue with Google"
    google_signup_enabled = models.BooleanField(default=True)     # batch 61: company sign-up with Google
    superadmin_reset_app_code = models.BooleanField(default=False)   # batch 64b: same as the company switch, for SU
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "platform_security_settings"

    @classmethod
    def get(cls):
        obj = cls.objects.order_by("id").first()
        return obj or cls.objects.create()


class UserSecurity(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="security")
    two_factor_enabled = models.BooleanField(default=False)     # own choice when the company says OPTIONAL
    failed_logins = models.PositiveIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    password_changed_at = models.DateTimeField(null=True, blank=True)
    last_activity_at = models.DateTimeField(null=True, blank=True)
    signed_out_at = models.DateTimeField(null=True, blank=True)    # tokens issued before this stop working
    # Batch 61: authenticator app + reset by the admin
    METHOD_CHOICES = [("EMAIL", "Code by email"), ("APP", "Authenticator app")]
    two_factor_method = models.CharField(max_length=5, choices=METHOD_CHOICES, default="EMAIL")
    totp_secret = EncryptedCharField(max_length=64, blank=True, default="", storage_length=255)
    totp_pending_secret = EncryptedCharField(max_length=64, blank=True, default="", storage_length=255)
    totp_pending_at = models.DateTimeField(null=True, blank=True)
    totp_confirmed_at = models.DateTimeField(null=True, blank=True)
    totp_last_step = models.BigIntegerField(null=True, blank=True)    # last accepted 30-second step (no reuse)
    skip_2fa_until = models.DateTimeField(null=True, blank=True)      # one sign-in without the code (admin reset)

    class Meta:
        db_table = "user_security"


class LoginChallenge(models.Model):
    token = models.CharField(max_length=64, unique=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    code_hash = models.CharField(max_length=200)
    expires_at = models.DateTimeField()
    attempts = models.PositiveIntegerField(default=0)
    resends = models.PositiveIntegerField(default=0)
    last_sent_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    ip = models.CharField(max_length=45, blank=True)
    user_agent = models.CharField(max_length=300, blank=True)
    channel = models.CharField(max_length=5, default="EMAIL")          # batch 61: EMAIL | APP
    email_failed = models.BooleanField(default=False)                  # batch 61: the code email could not be sent
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "login_challenges"


class RecoveryCode(models.Model):
    """Batch 61: one-time codes for when the authenticator phone is lost (stored as hashes)."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    code_hash = models.CharField(max_length=200)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "recovery_codes"


class SocialLogin(models.Model):
    """Batch 61: a Google account linked to a login (by Google's user id, not only the email)."""
    PROVIDER_CHOICES = [("GOOGLE", "Google")]
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="social_logins")
    provider = models.CharField(max_length=10, choices=PROVIDER_CHOICES, default="GOOGLE")
    subject = models.CharField(max_length=255)                 # Google "sub"
    email = models.EmailField()
    linked_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "social_logins"
        constraints = [models.UniqueConstraint(fields=["provider", "subject"], name="unique_social_subject"),
                       models.UniqueConstraint(fields=["user", "provider"], name="unique_social_user_provider")]


class TrustedDevice(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="trusted_devices")
    token_hash = models.CharField(max_length=64, unique=True)       # sha256 of the device token
    expires_at = models.DateTimeField()
    revoked = models.BooleanField(default=False)
    user_agent = models.CharField(max_length=300, blank=True)
    ip = models.CharField(max_length=45, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "trusted_devices"
        ordering = ["-created_at", "-id"]


class AppVersion(models.Model):
    """
    Batch 62: mobile app versions (super admin). Apps send X-App-Platform / X-App-Version on every call and ask
    accounts/app-version/check/ at start-up. Below min_supported_version every API answers 426 UPDATE_REQUIRED;
    below latest_version the app may show an optional "update available".
    """
    PLATFORM_CHOICES = [("EMPLOYEE_ANDROID", "Employee app (Android)"), ("EMPLOYEE_IOS", "Employee app (iOS)"),
                        ("ADMIN_ANDROID", "Admin app (Android)"), ("ADMIN_IOS", "Admin app (iOS)"),
                        ("KIOSK_ANDROID", "Kiosk app (Android)"), ("KIOSK_IOS", "Kiosk app (iOS)")]
    platform = models.CharField(max_length=20, choices=PLATFORM_CHOICES, unique=True)
    latest_version = models.CharField(max_length=20, blank=True, default="")
    min_supported_version = models.CharField(max_length=20, blank=True, default="")
    store_url = models.URLField(blank=True, default="")
    message = models.CharField(max_length=300, blank=True, default="")          # optional update text
    force_message = models.CharField(max_length=300, blank=True, default="")    # required update text
    is_active = models.BooleanField(default=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "app_versions"
        ordering = ["platform"]
