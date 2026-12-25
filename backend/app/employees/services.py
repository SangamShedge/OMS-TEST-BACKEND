
import logging
import secrets
import string

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction

from rest_framework.exceptions import ValidationError

from app.accounts.models import Role
from .models import Employee


logger = logging.getLogger(__name__)


def generate_employee_password(length=14):
    """Generate a random password containing letters, digits and symbols."""

    alphabet = string.ascii_letters + string.digits + "!@#$%^&*()-_=+"

    while True:
        password = "".join(
            secrets.choice(alphabet) for _ in range(length)
        )

        if (
            any(c.islower() for c in password)
            and any(c.isupper() for c in password)
            and any(c.isdigit() for c in password)
            and any(c in "!@#$%^&*()-_=+" for c in password)
        ):
            return password

# def generate_employee_password(length=14):
#     """Return a fixed temporary password for testing."""
#     return "user@123"


def _temporary_password():
    """Batch 51: random, unless local testing sets EMPLOYEE_TEST_PASSWORD (used only while DEBUG is on)."""
    fixed = getattr(settings, "EMPLOYEE_TEST_PASSWORD", None)
    if fixed and getattr(settings, "DEBUG", False):
        return fixed
    return generate_employee_password()



def _send_employee_account_email(user_id, password, employee_id, set_password_url="", resent=False):
    """Send employee credentials using the HTML email template (batch 51: + set-password link)."""
    User = get_user_model()

    try:
        user = User.objects.get(pk=user_id)
        employee = Employee.objects.select_related(
            "organization"
        ).get(pk=employee_id)

        organization_name = (
            employee.organization.organization_name
            if employee.organization
            else "Your Organization"
        )

        frontend_url = (settings.FRONTEND_URL or "").rstrip("/")

        context = {
            "first_name": user.first_name,
            "last_name": user.last_name,
            "username": user.username,
            "email": user.email,
            "password": password,  # Original plain-text password
            "employee_code": employee.employee_code,
            "organization_name": organization_name,
            "login_url": f"{frontend_url}/login" if frontend_url else "",
            "set_password_url": set_password_url,
            "link_hours": 72,
            "resent": resent,
        }

        # batch 41: shared email layout (company logo in the header)
        from common.emails import send_branded_email
        send_branded_email(
            to=user.email, subject=(f"New sign-in details - {organization_name}" if resent
                                    else f"Your employee account - {organization_name}"),
            template="employee_account_created.html", context=context, organization=employee.organization,
        )

        logger.info(
            "Employee account email sent for user ID %s, employee ID %s",
            user_id, employee_id,
        )

    except Exception:
        logger.exception(
            "Failed to send employee account email for user ID %s",
            user_id,
        )


def login_email_of(employee):
    """Batch 62: the email the employee's login uses (work email when chosen and set)."""
    if getattr(employee, "login_email_source", "PERSONAL") == "WORK" and (employee.work_email or "").strip():
        return employee.work_email.strip().lower()
    return (employee.personal_email or "").strip().lower()


def login_conflicts(email, mobile, exclude_user_id=None):
    """Batch 62: {"email": bool, "mobile": bool} — already used by another login on the platform."""
    User = get_user_model()
    out = {"email": False, "mobile": False}
    if email:
        out["email"] = User.objects.filter(email__iexact=email.strip()).exclude(pk=exclude_user_id).exists()
    m = (mobile or "").strip()
    if m:
        variants = {m, m[-10:], f"+91{m[-10:]}"}
        out["mobile"] = User.objects.filter(mobile__in=variants).exclude(pk=exclude_user_id).exists()
    return out


