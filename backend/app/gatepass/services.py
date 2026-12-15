"""
Gate pass rules and state changes (batch 27). Every rule lives here; views
stay thin. Nothing here touches attendance or payroll.
"""
import random
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .models import GatePass, GatePassHistory, GatePassSettings

MAX_DAYS_AHEAD = 30
PAST_SLACK_MINUTES = 30


class GatePassError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def get_settings(organization):
    obj, _ = GatePassSettings.objects.get_or_create(organization=organization)
    return obj


def approval_levels(organization, st=None):
    """
    Batch 29: gate pass levels live in the approval engine (module GATEPASS,
    0 / 1 / 2) like every other module. Organizations that never saved it there
    keep the value from gate pass settings.
    """
    from app.approvals.models import ApprovalWorkflow
    wf = ApprovalWorkflow.objects.filter(organization=organization, module="GATEPASS").only("levels").first()
    if wf is not None:
        return wf.levels
    return (st or get_settings(organization)).approval_levels


def set_approval_levels(organization, levels, user=None):
    from app.approvals.models import ApprovalWorkflow
    wf, _ = ApprovalWorkflow.objects.get_or_create(organization=organization, module="GATEPASS")
    wf.levels, wf.updated_by = levels, user
    wf.save()
    GatePassSettings.objects.filter(organization=organization).update(approval_levels=levels)


# =========================================================
# PARSING / TIME
# =========================================================

def parse_date(value, field):
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise GatePassError("Validation failed.", {field: ["Use YYYY-MM-DD."]})


def parse_time(value, field):
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(str(value).strip(), fmt).time()
        except (TypeError, ValueError):
            continue
    raise GatePassError("Validation failed.", {field: ["Use HH:MM (24 hour)."]})


def parse_bool(value, default=None):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    v = str(value).strip().lower()
    if v in ("true", "1", "yes"):
        return True
    if v in ("false", "0", "no"):
        return False
    raise GatePassError("Validation failed.", {"returning": ["Must be true or false."]})


def _coord(value, field, limit):
    if value in (None, ""):
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise GatePassError("Validation failed.", {field: ["Must be a number."]})
    if abs(d) > limit:
        raise GatePassError("Validation failed.", {field: [f"Must be between -{limit} and {limit}."]})
    return d.quantize(Decimal("0.000001"))


def aware(day, t):
    return timezone.make_aware(datetime.combine(day, t), timezone.get_current_timezone())


