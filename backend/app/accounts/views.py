from common.pagination import page_or_cap
import os
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.hashers import make_password, check_password
from django.contrib.auth import authenticate
from django.db import IntegrityError
from django.db import transaction
from django.http import FileResponse
from django.utils import timezone
from django.db.models import Count, Q

from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken, TokenError
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.throttling import AnonRateThrottle

from .services import is_super_admin, send_otp_email, send_user_registration_email, seed_organization_defaults
from common.s3_utils import (
    upload_to_s3,
    update_s3_file,
    delete_from_s3,
)
from common.code_generators import generate_organization_code

from .models import (
    User, Role, EmailOTP, Organization, OrganizationMembership, DatabaseBackup,
    AccessRole, AccessRolePermission, Branch, Permission,
)
from .serializers import (
    UserSerializer,
    UserCreateSerializer,
    UserUpdateSerializer,
    MyProfileUpdateSerializer,
    SendOTPSerializer,
    VerifyOTPSerializer,
    ForgotPasswordSerializer,
    RoleSerializer,
    OrganizationSerializer,
    DatabaseBackupSerializer,
    DatabaseBackupDownloadSerializer,
    DatabaseBackupRestoreSerializer,
    AccessRoleSerializer, AccessRoleWriteSerializer, BranchSerializer,
    BranchWriteSerializer, PermissionSerializer,
)

from .backup_services import (
    create_database_backup,
    restore_database_from_upload,
)

from app.communications.notification_service import notify
from app.audit.services import log_activity
from common.permissions import OrgAPIView, require_perm
from common.services import get_user_organization
from common.links import public_base, public_url  # batch 64

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# AUTHENTICATION
# ----------------------------------------------------------------------

class LoginRateThrottle(AnonRateThrottle):
    scope = 'login'