def create_employee_user(employee, base_url=None):
    """
    Create and link a User account to an existing Employee.

    Call this inside transaction.atomic().
    Returns (user, generated_password).
    """

    User = get_user_model()

    if employee.user_id:
        raise ValidationError(
            {"employee_id": "This employee already has a user account."}
        )

    email = login_email_of(employee)                          # batch 62: personal or work email
    mobile = (employee.mobile or "").strip()

    if not email:
        raise ValidationError(
            {"email": "The employee must have a personal email address (or a work email chosen for the login)."}
        )

    if not mobile:
        raise ValidationError(
            {"mobile": "The employee must have a mobile number."}
        )

    if User.objects.filter(email__iexact=email).exists():
        raise ValidationError(
            {"email": "A user account with this email already exists on My Office HRMS. Use a work email for the "
                      "login (work_email + login_email_source WORK), or create the employee without a login."}
        )

    if User.objects.filter(mobile=mobile).exists():
        raise ValidationError(
            {"mobile": "A user account with this mobile number already exists."}
        )

    try:
        employee_role = Role.objects.get(
            name__iexact="Employee",
            is_active=True,
        )
    except Role.DoesNotExist:
        raise ValidationError(
            {"role": "An active Employee role must exist before account creation."}
        )
    except Role.MultipleObjectsReturned:
        raise ValidationError(
            {"role": "Multiple Employee roles exist. Resolve the duplicate roles."}
        )

    # Use the employee code as the username (batch 51: as written, in capitals; sign-in ignores case).
    username = employee.employee_code

    if User.objects.filter(username__iexact=username).exists():
        raise ValidationError(
            {"username": "The generated employee username is already in use."}
        )

    generated_password = _temporary_password()

    user = User(
        username=username,
        first_name=employee.first_name,
        last_name=employee.last_name,
        email=email,
        mobile=mobile,
        role=employee_role,
        is_active=True,
    )

    user.set_password(generated_password)
    user.save()

    employee.user = user
    employee.save(update_fields=["user", "updated_at"])

    # Batch 51: temporary password + "set your password" link
    from app.accounts.password_setup import base_url as _base, issue, mark_temporary
    mark_temporary(user)
    link = issue(user, base_url or _base())

    # Send only after the database transaction has committed.
    transaction.on_commit(
        lambda user_id=user.pk,
        password=generated_password,
        employee_id=employee.pk, url=link: _send_employee_account_email(
            user_id,
            password,
            employee_id,
            url,
        )
    )

    return user, generated_password


def resend_employee_login(employee, base_url=None):
    """Batch 51: new temporary password + new link, emailed again (old link stops working)."""
    user = employee.user
    if user is None:
        raise ValidationError({"employee_id": "This employee has no login yet."})
    if not user.email:
        raise ValidationError({"email": "The login has no email address."})
    password = _temporary_password()
    user.set_password(password)
    user.save(update_fields=["password", "updated_at"])
    from app.accounts.password_setup import base_url as _base, issue, mark_temporary
    mark_temporary(user)
    link = issue(user, base_url or _base())
    transaction.on_commit(lambda: _send_employee_account_email(user.pk, password, employee.pk, link, resent=True))
    return user


def login_status(employee):
    """Batch 51: for HR — {has_login, username, email_sent_at, password_is_temporary, last_login}."""
    u = employee.user
    if u is None:
        return {"has_login": False}
    return {"has_login": True, "username": u.username, "email_sent_at": u.temp_password_sent_at,
            "password_is_temporary": u.password_is_temporary, "last_login": u.last_login}


# =========================================================
# ORGANIZATION ASSIGNMENTS (batch 1)
# branch / department / designation / access role / reporting manager
# =========================================================
ASSIGNMENT_KEYS = ("branch_id", "department_id", "designation_id", "access_role_id", "reports_to_id")


def _is_blank(value):
    return value is None or (isinstance(value, str) and value.strip().lower() in ("", "null", "none"))


def resolve_org_assignments(data, organization, employee=None, can_assign_access=True):
    """
    Validate the assignment keys present in `data` (all optional).
    A blank / null value clears the link.

    Returns (changes, errors):
      changes: {"branch": obj|None, "department_ref": ..., "designation_ref": ...,
                "access_role": ..., "reports_to": ...}  (only keys that were sent)
      errors:  {field: [message]}
    """
    from app.accounts.models import AccessRole, Branch
    from common.services import would_create_reporting_cycle
    from .models import Department, Designation

    lookups = {
        "branch_id": ("branch", Branch, "Branch"),
        "department_id": ("department_ref", Department, "Department"),
        "designation_id": ("designation_ref", Designation, "Designation"),
        "access_role_id": ("access_role", AccessRole, "Access role"),
        "reports_to_id": ("reports_to", Employee, "Reporting manager"),
    }

    changes, errors = {}, {}
    for key in ASSIGNMENT_KEYS:
        if key not in data:
            continue
        attr, model, label = lookups[key]
        value = data.get(key)

        if key == "access_role_id" and not can_assign_access:
            errors[key] = ["You do not have permission to assign access roles."]
            continue

        if _is_blank(value):
            changes[attr] = None
            continue

        try:
            pk = int(value)
        except (TypeError, ValueError):
            errors[key] = [f"{label} id must be a number."]
            continue

        obj = model.objects.filter(pk=pk, organization=organization, is_active=True).first()
        if obj is None:
            errors[key] = [f"Active {label.lower()} not found in this organization."]
            continue
        changes[attr] = obj

    manager = changes.get("reports_to")
    if manager is not None and employee is not None and would_create_reporting_cycle(employee, manager):
        errors["reports_to_id"] = ["This reporting manager would create a reporting loop."]

    return changes, errors


