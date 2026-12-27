"""
Organization-level permission checks.

- accounts.Role (Admin / Employee) is untouched and not used here.
- The organization owner has every permission.
- Any other user: the permissions of the AccessRole on their Employee
  record in this organization, plus the self-service codes.
- Super admin gets no implicit access to organization data.

Usage in a view (after get_user_organization):

    denied = require_perm(request, organization, "employee.update")
    if denied:
        return denied
"""
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from app.accounts.permission_catalog import ALL_CODES, SELF_SERVICE_CODES


def is_org_owner(user, organization):
    return bool(organization and user and organization.owner_id == user.id)


def get_user_employee(user, organization):
    """Active Employee row of `user` in `organization`, or None."""
    if not organization or not user or not user.is_authenticated:
        return None
    from app.employees.models import Employee

    return (
        Employee.objects.select_related("access_role")
        .filter(user=user, organization=organization, is_active=True)
        .first()
    )


def hidden_codes():
    """Batch 65: permission codes of modules switched off for the whole platform (e.g. social media)."""
    try:
        from app.subscriptions.modules import module_of_code
        from app.subscriptions.services import disabled_modules
        off = set(disabled_modules())
    except Exception:
        return set()
    if not off:
        return set()
    return {c for c in ALL_CODES if module_of_code(c) in off}


def visible_codes(codes):
    hide = hidden_codes()
    return sorted(c for c in codes if c not in hide) if hide else sorted(codes)


def get_permission_codes(user, organization):
    """Sorted list of permission codes the user has in the organization (batch 65: without codes of modules
    switched off for the platform)."""
    if not organization or not user or not user.is_authenticated:
        return []

    if is_org_owner(user, organization):
        return visible_codes(ALL_CODES)

    codes = set()
    employee = get_user_employee(user, organization)
    if employee:
        codes.update(SELF_SERVICE_CODES)
        role = employee.access_role
        if role and role.is_active and role.organization_id == organization.id:
            codes.update(role.permissions.values_list("code", flat=True))
    return visible_codes(codes)


def _role_codes(request, organization):
    cache = getattr(request, "_perm_cache", None)
    if cache is None:
        cache = {}
        try:
            request._perm_cache = cache
        except AttributeError:
            pass
    key = organization.id if organization else None
    if key not in cache:
        cache[key] = set(get_permission_codes(request.user, organization))
    return cache[key]


def has_role_perm(request, organization, code):
    """True if the caller has `code` from their access role / ownership / self-service (no manager rights)."""
    return code in _role_codes(request, organization)


def has_perm(request, organization, code):
    """
    True if the caller has `code`. Cached per request.
    Batch 32: on endpoints marked #RM (view attribute rm_codes), a reporting manager
    also has the codes listed there for their own team (see reporting_manager()).
    """
    if code in _role_codes(request, organization):
        return True
    if (code in view_rm_codes(request) and not role_covers_flow(_role_codes(request, organization), code)
            and reporting_manager(request, organization)["active"]):
        try:
            request._rm_used = True
        except AttributeError:
            pass
        return True
    return False


# =========================================================
# REPORTING MANAGER RIGHTS (batch 32)
#
# An employee with people reporting to them gets, without any access role,
# the codes below — but only on endpoints that list them in `rm_codes`
# (tagged #RM in urls.py) and only for their team (direct reports, or
# everyone below them when ReportingManagerSettings.reach = ALL_LEVELS).
# Never second-step approvals, reports, exports, settings or money.
# =========================================================
RM_ELIGIBLE_CODES = frozenset({
    "leave.view_team", "leave.approve",
    "attendance.view_team", "attendance.approve_correction",
    "gatepass.view_team", "gatepass.approve",
    "worklog.view_team", "worklog.approve",
    "employee.view_team", "exit.approve",
})


def _flow_scope_codes(code):
    prefix = code.split(".", 1)[0]
    if prefix == "exit":
        prefix = "employee"
    return f"{prefix}.view_team", f"{prefix}.view_all"


def role_covers_flow(role_codes, code):
    """
    True when the access role already sets the caller's reach for this flow (it has the
    flow's view_team / view_all). Manager rights are then not added: the role decides,
    so a role that sees everyone never gets team-only approval rights for everyone.
    """
    return any(c in role_codes for c in _flow_scope_codes(code))


def view_rm_codes(request):
    ctx = getattr(request, "parser_context", None) or {}
    view = ctx.get("view")
    return RM_ELIGIBLE_CODES.intersection(getattr(view, "rm_codes", ()) or ())


def reporting_manager_settings(organization):
    from app.approvals.models import ReportingManagerSettings
    obj, _ = ReportingManagerSettings.objects.get_or_create(organization=organization)
    return obj


def rm_team_ids(employee, reach="DIRECT", include_self=True):
    """The manager's team for manager rights: direct reports, or everyone below (reach ALL_LEVELS)."""
    if employee is None:
        return []
    if reach == "ALL_LEVELS":
        from common.services import get_team_employee_ids
        ids = list(get_team_employee_ids(employee, include_self=include_self))
    else:
        from app.employees.models import Employee
        ids = list(Employee.objects.filter(organization_id=employee.organization_id, reports_to=employee,
                                           is_active=True).exclude(pk=employee.pk).values_list("id", flat=True))
        if include_self:
            ids.append(employee.id)
    return ids


