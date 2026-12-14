"""
Batch 45: profile correction requests.

The employee picks fields, gives new values (+ a reason, and a proof file for identity / bank fields),
HR approves through the approval engine (module PROFILE_CHANGE, 1 or 2 levels) and the values are applied.
"email" is the login email (User.email); first / last name and mobile are copied to the login as well.
A field can be in only one open request at a time.
"""
import re
from datetime import date

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

# field: (label, kind, needs_proof)
FIELDS = {
    "first_name": ("First name", "name", True),
    "middle_name": ("Middle name", "name_optional", True),
    "last_name": ("Last name", "name", True),
    "date_of_birth": ("Date of birth", "date", True),
    "gender": ("Gender", "gender", False),
    "email": ("Login email", "login_email", False),
    "mobile": ("Mobile", "mobile", False),
    "alternate_mobile": ("Alternate mobile", "mobile_optional", False),
    "personal_email": ("Personal email", "email_optional", False),
    "address": ("Address", "text:1000", False),
    "state": ("State", "text:100", False),
    "district": ("District", "text:100", False),
    "taluka": ("Taluka", "text:100", False),
    "pincode": ("Pincode", "pincode", False),
    "emergency_contact_name": ("Emergency contact name", "text:150", False),
    "emergency_contact_number": ("Emergency contact number", "mobile_optional", False),
    "emergency_contact_relation": ("Emergency contact relation", "text:50", False),
    "pan_number": ("PAN", "pan", True),
    "pf_uan": ("PF UAN", "uan", True),
    "esi_ip_number": ("ESI IP number", "esi", True),
    "bank_account_number": ("Bank account number", "account", True),
    "bank_ifsc": ("Bank IFSC", "ifsc", True),
    "bank_name": ("Bank name", "text:100", False),
    "bank_branch": ("Bank branch", "text:100", False),
    "upi_id": ("UPI ID", "upi", False),
}
USER_SYNC = {"first_name": "first_name", "last_name": "last_name", "mobile": "mobile"}

NAME_RE = re.compile(r"^[A-Za-z][A-Za-z .'\-]{0,99}$")
MOBILE_RE = re.compile(r"^\+?[0-9]{10,15}$")
PIN_RE = re.compile(r"^[1-9][0-9]{5}$")
PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
UPI_RE = re.compile(r"^[A-Za-z0-9.\-_]{2,}@[A-Za-z]{2,}$")


class ChangeError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def current_value(employee, field):
    if field == "email":
        return (employee.user.email if employee.user_id else None) or None
    v = getattr(employee, field)
    if isinstance(v, date):
        return v.isoformat()
    return v if v not in ("",) else None


def _clean(field, value, employee):
    """Normalised new value (str or None) or raise ValueError(message)."""
    from app.accounts.models import User
    _label, kind, _proof = FIELDS[field]
    v = value
    if isinstance(v, str):
        v = " ".join(v.split()) if kind not in ("text:1000",) else v.strip()
    if v in (None, ""):
        if kind in ("name", "login_email", "mobile"):
            raise ValueError("This cannot be empty.")
        return None
    v = str(v)
    if kind in ("name", "name_optional"):
        if not NAME_RE.match(v):
            raise ValueError("Letters, spaces, dot, apostrophe and hyphen only (at most 100).")
        return v
    if kind == "date":
        try:
            d = date.fromisoformat(v)
        except ValueError:
            raise ValueError("Use YYYY-MM-DD.")
        if d >= timezone.localdate():
            raise ValueError("Must be in the past.")
        return d.isoformat()
    if kind == "gender":
        v = v.upper()
        if v not in ("MALE", "FEMALE", "OTHER"):
            raise ValueError("Use MALE, FEMALE or OTHER.")
        return v
    if kind in ("mobile", "mobile_optional"):
        v = v.replace(" ", "").replace("-", "")
        if not MOBILE_RE.match(v):
            raise ValueError("10 to 15 digits.")
        if kind == "mobile" and employee.user_id and \
                User.objects.filter(mobile=v).exclude(id=employee.user_id).exists():
            raise ValueError("This mobile number is used by another account.")
        return v
    if kind in ("login_email", "email_optional"):
        v = v.lower()
        try:
            validate_email(v)
        except ValidationError:
            raise ValueError("Enter a valid email address.")
        if kind == "login_email" and User.objects.filter(email__iexact=v).exclude(id=employee.user_id).exists():
            raise ValueError("This email is used by another account.")
        return v
    if kind == "pincode":
        if not PIN_RE.match(v):
            raise ValueError("6 digits, not starting with 0.")
        return v
    if kind == "pan":
        v = v.upper()
        if not PAN_RE.match(v):
            raise ValueError("PAN looks like ABCDE1234F.")
        return v
    if kind == "uan":
        if not (v.isdigit() and len(v) == 12):
            raise ValueError("12 digits.")
        return v
    if kind == "esi":
        if not (v.isdigit() and 10 <= len(v) <= 17):
            raise ValueError("10 to 17 digits.")
        return v
    if kind == "account":
        v = v.replace(" ", "")
        if not (v.isdigit() and 9 <= len(v) <= 18):
            raise ValueError("9 to 18 digits.")
        return v
    if kind == "ifsc":
        v = v.upper()
        if not IFSC_RE.match(v):
            raise ValueError("IFSC looks like SBIN0001234.")
        return v
    if kind == "upi":
        if not UPI_RE.match(v):
            raise ValueError("UPI ID looks like name@bank.")
        return v
    if kind.startswith("text:"):
        n = int(kind.split(":")[1])
        if len(v) > n:
            raise ValueError(f"At most {n} characters.")
        return v
    return v