def apply_org_assignments(employee, changes, text_sent=None):
    """
    Apply `changes` from resolve_org_assignments and keep the legacy text
    fields in step. `text_sent` = set of legacy text fields ("department",
    "designation") the client sent without the matching *_id: those are
    linked to a master with the same name when one exists.
    Saves only the changed fields. Returns the list of saved field names.
    """
    from .models import Department, Designation

    fields = []
    for attr, obj in changes.items():
        setattr(employee, attr, obj)
        fields.append(attr)
        if attr == "department_ref":
            employee.department = obj.name if obj else None
            fields.append("department")
        elif attr == "designation_ref":
            employee.designation = obj.name if obj else None
            fields.append("designation")

    for text_field, ref_attr, model in (
        ("department", "department_ref", Department),
        ("designation", "designation_ref", Designation),
    ):
        if text_sent and text_field in text_sent and ref_attr not in changes:
            raw = (getattr(employee, text_field) or "").strip()
            match = (
                model.objects.filter(organization=employee.organization, name__iexact=raw, is_active=True).first()
                if raw else None
            )
            setattr(employee, ref_attr, match)
            fields.append(ref_attr)

    if fields:
        fields = sorted(set(fields)) + ["updated_at"]
        employee.save(update_fields=fields)
    return fields



# =========================================================
# EXIT (batch 4)
# =========================================================
def close_open_assignments(employee, last_working_day):
    """
    End shift and salary assignments that are still running after the last
    working day. Assignments starting after that day are left untouched and
    only counted (delete them yourself if they were planned by mistake).
    """
    from django.db.models import Q

    from app.attendance.models import EmployeeShiftAssignment
    from app.payroll.models import EmployeeSalaryAssignment

    result = {}
    for key, model in (("shift", EmployeeShiftAssignment), ("salary", EmployeeSalaryAssignment)):
        running = model.objects.filter(
            employee=employee, effective_from__lte=last_working_day,
        ).filter(Q(effective_to__isnull=True) | Q(effective_to__gt=last_working_day))
        result[f"closed_{key}_assignments"] = running.update(effective_to=last_working_day)
        result[f"future_{key}_assignments"] = model.objects.filter(
            employee=employee, effective_from__gt=last_working_day,
        ).count()
    return result


# =========================================================
# BATCH 53: DIRECT REPORTS / MANAGER HANDOVER
# =========================================================
# (app label, model, employee path, pending statuses, label). Approvals follow Employee.reports_to
# at decision time, so moving people also moves their waiting requests to the new manager.
PENDING_SOURCES = (
    ("leave", "LeaveApplication", "employee_id", ("PENDING",), "Leave"),
    ("leave", "CompOffRequest", "employee_id", ("PENDING",), "Comp-off"),
    ("attendance", "AttendanceCorrection", "attendance__employee_id", ("PENDING",), "Attendance corrections"),
    ("attendance", "ShiftSwapRequest", "requester_id", ("PENDING_APPROVAL",), "Shift swaps"),
    ("calendar_app", "OptionalHolidaySelection", "employee_id", ("PENDING",), "Optional holidays"),
    ("expenses", "EmployeeReimbursement", "employee_id", ("PENDING",), "Reimbursements"),
    ("gatepass", "GatePass", "employee_id", ("PENDING",), "Gate passes"),
    ("worklog", "WorkEntry", "employee_id", ("SUBMITTED",), "Work diary"),
    ("exits", "ExitRequest", "employee_id", ("PENDING",), "Exits"),
    ("employees", "ProfileChangeRequest", "employee_id", ("PENDING",), "Profile corrections"),
)


def pending_requests_for(employee_ids):
    """{label: count} of waiting requests raised by these employees (only non-zero), and the total."""
    from django.apps import apps
    ids = list(employee_ids)
    out = {}
    if not ids:
        return out, 0
    for app_label, model_name, path, statuses, label in PENDING_SOURCES:
        try:
            model = apps.get_model(app_label, model_name)
        except LookupError:
            continue
        n = model.objects.filter(**{f"{path}__in": ids, "status__in": statuses}).count()
        if n:
            out[label] = n
    return out, sum(out.values())


def direct_reports_info(employee, limit=20):
    """Active people who report to this employee: {count, employees: [first `limit`], pending_requests}."""
    qs = Employee.objects.filter(reports_to=employee, is_active=True).order_by("first_name", "last_name", "id")
    ids = list(qs.values_list("id", flat=True))
    pending, total = pending_requests_for(ids)
    return {
        "count": len(ids),
        "employees": [{"id": e.id, "employee_code": e.employee_code,
                       "name": f"{e.first_name} {e.last_name or ''}".strip()} for e in qs[:limit]],
        "pending_requests": pending,
        "pending_total": total,
    }