def reporting_manager(request, organization):
    """{"active", "enabled", "reach", "employee", "team_ids" (incl. self)} — cached per request."""
    cache = getattr(request, "_rm_cache", None)
    key = organization.id if organization else None
    if cache is not None and key in cache:
        return cache[key]
    info = {"active": False, "enabled": False, "reach": "DIRECT", "employee": None, "team_ids": []}
    if organization is not None and getattr(request, "user", None) is not None and request.user.is_authenticated:
        st = reporting_manager_settings(organization)
        info["enabled"], info["reach"] = st.enabled, st.reach
        me = get_user_employee(request.user, organization)
        info["employee"] = me
        if me is not None:
            ids = rm_team_ids(me, st.reach)
            info["team_ids"] = ids
            info["active"] = st.enabled and len(ids) > 1
    try:
        if cache is None:
            cache = {}
            request._rm_cache = cache
        cache[key] = info
    except AttributeError:
        pass
    return info


def has_any_perm(request, organization, codes):
    return any(has_perm(request, organization, c) for c in codes)


def permission_denied():
    return Response(
        {
            "status": False,
            "message": "You do not have permission to perform this action.",
        },
        status=status.HTTP_403_FORBIDDEN,
    )


def require_perm(request, organization, *codes):
    """None if the caller has ANY of `codes`, else a 403 Response."""
    if has_any_perm(request, organization, codes):
        return None
    return permission_denied()


class OrgAPIView(APIView):
    """Small base for organization-scoped POST views (envelope helpers)."""

    permission_classes = [IsAuthenticated]

    @staticmethod
    def ok(message, data=None, http_status=status.HTTP_200_OK):
        body = {"status": True, "message": message}
        if data is not None:
            body["data"] = data
        return Response(body, status=http_status)

    @staticmethod
    def fail(message, errors=None, http_status=status.HTTP_400_BAD_REQUEST):
        body = {"status": False, "message": message}
        if errors is not None:
            body["errors"] = errors
        return Response(body, status=http_status)

    @staticmethod
    def parse_bool(value):
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes")


# =========================================================
# DECLARATIVE CHECK FOR CLASS-BASED VIEWS (batch 2)
#
#   class ShiftCreateAPIView(AttendanceBaseAPIView):
#       required_perms = ("settings.manage",)     # caller needs ANY of these
#
# Runs before the handler; answers with the normal envelope
# ({"status": false, "message": ...}) and status 403 / the organization
# error from get_user_organization. Views without required_perms are untouched.
# =========================================================
class _EarlyResponse(Exception):
    def __init__(self, response):
        super().__init__("early response")
        self.response = response


class RequiredPermsMixin:
    required_perms = ()

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not self.required_perms:
            return
        from common.services import get_user_organization

        organization, error = get_user_organization(request)
        if error is not None:
            raise _EarlyResponse(error)
        if not has_any_perm(request, organization, self.required_perms):
            raise _EarlyResponse(permission_denied())

    def handle_exception(self, exc):
        if isinstance(exc, _EarlyResponse):
            return exc.response
        return super().handle_exception(exc)

    def finalize_response(self, request, response, *args, **kwargs):
        """Batch 32: record approvals made with reporting-manager rights (not from a role)."""
        response = super().finalize_response(request, response, *args, **kwargs)
        try:
            codes = getattr(self, "rm_codes", ()) or ()
            if (getattr(request, "_rm_used", False) and 200 <= response.status_code < 300
                    and any(c in ("leave.approve", "attendance.approve_correction", "gatepass.approve",
                                  "worklog.approve", "exit.approve") for c in codes)):
                from app.audit.services import log_activity
                log_activity(request=request, action="UPDATE", module="APPROVALS",
                             object_type=type(self).__name__, object_id=None,
                             description=f"Reviewed as reporting manager (no access role): {request.path}")
        except Exception:
            pass
        return response


# =========================================================
# SCOPE: self | team | all  (batch 2)
# team = the caller + everyone below them via Employee.reports_to
# =========================================================
VALID_SCOPES = ("all", "team", "self")


class ScopeResult:
    """scope: 'all' | 'team' | 'self'; employee_ids: None (= everyone) or list."""

    def __init__(self, scope, employee_ids, employee):
        self.scope = scope
        self.employee_ids = employee_ids
        self.employee = employee

    def allows(self, employee_id):
        return self.employee_ids is None or employee_id in self.employee_ids

    def filter(self, queryset, field="employee_id"):
        if self.employee_ids is None:
            return queryset
        return queryset.filter(**{f"{field}__in": self.employee_ids})