def fields_for(employee):
    """The list the app shows: field, label, current value, proof needed, already in an open request."""
    pending = pending_fields(employee)
    return [{"field": f, "label": lab, "current": current_value(employee, f), "needs_proof": proof,
             "pending": f in pending} for f, (lab, _k, proof) in FIELDS.items()]


def pending_fields(employee, exclude_id=None):
    from .models import ProfileChangeRequest
    qs = ProfileChangeRequest.objects.filter(employee=employee, status="PENDING")
    if exclude_id:
        qs = qs.exclude(id=exclude_id)
    out = set()
    for ch in qs.values_list("changes", flat=True):
        out |= set((ch or {}).keys())
    return out


def build_changes(employee, raw):
    """{field: {"old", "new"}} for the fields that really change; ChangeError with per-field errors."""
    if not isinstance(raw, dict) or not raw:
        raise ChangeError("Validation failed.", {"changes": ["Send the fields to correct, e.g. {\"pan_number\": \"...\"}."]})
    errors, out = {}, {}
    pending = pending_fields(employee)
    for field, value in raw.items():
        if field not in FIELDS:
            errors[field] = ["This field cannot be changed through a request."]
            continue
        if field in pending:
            errors[field] = ["Already in an open request. Wait for it or cancel it."]
            continue
        try:
            new = _clean(field, value, employee)
        except ValueError as exc:
            errors[field] = [str(exc)]
            continue
        old = current_value(employee, field)
        if (old or None) == (new or None):
            continue
        out[field] = {"old": old, "new": new}
    if errors:
        raise ChangeError("Validation failed.", errors)
    if not out:
        raise ChangeError("Validation failed.", {"changes": ["Nothing differs from your current details."]})
    return out


def needs_proof(changes):
    return [f for f in changes if FIELDS[f][2]]


@transaction.atomic
def apply_changes(req, user):
    """Re-check every value (email / mobile may have been taken since) and write them. ChangeError on failure."""
    from .models import Employee
    emp = Employee.objects.select_for_update().select_related("user").get(pk=req.employee_id)
    errors, values = {}, {}
    for field, ch in (req.changes or {}).items():
        try:
            values[field] = _clean(field, ch.get("new"), emp)
        except ValueError as exc:
            errors[field] = [str(exc)]
    if errors:
        raise ChangeError("These values can no longer be applied.", errors)
    emp_fields, user_fields = [], []
    for field, v in values.items():
        if field == "email":
            if emp.user_id:
                emp.user.email = v
                user_fields.append("email")
            continue
        if field == "date_of_birth" and v:
            v = date.fromisoformat(v)
        setattr(emp, field, v)
        emp_fields.append(field)
        if field in USER_SYNC and emp.user_id and v:
            setattr(emp.user, USER_SYNC[field], v)
            user_fields.append(USER_SYNC[field])
    if emp_fields:
        emp.updated_by = user
        emp.save(update_fields=[*emp_fields, "updated_by", "updated_at"])
    if user_fields:
        emp.user.save(update_fields=sorted(set(user_fields)))
    req.applied_at = timezone.now()
    return emp


def row(req, detail=True):
    from app.approvals.engine import describe_for
    e = req.employee
    return {
        "id": req.id,
        "employee": {"id": e.id, "employee_code": e.employee_code,
                     "name": f"{e.first_name} {e.last_name or ''}".strip()},
        "changes": [{"field": f, "label": FIELDS.get(f, (f,))[0], "old": c.get("old"), "new": c.get("new")}
                    for f, c in (req.changes or {}).items()],
        "reason": req.reason,
        "proof": req.proof.name if req.proof else None,
        "status": req.status,
        "reviewed_by_name": (req.reviewed_by.get_full_name() or req.reviewed_by.username) if req.reviewed_by else None,
        "reviewed_at": req.reviewed_at,
        "review_note": req.review_note,
        "applied_at": req.applied_at,
        "approval": describe_for(req.organization, "PROFILE_CHANGE", req.id, pending=req.status == "PENDING"),
        "created_at": req.created_at,
    }