def planned_minutes(gp):
    if not gp.returning or gp.expected_return_time is None:
        return None
    return int((aware(gp.pass_date, gp.expected_return_time) - aware(gp.pass_date, gp.out_time)).total_seconds() // 60)


def is_overdue(gp, st=None, now=None):
    if gp.status != "OUT" or not gp.returning or gp.expected_return_time is None:
        return False
    now = now or timezone.now()
    grace = (st.overdue_grace_minutes if st else 0)
    return now > aware(gp.pass_date, gp.expected_return_time) + timedelta(minutes=grace)


def _new_number(organization, day):
    """Batch 51: GP260001 per company and year of the pass date."""
    from common.numbering import document_number
    return document_number(organization, "GP", GatePass, "pass_number", on=day)


def _history(gp, action, from_status, user, note="", stage=None):
    GatePassHistory.objects.create(gate_pass=gp, action=action, stage=stage, from_status=from_status or "",
                                   to_status=gp.status, note=note or "", by=user)


# =========================================================
# VALIDATION
# =========================================================

def parse_request(data):
    errors = {}
    for f in ("pass_date", "out_time", "reason"):
        if data.get(f) in (None, ""):
            errors[f] = ["This field is required."]
    if errors:
        raise GatePassError("Validation failed.", errors)
    out = {
        "pass_date": parse_date(data.get("pass_date"), "pass_date"),
        "out_time": parse_time(data.get("out_time"), "out_time"),
        "returning": parse_bool(data.get("returning"), True),
        "pass_type": str(data.get("pass_type") or "PERSONAL").upper(),
        "reason": str(data.get("reason") or "").strip(),
        "destination": str(data.get("destination") or "").strip()[:255],
    }
    if out["pass_type"] not in dict(GatePass.TYPE_CHOICES):
        errors["pass_type"] = ["Use PERSONAL or OFFICIAL."]
    if len(out["reason"]) > 1000:
        errors["reason"] = ["At most 1000 characters."]
    if out["returning"]:
        if data.get("expected_return_time") in (None, ""):
            errors["expected_return_time"] = ["Required when you are coming back."]
        else:
            out["expected_return_time"] = parse_time(data.get("expected_return_time"), "expected_return_time")
            if out["expected_return_time"] <= out["out_time"]:
                errors["expected_return_time"] = ["Must be after the out time (same day)."]
    else:
        out["expected_return_time"] = None
    if errors:
        raise GatePassError("Validation failed.", errors)
    return out


def _validate(organization, st, employee, values, *, now=None):
    now = now or timezone.now()
    today = timezone.localdate(now)
    day = values["pass_date"]
    errors = {}
    if not (employee.is_active and employee.employment_status == "ACTIVE"):
        raise GatePassError("The employee is not active.")
    if day < today:
        errors["pass_date"] = ["Cannot be in the past."]
    elif st.same_day_only and day != today:
        errors["pass_date"] = ["Gate passes are for today only in your organization."]
    elif day > today + timedelta(days=MAX_DAYS_AHEAD):
        errors["pass_date"] = [f"At most {MAX_DAYS_AHEAD} days ahead."]
    if not errors and day == today and aware(day, values["out_time"]) < now - timedelta(minutes=PAST_SLACK_MINUTES):
        errors["out_time"] = ["This time has already passed."]
    if values["returning"] and st.max_minutes_per_pass:
        mins = int((aware(day, values["expected_return_time"]) - aware(day, values["out_time"])).total_seconds() // 60)
        if mins > st.max_minutes_per_pass:
            errors["expected_return_time"] = [
                f"A gate pass can be for at most {st.max_minutes_per_pass} minutes; apply for leave instead."]
    if errors:
        raise GatePassError("Validation failed.", errors)

    from app.leave.models import LeaveApplication
    if LeaveApplication.objects.filter(organization=organization, employee=employee, status="APPROVED",
                                       start_date__lte=day, end_date__gte=day).exists():
        raise GatePassError("Validation failed.", {"pass_date": ["You are on approved leave that day."]})

    start = values["out_time"]
    end = values["expected_return_time"] if values["returning"] else None
    for other in GatePass.objects.filter(organization=organization, employee=employee, pass_date=day,
                                         status__in=GatePass.ACTIVE_STATUSES):
        o_end = other.expected_return_time if other.returning else None
        a_end = end or datetime.max.time()
        b_end = o_end or datetime.max.time()
        if start < b_end and other.out_time < a_end:
            raise GatePassError("Validation failed.", {"out_time": [
                f"Overlaps your gate pass {other.pass_number} ({other.get_status_display().lower()})."]})

    if values["pass_type"] == "PERSONAL" and st.max_passes_per_month:
        used = GatePass.objects.filter(
            organization=organization, employee=employee, pass_type="PERSONAL",
            pass_date__year=day.year, pass_date__month=day.month,
        ).exclude(status__in=("REJECTED", "CANCELLED")).count()
        if used >= st.max_passes_per_month:
            raise GatePassError("Validation failed.", {"pass_type": [
                f"Monthly limit of {st.max_passes_per_month} personal gate pass(es) reached."]})


def _create(organization, employee, values, user, *, status, levels, stage, issued_by=None):
    for _ in range(5):
        try:
            with transaction.atomic():
                return GatePass.objects.create(
                    organization=organization, employee=employee, pass_number=_new_number(organization, values["pass_date"]),
                    pass_type=values["pass_type"], pass_date=values["pass_date"], out_time=values["out_time"],
                    returning=values["returning"], expected_return_time=values["expected_return_time"],
                    reason=values["reason"], destination=values["destination"], status=status,
                    approval_levels=levels, current_stage=stage, issued_by=issued_by,
                    approved_at=timezone.now() if status == "APPROVED" else None, created_by=user,
                )
        except IntegrityError:
            continue
    raise GatePassError("Could not create the gate pass, please try again.")


def _lock_employee(employee):
    from app.employees.models import Employee
    return Employee.objects.select_for_update().get(pk=employee.pk)


# =========================================================
# ACTIONS
# =========================================================

@transaction.atomic
def request_pass(organization, employee, data, user):
    st = get_settings(organization)
    values = parse_request(data)
    employee = _lock_employee(employee)
    _validate(organization, st, employee, values)
    levels = approval_levels(organization, st)
    gp = _create(organization, employee, values, user,
                 status="APPROVED" if levels == 0 else "PENDING", levels=levels, stage=None if levels == 0 else 1)
    _history(gp, "REQUESTED", "", user)
    if levels == 0:
        _history(gp, "APPROVED", "PENDING", user, "Approved automatically (no approval needed).")
    return gp


@transaction.atomic
def issue_pass(organization, employee, data, user):
    st = get_settings(organization)
    values = parse_request(data)
    employee = _lock_employee(employee)
    _validate(organization, st, employee, values)
    gp = _create(organization, employee, values, user, status="APPROVED", levels=0, stage=None, issued_by=user)
    _history(gp, "ISSUED", "", user, values["reason"])
    return gp


def _lock(organization, pass_id):
    try:
        pass_id = int(pass_id)
    except (TypeError, ValueError):
        raise GatePassError("Validation failed.", {"gate_pass_id": ["This field is required."]})
    gp = GatePass.objects.select_for_update().filter(id=pass_id, organization=organization).first()
    if gp is None:
        raise GatePassError("Gate pass not found.", http_status=404)
    return gp


def stage_role(request, organization, gp, scope=None):
    """Which stage the caller may act on now (1 / 2) or None."""
    from common.permissions import get_user_employee, has_perm, resolve_scope

    if gp.status != "PENDING" or gp.current_stage is None:
        return None
    me = get_user_employee(request.user, organization)
    if me is not None and me.id == gp.employee_id:
        return None
    is_owner = organization.owner_id == request.user.id
    code = "gatepass.approve" if gp.current_stage == 1 else "gatepass.approve_final"
    if not has_perm(request, organization, code):
        return None
    if gp.current_stage == 2 and gp.stage1_by_id == request.user.id:
        from app.approvals.engine import owner_override
        if not (is_owner and owner_override(organization, "GATEPASS")):
            return None                   # a second person must approve
    if scope is None:
        scope, _err = resolve_scope(request, organization, None, self_code=None,
                                    team_code="gatepass.view_team", all_code="gatepass.view_all")
    if scope is None or scope.scope == "self" or not scope.allows(gp.employee_id):
        return None
    return gp.current_stage


@transaction.atomic
def review_pass(request, organization, pass_id, approve, note, user):
    gp = _lock(organization, pass_id)
    expire_stale(organization)
    gp.refresh_from_db()
    if gp.status != "PENDING":
        raise GatePassError(f"This gate pass is {gp.get_status_display().lower()}.")
    stage = stage_role(request, organization, gp)
    if stage is None:
        raise GatePassError("You cannot review this gate pass at its current stage.", http_status=403)
    if not approve and not (note or "").strip():
        raise GatePassError("Validation failed.", {"note": ["Give a reason for rejecting."]})
    now = timezone.now()
    setattr(gp, f"stage{stage}_by", user)
    setattr(gp, f"stage{stage}_at", now)
    setattr(gp, f"stage{stage}_note", (note or "").strip())
    before = gp.status
    from app.approvals.engine import mirror_stage
    mirror_stage(organization, "GATEPASS", gp.id, employee=gp.employee, levels=gp.approval_levels, stage=stage,
                 user=user, approve=approve, note=note,
                 summary=f"{gp.employee.employee_code}: gate pass {gp.pass_number} {gp.pass_date} {gp.out_time:%H:%M}")
    if not approve:
        gp.status, gp.rejected_stage, gp.current_stage = "REJECTED", stage, None
        gp.save()
        _history(gp, "REJECTED", before, user, note, stage)
    elif stage < gp.approval_levels:
        gp.current_stage = stage + 1
        gp.save()
        _history(gp, "APPROVED", before, user, note, stage)
    else:
        gp.status, gp.current_stage, gp.approved_at = "APPROVED", None, now
        gp.save()
        _history(gp, "APPROVED", before, user, note, stage)
    return gp, stage


@transaction.atomic
def cancel_pass(organization, employee, pass_id, reason, user):
    gp = _lock(organization, pass_id)
    if gp.employee_id != employee.id:
        raise GatePassError("Gate pass not found.", http_status=404)
    if gp.status not in ("PENDING", "APPROVED"):
        raise GatePassError(f"A gate pass that is {gp.get_status_display().lower()} cannot be cancelled.")
    before = gp.status
    gp.status, gp.current_stage = "CANCELLED", None
    gp.cancelled_by, gp.cancelled_at, gp.cancel_reason = user, timezone.now(), (reason or "").strip()
    from app.approvals.engine import cancel_open
    cancel_open(organization, "GATEPASS", gp.id, user, "Cancelled by the employee.")
    gp.save()
    _history(gp, "CANCELLED", before, user, reason)
    return gp


@transaction.atomic
def revoke_pass(organization, pass_id, reason, user):
    gp = _lock(organization, pass_id)
    if gp.status != "APPROVED":
        raise GatePassError("Only an approved gate pass that is not used yet can be revoked.")
    if not (reason or "").strip():
        raise GatePassError("Validation failed.", {"reason": ["This field is required."]})
    gp.status = "CANCELLED"
    gp.cancelled_by, gp.cancelled_at, gp.cancel_reason = user, timezone.now(), reason.strip()
    gp.save()
    _history(gp, "REVOKED", "APPROVED", user, reason)
    return gp


def _check_mode(st, method):
    if st.exit_tracking == "NONE":
        raise GatePassError("Exit / return marking is turned off in your organization.")
    if st.exit_tracking != method:
        who = "security / reception" if st.exit_tracking == "DESK" else "the employee in the app"
        raise GatePassError(f"In your organization exit and return are marked by {who}.")


@transaction.atomic
def mark_out(organization, pass_id, user, method, *, employee=None, lat=None, lng=None):
    st = get_settings(organization)
    _check_mode(st, method)
    gp = _lock(organization, pass_id)
    if employee is not None and gp.employee_id != employee.id:
        raise GatePassError("Gate pass not found.", http_status=404)
    if gp.status != "APPROVED":
        raise GatePassError(f"This gate pass is {gp.get_status_display().lower()}; it cannot be used to go out.")
    now = timezone.now()
    if gp.pass_date != timezone.localdate(now):
        raise GatePassError(f"This gate pass is for {gp.pass_date}.")
    if method == "SELF":
        lat, lng = _coord(lat, "latitude", 90), _coord(lng, "longitude", 180)
        if st.require_location_on_self_mark and (lat is None or lng is None):
            raise GatePassError("Validation failed.", {"latitude": ["Location is required."]})
    gp.actual_out_at, gp.out_marked_by, gp.out_method = now, user, method
    gp.out_latitude, gp.out_longitude = lat, lng
    gp.status = "OUT" if gp.returning else "CLOSED"
    gp.save()
    _history(gp, "OUT", "APPROVED", user)
    return gp


@transaction.atomic
def mark_in(organization, pass_id, user, method, *, employee=None, lat=None, lng=None):
    st = get_settings(organization)
    _check_mode(st, method)
    gp = _lock(organization, pass_id)
    if employee is not None and gp.employee_id != employee.id:
        raise GatePassError("Gate pass not found.", http_status=404)
    if gp.status != "OUT":
        raise GatePassError("This gate pass is not marked out.")
    if method == "SELF":
        lat, lng = _coord(lat, "latitude", 90), _coord(lng, "longitude", 180)
        if st.require_location_on_self_mark and (lat is None or lng is None):
            raise GatePassError("Validation failed.", {"latitude": ["Location is required."]})
    now = timezone.now()
    gp.actual_in_at, gp.in_marked_by, gp.in_method = now, user, method
    gp.in_latitude, gp.in_longitude = lat, lng
    if gp.expected_return_time is not None:
        late = (now - aware(gp.pass_date, gp.expected_return_time) -
                timedelta(minutes=st.overdue_grace_minutes)).total_seconds() // 60
        gp.late_return_minutes = int(max(late, 0))
    gp.status = "CLOSED"
    gp.save()
    _history(gp, "IN", "OUT", user)
    return gp


def expire_stale(organization):
    """Lazy end-of-day clean-up for passes whose day has passed."""
    today = timezone.localdate()
    st = get_settings(organization)
    old = GatePass.objects.filter(organization=organization, pass_date__lt=today)
    n = 0
    for gp in old.filter(status__in=("PENDING", "APPROVED", "OUT")):
        before = gp.status
        if before == "PENDING":
            gp.status, gp.current_stage = "EXPIRED", None
            from app.approvals.engine import cancel_open
            cancel_open(organization, "GATEPASS", gp.id, None, "Gate pass expired.")
        elif before == "APPROVED":
            gp.status = "CLOSED" if st.exit_tracking == "NONE" else "EXPIRED"
        else:
            gp.status, gp.return_not_recorded = "CLOSED", True
        gp.save(update_fields=["status", "current_stage", "return_not_recorded", "updated_at"])
        _history(gp, gp.status if gp.status != "CLOSED" else "CLOSED", before, None, "Day ended.")
        n += 1
    return n


# =========================================================
# APPROVERS / LISTS
# =========================================================

def approvers_for(organization, gp, stage):
    from common.permissions import get_approver_users
    code = "gatepass.approve" if stage == 1 else "gatepass.approve_final"
    users = get_approver_users(organization, gp.employee, code, team_code="gatepass.view_team",
                               all_code="gatepass.view_all")
    skip = {gp.employee.user_id}
    if stage == 2 and gp.stage1_by_id and gp.stage1_by_id != organization.owner_id:
        skip.add(gp.stage1_by_id)
    return [u for u in users if u.id not in skip]


def apply_filters(qs, data):
    status = data.get("status")
    if status:
        if status not in dict(GatePass.STATUS_CHOICES):
            raise GatePassError("Validation failed.", {"status": ["Unknown status."]})
        qs = qs.filter(status=status)
    if data.get("pass_type"):
        qs = qs.filter(pass_type=str(data.get("pass_type")).upper())
    if data.get("employee_id"):
        try:
            qs = qs.filter(employee_id=int(data.get("employee_id")))
        except (TypeError, ValueError):
            raise GatePassError("Validation failed.", {"employee_id": ["Must be an id."]})
    if data.get("from_date"):
        qs = qs.filter(pass_date__gte=parse_date(data.get("from_date"), "from_date"))
    if data.get("to_date"):
        qs = qs.filter(pass_date__lte=parse_date(data.get("to_date"), "to_date"))
    search = (data.get("search") or "").strip()
    if search:
        qs = qs.filter(Q(pass_number__codecontains=search) | Q(employee__first_name__icontains=search)
                       | Q(employee__last_name__icontains=search) | Q(employee__employee_code__codecontains=search)
                       | Q(reason__icontains=search))
    return qs


def overdue_q(st, now=None):
    """OUT passes past expected return + grace (today)."""
    now = timezone.localtime(now or timezone.now())
    limit = (now - timedelta(minutes=st.overdue_grace_minutes))
    return Q(status="OUT", returning=True, pass_date=limit.date(), expected_return_time__lt=limit.time()) | \
        Q(status="OUT", returning=True, pass_date__lt=limit.date())


# =========================================================
# REPORT (reports/gatepass/ and list format xlsx)
# =========================================================

def build_gatepass_report(organization, qs, data, from_date, to_date, features=None):
    from app.reports.services.common import build_report, col, dept_name, emp_name

    has_departments = features["has_departments"] if features else True
    st = get_settings(organization)
    labels = dict(GatePass.STATUS_CHOICES)
    passes = list(qs.filter(pass_date__range=(from_date, to_date)).select_related(
        "employee", "employee__department_ref", "stage1_by", "stage2_by", "issued_by")
        .order_by("pass_date", "out_time", "id"))

    def who(u):
        return (u.get_full_name() or u.username) if u else None

    def t(dt):
        return timezone.localtime(dt).strftime("%H:%M") if dt else None

    rows = []
    for gp in passes:
        away = int((gp.actual_in_at - gp.actual_out_at).total_seconds() // 60) \
            if gp.actual_in_at and gp.actual_out_at else None
        rows.append({
            "pass_number": gp.pass_number, "pass_date": str(gp.pass_date),
            "employee_code": gp.employee.employee_code, "employee": emp_name(gp.employee),
            "department": dept_name(gp.employee), "pass_type": gp.get_pass_type_display(),
            "reason": gp.reason, "destination": gp.destination or None,
            "out_time": gp.out_time.strftime("%H:%M"),
            "expected_return_time": gp.expected_return_time.strftime("%H:%M") if gp.expected_return_time else None,
            "actual_out": t(gp.actual_out_at), "actual_in": t(gp.actual_in_at), "minutes_away": away,
            "late_return_minutes": gp.late_return_minutes or None,
            "status": labels.get(gp.status, gp.status) + (" (overdue)" if is_overdue(gp, st) else ""),
            "approved_by": who(gp.stage2_by) or who(gp.stage1_by),
            "issued_by": who(gp.issued_by),
        })
    columns = [col("pass_number", "Pass no."), col("pass_date", "Date", "date"), col("employee_code", "Code"),
               col("employee", "Employee"), col("department", "Department", optional=has_departments),
               col("pass_type", "Type"), col("reason", "Reason"), col("destination", "Destination", optional="data"),
               col("out_time", "Out (planned)", "time"), col("expected_return_time", "Back (planned)", "time"),
               col("actual_out", "Out (actual)", "time", optional="data"),
               col("actual_in", "In (actual)", "time", optional="data"),
               col("minutes_away", "Minutes away", "number", optional="data"),
               col("late_return_minutes", "Late by (min)", "number", optional="data"),
               col("status", "Status"), col("approved_by", "Approved by", optional="data"),
               col("issued_by", "Issued by", optional="data")]
    filters = {"from_date": str(from_date), "to_date": str(to_date)}
    for k in ("status", "pass_type", "employee_id", "search"):
        if data.get(k) not in (None, ""):
            filters[k] = data.get(k)
    totals = {"passes": len(rows), "minutes_away": sum(r["minutes_away"] or 0 for r in rows)}
    return build_report(key="gatepass", title=f"Gate passes {from_date:%d %b %Y} - {to_date:%d %b %Y}",
                        filters=filters, columns=columns, rows=rows, totals=totals)


def period(data, default_days=30):
    today = timezone.localdate()
    to_date = parse_date(data["to_date"], "to_date") if data.get("to_date") else today
    from_date = parse_date(data["from_date"], "from_date") if data.get("from_date") \
        else to_date - timedelta(days=default_days - 1)
    if from_date > to_date:
        raise GatePassError("Validation failed.", {"from_date": ["from_date is after to_date."]})
    if (to_date - from_date).days > 366:
        raise GatePassError("Validation failed.", {"to_date": ["At most 366 days at a time."]})
    return from_date, to_date