def resolve_scope(request, organization, requested=None, self_code=None, team_code=None, all_code=None):
    """
    Clamp the requested scope to what the caller may see.

    - requested empty  -> the widest allowed scope
    - requested higher than allowed -> the next lower allowed scope
      (never higher than requested)
    - 'self' needs an Employee row (and self_code when given)
    - 'team' needs team_code and an Employee row
    - 'all'  needs all_code (organization owner always has it)

    Returns (ScopeResult, None) or (None, error Response).
    """
    from common.services import get_team_employee_ids

    requested = (requested or "").strip().lower() if isinstance(requested, str) else requested
    if requested and requested not in VALID_SCOPES:
        return None, Response(
            {"status": False, "message": "scope must be self, team or all."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    employee = get_user_employee(request.user, organization)
    role_team = bool(team_code) and employee is not None and has_role_perm(request, organization, team_code)
    rm_team = bool(team_code) and employee is not None and not role_team and has_perm(request, organization, team_code)
    allowed = {
        "all": bool(all_code) and has_role_perm(request, organization, all_code),
        "team": role_team or rm_team,
        "self": employee is not None and (self_code is None or has_perm(request, organization, self_code)),
    }

    start = VALID_SCOPES.index(requested) if requested else 0
    for scope in VALID_SCOPES[start:]:
        if not allowed[scope]:
            continue
        if scope == "all":
            return ScopeResult("all", None, employee), None
        if scope == "team":
            if role_team:
                return ScopeResult("team", get_team_employee_ids(employee), employee), None
            # Batch 32: reporting manager rights (endpoint marked #RM), team by the setting's reach.
            try:
                request._scope_via_rm = True
            except AttributeError:
                pass
            return ScopeResult("team", reporting_manager(request, organization)["team_ids"], employee), None
        return ScopeResult("self", [employee.id], employee), None

    return None, permission_denied()


def own_request_denied():
    return Response(
        {"status": False, "message": "You cannot review your own request."},
        status=status.HTTP_403_FORBIDDEN,
    )


def out_of_scope_denied():
    return Response(
        {"status": False, "message": "This record is outside your team."},
        status=status.HTTP_403_FORBIDDEN,
    )


class SuperAdminOnlyMixin:
    """Platform master data (location lists): super admin only (batch 4)."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        user = request.user
        if not (user and user.is_authenticated and user.is_active and user.is_superuser):
            raise _EarlyResponse(Response(
                {"status": False, "message": "Only the super admin can change master data."},
                status=status.HTTP_403_FORBIDDEN,
            ))

    def handle_exception(self, exc):
        if isinstance(exc, _EarlyResponse):
            return exc.response
        return super().handle_exception(exc)


# =========================================================
# APPROVER RECIPIENTS (notifications)
# =========================================================
def get_approver_users(organization, employee, approve_code, team_code=None, all_code=None):
    """
    Users who can act on `employee`'s request (same rule as the review
    endpoints), for notifications:
      - access role has approve_code, and
      - all_code is None (no scope, e.g. reimbursements), or the role has
        all_code, or the role has team_code and the person is above
        `employee` on the reporting line (any level).
    The employee themself is never included. If nobody qualifies, the
    organization owner is returned so a request never goes unnoticed.
    """
    from app.employees.models import Employee

    managers, current, hops = set(), employee.reports_to, 0
    while current is not None and hops < 1000 and current.id not in managers:
        managers.add(current.id)
        current = current.reports_to
        hops += 1

    candidates = (
        Employee.objects.filter(
            organization=organization,
            is_active=True,
            user__isnull=False,
            user__is_active=True,
            access_role__is_active=True,
            access_role__organization=organization,
            access_role__permissions__code=approve_code,
        )
        .exclude(pk=employee.pk)
        .select_related("user", "access_role")
        .prefetch_related("access_role__permissions")
        .distinct()
    )

    users = []
    for candidate in candidates:
        codes = {p.code for p in candidate.access_role.permissions.all()}
        if (
            all_code is None
            or all_code in codes
            or (team_code and team_code in codes and candidate.id in managers)
        ):
            users.append(candidate.user)

    # Batch 32: the reporting manager(s) for first-step codes (no role needed).
    if approve_code in RM_ELIGIBLE_CODES:
        st = reporting_manager_settings(organization)
        if st.enabled:
            have = {u.id for u in users}
            chain = list(managers) if st.reach == "ALL_LEVELS" else ([employee.reports_to_id] if employee.reports_to_id else [])
            for m in Employee.objects.filter(id__in=chain, organization=organization, is_active=True,
                                             user__isnull=False, user__is_active=True).select_related(
                    "user", "access_role").prefetch_related("access_role__permissions"):
                role = set()
                if m.access_role_id and m.access_role.is_active and m.access_role.organization_id == organization.id:
                    role = {p.code for p in m.access_role.permissions.all()}
                if role_covers_flow(role, approve_code):
                    continue          # their role decides (already handled above)
                if m.user_id not in have and m.user_id != employee.user_id:
                    users.append(m.user)
                    have.add(m.user_id)

    if not users and organization.owner_id and organization.owner_id != employee.user_id:
        users.append(organization.owner)
    return users