class _FlexibleRateMixin:
    """
    Batch 21: DRF only understands "5/m", "5/h"... A rate like "5/10minutes"
    (settings otp_send / otp_verify) made DRF raise KeyError -> every
    send-otp / verify-otp call failed with 500. This accepts "<n>/<k><unit>",
    e.g. "5/10minutes", "5/10m", "3/hour".
    """

    def parse_rate(self, rate):
        import re

        if rate is None:
            return (None, None)
        num, period = rate.split("/")
        match = re.match(r"^\s*(\d*)\s*([smhd])", period.strip().lower())
        if not match:
            return super().parse_rate(rate)
        count = int(match.group(1) or 1)
        unit = {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
        return (int(num), count * unit)


class OTPSendRateThrottle(_FlexibleRateMixin, AnonRateThrottle):
    scope = 'otp_send'

class OTPVerifyRateThrottle(_FlexibleRateMixin, AnonRateThrottle):
    scope = 'otp_verify'

# Batch 21: forgot-password must follow a verified OTP within this window.
RESET_WINDOW_MINUTES = 10



def _super_admin_only(request):
    """Batch 52d: 403 unless the caller is the super admin (these endpoints were open to any signed-in user)."""
    if is_super_admin(request.user):
        return None
    return Response({"status": False, "message": "Only the platform super admin can do this.", "data": None},
                    status=status.HTTP_403_FORBIDDEN)

def logout_all_sessions(user, keep_jti=None):
    """Blacklist every unexpired refresh token of `user` (except keep_jti). Returns how many."""
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

    count = 0
    tokens = OutstandingToken.objects.filter(user=user, expires_at__gt=timezone.now())
    if keep_jti:
        tokens = tokens.exclude(jti=keep_jti)
    for token in tokens:
        _, created = BlacklistedToken.objects.get_or_create(token=token)
        count += int(created)
    return count


def deactivate_device_tokens(user, token=None):
    """Stop push notifications to one device (token) or to all of the user's devices."""
    from app.communications.models import DeviceToken

    qs = DeviceToken.objects.filter(user=user, is_active=True)
    if token:
        qs = qs.filter(token=token)
    return qs.update(is_active=False)


class PasswordResetRateThrottle(AnonRateThrottle):
    scope = 'password_reset'

class RegisterRateThrottle(AnonRateThrottle):
    scope = 'register'


# ----------------------------------------------------------------------
# AUTHENTICATION
# ----------------------------------------------------------------------

class RegisterAPIView(APIView):
    """
    API endpoint to register a new user.

    - Accepts user data and an optional profile photo.
    - Uploads the photo to S3 before creating the user.
    - Sends a welcome email with credentials.
    - Logs the action and handles failures gracefully.
    """

    permission_classes = [IsAuthenticated]   # batch 52d: super admin only (was public)
    # throttle_classes = [RegisterRateThrottle]

    def post(self, request):
        denied = _super_admin_only(request)  # batch 52d: platform accounts / roles are super admin only
        if denied:
            return denied
        data = request.data.copy()
        profile_photo = request.FILES.get("profile_photo")

        # Remove file from data so the serializer doesn't try to process it
        data.pop("profile_photo", None)

        serializer = UserCreateSerializer(data=data)
        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        plain_password = serializer.validated_data["password"]
        profile_photo_path = None

        try:
            if profile_photo:
                profile_photo_path = upload_to_s3(
                    file=profile_photo,
                    folder="users/profile"
                )

            user = serializer.save(
                profile_photo=profile_photo_path
            )

            log_activity(
                request=request,
                action="CREATE",
                module="USER",
                object_type="User",
                object_id=user.id,
                description=f"User '{user.username}' created.",
                new_data=UserSerializer(user).data,
            )

            email_sent = True
            try:
                send_user_registration_email(
                    user=user,
                    plain_password=plain_password
                )
            except Exception:
                email_sent = False

            message = "User registered successfully."
            if email_sent:
                message = (
                    "User registered successfully. "
                    "Login credentials sent to user's email."
                )
            else:
                message = (
                    "User registered successfully, "
                    "but registration email could not be sent."
                )

            return Response(
                {
                    "status": True,
                    "message": message,
                    "data": UserSerializer(user).data,
                },
                status=status.HTTP_201_CREATED,
            )

        except Exception:
            if profile_photo_path:
                delete_from_s3(profile_photo_path)

            return Response(
                {
                    "status": False,
                    "message": "Unable to register user.",
                    "data": None,
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )



class LoginAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [LoginRateThrottle]

    def post(self, request):
        username_or_email = request.data.get("username")
        password = request.data.get("password")

        if not username_or_email or not password:
            return Response(
                {
                    "status": False,
                    "message": "Username/email and password are required.",
                    "data": None,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Check whether the input is an email or username
        user = User.objects.filter(
            username__iexact=username_or_email
        ).first()
        
        if user is None:
            user = User.objects.filter(
                email__iexact=username_or_email
            ).first()

        if user is None:
            # Batch 41: failed sign-ins are audited (platform level: no known user / company)
            log_activity(request=request, action="LOGIN_FAILED", module="AUTH", object_type="User",
                         description=f"Failed sign-in: no account for '{str(username_or_email)[:80]}'.")
            return Response(
                {
                    "status": False,
                    "message": "Invalid username/email or password.",
                    "data": None,
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # Batch 57: locked after too many wrong passwords
        from . import security as _sec
        try:
            _sec.check_locked(user)
        except _sec.SecurityError as exc:
            return Response({"status": False, "message": exc.message, "data": exc.data}, status=exc.http_status)

        # Authenticate using the actual username
        authenticated_user = authenticate(
            request=request,
            username=user.username,
            password=password,
        )

        if authenticated_user is None:
            log_activity(request=request, user=user, action="LOGIN_FAILED", module="AUTH", object_type="User",
                         object_id=user.id, description=f"Failed sign-in for '{user.username}': wrong password.")
            locked = _sec.register_failure(user) if user.is_active else None      # batch 57
            if locked:
                return Response({"status": False, "message": locked, "data": {"reason": "LOCKED"}},
                                status=status.HTTP_403_FORBIDDEN)
            return Response(
                {
                    "status": False,
                    "message": "Invalid username/email or password.",
                    "data": None,
                },
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if not authenticated_user.is_active:
            log_activity(request=request, user=authenticated_user, action="LOGIN_FAILED", module="AUTH",
                         object_type="User", object_id=authenticated_user.id,
                         description=f"Failed sign-in for '{authenticated_user.username}': account inactive.")
            return Response(
                {
                    "status": False,
                    "message": "Your account is inactive.",
                    "data": None,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        # Batch 50: people of a suspended / closed company (not its owner) cannot sign in.
        from .org_status import effective_status, sign_in_block
        blocked = sign_in_block(authenticated_user)
        if blocked:
            message, org = blocked
            log_activity(request=request, user=authenticated_user, action="LOGIN_FAILED", module="AUTH",
                         object_type="User", object_id=authenticated_user.id,
                         description=f"Failed sign-in for '{authenticated_user.username}': company not active.")
            return Response(
                {
                    "status": False,
                    "message": message,
                    "data": {"organization_status": {"id": org.id, "name": org.organization_name,
                                                     "status": effective_status(org)}},
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        _sec.register_success(authenticated_user)
        return two_step_or_finish(request, authenticated_user)



class RefreshTokenAPIView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):

        refresh_token = request.data.get("refresh")

        if not refresh_token:
            return Response({
                "status": False,
                "message": "Refresh token is required.",
                "data": None
            }, status=status.HTTP_400_BAD_REQUEST)

        try:
            refresh = RefreshToken(refresh_token)

            user_id = refresh.payload.get("user_id")

            user = User.objects.filter(
                id=user_id,
                is_active=True
            ).first()

            if not user:
                return Response({
                    "status": False,
                    "message": "User not found or inactive.",
                    "data": None
                }, status=status.HTTP_401_UNAUTHORIZED)

            # Batch 50: stopped company -> no new tokens (except its owner)
            from .org_status import sign_in_block
            blocked = sign_in_block(user)
            if blocked:
                return Response({
                    "status": False,
                    "message": blocked[0],
                    "data": None
                }, status=status.HTTP_403_FORBIDDEN)

            # Generate new access token
            access_token = str(refresh.access_token)

            # Rotate refresh token
            refresh.blacklist()

            new_refresh = RefreshToken.for_user(user)

            return Response({
                "status": True,
                "message": "Token refreshed successfully.",
                "data": {
                    "access": access_token,
                    "refresh": str(new_refresh)
                }
            }, status=status.HTTP_200_OK)

        except TokenError:
            return Response({
                "status": False,
                "message": "Invalid or expired refresh token. Please login again.",
                "data": None
            }, status=status.HTTP_401_UNAUTHORIZED)


class ChangePasswordAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        old_password = request.data.get("old_password")
        new_password = request.data.get("new_password")
        confirm_password = request.data.get("confirm_password")

        # Validate required fields
        if not old_password:
            return Response(
                {"status": False, "message": "Old password is required.", "data": None},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not new_password:
            return Response(
                {"status": False, "message": "New password is required.", "data": None},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not confirm_password:
            return Response(
                {"status": False, "message": "Confirm password is required.", "data": None},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Verify old password
        if not user.check_password(old_password):
            return Response(
                {"status": False, "message": "Old password is incorrect.", "data": None},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Check new passwords match
        if new_password != confirm_password:
            return Response(
                {"status": False, "message": "New password and confirm password do not match.", "data": None},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Prevent using the same password
        if user.check_password(new_password):
            return Response(
                {"status": False, "message": "New password cannot be the same as old password.", "data": None},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Run Django password validators
        # try:
        #     validate_password(new_password, user=user)
        # except ValidationError as error:
        #     return Response(
        #         {"status": False, "message": "Password validation failed.", "errors": error.messages},
        #         status=status.HTTP_400_BAD_REQUEST,
        #     )

        # Batch 57: the company's password rules
        from . import security as _sec
        rule_errors = _sec.password_errors(user, new_password)
        if rule_errors:
            return Response({"status": False, "message": " ".join(rule_errors), "errors": {"new_password": rule_errors},
                             "data": None}, status=status.HTTP_400_BAD_REQUEST)

        # Update password
        user.set_password(new_password)
        user.password_is_temporary = False          # batch 51
        user.save(update_fields=["password", "password_is_temporary", "updated_at"])
        _sec.mark_password_changed(user)            # batch 57
        # Batch 21: every refresh token of this user stops working; the
        # response already says "Please login again".
        logout_all_sessions(user)

        # --- Audit Logging ---
        log_activity(
            request=request,
            action="PASSWORD_CHANGE",
            module="USER",
            object_type="User",
            object_id=user.id,
            description=f"User '{user.username}' changed password.",
            # No old_data/new_data to avoid exposing passwords
        )

        # ---- Notify user that their password was changed ----
        _user = user
        transaction.on_commit(lambda: notify(
            users=_user,
            event_code="PASSWORD_CHANGED",
            title="Password changed",
            body=(
                "Your password was changed just now. "
                "If this wasn't you, contact your admin immediately."
            ),
            reference_type=None,
            reference_id=None,
            priority="HIGH",
        ))

        return Response(
            {"status": True, "message": "Password changed successfully. Please login again.", "data": None},
            status=status.HTTP_200_OK,
        )


class ForgotPasswordAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetRateThrottle]

    def post(self, request):
        serializer = ForgotPasswordSerializer(data=request.data)

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        email = serializer.validated_data["email"]
        new_password = serializer.validated_data["new_password"]

        # Batch 21: a password can only be reset with an OTP for this email
        # that was verified (verify-otp) in the last RESET_WINDOW_MINUTES. The
        # OTP is used once. Same answer for an unknown email (no account probing).
        not_verified = Response(
            {
                "status": False,
                "message": "OTP verification required. Verify the OTP sent to your email, then try again.",
                "data": None,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

        try:
            with transaction.atomic():
                otp_record = (
                    EmailOTP.objects.select_for_update()
                    .filter(
                        email__iexact=email,
                        is_verified=True,
                        verified_at__gte=timezone.now() - timedelta(minutes=RESET_WINDOW_MINUTES),
                    )
                    .filter(Q(purpose="FORGOT_PASSWORD") | Q(purpose__isnull=True) | Q(purpose=""))
                    .order_by("-verified_at")
                    .first()
                )
                user = User.objects.filter(email__iexact=email, is_active=True).first()
                if otp_record is None or user is None:
                    return not_verified
                from . import security as _sec              # batch 57: password rules
                if _sec.reset_needs_app(user):              # batch 64 / 64b: authenticator / recovery code too
                    totp = str(request.data.get("totp_code") or "").strip().replace(" ", "")
                    rcode = str(request.data.get("recovery_code") or "").strip()
                    if not totp and not rcode:
                        return Response({"status": False, "message": "Enter the code from your authenticator app "
                                         "or a recovery code.", "errors": {"totp_code": ["Required."]},
                                         "data": {"second_step": _sec.reset_second_step(user)}},
                                        status=status.HTTP_400_BAD_REQUEST)
                    ok = _sec.check_app_code(user, totp) if totp else _sec.use_recovery_code(user, rcode)
                    if not ok:
                        otp_record.attempts += 1
                        left = 5 - otp_record.attempts
                        if left <= 0:
                            otp_record.delete()
                            msg = "Too many wrong codes. Start again and request a new email code."
                        else:
                            otp_record.save(update_fields=["attempts"])
                            msg = f"Wrong code. {left} tries left."
                        return Response({"status": False, "message": msg, "data": {"remaining_attempts": max(left, 0)},
                                         "errors": {"recovery_code" if not totp else "totp_code": [msg]}},
                                        status=status.HTTP_400_BAD_REQUEST)
                rule_errors = _sec.password_errors(user, new_password)
                if rule_errors:
                    return Response({"status": False, "message": " ".join(rule_errors),
                                     "errors": {"new_password": rule_errors}, "data": None},
                                    status=status.HTTP_400_BAD_REQUEST)

                user.set_password(new_password)
                user.password_is_temporary = False          # batch 51
                user.save(update_fields=["password", "password_is_temporary", "updated_at"])
                _sec.mark_password_changed(user)
                _sec.unlock(user)                           # a reset also clears a lockout

                # Single use: every verified reset OTP of this email is spent.
                EmailOTP.objects.filter(email__iexact=email, is_verified=True).filter(
                    Q(purpose="FORGOT_PASSWORD") | Q(purpose__isnull=True) | Q(purpose="")
                ).delete()
                logged_out = logout_all_sessions(user)

            log_activity(
                request=request,
                user=user,
                action="PASSWORD_RESET",
                module="AUTH",
                object_type="User",
                object_id=user.id,
                description=f"Password reset for user '{user.username}' ({logged_out} session(s) ended).",
            )

            # ---- Notify user that their password was reset ----
            _user = user
            transaction.on_commit(lambda: notify(
                users=_user,
                event_code="PASSWORD_RESET_SUCCESSFUL",
                title="Password reset",
                body=(
                    "Your password was reset just now. "
                    "If this wasn't you, contact your admin immediately."
                ),
                reference_type=None,
                reference_id=None,
                priority="HIGH",
            ))

            return Response(
                {
                    "status": True,
                    "message": "Password reset successfully. Please login with your new password.",
                    "data": None,
                },
                status=status.HTTP_200_OK,
            )

        except Exception:
            return Response(
                {
                    "status": False,
                    "message": "Unable to reset password. Please try again.",
                    "data": None,
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


# ----------------------------------------------------------------------
# MY PROFILE
# ----------------------------------------------------------------------

class MyProfileAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = (
            User.objects
            .select_related("role")
            .get(id=request.user.id)
        )

        data = UserSerializer(user).data
        data.update(build_access_profile(request, user))

        return Response(
            {
                "status": True,
                "message": "Profile fetched successfully.",
                "data": data,
            },
            status=status.HTTP_200_OK,
        )


def build_access_profile(request, user):
    """
    Additive my-profile fields (batch 1). Never fails the request:
    users without an organization (e.g. super admin) get nulls.
    """
    from common.services import get_user_organization
    from common.permissions import get_permission_codes, get_user_employee, is_org_owner

    profile = {
        "account_role": user.role.name if user.role else None,
        "is_org_owner": False,
        "organization": None,
        "employee": None,
        "access_role": None,
        "permissions": [],
    }

    organization, error = get_user_organization(request)
    # Batch 51: still on the temporary password from the welcome email -> app shows a tip
    profile["password_is_temporary"] = bool(getattr(user, "password_is_temporary", False))
    # Batch 57: password older than the company's expiry -> the app asks for a new one
    try:
        from .security import password_change_required
        profile["password_change_required"] = password_change_required(user)
    except Exception:
        profile["password_change_required"] = False
    # Batch 50: company status (ACTIVE / SUSPENDED / CLOSED) for the screen to show
    from .org_status import inactive_membership_org, status_brief
    if organization is not None:
        profile["organization_status"] = status_brief(organization, user)
    else:
        stopped = inactive_membership_org(user)
        profile["organization_status"] = status_brief(stopped, user) if stopped else None
    if error or organization is None:
        return profile

    profile["organization"] = {"id": organization.id, "name": organization.organization_name}
    profile["is_org_owner"] = is_org_owner(user, organization)
    profile["permissions"] = get_permission_codes(user, organization)
    # Batch 54: plan access (modules switched on, read-only) so the apps hide what the plan does not include
    from django.apps import apps as _apps
    if _apps.is_installed("app.subscriptions"):
        from app.subscriptions.services import public_access
        profile["plan_access"] = public_access(organization)
        from app.subscriptions.services import legal_flags
        profile["plan_access"]["legal_to_accept"] = legal_flags(user, organization)   # batch 56
        from app.subscriptions.legal import status_for as _legal_status
        profile["legal"] = _legal_status(user, organization)                         # batch 62

    employee = get_user_employee(user, organization)
    if employee:
        def ref(obj, attr="name"):
            return {"id": obj.id, "name": getattr(obj, attr)} if obj else None

        manager = employee.reports_to
        profile["employee"] = {
            "id": employee.id,
            "employee_code": employee.employee_code,
            "full_name": " ".join(p for p in [employee.first_name, employee.middle_name, employee.last_name] if p),
            "branch": ref(employee.branch),
            "department": ref(employee.department_ref) or (
                {"id": None, "name": employee.department} if employee.department else None),
            "designation": ref(employee.designation_ref) or (
                {"id": None, "name": employee.designation} if employee.designation else None),
            "reports_to": (
                {"id": manager.id, "full_name": f"{manager.first_name} {manager.last_name}".strip()}
                if manager else None
            ),
        }
        if employee.access_role and employee.access_role.is_active:
            profile["access_role"] = ref(employee.access_role)

    # Batch 32: reporting manager block (the app shows manager pages only when is_reporting_manager).
    profile["reporting_manager"] = _reporting_manager_block(request, organization, employee)
    # Batch 59: how attendance is taken + the punch rules (the app decides camera / GPS / punch button from it)
    profile["attendance"] = _attendance_block(request, organization, employee)
    return profile


def _attendance_block(request, organization, employee):
    try:
        from app.attendance.services import get_attendance_settings
        from common.permissions import has_perm
        st = get_attendance_settings(organization)
        mode = getattr(st, "attendance_mode", "PUNCH") or "PUNCH"
        return {"mode": mode, "can_punch": mode != "MANUAL" and employee is not None,
                "can_mark_manual": bool(has_perm(request, organization, "attendance.correct")),
                "photo_required": bool(st.photo_required), "location_required": bool(st.location_required),
                "allowed_radius_meters": st.allowed_radius_meters}
    except Exception:                                          # noqa: BLE001 - never break login
        return None


def _reporting_manager_block(request, organization, employee):
    from common.permissions import RM_ELIGIBLE_CODES, reporting_manager
    block = {"enabled": False, "reach": "DIRECT", "is_reporting_manager": False, "direct_reports": 0,
             "team_size": 0, "pending_approvals": 0, "rm_permissions": []}
    try:
        info = reporting_manager(request, organization)
        block["enabled"], block["reach"] = info["enabled"], info["reach"]
        if employee is None:
            return block
        from app.employees.models import Employee
        block["direct_reports"] = Employee.objects.filter(organization=organization, reports_to=employee,
                                                          is_active=True).exclude(pk=employee.pk).count()
        block["team_size"] = max(len(info["team_ids"]) - 1, 0) if info["active"] else 0
        block["is_reporting_manager"] = bool(info["active"])
        if info["active"]:
            from app.approvals.team import team_pending
            block["pending_approvals"] = team_pending(request, organization)["total"]
            from common.permissions import get_permission_codes, role_covers_flow
            role = set(get_permission_codes(request.user, organization))
            block["rm_permissions"] = sorted(c for c in RM_ELIGIBLE_CODES if not role_covers_flow(role, c))
    except Exception:
        pass
    return block


def _remove_user_photo(request, user, old_path):
    """Batch 61b: {remove_profile_photo: true} clears the login's profile picture and deletes the file.
    A new file sent in the same request wins (this is not called then)."""
    flag = request.data.get("remove_profile_photo")
    if not (flag is True or str(flag).strip().lower() in ("1", "true", "yes")) or not old_path:
        return False
    user.profile_photo = None
    user.save(update_fields=["profile_photo"])
    transaction.on_commit(lambda: _quiet_delete(old_path))
    return True


def _quiet_delete(path):
    """Delete a stored file; a storage error is logged, never shown to the person (the change is saved)."""
    try:
        delete_from_s3(path)
    except Exception:                                          # noqa: BLE001 - delete_from_s3 logs it
        pass


class MyProfileUpdateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user

        old_data = UserSerializer(user).data.copy()

        data = request.data.copy()

        data.pop("profile_photo", None)

        # Batch 45: an employee's name / login email / mobile change only through a correction request
        # (employees/change-requests/create/). Sending the same value is fine.
        from app.employees.models import Employee as _Emp
        if _Emp.objects.filter(user=user, is_active=True).exists():
            locked = {}
            for f in ("first_name", "last_name", "email", "mobile"):
                if f in data:
                    new = str(data.get(f) or "").strip()
                    cur = str(getattr(user, f) or "").strip()
                    if (new.lower() if f == "email" else new) != (cur.lower() if f == "email" else cur):
                        locked[f] = ["Employees change this through a correction request to HR."]
            if locked:
                return Response({"status": False, "message": "Send a correction request to change these details.",
                                 "errors": locked}, status=status.HTTP_400_BAD_REQUEST)

        old_profile_photo = (
            user.profile_photo.name
            if user.profile_photo
            else None
        )

        serializer = MyProfileUpdateSerializer(
            user,
            data=data,
            partial=True
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        new_profile_photo = request.FILES.get("profile_photo")
        new_profile_photo_path = None

        try:
            if new_profile_photo:
                new_profile_photo_path = upload_to_s3(
                    file=new_profile_photo,
                    folder="users/profile"
                )

            if new_profile_photo_path:
                user = serializer.save(profile_photo=new_profile_photo_path)
            else:
                user = serializer.save()

            if (
                new_profile_photo_path
                and old_profile_photo
                and old_profile_photo != new_profile_photo_path
            ):
                delete_from_s3(old_profile_photo)
            elif not new_profile_photo_path:
                _remove_user_photo(request, user, old_profile_photo)     # batch 61b: remove_profile_photo

            log_activity(
                request=request,
                action="UPDATE",
                module="USER",
                object_type="User",
                object_id=user.id,
                description=f"User '{user.username}' updated own profile.",
                old_data=old_data,
                new_data=UserSerializer(user).data,
            )

            return Response(
                {
                    "status": True,
                    "message": "Profile updated successfully.",
                    "data": UserSerializer(user).data,
                },
                status=status.HTTP_200_OK,
            )

        except Exception:
            # Delete newly uploaded file if update fails
            if new_profile_photo_path:
                delete_from_s3(new_profile_photo_path)

            return Response(
                {
                    "status": False,
                    "message": "Unable to update profile.",
                    "data": None,
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


# ----------------------------------------------------------------------
# OTP
# ----------------------------------------------------------------------

class SendOTPAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [OTPSendRateThrottle]

    def post(self, request):
        serializer = SendOTPSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        email = serializer.validated_data["email"]
        purpose = serializer.validated_data.get("purpose")

        # Expire any previous unverified OTPs for this email/purpose
        EmailOTP.objects.filter(
            email=email,
            purpose=purpose,
            is_verified=False,
            expires_at__gt=timezone.now(),
        ).update(expires_at=timezone.now())

        # Generate 6-digit OTP
        otp = f"{secrets.randbelow(1000000):06d}"

        # Create OTP record (batch 61: only a keyed hash of the code is stored; expires in 5 minutes)
        from .security import otp_hash
        otp_record = EmailOTP.objects.create(
            email=email,
            purpose=purpose,
            otp=otp_hash(email, otp),
            expires_at=timezone.now() + timedelta(minutes=5),
        )

        # Send OTP via email (batch 41: branded template, purpose-specific wording)
        try:
            send_otp_email(email, otp, purpose, minutes=5)
        except Exception:
            # Expire the OTP if email fails
            otp_record.expires_at = timezone.now()
            otp_record.save(update_fields=["expires_at"])
            return Response(
                {
                    "status": False,
                    "message": "Unable to send OTP. Please try again.",
                    "data": None,
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return Response(
            {
                "status": True,
                "message": "OTP sent successfully.",
                "data": {"expires_at": otp_record.expires_at},
            },
            status=status.HTTP_200_OK,
        )


class VerifyOTPAPIView(APIView):
    permission_classes = [AllowAny]
    throttle_classes = [OTPVerifyRateThrottle]

    MAX_ATTEMPTS = 5

    def post(self, request):
        serializer = VerifyOTPSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        email = serializer.validated_data["email"]
        otp = serializer.validated_data["otp"]
        purpose = serializer.validated_data.get("purpose")

        # Get the latest unverified OTP for this email/purpose
        otp_record = (
            EmailOTP.objects
            .filter(email=email, purpose=purpose, is_verified=False)
            .order_by("-created_at")
            .first()
        )

        if not otp_record:
            return Response(
                {
                    "status": False,
                    "message": "No OTP found. Please request a new OTP.",
                    "data": None,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Check expiration
        if timezone.now() >= otp_record.expires_at:
            return Response(
                {
                    "status": False,
                    "message": "OTP has expired. Please request a new OTP.",
                    "data": None,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Check attempt limit
        if otp_record.attempts >= self.MAX_ATTEMPTS:
            return Response(
                {
                    "status": False,
                    "message": "Maximum OTP attempts exceeded. Please request a new OTP.",
                    "data": None,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Verify OTP (batch 61: compared with the stored hash)
        from .security import otp_matches
        if not otp_matches(otp_record, otp):
            otp_record.attempts += 1
            otp_record.save(update_fields=["attempts"])
            remaining_attempts = max(0, self.MAX_ATTEMPTS - otp_record.attempts)
            return Response(
                {
                    "status": False,
                    "message": "Invalid OTP.",
                    "data": {"remaining_attempts": remaining_attempts},
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Mark OTP as verified
        otp_record.is_verified = True
        otp_record.verified_at = timezone.now()
        otp_record.attempts = 0                     # batch 64: second-step tries start fresh
        otp_record.save(update_fields=["is_verified", "verified_at", "attempts"])

        data = None
        if purpose in (None, "", "FORGOT_PASSWORD"):    # batch 64: authenticator step for password reset
            from .security import reset_second_step
            data = {"second_step": reset_second_step(
                User.objects.filter(email__iexact=email, is_active=True).first())}

        return Response(
            {
                "status": True,
                "message": "OTP verified successfully.",
                "data": data,
            },
            status=status.HTTP_200_OK,
        )


# ----------------------------------------------------------------------
# USER MANAGEMENT
# ----------------------------------------------------------------------

class UserListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        denied = _super_admin_only(request)  # batch 52d: platform accounts / roles are super admin only
        if denied:
            return denied
        # Batch 52d: {status? ACTIVE (default) | INACTIVE | ALL, search? (name, username, email, mobile)}
        want = str(request.data.get("status") or "ACTIVE").upper()
        users = User.objects.select_related("role").order_by("-id")
        if want == "ACTIVE":
            users = users.filter(is_active=True)
        elif want == "INACTIVE":
            users = users.filter(is_active=False)
        elif want != "ALL":
            return Response({"status": False, "message": "status must be ACTIVE, INACTIVE or ALL.", "data": None},
                            status=status.HTTP_400_BAD_REQUEST)
        term = str(request.data.get("search") or "").strip()
        if term:
            users = users.filter(Q(username__icontains=term) | Q(email__icontains=term) | Q(mobile__icontains=term)
                                 | Q(first_name__icontains=term) | Q(last_name__icontains=term))
        _rows, _pagination = page_or_cap(request, users)  # batch 52: page / safety cap
        serializer = UserSerializer(_rows, many=True)
        _resp = Response(
            {
                "status": True,
                "message": "Accounts fetched successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp


class UserDetailAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        denied = _super_admin_only(request)  # batch 52d: platform accounts / roles are super admin only
        if denied:
            return denied
        user_id = request.data.get("id")
        if not user_id:
            return Response(
                {
                    "status": False,
                    "message": "Account id is required.",
                    "data": None,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            user = User.objects.select_related("role").get(id=user_id, is_active=True)
        except User.DoesNotExist:
            return Response(
                {
                    "status": False,
                    "message": "Account not found.",
                    "data": None,
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(
            {
                "status": True,
                "message": "Account fetched successfully.",
                "data": UserSerializer(user).data,
            },
            status=status.HTTP_200_OK,
        )


class UserUpdateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        denied = _super_admin_only(request)  # batch 52d: platform accounts / roles are super admin only
        if denied:
            return denied
        user_id = request.data.get("id")
        if not user_id:
            return Response(
                {"status": False, "message": "User id is required.", "data": None},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Fetch the user
        try:
            user = User.objects.get(id=user_id, is_active=True)
        except User.DoesNotExist:
            return Response(
                {"status": False, "message": "User not found.", "data": None},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Capture old data BEFORE any changes (for audit)
        old_data = UserSerializer(user).data.copy()

        # Prepare data for the serializer
        data = request.data.copy()
        data.pop("profile_photo", None)   # remove file field
        data.pop("id", None)              # id not needed in serializer

        # Store old photo path before it gets overwritten
        old_profile_photo = user.profile_photo.name if user.profile_photo else None

        serializer = UserUpdateSerializer(user, data=data, partial=True)
        if not serializer.is_valid():
            return Response(
                {"status": False, "message": "Validation failed.", "errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        new_profile_photo = request.FILES.get("profile_photo")
        new_profile_photo_path = None

        try:
            # Upload new photo first (if provided)
            if new_profile_photo:
                new_profile_photo_path = upload_to_s3(
                    file=new_profile_photo,
                    folder="users/profile"
                )

            # Save user with the new photo path (or without changes)
            if new_profile_photo_path:
                user = serializer.save(profile_photo=new_profile_photo_path)
            else:
                user = serializer.save()

            # After successful DB save, delete old photo (if it exists and is different)
            if new_profile_photo_path and old_profile_photo and old_profile_photo != new_profile_photo_path:
                delete_from_s3(old_profile_photo)
            elif not new_profile_photo_path:
                _remove_user_photo(request, user, old_profile_photo)     # batch 61b: remove_profile_photo

            # --- Audit Logging ---
            log_activity(
                request=request,
                action="UPDATE",
                module="USER",
                object_type="User",
                object_id=user.id,
                description=f"User '{user.username}' updated.",
                old_data=old_data,
                new_data=UserSerializer(user).data,
            )

            return Response(
                {"status": True, "message": "User updated successfully.", "data": UserSerializer(user).data},
                status=status.HTTP_200_OK,
            )

        except Exception:
            # If anything fails after upload, clean up the newly uploaded file
            if new_profile_photo_path:
                delete_from_s3(new_profile_photo_path)

            return Response(
                {"status": False, "message": "Unable to update user.", "data": None},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class UserDeactivateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        denied = _super_admin_only(request)  # batch 52d: platform accounts / roles are super admin only
        if denied:
            return denied
        user_id = request.data.get("id")
        if not user_id:
            return Response(
                {"status": False, "message": "Account id is required.", "data": None},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            user = User.objects.get(id=user_id, is_active=True)
        except User.DoesNotExist:
            return Response(
                {"status": False, "message": "Account not found or already inactive.", "data": None},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Batch 52d: never lock the platform out
        if user.pk == request.user.pk:
            return Response({"status": False, "message": "You cannot deactivate your own account.", "data": None},
                            status=status.HTTP_400_BAD_REQUEST)
        if user.is_superuser and not User.objects.filter(is_superuser=True, is_active=True).exclude(pk=user.pk).exists():
            return Response({"status": False, "message": "This is the last active super admin; it cannot be "
                             "deactivated.", "data": None}, status=status.HTTP_400_BAD_REQUEST)

        # Capture old data before deactivation
        old_data = UserSerializer(user).data.copy()

        # Soft delete
        user.is_active = False
        user.save(update_fields=["is_active", "updated_at"])
        logout_all_sessions(user)          # batch 52d: signed out everywhere at once
        deactivate_device_tokens(user)     # and no more push notifications to the phone

        # --- Audit Logging ---
        log_activity(
            request=request,
            action="DELETE",
            module="USER",
            object_type="User",
            object_id=user.id,
            description=f"User '{user.username}' deactivated.",
            old_data=old_data,
            new_data=UserSerializer(user).data,
        )

        return Response(
            {"status": True, "message": "Account deactivated successfully.", "data": None},
            status=status.HTTP_200_OK,
        )


# ----------------------------------------------------------------------
# ROLE MANAGEMENT
# ----------------------------------------------------------------------

class RoleCreateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        denied = _super_admin_only(request)  # batch 52d: platform accounts / roles are super admin only
        if denied:
            return denied
        serializer = RoleSerializer(data=request.data)
        if serializer.is_valid():
            try:
                role = serializer.save()
                log_activity(
                    request=request,
                    action="CREATE",
                    module="ROLE",
                    object_type="Role",
                    object_id=role.id,
                    description=f"Role '{role.name}' created.",
                    new_data=RoleSerializer(role).data,
                )
                return Response(
                    {
                        "status": True,
                        "message": "Role created successfully.",
                        "data": RoleSerializer(role).data,
                    },
                    status=status.HTTP_201_CREATED,
                )
            except IntegrityError:
                return Response(
                    {
                        "status": False,
                        "message": "Role with this name already exists.",
                        "data": None,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
        return Response(
            {
                "status": False,
                "message": "Validation failed.",
                "errors": serializer.errors,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )


class RoleListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        denied = _super_admin_only(request)  # batch 52d: platform accounts / roles are super admin only
        if denied:
            return denied
        roles = Role.objects.filter(is_active=True).order_by("-id")
        serializer = RoleSerializer(roles, many=True)
        return Response(
            {
                "status": True,
                "message": "Roles fetched successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


class RoleDetailAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        denied = _super_admin_only(request)  # batch 52d: platform accounts / roles are super admin only
        if denied:
            return denied
        role_id = request.data.get("id")
        if not role_id:
            return Response(
                {
                    "status": False,
                    "message": "Role id is required.",
                    "data": None,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            role = Role.objects.get(id=role_id, is_active=True)
        except Role.DoesNotExist:
            return Response(
                {
                    "status": False,
                    "message": "Role not found.",
                    "data": None,
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(
            {
                "status": True,
                "message": "Role fetched successfully.",
                "data": RoleSerializer(role).data,
            },
            status=status.HTTP_200_OK,
        )


class RoleUpdateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        denied = _super_admin_only(request)  # batch 52d: platform accounts / roles are super admin only
        if denied:
            return denied
        role_id = request.data.get("id")
        if not role_id:
            return Response(
                {
                    "status": False,
                    "message": "Role id is required.",
                    "data": None,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            role = Role.objects.get(id=role_id, is_active=True)
        except Role.DoesNotExist:
            return Response(
                {
                    "status": False,
                    "message": "Role not found.",
                    "data": None,
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        old_data = RoleSerializer(role).data.copy()
        serializer = RoleSerializer(role, data=request.data, partial=True)
        if serializer.is_valid():
            try:
                role = serializer.save()
                log_activity(
                    request=request,
                    action="UPDATE",
                    module="ROLE",
                    object_type="Role",
                    object_id=role.id,
                    description=f"Role '{role.name}' updated.",
                    old_data=old_data,
                    new_data=RoleSerializer(role).data,
                )
                return Response(
                    {
                        "status": True,
                        "message": "Role updated successfully.",
                        "data": RoleSerializer(role).data,
                    },
                    status=status.HTTP_200_OK,
                )
            except IntegrityError:
                return Response(
                    {
                        "status": False,
                        "message": "Role with this name already exists.",
                        "data": None,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
        return Response(
            {
                "status": False,
                "message": "Validation failed.",
                "errors": serializer.errors,
            },
            status=status.HTTP_400_BAD_REQUEST,
        )


class RoleDeleteAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        denied = _super_admin_only(request)  # batch 52d: platform accounts / roles are super admin only
        if denied:
            return denied
        role_id = request.data.get("id")
        if not role_id:
            return Response(
                {
                    "status": False,
                    "message": "Role id is required.",
                    "data": None,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            role = Role.objects.get(id=role_id, is_active=True)
        except Role.DoesNotExist:
            return Response(
                {
                    "status": False,
                    "message": "Role not found or already deleted.",
                    "data": None,
                },
                status=status.HTTP_404_NOT_FOUND,
            )
        # Soft delete
        old_data = RoleSerializer(role).data.copy()
        role.is_active = False
        role.save(update_fields=["is_active", "updated_at"])
        log_activity(
            request=request,
            action="DELETE",
            module="ROLE",
            object_type="Role",
            object_id=role.id,
            description=f"Role '{role.name}' deactivated.",
            old_data=old_data,
            new_data=RoleSerializer(role).data,
        )
        return Response(
            {
                "status": True,
                "message": "Role deleted successfully.",
                "data": None,
            },
            status=status.HTTP_200_OK,
        )


# ----------------------------------------------------------------------
# ORGANIZATION MANAGEMENT
# ----------------------------------------------------------------------


class OrganizationCreateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        if not is_super_admin(request.user):
            return Response(
                {
                    "status": False,
                    "message": "Only the super admin can create organizations.",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        data = request.data.copy()
        logo = request.FILES.get("logo")
        data.pop("logo", None)
        # Batch 51: company letters (optional; suggested from the name when empty)
        code_letters = data.pop("code_letters", None)
        if isinstance(code_letters, list):
            code_letters = code_letters[0] if code_letters else None

        serializer = OrganizationSerializer(data=data)

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        from common.numbering import CodeError
        try:
            org_code, letters = generate_organization_code(serializer.validated_data.get("organization_name"),
                                                           code_letters)
        except CodeError as exc:
            return Response({"status": False, "message": "Validation failed.", "errors": {"code_letters": [str(exc)]}},
                            status=status.HTTP_400_BAD_REQUEST)

        logo_path = None

        try:
            if logo:
                logo_path = upload_to_s3(
                    file=logo,
                    folder="organizations/logos",
                )

            organization = serializer.save(
                organization_code=org_code,
                code_prefix=letters,
                owner=None,
                created_by=request.user,
                updated_by=request.user,
                logo=logo_path,
            )

            # Batch 1: default access roles (HR Manager, HR Executive,
            # Department Manager, Payroll Manager).
            seed_organization_defaults(organization, created_by=request.user)

            # Batch 52: every settings record + starter data (shift, leave types, categories, salary structures).
            from .company_defaults import defaults_for_new_company
            defaults_for_new_company(organization, request.user)

            log_activity(
                request=request,
                action="CREATE",
                module="ORGANIZATION",
                object_type="Organization",
                object_id=organization.id,
                description=(
                    f"Organization '{organization.organization_name}' created."
                ),
                new_data=OrganizationSerializer(organization).data,
            )

            return Response(
                {
                    "status": True,
                    "message": "Organization created successfully.",
                    "data": OrganizationSerializer(organization).data,
                },
                status=status.HTTP_201_CREATED,
            )

        except Exception:
            if logo_path:
                try:
                    delete_from_s3(logo_path)
                except Exception:
                    pass

            return Response(
                {
                    "status": False,
                    "message": "Unable to create organization.",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )



class OrganizationListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organizations = Organization.objects.filter(is_active=True)

        # Batch 50: super admin {status: ACTIVE | SUSPENDED | CLOSED | ALL, q?} (default: active only, as before)
        if is_super_admin(request.user) and request.data.get("status"):
            from .org_status import org_filter
            want = str(request.data.get("status")).upper()
            organizations = org_filter(Organization.objects.all(), None if want == "ALL" else want,
                                       request.data.get("q"))

        if not is_super_admin(request.user):
            organizations = organizations.filter(
                Q(owner=request.user)
                | Q(
                    memberships__user=request.user,
                    memberships__is_active=True,
                )
            ).distinct()

        organizations = organizations.order_by("-id")

        _rows, _pagination = page_or_cap(request, organizations)  # batch 52: page / safety cap
        serializer = OrganizationSerializer(
            _rows,
            many=True,
        )

        _resp = Response(
            {
                "status": True,
                "message": "Organizations fetched successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp



class OrganizationDetailAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization_id = request.data.get("id")

        if not organization_id:
            return Response(
                {
                    "status": False,
                    "message": "Organization id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        organizations = Organization.objects.filter(is_active=True)

        if is_super_admin(request.user):
            organizations = Organization.objects.all()        # batch 50: suspended / closed too

        if not is_super_admin(request.user):
            organizations = organizations.filter(
                Q(owner=request.user)
                | Q(
                    memberships__user=request.user,
                    memberships__is_active=True,
                )
            ).distinct()

        organization = organizations.filter(
            id=organization_id,
        ).first()

        if not organization:
            return Response(
                {
                    "status": False,
                    "message": "Organization not found or access denied.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(
            {
                "status": True,
                "message": "Organization fetched successfully.",
                "data": OrganizationSerializer(organization).data,
            },
            status=status.HTTP_200_OK,
        )



class OrganizationAssignOwnerAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        if not is_super_admin(request.user):
            return Response(
                {
                    "status": False,
                    "message": "Only the super admin can assign an organization owner.",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        organization_id = request.data.get("organization_id")
        user_id = request.data.get("user_id")

        if not organization_id or not user_id:
            return Response(
                {
                    "status": False,
                    "message": "organization_id and user_id are required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization = Organization.objects.select_for_update().filter(
            id=organization_id,
            is_active=True,
        ).first()

        if not organization:
            return Response(
                {
                    "status": False,
                    "message": "Organization not found or inactive.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        user = User.objects.select_for_update().filter(
            id=user_id,
            is_active=True,
        ).first()

        if not user:
            return Response(
                {
                    "status": False,
                    "message": "User not found or inactive.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        admin_role = Role.objects.filter(
            name__iexact="Admin",
            is_active=True,
        ).first()

        # The previous owner becomes a normal Employee (accounts.Role
        # has only Admin and Employee).
        employee_role = Role.objects.filter(
            name__iexact="Employee",
            is_active=True,
        ).first()

        if not admin_role or not employee_role:
            return Response(
                {
                    "status": False,
                    "message": (
                        "Active Admin and Employee roles must exist."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # A user may not belong to another active organization.
        other_membership = OrganizationMembership.objects.filter(
            user=user,
            is_active=True,
            organization__is_active=True,
        ).exclude(
            organization_id=organization.id,
        ).first()

        if other_membership:
            return Response(
                {
                    "status": False,
                    "message": (
                        "This user already belongs to another active organization."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_owner_id = organization.owner_id

        # If ownership is changing, downgrade the previous owner.
        if old_owner_id and old_owner_id != user.id:
            previous_owner = User.objects.select_for_update().filter(
                id=old_owner_id,
            ).first()

            if previous_owner:
                previous_owner.role = employee_role
                previous_owner.save(update_fields=["role"])

                # Keep the previous owner's membership active.
                OrganizationMembership.objects.filter(
                    organization=organization,
                    user_id=old_owner_id,
                ).update(
                    is_active=True,
                    updated_at=timezone.now(),
                )

        # Assign Admin role to the new owner.
        user.role = admin_role
        user.save(update_fields=["role"])

        organization.owner = user
        organization.updated_by = request.user
        organization.save(
            update_fields=["owner", "updated_by", "updated_at"]
        )

        # Create/reactivate the membership; no role is stored here.
        membership, created = OrganizationMembership.objects.update_or_create(
            organization=organization,
            user=user,
            defaults={"is_active": True},
        )

        log_activity(
            request=request,
            action="UPDATE",
            module="ORGANIZATION",
            object_type="Organization",
            object_id=organization.id,
            description=(
                f"Owner assigned to organization "
                f"'{organization.organization_name}'."
            ),
            old_data={"owner_id": old_owner_id},
            new_data={
                "owner_id": user.id,
                "owner_username": user.username,
                "role": admin_role.name,
                "membership_id": membership.id,
            },
        )

        return Response(
            {
                "status": True,
                "message": "Organization owner assigned successfully.",
                "data": {
                    "organization_id": organization.id,
                    "organization_name": organization.organization_name,
                    "owner_id": user.id,
                    "owner_username": user.username,
                    "owner_email": user.email,
                    "role_id": admin_role.id,
                    "role": admin_role.name,
                    "membership_id": membership.id,
                    "membership_created": created,
                },
            },
            status=status.HTTP_200_OK,
        )


class OrganizationAssignUserAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization_id = request.data.get("organization_id")
        user_id = request.data.get("user_id")
        role_id = request.data.get("role_id")
        # Batch 53: the owner has no user list, so the login can be named by its exact email or mobile,
        # and role_id defaults to the Employee role.
        email = str(request.data.get("email") or "").strip()
        mobile = "".join(ch for ch in str(request.data.get("mobile") or "") if ch.isdigit())

        if not organization_id or not (user_id or email or mobile):
            return Response(
                {
                    "status": False,
                    "message": (
                        "organization_id and one of user_id, email or mobile are required."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not role_id:
            default_role = Role.objects.filter(name__iexact="Employee", is_active=True).first()
            role_id = default_role.id if default_role else None
            if not role_id:
                return Response({"status": False, "message": "role_id is required (no active Employee role)."},
                                status=status.HTTP_400_BAD_REQUEST)

        organization = Organization.objects.filter(
            id=organization_id,
            is_active=True,
        ).first()

        if not organization:
            return Response(
                {
                    "status": False,
                    "message": "Organization not found or inactive.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # -------------------------------------------------
        # PERMISSION CHECK
        # Super admin OR the organization's owner (Admin) may assign.
        # -------------------------------------------------
        is_org_owner = organization.owner_id == request.user.id

        if not is_super_admin(request.user) and not is_org_owner:
            return Response(
                {
                    "status": False,
                    "message": (
                        "Only the super admin or the organization owner "
                        "can assign organization members."
                    ),
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        if user_id:
            user_q = Q(id=user_id)
        elif email:
            user_q = Q(email__iexact=email)
        else:
            user_q = Q(mobile=mobile) | Q(mobile=mobile[-10:]) | Q(mobile=f"+91{mobile[-10:]}")
        user = User.objects.select_for_update().filter(
            user_q,
            is_active=True,
        ).first()

        if not user:
            return Response(
                {
                    "status": False,
                    "message": "User not found or inactive.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        role = Role.objects.filter(
            id=role_id,
            is_active=True,
        ).first()

        if not role:
            return Response(
                {
                    "status": False,
                    "message": "Role not found or inactive.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # Admin is reserved for organization owners.
        if role.name.strip().lower() == "admin":
            return Response(
                {
                    "status": False,
                    "message": (
                        "The Admin role is reserved for organization owners. "
                        "Use the owner assignment API instead."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # The owner must be changed through the owner assignment API.
        if organization.owner_id == user.id:
            return Response(
                {
                    "status": False,
                    "message": (
                        "This user is the organization owner. "
                        "Use the owner assignment API to manage ownership."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Enforce one active organization per user.
        other_membership = OrganizationMembership.objects.filter(
            user=user,
            is_active=True,
            organization__is_active=True,
        ).exclude(
            organization_id=organization.id,
        ).first()

        if other_membership:
            return Response(
                {
                    "status": False,
                    "message": (
                        "This user already belongs to another active organization."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_role_name = user.role.name if user.role else None

        # Role is stored only on User.
        user.role = role
        user.save(update_fields=["role"])

        # Membership stores organization association and active status only.
        membership, created = OrganizationMembership.objects.update_or_create(
            organization=organization,
            user=user,
            defaults={"is_active": True},
        )

        log_activity(
            request=request,
            action="CREATE" if created else "UPDATE",
            module="ORGANIZATION",
            object_type="OrganizationMembership",
            object_id=membership.id,
            description=(
                f"User '{user.username}' assigned to organization "
                f"'{organization.organization_name}'."
            ),
            old_data={"role": old_role_name},
            new_data={
                "user_id": user.id,
                "username": user.username,
                "role_id": role.id,
                "role": role.name,
                "organization_id": organization.id,
                "membership_id": membership.id,
            },
        )

        return Response(
            {
                "status": True,
                "message": (
                    "Organization member assigned successfully."
                    if created
                    else "Organization member updated successfully."
                ),
                "data": {
                    "membership_id": membership.id,
                    "organization_id": organization.id,
                    "organization_name": organization.organization_name,
                    "user_id": user.id,
                    "username": user.username,
                    "email": user.email,
                    "role_id": role.id,
                    "role": role.name,
                    "is_active": membership.is_active,
                },
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class MyOrganizationsAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organizations = Organization.objects.filter(
            is_active=True,
        ).filter(
            Q(owner=request.user)
            | Q(
                memberships__user=request.user,
                memberships__is_active=True,
            )
        ).distinct().order_by("-id")

        serializer = OrganizationSerializer(
            organizations,
            many=True,
        )

        return Response(
            {
                "status": True,
                "message": "Your organizations fetched successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


class OrganizationUpdateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization_id = request.data.get("id")

        if not organization_id:
            return Response(
                {
                    "status": False,
                    "message": "Organization id is required.",
                    "data": None,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            organization = Organization.objects.get(
                id=organization_id,
                owner=request.user,
                is_active=True,
            )
        except Organization.DoesNotExist:
            return Response(
                {
                    "status": False,
                    "message": "Organization not found.",
                    "data": None,
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        old_data = OrganizationSerializer(organization).data.copy()
        old_logo_path = (
            organization.logo.name if organization.logo else None
        )

        data = request.data.copy()
        data.pop("id", None)
        data.pop("logo", None)

        serializer = OrganizationSerializer(
            organization,
            data=data,
            partial=True,
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        new_logo = request.FILES.get("logo")
        new_logo_path = None

        try:
            if new_logo:
                new_logo_path = upload_to_s3(
                    file=new_logo,
                    folder="organizations/logos",
                )

            save_kwargs = {
                "updated_by": request.user,
            }

            if new_logo_path:
                save_kwargs["logo"] = new_logo_path

            organization = serializer.save(**save_kwargs)

            # Delete the old logo only after the new logo is saved.
            if (
                new_logo_path
                and old_logo_path
                and old_logo_path != new_logo_path
            ):
                try:
                    delete_from_s3(old_logo_path)
                except Exception:
                    # Keep the successfully saved organization intact.
                    pass

            log_activity(
                request=request,
                action="UPDATE",
                module="ORGANIZATION",
                object_type="Organization",
                object_id=organization.id,
                description=(
                    f"Organization '{organization.organization_name}' updated."
                ),
                old_data=old_data,
                new_data=OrganizationSerializer(organization).data,
            )

            return Response(
                {
                    "status": True,
                    "message": "Organization updated successfully.",
                    "data": OrganizationSerializer(organization).data,
                },
                status=status.HTTP_200_OK,
            )

        except Exception:
            if new_logo_path:
                try:
                    delete_from_s3(new_logo_path)
                except Exception:
                    pass

            return Response(
                {
                    "status": False,
                    "message": "Unable to update organization.",
                    "data": None,
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class OrganizationDeactivateAPIView(APIView):
    """#A Batch 50: no longer switches the company off. It sends a DEACTIVATE request to the super admin
    {id, reason, effective_date?, document?} (same as organization/status-request/ with request_type DEACTIVATE)."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from . import org_status as svc
        organization_id = request.data.get("id")
        if not organization_id:
            return Response({"status": False, "message": "Organization id is required.", "data": None},
                            status=status.HTTP_400_BAD_REQUEST)
        organization = Organization.objects.filter(id=organization_id, owner=request.user, is_active=True).first()
        if organization is None:
            return Response({"status": False, "message": "Organization not found or already inactive.", "data": None},
                            status=status.HTTP_404_NOT_FOUND)
        data = {"request_type": "DEACTIVATE", "reason": request.data.get("reason"),
                "effective_date": request.data.get("effective_date")}
        try:
            req = svc.create_request(organization, request.user, data, request.FILES.get("document"))
        except svc.StatusError as exc:
            return Response({"status": False, "message": str(exc), "errors": exc.errors, "data": None},
                            status=exc.http_status)
        svc.notify_super_admins(req)
        log_activity(request=request, action="CREATE", module="ORGANIZATION", object_type="OrganizationStatusRequest",
                     object_id=req.id, description=f"Deactivation of '{organization.organization_name}' requested.")
        return Response({"status": True, "message": "Deactivation request sent to the platform admin.",
                         "data": svc.request_row(req)}, status=status.HTTP_201_CREATED)


# ----------------------------------------------------------------------
# DATABASE BACKUP
# ----------------------------------------------------------------------

class DatabaseBackupCreateAPIView(APIView):

    permission_classes = [IsAuthenticated]

    def post(self, request):

        if not is_super_admin(request.user):
            return Response(
                {
                    "status": False,
                    "message": "Only the super admin can create database backups.",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        try:

            backup = create_database_backup(
                created_by=request.user
            )

            return Response(
                {
                    "status": True,
                    "message": "Database backup created successfully.",
                    "data": DatabaseBackupSerializer(backup).data,
                },
                status=status.HTTP_201_CREATED,
            )

        except Exception:

            logger.exception("Database backup creation failed.")

            return Response(
                {
                    "status": False,
                    "message": "Unable to create database backup.",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class DatabaseBackupListAPIView(APIView):

    permission_classes = [IsAuthenticated]

    def post(self, request):

        if not is_super_admin(request.user):
            return Response(
                {
                    "status": False,
                    "message": "Only the super admin can view database backups.",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        backups = DatabaseBackup.objects.all().order_by(
            "-created_at"
        )
        _kind = str(request.data.get("kind") or "").upper()      # batch 60: AUTO | MANUAL
        if _kind in ("AUTO", "MANUAL"):
            backups = backups.filter(kind=_kind)

        _rows, _pagination = page_or_cap(request, backups)  # batch 52: page / safety cap
        serializer = DatabaseBackupSerializer(
            _rows,
            many=True
        )

        _resp = Response(
            {
                "status": True,
                "message": "Database backups fetched successfully.",
                "data": {
                    "total_backups": backups.count(),
                    "backups": serializer.data,
                },
            },
            status=status.HTTP_200_OK,
        )
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp


class DatabaseBackupDownloadAPIView(APIView):

    permission_classes = [IsAuthenticated]

    def post(self, request):

        if not is_super_admin(request.user):
            return Response(
                {
                    "status": False,
                    "message": "Only the super admin can download database backups.",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = DatabaseBackupDownloadSerializer(
            data=request.data
        )

        if not serializer.is_valid():

            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        backup = DatabaseBackup.objects.filter(
            id=serializer.validated_data["id"]
        ).first()

        if not backup:
            return Response(
                {
                    "status": False,
                    "message": "Database backup not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        if not default_storage.exists(backup.file.name):
            return Response(
                {
                    "status": False,
                    "message": "Backup file not found in storage.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        try:

            file = default_storage.open(
                backup.file.name,
                "rb"
            )

            return FileResponse(
                file,
                as_attachment=True,
                filename=os.path.basename(backup.file.name),
                content_type="application/sql",
            )

        except Exception:

            logger.exception("Database backup download failed.")

            return Response(
                {
                    "status": False,
                    "message": "Unable to download database backup.",
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class DatabaseBackupRestoreAPIView(APIView):

    permission_classes = [IsAuthenticated]

    parser_classes = [
        MultiPartParser,
        FormParser,
    ]

    def post(self, request):

        if not is_super_admin(request.user):
            return Response(
                {
                    "status": False,
                    "message": "Only the super admin can restore the database.",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = DatabaseBackupRestoreSerializer(
            data=request.data
        )

        if not serializer.is_valid():

            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        uploaded_file = serializer.validated_data["file"]

        try:

            restore_database_from_upload(
                uploaded_file=uploaded_file
            )

            return Response(
                {
                    "status": True,
                    "message": "Database restored successfully.",
                    "data": {
                        "file_name": uploaded_file.name,
                        "restored_at": timezone.now(),
                    },
                },
                status=status.HTTP_200_OK,
            )

        except Exception:

            logger.exception("Database restore operation failed.")

            return Response(
                {
                    "status": False,
                    "message": (
                        "Database restore failed. "
                        "The database may be partially restored."
                    ),
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


# =========================================================
# =========================================================
# ORGANIZATION STRUCTURE + ACCESS (branches, access roles,
# permission catalog). Organization level, see org access notes
# in admin.txt.
# =========================================================
# =========================================================
def _active_employee_q():
    return Q(employees__is_active=True)


# =========================================================
# BRANCH
# =========================================================
def _branch_queryset(organization):
    return (
        Branch.objects.filter(organization=organization)
        .select_related("state")
        .annotate(employee_count=Count("employees", filter=_active_employee_q(), distinct=True))
    )


class BranchListAPIView(OrgAPIView):
    """Any member (dropdowns)."""

    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error

        qs = _branch_queryset(organization)
        search = (request.data.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(code__icontains=search) | Q(city__icontains=search))
        is_active = self.parse_bool(request.data.get("is_active"))
        if is_active is not None:
            qs = qs.filter(is_active=is_active)

        return self.ok("Branches fetched successfully.", BranchSerializer(qs.order_by("name"), many=True).data)


class BranchCreateAPIView(OrgAPIView):
    @transaction.atomic
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        denied = require_perm(request, organization, "org.manage")
        if denied:
            return denied

        serializer = BranchWriteSerializer(data=request.data, context={"organization": organization})
        if not serializer.is_valid():
            return self.fail("Validation failed.", serializer.errors)

        branch = serializer.save(organization=organization, created_by=request.user, updated_by=request.user)
        data = BranchSerializer(_branch_queryset(organization).get(pk=branch.pk)).data
        log_activity(request=request, action="CREATE", module="BRANCH", object_type="Branch",
                     object_id=branch.id, description=f"Branch '{branch.name}' created.", new_data=data)
        return self.ok("Branch created successfully.", data, status.HTTP_201_CREATED)


class BranchUpdateAPIView(OrgAPIView):
    @transaction.atomic
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        denied = require_perm(request, organization, "org.manage")
        if denied:
            return denied

        branch_id = request.data.get("branch_id")
        if not branch_id:
            return self.fail("branch_id is required.")
        branch = Branch.objects.filter(id=branch_id, organization=organization).first()
        if not branch:
            return self.fail("Branch not found.", http_status=status.HTTP_404_NOT_FOUND)

        old = BranchSerializer(_branch_queryset(organization).get(pk=branch.pk)).data
        serializer = BranchWriteSerializer(branch, data=request.data, partial=True,
                                           context={"organization": organization})
        if not serializer.is_valid():
            return self.fail("Validation failed.", serializer.errors)

        branch = serializer.save(updated_by=request.user)
        data = BranchSerializer(_branch_queryset(organization).get(pk=branch.pk)).data
        log_activity(request=request, action="UPDATE", module="BRANCH", object_type="Branch",
                     object_id=branch.id, description=f"Branch '{branch.name}' updated.",
                     old_data=old, new_data=data)
        return self.ok("Branch updated successfully.", data)


class BranchDeactivateAPIView(OrgAPIView):
    @transaction.atomic
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        denied = require_perm(request, organization, "org.manage")
        if denied:
            return denied

        branch_id = request.data.get("branch_id")
        if not branch_id:
            return self.fail("branch_id is required.")
        branch = Branch.objects.filter(id=branch_id, organization=organization, is_active=True).first()
        if not branch:
            return self.fail("Active branch not found.", http_status=status.HTTP_404_NOT_FOUND)

        in_use = branch.employees.filter(is_active=True).count()
        if in_use:
            return self.fail(f"This branch is assigned to {in_use} active employee(s). Move them first.")

        branch.is_active = False
        branch.updated_by = request.user
        branch.save(update_fields=["is_active", "updated_by", "updated_at"])
        log_activity(request=request, action="DELETE", module="BRANCH", object_type="Branch",
                     object_id=branch.id, description=f"Branch '{branch.name}' deactivated.",
                     old_data={"is_active": True}, new_data={"is_active": False})
        return self.ok("Branch deactivated successfully.", {"id": branch.id, "is_active": False})


# =========================================================
# PERMISSION (read only)
# =========================================================
class PermissionListAPIView(OrgAPIView):
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        denied = require_perm(request, organization, "access.manage")
        if denied:
            return denied
        from common.permissions import hidden_codes          # batch 65: platform-off modules left out
        return self.ok("Permissions fetched successfully.",
                       PermissionSerializer(Permission.objects.exclude(code__in=hidden_codes()), many=True).data)


# =========================================================
# ACCESS ROLE
# =========================================================
def _access_role_queryset(organization):
    return (
        AccessRole.objects.filter(organization=organization)
        .prefetch_related("permissions")
        .annotate(employee_count=Count("employees", filter=_active_employee_q(), distinct=True))
    )


def _set_role_permissions(role, codes):
    # Batch 65: codes of modules switched off for the platform are neither added nor removed here (they stay as
    # they were, so switching the module back on restores them).
    from common.permissions import hidden_codes
    hide = hidden_codes()
    codes = set(codes) - hide
    AccessRolePermission.objects.filter(access_role=role).exclude(permission__code__in=codes).exclude(
        permission__code__in=hide).delete()
    existing = set(AccessRolePermission.objects.filter(access_role=role).values_list("permission__code", flat=True))
    to_add = Permission.objects.filter(code__in=codes - existing)
    AccessRolePermission.objects.bulk_create(
        [AccessRolePermission(access_role=role, permission=p) for p in to_add]
    )


class AccessRoleListAPIView(OrgAPIView):
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        denied = require_perm(request, organization, "access.manage")
        if denied:
            return denied

        qs = _access_role_queryset(organization)
        is_active = self.parse_bool(request.data.get("is_active"))
        if is_active is not None:
            qs = qs.filter(is_active=is_active)
        return self.ok("Access roles fetched successfully.",
                       AccessRoleSerializer(qs.order_by("name"), many=True).data)


class AccessRoleCreateAPIView(OrgAPIView):
    @transaction.atomic
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        denied = require_perm(request, organization, "access.manage")
        if denied:
            return denied

        serializer = AccessRoleWriteSerializer(data=request.data, context={"organization": organization})
        if not serializer.is_valid():
            return self.fail("Validation failed.", serializer.errors)

        codes = serializer.validated_data.pop("permission_codes", [])
        role = serializer.save(organization=organization, created_by=request.user, updated_by=request.user)
        _set_role_permissions(role, codes)

        data = AccessRoleSerializer(_access_role_queryset(organization).get(pk=role.pk)).data
        log_activity(request=request, action="CREATE", module="ACCESS_ROLE", object_type="AccessRole",
                     object_id=role.id, description=f"Access role '{role.name}' created.", new_data=data)
        return self.ok("Access role created successfully.", data, status.HTTP_201_CREATED)


class AccessRoleUpdateAPIView(OrgAPIView):
    @transaction.atomic
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        denied = require_perm(request, organization, "access.manage")
        if denied:
            return denied

        role_id = request.data.get("access_role_id")
        if not role_id:
            return self.fail("access_role_id is required.")
        role = AccessRole.objects.filter(id=role_id, organization=organization).first()
        if not role:
            return self.fail("Access role not found.", http_status=status.HTTP_404_NOT_FOUND)

        old = AccessRoleSerializer(_access_role_queryset(organization).get(pk=role.pk)).data
        serializer = AccessRoleWriteSerializer(role, data=request.data, partial=True,
                                               context={"organization": organization})
        if not serializer.is_valid():
            return self.fail("Validation failed.", serializer.errors)

        codes = serializer.validated_data.pop("permission_codes", None)
        role = serializer.save(updated_by=request.user)
        if codes is not None:  # full replacement when sent
            _set_role_permissions(role, codes)

        data = AccessRoleSerializer(_access_role_queryset(organization).get(pk=role.pk)).data
        log_activity(request=request, action="UPDATE", module="ACCESS_ROLE", object_type="AccessRole",
                     object_id=role.id, description=f"Access role '{role.name}' updated.",
                     old_data=old, new_data=data)
        return self.ok("Access role updated successfully.", data)


class AccessRoleDeactivateAPIView(OrgAPIView):
    @transaction.atomic
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        denied = require_perm(request, organization, "access.manage")
        if denied:
            return denied

        role_id = request.data.get("access_role_id")
        if not role_id:
            return self.fail("access_role_id is required.")
        role = AccessRole.objects.filter(id=role_id, organization=organization, is_active=True).first()
        if not role:
            return self.fail("Active access role not found.", http_status=status.HTTP_404_NOT_FOUND)

        in_use = role.employees.filter(is_active=True).count()
        if in_use:
            return self.fail(f"This access role is assigned to {in_use} active employee(s). Reassign them first.")

        role.is_active = False
        role.updated_by = request.user
        role.save(update_fields=["is_active", "updated_by", "updated_at"])
        log_activity(request=request, action="DELETE", module="ACCESS_ROLE", object_type="AccessRole",
                     object_id=role.id, description=f"Access role '{role.name}' deactivated.",
                     old_data={"is_active": True}, new_data={"is_active": False})
        return self.ok("Access role deactivated successfully.", {"id": role.id, "is_active": False})


# =========================================================
# BATCH 21 — LOGOUT / LOGOUT FROM ALL DEVICES
# =========================================================

class LogoutAPIView(APIView):
    """
    End this device's session: the refresh token is blacklisted (cannot get
    new access tokens) and, if sent, the device's push token is turned off.
    Works even when the access token has already expired.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        raw = (request.data.get("refresh") or "").strip()
        if not raw:
            return Response({"status": False, "message": "refresh is required.", "data": None},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            token = RefreshToken(raw)
        except TokenError:
            # Already blacklisted / expired: the session is over anyway.
            return Response({"status": True, "message": "Logged out.", "data": None}, status=status.HTTP_200_OK)
        user = User.objects.filter(pk=token.get("user_id")).first()
        try:
            token.blacklist()
        except Exception:
            pass
        if user is not None:
            device_token = (request.data.get("device_token") or "").strip()
            if device_token:
                deactivate_device_tokens(user, device_token)
            log_activity(request=request, user=user, action="LOGOUT", module="AUTH", object_type="User",
                         object_id=user.id, description=f"User '{user.username}' logged out.")
        return Response({"status": True, "message": "Logged out.", "data": None}, status=status.HTTP_200_OK)


class LogoutAllAPIView(APIView):
    """
    End every session of the logged-in user (lost phone, suspected leak):
    all refresh tokens blacklisted, all push tokens turned off. Access tokens
    already issued stay valid until they expire.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        user = request.user
        sessions = logout_all_sessions(user)
        devices = deactivate_device_tokens(user)
        log_activity(request=request, user=user, action="LOGOUT", module="AUTH", object_type="User",
                     object_id=user.id,
                     description=f"User '{user.username}' logged out of all devices ({sessions} session(s)).")
        return Response({
            "status": True,
            "message": "Logged out of all devices.",
            "data": {"sessions_ended": sessions, "devices_signed_out": devices},
        }, status=status.HTTP_200_OK)


# Batch 32: lets my-profile count the team approvals a reporting manager may act on.
from common.permissions import RM_ELIGIBLE_CODES as _RM_CODES  # noqa: E402
MyProfileAPIView.rm_codes = tuple(sorted(_RM_CODES))


# =========================================================
# BATCH 50: COMPANY STATUS (suspend / close / reactivate)
#   #A  organization/status/                    owner: status, open request, history, impact
#   #A  organization/status-request/            owner: DEACTIVATE | CLOSE | REACTIVATE request
#   #A  organization/status-request/cancel/     owner
#   #SU organization/su/status-requests/        list
#   #SU organization/su/status-requests/review/ approve / reject
#   #SU organization/su/set-status/             suspend / close / reactivate directly
#   #SU organization/su/status-history/         one company's log + requests
# Owner endpoints work while the company is suspended / closed (they look the company up by owner).
# =========================================================

class _OrgStatusBase(APIView):
    permission_classes = [IsAuthenticated]

    @staticmethod
    def ok(message, data=None, http_status=status.HTTP_200_OK):
        return Response({"status": True, "message": message, "data": data}, status=http_status)

    @staticmethod
    def fail(message, errors=None, http_status=status.HTTP_400_BAD_REQUEST):
        body = {"status": False, "message": message, "data": None}
        if errors:
            body["errors"] = errors
        return Response(body, status=http_status)

    def owned(self, request):
        from .org_status import owned_org
        org = owned_org(request.user, request.data.get("organization_id"))
        if org is None:
            return None, self.fail("Only the company owner can do this (send organization_id if you own several).",
                                   http_status=status.HTTP_403_FORBIDDEN)
        return org, None

    def su(self, request):
        if not is_super_admin(request.user):
            return self.fail("Only the super admin can do this.", http_status=status.HTTP_403_FORBIDDEN)
        return None


class OrganizationStatusAPIView(_OrgStatusBase):
    """#A owner {organization_id?}"""

    def post(self, request):
        from . import org_status as svc
        org, err = self.owned(request)
        if err:
            return err
        data = svc.status_brief(org, request.user)
        data["impact"] = svc.impact(org)
        data["requests"] = [svc.request_row(r) for r in org.status_requests.select_related(
            "requested_by", "reviewed_by")[:10]]
        data["history"] = [svc.log_row(l) for l in org.status_logs.select_related("changed_by")[:20]]
        data["can_request"] = (["REACTIVATE"] if data["status"] != "ACTIVE" else ["DEACTIVATE", "CLOSE"]) \
            if data["open_request"] is None else []
        return self.ok("Company status fetched successfully.", data)


class OrganizationStatusRequestAPIView(_OrgStatusBase):
    """#A owner {organization_id?, request_type DEACTIVATE|CLOSE|REACTIVATE, reason, effective_date?, document?}
    JSON or multipart."""

    def post(self, request):
        from . import org_status as svc
        org, err = self.owned(request)
        if err:
            return err
        try:
            req = svc.create_request(org, request.user, request.data, request.FILES.get("document"))
        except svc.StatusError as exc:
            return self.fail(str(exc), exc.errors, exc.http_status)
        svc.notify_super_admins(req)
        log_activity(request=request, action="CREATE", module="ORGANIZATION", object_type="OrganizationStatusRequest",
                     object_id=req.id, description=f"{req.get_request_type_display()} of '{org.organization_name}' "
                                                   f"requested.")
        return self.ok("Request sent to the platform admin.", svc.request_row(req), status.HTTP_201_CREATED)


class OrganizationStatusRequestCancelAPIView(_OrgStatusBase):
    """#A owner {request_id} while PENDING (or approved but not applied yet)."""

    def post(self, request):
        from . import org_status as svc
        from .models import OrganizationStatusRequest
        req = OrganizationStatusRequest.objects.filter(id=request.data.get("request_id") or 0,
                                                       organization__owner=request.user).first()
        if req is None:
            return self.fail("Request not found.", http_status=status.HTTP_404_NOT_FOUND)
        if not (req.status == "PENDING" or (req.status == "APPROVED" and req.applied_at is None)):
            return self.fail("This request can no longer be cancelled.")
        req.status = "CANCELLED"
        req.save(update_fields=["status"])
        return self.ok("Request cancelled.", svc.request_row(req))


class SuOrganizationStatusRequestListAPIView(_OrgStatusBase):
    """#SU {status? PENDING|APPROVED|REJECTED|CANCELLED, request_type?, organization_id?, page?, page_size?}"""

    def post(self, request):
        if (err := self.su(request)):
            return err
        from common.pagination import PaginationError, paginate

        from . import org_status as svc
        from .models import OrganizationStatusRequest
        qs = OrganizationStatusRequest.objects.select_related("organization", "organization__owner",
                                                               "requested_by", "reviewed_by")
        d = request.data
        if d.get("status"):
            qs = qs.filter(status=str(d.get("status")).upper())
        if d.get("request_type"):
            qs = qs.filter(request_type=str(d.get("request_type")).upper())
        if d.get("organization_id"):
            qs = qs.filter(organization_id=d.get("organization_id"))
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        if pagination is None:
            rows = rows[:200]
        body = self.ok("Status requests fetched successfully.", [svc.request_row(r, with_org=True) for r in rows])
        if pagination:
            body.data["pagination"] = pagination
        return body


class SuOrganizationStatusRequestReviewAPIView(_OrgStatusBase):
    """#SU {request_id, approve true|false, review_note (needed to reject)}"""

    def post(self, request):
        if (err := self.su(request)):
            return err
        from . import org_status as svc
        from .models import OrganizationStatusRequest
        req = OrganizationStatusRequest.objects.select_related("organization").filter(
            id=request.data.get("request_id") or 0).first()
        if req is None:
            return self.fail("Request not found.", http_status=status.HTTP_404_NOT_FOUND)
        approve = str(request.data.get("approve")).lower() in ("1", "true", "yes")
        try:
            with transaction.atomic():
                req, applied = svc.review(req, request.user, approve, request.data.get("review_note"))
        except svc.StatusError as exc:
            return self.fail(str(exc), exc.errors, exc.http_status)
        log_activity(request=request, action="UPDATE", module="ORGANIZATION", object_type="OrganizationStatusRequest",
                     object_id=req.id, description=f"{req.get_request_type_display()} request for "
                                                   f"'{req.organization.organization_name}' {req.status.lower()}.")
        msg = ("Approved and applied." if applied else
               f"Approved; it applies on {req.effective_date:%d %b %Y}." if approve else "Rejected.")
        return self.ok(msg, svc.request_row(req, with_org=True))


class SuOrganizationSetStatusAPIView(_OrgStatusBase):
    """#SU {organization_id, status ACTIVE|SUSPENDED|CLOSED, reason} — applies now."""

    def post(self, request):
        if (err := self.su(request)):
            return err
        from . import org_status as svc
        org = Organization.objects.filter(id=request.data.get("organization_id") or 0).first()
        if org is None:
            return self.fail("Organization not found.", http_status=status.HTTP_404_NOT_FOUND)
        to = str(request.data.get("status") or "").upper()
        reason = str(request.data.get("reason") or "").strip()
        errors = {}
        if to not in ("ACTIVE", "SUSPENDED", "CLOSED"):
            errors["status"] = ["ACTIVE, SUSPENDED or CLOSED."]
        if not 5 <= len(reason) <= 2000:
            errors["reason"] = ["5-2000 characters."]
        if errors:
            return self.fail("Validation failed.", errors)
        try:
            svc.apply(org, to, reason, request.user)
        except svc.StatusError as exc:
            return self.fail(str(exc), exc.errors, exc.http_status)
        # an open request that this change makes pointless is closed
        org.status_requests.filter(status="PENDING").update(
            status="CANCELLED", review_note="Closed: the platform admin changed the status directly.")
        org.refresh_from_db()
        log_activity(request=request, action="UPDATE", module="ORGANIZATION", object_type="Organization",
                     object_id=org.id, description=f"'{org.organization_name}' set to {to}: {reason[:200]}")
        return self.ok(f"Company is now {svc.LABEL[to]}.", svc.status_brief(org))


class SuOrganizationStatusHistoryAPIView(_OrgStatusBase):
    """#SU {organization_id} status, impact, history, requests."""

    def post(self, request):
        if (err := self.su(request)):
            return err
        from . import org_status as svc
        org = Organization.objects.filter(id=request.data.get("organization_id") or 0).first()
        if org is None:
            return self.fail("Organization not found.", http_status=status.HTTP_404_NOT_FOUND)
        data = svc.status_brief(org)
        data["impact"] = svc.impact(org)
        data["history"] = [svc.log_row(l) for l in org.status_logs.select_related("changed_by")[:50]]
        data["requests"] = [svc.request_row(r) for r in org.status_requests.select_related(
            "requested_by", "reviewed_by")[:50]]
        return self.ok("Company status history fetched successfully.", data)


# =========================================================
# BATCH 51: COMPANY LETTERS / CODES (super admin only)
#   #SU organization/su/code-check/         {letters, organization_id?} -> available?, suggestion
#   #SU organization/su/set-code/           {organization_id, letters, confirm?} -> preview / change
#   #SU organization/su/renumber-employees/ {organization_id, confirm?} -> preview / renumber (before first
#        finalised payroll only)
# =========================================================

class SuCompanyCodeCheckAPIView(_OrgStatusBase):
    """#SU {letters, organization_id?} or {name} for a suggestion."""

    def post(self, request):
        if (err := self.su(request)):
            return err
        from common.numbering import CodeError, clean_letters, letters_problem, suggest_letters
        org = Organization.objects.filter(id=request.data.get("organization_id") or 0).first()
        name = request.data.get("name") or (org.organization_name if org else "")
        letters = clean_letters(request.data.get("letters"))
        try:
            suggestion = suggest_letters(name, org) if name else None
        except CodeError:
            suggestion = None
        problem = letters_problem(letters, org) if letters else "Type 2 to 4 letters."
        return self.ok("Checked.", {"letters": letters or None, "available": problem is None, "reason": problem,
                                    "suggestion": suggestion})


class SuCompanyCodeSetAPIView(_OrgStatusBase):
    """#SU {organization_id, letters, confirm}. Without confirm: preview (new company code, employees who keep
    their codes). Existing employee codes never change here."""

    def post(self, request):
        if (err := self.su(request)):
            return err
        from app.employees.models import Employee
        from common.numbering import CodeError, clean_letters, company_code, letters_problem, set_letters
        org = Organization.objects.filter(id=request.data.get("organization_id") or 0).first()
        if org is None:
            return self.fail("Organization not found.", http_status=status.HTTP_404_NOT_FOUND)
        letters = clean_letters(request.data.get("letters"))
        problem = letters_problem(letters, org)
        if problem:
            return self.fail("Validation failed.", {"letters": [problem]})
        keep = Employee.objects.filter(organization=org).count()
        preview = {"organization_id": org.id, "old_letters": org.code_prefix, "letters": letters,
                   "old_company_code": org.organization_code,
                   "company_code": company_code(letters, org.created_at or timezone.now()),
                   "employees_keeping_old_codes": keep, "next_employee_code": f"{letters}001" if not org.code_prefix
                   or org.code_prefix != letters else None,
                   "warning": (f"{keep} employee(s) keep their current codes (they are their login names); "
                               f"new employees get {letters}...") if keep else None}
        if str(request.data.get("confirm")).lower() not in ("1", "true", "yes"):
            return self.ok("Preview. Send confirm: true to change.", preview)
        from app.accounts.models import CodeSequence
        try:
            with transaction.atomic():
                old = org.code_prefix
                set_letters(org, letters)
                if old != letters:          # new letters start a new employee series
                    CodeSequence.objects.filter(organization=org, key="EMPLOYEE", year=0).delete()
        except CodeError as exc:
            return self.fail("Validation failed.", {"letters": [str(exc)]})
        log_activity(request=request, action="UPDATE", module="ORGANIZATION", object_type="Organization",
                     object_id=org.id, description=f"Company letters of '{org.organization_name}' set to {letters}.")
        preview["company_code"] = org.organization_code
        return self.ok("Company letters changed.", preview)


class SuRenumberEmployeesAPIView(_OrgStatusBase):
    """#SU {organization_id, confirm}. Gives every employee a new code (letters + counter, in joining order) and
    the same username. Only before the company's first finalised payroll. Each employee is told."""

    def post(self, request):
        if (err := self.su(request)):
            return err
        from app.employees.models import Employee
        from app.payroll.models import PayrollRun
        from common.numbering import ensure_letters
        org = Organization.objects.filter(id=request.data.get("organization_id") or 0).first()
        if org is None:
            return self.fail("Organization not found.", http_status=status.HTTP_404_NOT_FOUND)
        if PayrollRun.objects.filter(organization=org, status="FINALIZED").exists():
            return self.fail("This company already has a finalised payroll; employee codes can no longer change.")
        letters = org.code_prefix or ensure_letters(org, save=False)
        emps = list(Employee.objects.filter(organization=org).select_related("user")
                    .order_by("joining_date", "created_at", "id"))
        plan, n = [], 0
        for e in emps:
            n += 1
            plan.append((e, f"{letters}{n:03d}"))
        clash = set(Employee.objects.filter(employee_code__in=[c for _e, c in plan])
                    .exclude(organization=org).values_list("employee_code", flat=True))
        rows = [{"employee_id": e.id, "name": e.get_full_name() if hasattr(e, "get_full_name") else
                 f"{e.first_name} {e.last_name}".strip(), "old_code": e.employee_code, "new_code": c,
                 "has_login": bool(e.user_id)} for e, c in plan]
        if clash:
            return self.fail("Some new codes are used by another company; change the letters first.",
                             {"codes": sorted(clash)})
        if str(request.data.get("confirm")).lower() not in ("1", "true", "yes"):
            return self.ok("Preview. Send confirm: true to renumber.", {"letters": letters, "employees": rows})
        from django.contrib.auth import get_user_model

        from app.accounts.models import CodeSequence
        from app.communications.notification_service import notify
        User = get_user_model()
        with transaction.atomic():
            if not org.code_prefix:
                ensure_letters(org)
            # two passes so a new code never collides with an old one inside the company
            for e, _c in plan:
                Employee.objects.filter(pk=e.pk).update(employee_code=f"RN{e.pk}")
            for e, c in plan:
                Employee.objects.filter(pk=e.pk).update(employee_code=c)
                if e.user_id:
                    User.objects.filter(pk=e.user_id).update(username=c)
            seq, _ = CodeSequence.objects.get_or_create(organization=org, key="EMPLOYEE", year=0)
            seq.last_value = len(plan)
            seq.save(update_fields=["last_value"])
            for e, c in plan:
                if e.user_id:
                    transaction.on_commit(lambda u=e.user, code=c: notify(
                        users=u, event_code="EMPLOYEE_CODE_CHANGED", title="Your employee code has changed",
                        body=f"Your new employee code and username is {code}. Your password stays the same.",
                        reference_type="employee", reference_id=None))
        log_activity(request=request, action="UPDATE", module="ORGANIZATION", object_type="Organization",
                     object_id=org.id, description=f"{len(plan)} employee codes of '{org.organization_name}' renumbered.")
        return self.ok(f"{len(plan)} employee(s) renumbered.", {"letters": letters, "employees": rows})


# =========================================================
# BATCH 51: SET-PASSWORD LINK (public page from the welcome email)
#   #PUB accounts/set-password/<token>/   GET form, POST {password, confirm_password}
# =========================================================
from django.shortcuts import render as _render
from django.views import View as _View


class SetPasswordPublicView(_View):
    template_name = "set_password.html"

    def _ctx(self, t, **extra):
        user = t.user if t else None
        org = None
        if user is not None:
            from app.employees.models import Employee
            e = Employee.objects.select_related("organization").filter(user=user).first()
            org = e.organization if e else None
        ctx = {"username": user.username if user else None, "first_name": user.first_name if user else None,
               "company_name": org.organization_name if org else None}
        try:
            from common.branding import load_organization_logo
            if org is not None:
                logo, _n, mime = load_organization_logo(org, as_base64=True)
                if logo:
                    ctx.update({"logo_data": logo, "logo_mime": mime or "image/png"})
        except Exception:
            pass
        ctx.update(extra)
        return ctx

    def get(self, request, token):
        from .password_setup import find
        t, state = find(token)
        return _render(request, self.template_name, self._ctx(t, state=state),
                       status={"OPEN": 200, "MISSING": 404}.get(state, 410))

    def post(self, request, token):
        from .password_setup import SetupError, find, use
        try:
            user = use(token, request.POST.get("password", ""), request.POST.get("confirm_password", ""))
        except SetupError as exc:
            t, state = find(token)
            return _render(request, self.template_name, self._ctx(t, state=state, error=str(exc)),
                           status=400 if state == "OPEN" else 410)
        frontend = (getattr(settings, "FRONTEND_URL", None) or "").rstrip("/")
        return _render(request, self.template_name, {"state": "DONE", "username": user.username,
                                                     "login_url": f"{frontend}/login" if frontend else ""})


# =========================================================
# Batch 52: company defaults, platform setup, renumber (#SU)
# =========================================================
def _yes(value):
    return str(value or "").strip().lower() in ("true", "1", "yes")


class SuApplyDefaultsAPIView(_OrgStatusBase):
    """#SU {organization_id, starter_data?, confirm?}. Missing settings records always; starter data (shift, leave
    types, categories, salary structures) only with starter_data true and only into empty lists. Without confirm:
    preview. Never changes or deletes anything that exists."""

    def post(self, request):
        err = self.su(request)
        if err:
            return err
        org = Organization.objects.filter(id=request.data.get("organization_id")).first()
        if org is None:
            return self.fail("Company not found.", {"organization_id": ["Company not found."]},
                             http_status=status.HTTP_404_NOT_FOUND)
        from .company_defaults import apply_company_defaults
        apply = _yes(request.data.get("confirm"))
        result = apply_company_defaults(org, request.user, starter_data=_yes(request.data.get("starter_data")),
                                        apply=apply)
        result["organization_id"] = org.id
        count = len(result["settings"]) + len(result["starter_data"] or [])
        if apply:
            if count:
                log_activity(request=request, action="UPDATE", module="ORGANIZATION", object_type="Organization",
                             object_id=org.id, description=f"Company defaults applied to '{org.organization_name}'.",
                             new_data=result)
            return self.ok(f"{count} item(s) added." if count else "Nothing was missing.", result)
        return self.ok(f"Preview: {count} item(s) would be added. Send confirm: true to add them."
                       if count else "Nothing is missing.", result)


class PlatformSetupStatusAPIView(_OrgStatusBase):
    """#SU Checklist of platform data: present / missing / warning. Changes nothing."""

    def post(self, request):
        err = self.su(request)
        if err:
            return err
        from .platform_setup import run_setup
        result = run_setup(apply=False, fix_outdated=_yes(request.data.get("fix_outdated")))
        msg = (f"{result['to_add']} item(s) can be filled in." if result["to_add"] else "Nothing is missing.")
        if result["warnings"]:
            msg += f" {result['warnings']} warning(s)."
        return self.ok(msg, result)


class PlatformSetupRunAPIView(_OrgStatusBase):
    """#SU {confirm?, fix_outdated?}. Adds what is missing (roles, permissions, tax rules, statutory rates, PT
    Maharashtra, support settings, storage rules, company settings records; clears links to missing users).
    Without confirm: preview. Safe to run again."""

    def post(self, request):
        err = self.su(request)
        if err:
            return err
        from .platform_setup import run_setup
        apply = _yes(request.data.get("confirm"))
        result = run_setup(apply=apply, fix_outdated=_yes(request.data.get("fix_outdated")))
        if not apply:
            return self.ok(f"Preview: {result['to_add']} item(s) would be added. Send confirm: true to add them."
                           if result["to_add"] else "Nothing is missing.", result)
        if result["added"]:
            log_activity(request=request, action="UPDATE", module="PLATFORM", object_type="PlatformSetup",
                         description=f"Platform setup: {result['added']} item(s) filled in.",
                         new_data={"items": [i for i in result["items"] if i["added"]]})
        return self.ok(f"{result['added']} item(s) filled in." if result["added"] else "Nothing was missing.", result)


class PlatformRenumberAPIView(_OrgStatusBase):
    """#DEV #SU {tables? "location" | "platform" | "all" (default all), confirm?}. Renumbers ONLY the 7 tables copied
    to live by SQL to 1, 2, 3 ... (MySQL). Preview without confirm. confirm works only while DEBUG is True (your PC);
    never use it on live once companies use it."""

    def post(self, request):
        err = self.su(request)
        if err:
            return err
        from django.conf import settings as dj_settings
        from app.location_master.renumber import LOCATION_KEYS, PLATFORM_KEYS, RenumberError, renumber
        which = str(request.data.get("tables") or "all").lower()
        keys = {"location": LOCATION_KEYS, "platform": PLATFORM_KEYS}.get(which, LOCATION_KEYS + PLATFORM_KEYS)
        apply = _yes(request.data.get("confirm"))
        if apply and not dj_settings.DEBUG:
            return self.fail("Renumbering is a development tool: it works only while DEBUG is True (your own PC).",
                             http_status=status.HTTP_403_FORBIDDEN)
        try:
            report = renumber(apply=apply, keys=keys)
        except RenumberError as exc:
            return self.fail(str(exc))
        if report["applied"]:
            log_activity(request=request, action="UPDATE", module="PLATFORM", object_type="Renumber",
                         description=f"Ids renumbered ({which}).", new_data={"tables": report["tables"]})
            return self.ok("Done: numbered 1, 2, 3 ... and all references follow.", report)
        if report["changes"] == 0:
            return self.ok("Already numbered 1, 2, 3 ... nothing to do.", report)
        return self.ok(f"Preview: {report['changes']} id(s) would change. Send confirm: true to do it "
                       "(take a database backup first).", report)


class UserReactivateAPIView(APIView):
    """
    #SU Batch 52d {id, reason?}: switch a deactivated account back on.
    Refused when the account belongs to a deactivated employee (reactivate the employee in that company instead:
    employees/reactivate/ sets a new joining date and turns the login on) or when all of its companies are
    suspended / closed (reactivate the company first).
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        denied = _super_admin_only(request)
        if denied:
            return denied
        user = User.objects.filter(id=request.data.get("id") or 0).first()
        if user is None:
            return Response({"status": False, "message": "Account not found.", "data": None},
                            status=status.HTTP_404_NOT_FOUND)
        if user.is_active:
            return Response({"status": False, "message": "This account is already active.", "data": None},
                            status=status.HTTP_400_BAD_REQUEST)
        from app.employees.models import Employee
        emp = Employee.objects.filter(user=user, is_active=False).select_related("organization").first()
        if emp is not None and not Employee.objects.filter(user=user, is_active=True).exists():
            return Response({"status": False, "data": None,
                             "message": f"This account belongs to employee {emp.employee_code} of "
                                        f"{emp.organization.organization_name}, who has left. Reactivate the "
                                        f"employee in that company (employees/reactivate/) - that also turns the "
                                        f"login back on."}, status=status.HTTP_400_BAD_REQUEST)
        companies = Organization.objects.filter(Q(owner=user) | Q(memberships__user=user)).distinct()
        if companies.exists() and not companies.filter(is_active=True).exists():
            names = ", ".join(companies.values_list("organization_name", flat=True)[:3])
            return Response({"status": False, "data": None,
                             "message": f"Every company of this account is suspended or closed ({names}). "
                                        f"Reactivate the company first."}, status=status.HTTP_400_BAD_REQUEST)
        user.is_active = True
        user.save(update_fields=["is_active", "updated_at"])
        reason = str(request.data.get("reason") or "").strip()
        log_activity(request=request, action="UPDATE", module="USER", object_type="User", object_id=user.id,
                     description=f"User '{user.username}' reactivated." + (f" Reason: {reason}" if reason else ""),
                     new_data=UserSerializer(user).data)
        return Response({"status": True, "message": "Account reactivated. The person can sign in again.",
                         "data": UserSerializer(user).data}, status=status.HTTP_200_OK)


# =========================================================
# BATCH 53: SUPER ADMIN — FIND A LOGIN / OWNER SIGN-IN HELP
# =========================================================
def _login_brief(u):
    from app.employees.models import Employee
    memberships = OrganizationMembership.objects.filter(user=u).select_related("organization")
    return {
        "id": u.id, "username": u.username, "name": (u.get_full_name() or u.username).strip(),
        "email": u.email, "mobile": getattr(u, "mobile", None), "is_active": u.is_active,
        "role": u.role.name if getattr(u, "role_id", None) else None, "is_super_admin": is_super_admin(u),
        "last_login": u.last_login, "password_is_temporary": getattr(u, "password_is_temporary", False),
        "companies": [{"organization_id": m.organization_id, "organization_name": m.organization.organization_name,
                       "organization_code": m.organization.organization_code,
                       "company_status": m.organization.status, "membership_active": m.is_active,
                       "is_owner": m.organization.owner_id == u.id} for m in memberships],
        "employee_records": [{"employee_id": e.id, "employee_code": e.employee_code,
                              "organization_id": e.organization_id, "is_active": e.is_active,
                              "employment_status": e.employment_status}
                             for e in Employee.objects.filter(user=u)],
    }


class UserLookupAPIView(OrgAPIView):
    """#SU {email? | mobile? | username?} exact match (email / username ignore case). The login(s) found with
    their companies, owner flags and employee records."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        denied = _super_admin_only(request)
        if denied:
            return denied
        email = str(request.data.get("email") or "").strip()
        mobile = "".join(ch for ch in str(request.data.get("mobile") or "") if ch.isdigit())
        username = str(request.data.get("username") or "").strip()
        if not (email or mobile or username):
            return self.fail("Send email, mobile or username.", {"email": ["Send email, mobile or username."]})
        q = Q()
        if email:
            q |= Q(email__iexact=email)
        if mobile:
            q |= Q(mobile=mobile) | Q(mobile=mobile[-10:]) | Q(mobile=f"+91{mobile[-10:]}")
        if username:
            q |= Q(username__iexact=username)
        users = list(User.objects.filter(q).select_related("role")[:5])
        if not users:
            return self.fail("No login found.", http_status=status.HTTP_404_NOT_FOUND)
        return self.ok("Login found.", [_login_brief(u) for u in users])


class SuOwnerLoginHelpAPIView(OrgAPIView):
    """#SU {organization_id} the owner gets a new temporary password and a set-password link by email
    (old links stop working). Refused when the company has no owner, the owner login is inactive or has
    no email."""
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        denied = _super_admin_only(request)
        if denied:
            return denied
        org = Organization.objects.select_related("owner").filter(id=request.data.get("organization_id") or 0).first()
        if org is None:
            return self.fail("Company not found.", http_status=status.HTTP_404_NOT_FOUND)
        owner = org.owner
        if owner is None:
            return self.fail("This company has no owner. Assign one first (organization/assign-owner/).")
        if not owner.is_active:
            return self.fail("The owner's login is deactivated. Reactivate it first (user/reactivate/).")
        if not owner.email:
            return self.fail("The owner's login has no email address.")
        from app.employees.services import _temporary_password
        from .password_setup import issue, mark_temporary
        password = _temporary_password()
        owner.set_password(password)
        owner.save(update_fields=["password"])
        mark_temporary(owner)
        link = issue(owner, public_base(request))
        logout_all_sessions(owner)

        def _send(user_id=owner.pk, pwd=password, url=link, org_id=org.pk):
            from common.emails import send_branded_email
            u = User.objects.get(pk=user_id)
            o = Organization.objects.get(pk=org_id)
            frontend = (settings.FRONTEND_URL or "").rstrip("/")
            try:
                send_branded_email(
                    to=u.email, subject=f"New sign-in details - {o.organization_name}",
                    template="employee_account_created.html", organization=o,
                    context={"first_name": u.first_name, "last_name": u.last_name, "username": u.username,
                             "email": u.email, "password": pwd, "employee_code": u.username,
                             "organization_name": o.organization_name,
                             "login_url": f"{frontend}/login" if frontend else "", "set_password_url": url,
                             "link_hours": 72, "resent": True})
            except Exception:
                logging.getLogger(__name__).exception("Owner sign-in email failed for user %s", user_id)

        transaction.on_commit(_send)
        log_activity(request=request, action="PASSWORD_CHANGE", module="USER", object_type="User", object_id=owner.id,
                     description=f"Super admin sent new sign-in details to the owner of {org.organization_name}.")
        return self.ok("New sign-in details are being emailed to the owner.",
                       {"organization_id": org.id, "owner": {"id": owner.id, "username": owner.username,
                                                             "email": owner.email}})


# =========================================================
# BATCH 57: SIGN-IN FINISH, 2-STEP SIGN-IN, SECURITY SETTINGS
# =========================================================
def two_step_or_finish(request, user, pol=None, via=None):
    """Batch 57/61: ask for the 2-step code (email or authenticator app) unless not needed, the device is trusted or
    an admin reset allows one sign-in without it; otherwise sign in."""
    from . import security as _sec
    pol = pol or _sec.policy(user)
    need = _sec.needs_two_factor(user, pol)
    if need and via == "GOOGLE" and pol["two_factor"] != "REQUIRED":
        need = False                       # batch 61: Google sign-in skips an OPTIONAL 2-step (not a REQUIRED one)
    if need and _sec.device_trusted(user, request.data.get("trusted_device_token")):
        need = False
    if need and _sec.use_skip(user):
        log_activity(request=request, user=user, action="LOGIN", module="SECURITY", object_type="User",
                     object_id=user.id, description="Signed in without the 2-step code once (after an admin reset).")
        need = False
    if not need:
        return finish_login(request, user, pol)
    try:
        with transaction.atomic():
            _ch, data = _sec.start_challenge(user, request, pol)
    except _sec.SecurityError as exc:
        return Response({"status": False, "message": exc.message, "data": exc.data}, status=exc.http_status)
    data["trust_device_days"] = pol.get("trust_days") or 0
    if data["channel"] == "APP":
        msg = "Enter the 6-digit code from your authenticator app."
    elif data.get("email_sent") is False:
        msg = (f"We could not send the code to {data['sent_to']}. Tap 'Resend code' in a minute, or ask your "
               f"admin to check your email address.")
    else:
        msg = f"Enter the code sent to {data['sent_to']}."
    return Response({"status": True, "message": msg, "data": data}, status=status.HTTP_200_OK)


def finish_login(request, user, pol=None, trusted_device_token=None, message="Login successful."):
    """Tokens + the usual login response; signs out the oldest devices beyond the company's limit."""
    from . import security as _sec
    pol = pol or _sec.policy(user)
    refresh = RefreshToken.for_user(user)
    signed_out = _sec.enforce_device_limit(user, pol)
    log_activity(request=request, user=user, action="LOGIN", module="AUTH", object_type="User", object_id=user.id,
                 description=f"User '{user.username}' logged in successfully.")
    data = {"access": str(refresh.access_token), "refresh": str(refresh), "user": UserSerializer(user).data,
            "password_change_required": _sec.password_change_required(user, pol)}
    if trusted_device_token:
        data["trusted_device_token"] = trusted_device_token
    if signed_out:
        data["devices_signed_out"] = signed_out
    return Response({"status": True, "message": message, "data": data}, status=status.HTTP_200_OK)


class LoginVerifyTwoFactorAPIView(APIView):
    """#PUB {challenge_token, code, method? (RECOVERY for a recovery code), trust_device? (true)} -> tokens
    (+ trusted_device_token to send as trusted_device_token on the next login from this device)."""
    permission_classes = [AllowAny]
    throttle_classes = [LoginRateThrottle]

    def post(self, request):
        from . import security as _sec
        try:
            user = _sec.verify_challenge(request.data.get("challenge_token"), request.data.get("code"),
                                         method=request.data.get("method"))
        except _sec.SecurityError as exc:
            return Response({"status": False, "message": exc.message, "data": exc.data}, status=exc.http_status)
        if not user.is_active:
            return Response({"status": False, "message": "Your account is inactive.", "data": None},
                            status=status.HTTP_403_FORBIDDEN)
        pol = _sec.policy(user)
        token = None
        trust = str(request.data.get("trust_device") or "").lower() in ("1", "true", "yes")
        if trust and pol.get("trust_days"):
            token = _sec.trust_device(user, pol["trust_days"], request)
        return finish_login(request, user, pol, trusted_device_token=token)


class LoginResendTwoFactorAPIView(APIView):
    """#PUB {challenge_token, method? (EMAIL: on an authenticator-app sign-in, send a code by email instead)}
    new code (once a minute, 5 times)."""
    permission_classes = [AllowAny]
    throttle_classes = [LoginRateThrottle]

    def post(self, request):
        from . import security as _sec
        try:
            with transaction.atomic():
                ch = _sec.resend_challenge(request.data.get("challenge_token"), method=request.data.get("method"))
        except _sec.SecurityError as exc:
            return Response({"status": False, "message": exc.message, "data": exc.data}, status=exc.http_status)
        ch.refresh_from_db(fields=["email_failed"])
        data = {"channel": "EMAIL", "sent_to": _sec._mask(ch.user.email), "email_sent": not ch.email_failed}
        if ch.email_failed:
            return Response({"status": False, "message": "We could not send the code. Try again in a minute, or ask "
                                                         "your admin to check your email address.", "data": data},
                            status=status.HTTP_502_BAD_GATEWAY)
        return Response({"status": True, "message": f"A new code was sent to {data['sent_to']}.", "data": data})


SEC_FIELDS = {"admin_2fa": "choice", "employee_2fa": "choice", "trust_device_days": (0, 90),
              "password_min_length": (6, 64), "password_require_mix": "bool", "password_expiry_days": (0, 365),
              "lockout_attempts": (0, 20), "lockout_minutes": (1, 1440), "idle_timeout_minutes": (0, 1440),
              "max_devices": (0, 20),
              "allow_email_2fa": "bool", "allow_app_2fa": "bool", "allow_google_login": "bool",       # batch 61
              "reset_requires_app_code": "bool"}                                                    # batch 64b


def _sec_row(s):
    from .models import PlatformSecuritySettings
    row = {k: getattr(s, k) for k in SEC_FIELDS}
    plat = PlatformSecuritySettings.get()
    row["admin_2fa_forced_by_platform"] = plat.force_admin_2fa
    from . import google_auth                                      # batch 61
    row["google_available"] = bool(plat.google_login_enabled and google_auth.configured())
    row["updated_at"] = s.updated_at
    return row


class CompanySecuritySettingsAPIView(OrgAPIView):
    """#A perm settings.manage: get (empty body) / save {admin_2fa OFF|OPTIONAL|REQUIRED, employee_2fa, trust_device_days
    0-90 (0 = ask every time), password_min_length 6-64, password_require_mix, password_expiry_days 0-365 (0 = never),
    lockout_attempts 0-20 (0 = never), lockout_minutes, idle_timeout_minutes 0-1440 (0 = off), max_devices 0-20,
    reset_requires_app_code (batch 64b, default false: forgot password = email code only)}."""

    def post(self, request):
        from . import security as _sec
        from common.permissions import require_perm
        org, err = get_user_organization(request)
        if err:
            return err
        denied = require_perm(request, org, "settings.manage")
        if denied:
            return denied
        s = _sec.company_settings(org)
        d, errors, changed = request.data, {}, {}
        for k, kind in SEC_FIELDS.items():
            if k not in d:
                continue
            v = d.get(k)
            if kind == "choice":
                v = str(v or "").upper()
                if v not in ("OFF", "OPTIONAL", "REQUIRED"):
                    errors[k] = ["OFF, OPTIONAL or REQUIRED."]
                    continue
            elif kind == "bool":
                v = str(v).lower() in ("1", "true", "yes")
            else:
                lo, hi = kind
                if not str(v).isdigit() or not lo <= int(v) <= hi:
                    errors[k] = [f"{lo} to {hi}."]
                    continue
                v = int(v)
            if getattr(s, k) != v:
                changed[k] = v
        if not changed.get("allow_email_2fa", s.allow_email_2fa) and not changed.get("allow_app_2fa", s.allow_app_2fa):
            errors["allow_email_2fa"] = ["Keep at least one 2-step method (email or authenticator app)."]
        if errors:
            return self.fail("Validation failed.", errors)
        if changed:
            for k, v in changed.items():
                setattr(s, k, v)
            s.updated_by = request.user
            s.save()
            log_activity(request=request, action="UPDATE", module="SECURITY", object_type="CompanySecuritySettings",
                         object_id=s.id, description="Security settings changed.", new_data=changed, organization=org)
        return self.ok("Saved." if changed else "Security settings fetched.", _sec_row(s))


class MySecurityAPIView(OrgAPIView):
    """#E #A #SU my sign-in security: 2-step rule for me, my choice, trusted devices, password expiry."""

    def post(self, request):
        from . import security as _sec
        from .models import TrustedDevice
        pol = _sec.policy(request.user)
        sec = _sec.user_sec(request.user)
        from .models import SocialLogin
        from . import google_auth
        return self.ok("Fetched.", {
            "two_factor_rule": pol["two_factor"], "two_factor_on": _sec.needs_two_factor(request.user, pol),
            "can_choose": pol["two_factor"] == "OPTIONAL", "my_choice": sec.two_factor_enabled,
            # batch 61
            "tier": pol.get("tier") or "EMPLOYEE", "method": _sec.method_for(request.user, pol, sec),
            "app_allowed": pol.get("allow_app", True), "email_allowed": pol.get("allow_email", True),
            "app_configured": bool(sec.totp_secret), "app_since": sec.totp_confirmed_at,
            "recovery_codes_left": _sec.recovery_left(request.user) if sec.totp_secret else 0,
            "google_available": bool(pol.get("allow_google", True) and google_auth.configured()),
            "google_linked": SocialLogin.objects.filter(user=request.user, provider="GOOGLE").exists(),
            "has_password": request.user.has_usable_password(),
            "trust_device_days": pol.get("trust_days") or 0,
            "password_change_required": _sec.password_change_required(request.user, pol),
            "password_changed_at": sec.password_changed_at,
            "trusted_devices": [_sec.device_row(t) for t in TrustedDevice.objects.filter(
                user=request.user, revoked=False, expires_at__gt=timezone.now())]})


class MyTwoFactorAPIView(OrgAPIView):
    """#E #A #SU {enable true|false, password} turn my own 2-step sign-in on / off (only when the rule is OPTIONAL)."""

    def post(self, request):
        from . import security as _sec
        pol = _sec.policy(request.user)
        if pol["two_factor"] != "OPTIONAL":
            return self.fail("2-step sign-in is " + ("required" if pol["two_factor"] == "REQUIRED" else "switched off")
                             + " by your company; you cannot change it.")
        if not request.user.check_password(str(request.data.get("password") or "")):
            return self.fail("Validation failed.", {"password": ["Wrong password."]})
        enable = self.parse_bool(request.data.get("enable"))
        if enable is None:
            return self.fail("Validation failed.", {"enable": ["true or false."]})
        sec = _sec.user_sec(request.user)
        sec.two_factor_enabled = bool(enable)
        sec.save(update_fields=["two_factor_enabled"])
        log_activity(request=request, action="UPDATE", module="SECURITY", object_type="User", object_id=request.user.id,
                     description=f"2-step sign-in turned {'on' if enable else 'off'}.")
        return self.ok("2-step sign-in is " + ("on." if enable else "off."), {"my_choice": bool(enable)})


class MyDevicesRevokeAPIView(OrgAPIView):
    """#E #A #SU {device_id | all: true} forget trusted devices (the code is asked again there)."""

    def post(self, request):
        from .models import TrustedDevice
        qs = TrustedDevice.objects.filter(user=request.user, revoked=False)
        if not self.parse_bool(request.data.get("all")):
            qs = qs.filter(id=request.data.get("device_id") or 0)
        n = qs.update(revoked=True)
        return self.ok(f"{n} device(s) forgotten.", {"revoked": n})


class SecurityUnlockAPIView(OrgAPIView):
    """#A perm employee.update {employee_id} unlock a login locked by wrong passwords. #SU: {user_id} any login."""

    def post(self, request):
        from . import security as _sec
        if is_super_admin(request.user) and request.data.get("user_id"):
            target = User.objects.filter(id=request.data.get("user_id")).first()
        else:
            from app.employees.models import Employee
            from common.permissions import require_perm
            org, err = get_user_organization(request)
            if err:
                return err
            denied = require_perm(request, org, "employee.update")
            if denied:
                return denied
            emp = Employee.objects.filter(organization=org, id=request.data.get("employee_id") or 0).first()
            target = emp.user if emp and emp.user_id else None
        if target is None:
            return self.fail("Login not found.", http_status=status.HTTP_404_NOT_FOUND)
        _sec.unlock(target)
        log_activity(request=request, action="UPDATE", module="SECURITY", object_type="User", object_id=target.id,
                     description=f"Login '{target.username}' unlocked.")
        return self.ok("Unlocked.")


class SuSecuritySettingsAPIView(OrgAPIView):
    """#SU get / save {superadmin_2fa, superadmin_trust_device_days 0-90, force_admin_2fa, lockout_attempts 0-20,
    lockout_minutes, password_min_length 6-64, google_login_enabled, google_signup_enabled (batch 61), superadmin_reset_app_code (batch 64b, default false)}. Warning in the answer when super admin 2-step sign-in is off."""

    def post(self, request):
        from .models import PlatformSecuritySettings
        denied = _super_admin_only(request)
        if denied:
            return denied
        p = PlatformSecuritySettings.get()
        d, errors, changed = request.data, {}, {}
        for k in ("superadmin_2fa", "force_admin_2fa", "google_login_enabled", "google_signup_enabled",  # b61
                  "superadmin_reset_app_code"):                                                         # b64b
            if k in d:
                changed[k] = str(d.get(k)).lower() in ("1", "true", "yes")
        for k, lo, hi in (("superadmin_trust_device_days", 0, 90), ("lockout_attempts", 0, 20),
                          ("lockout_minutes", 1, 1440), ("password_min_length", 6, 64)):
            if k in d:
                if not str(d.get(k)).isdigit() or not lo <= int(d.get(k)) <= hi:
                    errors[k] = [f"{lo} to {hi}."]
                else:
                    changed[k] = int(d.get(k))
        if errors:
            return self.fail("Validation failed.", errors)
        if changed:
            for k, v in changed.items():
                setattr(p, k, v)
            p.updated_by = request.user
            p.save()
            log_activity(request=request, action="UPDATE", module="SECURITY", object_type="PlatformSecuritySettings",
                         object_id=p.id, description="Platform security settings changed.", new_data=changed)
        row = {k: getattr(p, k) for k in ("superadmin_2fa", "superadmin_trust_device_days", "force_admin_2fa",
                                          "lockout_attempts", "lockout_minutes", "password_min_length",
                                          "google_login_enabled", "google_signup_enabled",
                                          "superadmin_reset_app_code")}
        from . import google_auth
        row["google_configured"] = google_auth.configured()          # batch 61: GOOGLE_CLIENT_IDS in .env
        row["warnings"] = [] if p.superadmin_2fa else [
            "2-step sign-in for super admins is off. Keep it on in production: this login controls every company."]
        row["updated_at"] = p.updated_at
        return self.ok("Saved." if changed else "Fetched.", row)


# =========================================================
# Batch 58: health checks
# =========================================================

class HealthPingAPIView(APIView):
    """#PUB GET or POST. For a load balancer / uptime monitor: 200 when the database answers, else 503. No data."""
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = []

    def _answer(self):
        from .health import ping
        result = ping()
        code = status.HTTP_200_OK if result["status"] == "ok" else status.HTTP_503_SERVICE_UNAVAILABLE
        return Response({"status": result["status"] == "ok",
                         "message": "OK" if code == 200 else "Database not reachable", "data": result},
                        status=code)

    def get(self, request):
        return self._answer()

    def post(self, request):
        return self._answer()


class SuHealthAPIView(OrgAPIView):
    """#SU Platform health: database, migrations, Celery, cache, file storage, disk, email, Sentry, keys, debug.
    {skip?: ["storage", "celery"]}"""

    def post(self, request):
        from .health import details
        denied = _super_admin_only(request)
        if denied:
            return denied
        skip = request.data.get("skip") or []
        if isinstance(skip, str):
            skip = [s.strip() for s in skip.split(",") if s.strip()]
        return self.ok("Platform health checked.", details(skip=set(skip)))


# =========================================================
# Batch 60: automatic daily database backup settings
# =========================================================

class DatabaseBackupSettingsAPIView(OrgAPIView):
    """#SU get (empty body) / save {auto_backup_enabled?, keep_auto_backups? (1-100), keep_manual_days? (1-365)};
    {run_now: true} makes one automatic backup now (same as the daily run)."""

    def post(self, request):
        from .backup_services import backup_settings_row, run_auto_backup
        from .models import BackupSettings
        denied = _super_admin_only(request)
        if denied:
            return denied
        d, errors, changed = request.data, {}, False
        st = BackupSettings.get()
        if "auto_backup_enabled" in d:
            st.auto_backup_enabled, changed = bool(self.parse_bool(d.get("auto_backup_enabled"))), True
        if "keep_manual_days" in d:
            try:
                v = int(d.get("keep_manual_days"))
                if not 1 <= v <= 365:
                    raise ValueError
                st.keep_manual_days, changed = v, True
            except (TypeError, ValueError):
                errors["keep_manual_days"] = ["1 to 365 days."]
        keep = None
        if "keep_auto_backups" in d:
            try:
                keep = int(d.get("keep_auto_backups"))
                if not 1 <= keep <= 100:
                    raise ValueError
            except (TypeError, ValueError):
                errors["keep_auto_backups"] = ["1 to 100 backups."]
        if errors:
            return self.fail("Validation failed.", errors)
        if changed:
            st.updated_by = request.user
            st.save()
        if keep is not None:
            from app.storage_manager.services import DB_BACKUP_DEFAULT_KEEP  # noqa: F401
            from app.storage_manager.models import StoragePolicy
            pol, _ = StoragePolicy.objects.get_or_create(category="DB_BACKUPS", defaults={"enabled": True})
            pol.keep_last, pol.updated_by = keep, request.user
            pol.save(update_fields=["keep_last", "updated_by", "updated_at"])
            changed = True
        result = None
        if self.parse_bool(d.get("run_now")):
            result = run_auto_backup(force=True)
        if changed or result:
            try:
                log_activity(request=request, organization=None, action="UPDATE", module="ACCOUNTS",
                             object_type="BackupSettings", object_id=st.id,
                             description=("Backup settings saved. " if changed else "")
                                         + (f"Backup run now: {result['status']}." if result else ""))
            except Exception:
                pass
        data = backup_settings_row(BackupSettings.get())
        if result:
            data["run_now"] = result
        msg = ("Backup made." if result and result["status"] == "DONE" else
               "Backup failed: " + str(result.get("error")) if result else
               "Backup settings saved." if changed else "Backup settings fetched.")
        return self.ok(msg, data)


# =========================================================
# Batch 61: authenticator app, recovery codes, 2-step reset, Google sign-in
# =========================================================

def _security_mail(user, title, body):
    """Short security notice to the person (never raises)."""
    if not user.email:
        return
    try:
        from common.emails import send_branded_email
        from . import security as _sec
        org = _sec.user_org(user)
        send_branded_email(to=user.email, subject=title, template="email/security_notice.html", organization=org,
                           context={"title": title, "body": body, "name": user.first_name or ""},
                           text=f"{title}\n\n{body}\n\nWas this not you? Contact your company admin at once.",
                           fail_silently=True)
    except Exception:                                          # noqa: BLE001
        logging.getLogger(__name__).exception("Security notice email failed")


def _check_password_field(request):
    pw = str(request.data.get("password") or "")
    if not request.user.has_usable_password():
        return None                    # signed up with Google and never set a password: nothing to confirm
    if not request.user.check_password(pw):
        return {"password": ["Wrong password."]}
    return None


class MyAppTwoFactorSetupAPIView(OrgAPIView):
    """#E #A #SU {password} start the authenticator app setup -> otpauth_uri (show as QR) + secret (type in by hand).
    Valid 15 minutes; nothing changes until confirm."""

    def post(self, request):
        from . import security as _sec
        pol = _sec.policy(request.user)
        if not pol.get("allow_app", True):
            return self.fail("Your company does not allow authenticator apps. Codes come by email.", http_status=403)
        bad = _check_password_field(request)
        if bad:
            return self.fail("Validation failed.", bad)
        return self.ok("Scan the QR code with Google Authenticator (or any authenticator app), then enter the "
                       "6-digit code to finish.", _sec.app_setup(request.user))


class MyAppTwoFactorConfirmAPIView(OrgAPIView):
    """#E #A #SU {code} finish the setup: the app is now used for 2-step sign-in. Returns 10 recovery codes ONCE."""

    def post(self, request):
        from . import security as _sec
        try:
            with transaction.atomic():
                codes = _sec.app_confirm(request.user, request.data.get("code"))
        except _sec.SecurityError as exc:
            return self.fail(exc.message, {"code": [exc.message]}, http_status=exc.http_status)
        log_activity(request=request, action="UPDATE", module="SECURITY", object_type="User",
                     object_id=request.user.id, description="Authenticator app turned on for 2-step sign-in.")
        _security_mail(request.user, "Authenticator app turned on",
                       "Your sign-in now asks for the 6-digit code from your authenticator app.")
        return self.ok("Authenticator app is on. Save these recovery codes somewhere safe: each works once if you "
                       "lose your phone. They will not be shown again.",
                       {"method": "APP", "recovery_codes": codes, "recovery_codes_left": len(codes)})


class MyAppTwoFactorDisableAPIView(OrgAPIView):
    """#E #A #SU {password, code (from the app or a recovery code)} stop using the app; codes come by email."""

    def post(self, request):
        from . import security as _sec
        sec = _sec.user_sec(request.user)
        if not sec.totp_secret:
            return self.fail("The authenticator app is not set up.")
        bad = _check_password_field(request)
        if bad:
            return self.fail("Validation failed.", bad)
        code = str(request.data.get("code") or "").strip().replace(" ", "")
        with transaction.atomic():
            ok = _sec.check_app_code(request.user, code) or _sec.use_recovery_code(request.user, code)
            if not ok:
                return self.fail("Wrong code.", {"code": ["Enter the code from your app or a recovery code."]})
            _sec.app_disable(request.user)
        log_activity(request=request, action="UPDATE", module="SECURITY", object_type="User",
                     object_id=request.user.id, description="Authenticator app turned off for 2-step sign-in.")
        _security_mail(request.user, "Authenticator app turned off",
                       "Your 2-step sign-in codes now come by email (when 2-step sign-in applies to you).")
        return self.ok("Authenticator app is off. Codes now come by email.", {"method": "EMAIL"})


class MyRecoveryCodesAPIView(OrgAPIView):
    """#E #A #SU {password} new set of 10 recovery codes (the old ones stop working). Shown once."""

    def post(self, request):
        from . import security as _sec
        if not _sec.user_sec(request.user).totp_secret:
            return self.fail("Recovery codes are for the authenticator app. Set up the app first.")
        bad = _check_password_field(request)
        if bad:
            return self.fail("Validation failed.", bad)
        with transaction.atomic():
            codes = _sec.new_recovery_codes(request.user)
        log_activity(request=request, action="UPDATE", module="SECURITY", object_type="User",
                     object_id=request.user.id, description="New recovery codes made.")
        return self.ok("New recovery codes. The old ones no longer work.",
                       {"recovery_codes": codes, "recovery_codes_left": len(codes)})


class MyGoogleUnlinkAPIView(OrgAPIView):
    """#E #A #SU {password} remove the linked Google account (sign in with Google links it again).
    Refused when the login has no password yet (it would lock the person out)."""

    def post(self, request):
        from .models import SocialLogin
        if not request.user.has_usable_password():
            return self.fail("Set a password first (Forgot password), then you can remove Google sign-in.")
        if not request.user.check_password(str(request.data.get("password") or "")):
            return self.fail("Validation failed.", {"password": ["Wrong password."]})
        n = SocialLogin.objects.filter(user=request.user, provider="GOOGLE").delete()[0]
        if n:
            log_activity(request=request, action="UPDATE", module="SECURITY", object_type="User",
                         object_id=request.user.id, description="Google account unlinked.")
        return self.ok("Google account removed." if n else "No Google account was linked.", {"google_linked": False})


class SecurityTwoFactorResetAPIView(OrgAPIView):
    """#A perm employee.update {employee_id, allow_skip?} / #SU {user_id, allow_skip?}: reset someone's 2-step
    sign-in (lost phone, wrong email, codes not arriving): own choice off, authenticator app + recovery codes
    removed, remembered devices forgotten. allow_skip: their next sign-in within 24 hours needs no code (once).
    The company rule still applies after that. The person is told by email."""

    def post(self, request):
        from . import security as _sec
        org = None
        if is_super_admin(request.user) and request.data.get("user_id"):
            target = User.objects.filter(id=request.data.get("user_id")).first()
        else:
            from app.employees.models import Employee
            from common.permissions import require_perm
            org, err = get_user_organization(request)
            if err:
                return err
            denied = require_perm(request, org, "employee.update")
            if denied:
                return denied
            emp = Employee.objects.filter(organization=org, id=request.data.get("employee_id") or 0).first()
            target = emp.user if emp and emp.user_id else None
            if target is not None and org.owner_id == target.id and request.user.id != target.id:
                return self.fail("Only the super admin can reset the company owner's 2-step sign-in.",
                                 http_status=status.HTTP_403_FORBIDDEN)
        if target is None:
            return self.fail("Login not found.", http_status=status.HTTP_404_NOT_FOUND)
        if target.is_superuser and not is_super_admin(request.user):
            return self.fail("Login not found.", http_status=status.HTTP_404_NOT_FOUND)
        allow_skip = bool(self.parse_bool(request.data.get("allow_skip")))
        with transaction.atomic():
            done = _sec.reset_two_factor(target, allow_skip=allow_skip)
        log_activity(request=request, action="UPDATE", module="SECURITY", object_type="User", object_id=target.id,
                     organization=org,
                     description=f"2-step sign-in reset for '{target.username}'"
                                 + (" (one sign-in without the code within 24 h)." if allow_skip else "."))
        _security_mail(target, "Your 2-step sign-in was reset",
                       "Your admin reset your 2-step sign-in: the authenticator app and remembered devices were "
                       "removed." + (" Your next sign-in in the next 24 hours will not ask for a code; set up "
                                     "2-step sign-in again after that." if allow_skip else
                                     " Sign in again; codes come by email until you set up the app again."))
        return self.ok("2-step sign-in reset." + (" The next sign-in within 24 hours needs no code."
                                                  if allow_skip else ""),
                       {"user_id": target.id, "devices_forgotten": done["devices_forgotten"],
                        "skip_until": done["skip_until"]})


class LoginGoogleAPIView(APIView):
    """#PUB {id_token, trusted_device_token?} "Continue with Google". The Google email must belong to an existing
    login (no account is made here: companies add their people). Then the usual checks: active, locked, company
    status, 2-step (asked only when the company rule is REQUIRED), device limit -> tokens or a 2-step challenge."""
    permission_classes = [AllowAny]
    throttle_classes = [LoginRateThrottle]

    def post(self, request):
        from . import google_auth
        from . import security as _sec
        from .models import PlatformSecuritySettings

        def no(message, code, reason=None, data=None):
            return Response({"status": False, "message": message, "data": {"reason": reason, **(data or {})}},
                            status=code)

        if not PlatformSecuritySettings.get().google_login_enabled:
            return no("Sign-in with Google is switched off. Sign in with your password.", 403, "GOOGLE_OFF")
        try:
            info = google_auth.verify(request.data.get("id_token"))
            user, link = google_auth.find_user(info)
        except google_auth.GoogleError as exc:
            return no(exc.message, exc.http_status, exc.reason)
        if user is None:
            log_activity(request=request, action="LOGIN_FAILED", module="AUTH", object_type="User",
                         description=f"Google sign-in: no account for '{info['email'][:80]}'.")
            return no("No account found for this Google email. Ask your company admin to add you, or sign up your "
                      "company.", 404, "NO_ACCOUNT", {"email": info["email"]})
        try:
            _sec.check_locked(user)
        except _sec.SecurityError as exc:
            return Response({"status": False, "message": exc.message, "data": exc.data}, status=exc.http_status)
        if not user.is_active:
            return no("Your account is inactive.", 403, "INACTIVE")
        from .org_status import effective_status, sign_in_block
        blocked = sign_in_block(user)
        if blocked:
            message, org = blocked
            return no(message, 403, "COMPANY_NOT_ACTIVE", {"organization_status": {
                "id": org.id, "name": org.organization_name, "status": effective_status(org)}})
        pol = _sec.policy(user)
        if not pol.get("allow_google", True):
            return no("Your company does not allow sign-in with Google. Sign in with your password.", 403,
                      "GOOGLE_OFF_FOR_COMPANY")
        first = link is None
        google_auth.link(user, info, link)
        if first:
            log_activity(request=request, user=user, action="UPDATE", module="SECURITY", object_type="User",
                         object_id=user.id, description="Google account linked (first Google sign-in).")
        _sec.register_success(user)
        return two_step_or_finish(request, user, pol, via="GOOGLE")


# =========================================================
# Batch 62: app version control
# =========================================================

class AppVersionCheckAPIView(APIView):
    """#PUB {platform EMPLOYEE_ANDROID|EMPLOYEE_IOS|ADMIN_ANDROID|ADMIN_IOS|KIOSK_ANDROID|KIOSK_IOS, version}
    -> {update NONE|OPTIONAL|REQUIRED, latest_version, min_supported_version, store_url, message}."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        from .app_versions import check
        res = check(request.data.get("platform"), request.data.get("version"))
        if res is None:
            res = {"update": "NONE", "latest_version": None, "min_supported_version": None, "store_url": None,
                   "message": ""}
        return Response({"status": True, "message": res["message"] or "Up to date.", "data": res})


class SuAppVersionsAPIView(OrgAPIView):
    """#SU get {} / save {platform, latest_version?, min_supported_version?, store_url?, message?, force_message?,
    is_active?}. Versions like 1.4.2."""

    def post(self, request):
        from .app_versions import clear, parse
        from .models import AppVersion
        denied = _super_admin_only(request)
        if denied:
            return denied
        d = request.data
        if d.get("platform"):
            platform = str(d.get("platform")).upper()
            if platform not in dict(AppVersion.PLATFORM_CHOICES):
                return self.fail("Validation failed.", {"platform": [" | ".join(dict(AppVersion.PLATFORM_CHOICES))]})
            row, _ = AppVersion.objects.get_or_create(platform=platform)
            errors = {}
            for k in ("latest_version", "min_supported_version"):
                if k in d:
                    v = str(d.get(k) or "").strip()
                    if v and parse(v) is None:
                        errors[k] = ["Use a version like 1.4.2."]
                    else:
                        setattr(row, k, v[:20])
            if row.latest_version and row.min_supported_version and \
                    parse(row.min_supported_version) > parse(row.latest_version):
                errors["min_supported_version"] = ["Cannot be newer than latest_version."]
            for k, n in (("store_url", 200), ("message", 300), ("force_message", 300)):
                if k in d:
                    setattr(row, k, str(d.get(k) or "").strip()[:n])
            if "is_active" in d:
                row.is_active = bool(self.parse_bool(d.get("is_active")))
            if errors:
                return self.fail("Validation failed.", errors)
            row.updated_by = request.user
            row.save()
            clear()
            log_activity(request=request, action="UPDATE", module="PLATFORM", object_type="AppVersion",
                         object_id=row.id, description=f"App version {platform}: latest {row.latest_version}, "
                                                       f"minimum {row.min_supported_version}.")
        rows = {a.platform: a for a in AppVersion.objects.all()}
        data = []
        for code, label in AppVersion.PLATFORM_CHOICES:
            a = rows.get(code)
            data.append({"platform": code, "label": label,
                         "latest_version": a.latest_version if a else "",
                         "min_supported_version": a.min_supported_version if a else "",
                         "store_url": a.store_url if a else "", "message": a.message if a else "",
                         "force_message": a.force_message if a else "", "is_active": a.is_active if a else False,
                         "updated_at": a.updated_at if a else None})
        return self.ok("Saved." if d.get("platform") else "App versions fetched.", data)
