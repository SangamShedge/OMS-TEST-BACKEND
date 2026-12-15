"""
Shift swap (batch 25).

Two employees exchange their shifts for ONE date:
    requester creates  -> PENDING_PEER
    peer accepts       -> PENDING_APPROVAL (or APPROVED when the organization
                          does not require approval)
    approver approves  -> APPROVED
    peer / approver rejects -> REJECTED
    requester / peer cancels while pending, admin revokes -> CANCELLED
    still pending after the date -> EXPIRED

Shift assignments are never edited. While APPROVED the request is a one-day
override read by get_employee_shift(): the requester works peer_shift and
the peer works requester_shift. Punch, late / overtime, auto-absent, the
register, the calendar and payroll all use that lookup.

Every state change re-checks the rules (`evaluate_pair`) under row locks on
both employees, so two requests can never claim the same person and date.
"""
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from app.employees.models import Employee

from .models import AttendanceRecord, EmployeeShiftAssignment, ShiftSwapRequest

MAX_DAYS_AHEAD = 90


class SwapError(ValueError):
    pass


# =========================================================
# OVERRIDE LOOKUP (used by get_employee_shift)
# =========================================================

def get_swapped_shift(employee, organization, work_date):
    """Shift from an APPROVED swap on work_date, else None."""
    swap = (
        ShiftSwapRequest.objects.filter(
            organization=organization, status="APPROVED", swap_date=work_date,
        )
        .filter(Q(requester_id=employee.id) | Q(peer_id=employee.id))
        .select_related("requester_shift", "peer_shift")
        .first()
    )
    if swap is None:
        return None
    shift = swap.peer_shift if swap.requester_id == employee.id else swap.requester_shift
    return shift if shift.is_active else None


def swapped_shift_map(organization, employee_ids, from_date, to_date):
    """{(employee_id, date): Shift} for APPROVED swaps, one query."""
    ids = list(employee_ids)
    out = {}
    if not ids:
        return out
    swaps = (
        ShiftSwapRequest.objects.filter(
            organization=organization, status="APPROVED", swap_date__range=(from_date, to_date),
        )
        .filter(Q(requester_id__in=ids) | Q(peer_id__in=ids))
        .select_related("requester_shift", "peer_shift")
    )
    for s in swaps:
        if s.peer_shift.is_active:
            out[(s.requester_id, s.swap_date)] = s.peer_shift
        if s.requester_shift.is_active:
            out[(s.peer_id, s.swap_date)] = s.requester_shift
    return out


# =========================================================
# RULES
# =========================================================

def _settings(organization):
    from .services import get_attendance_settings
    return get_attendance_settings(organization)


def in_peer_scope(attendance_settings, a, b):
    scope = attendance_settings.shift_swap_peer_scope
    same_branch = a.branch_id == b.branch_id
    same_dept = a.department_ref_id == b.department_ref_id
    if scope == "BRANCH":
        return same_branch
    if scope == "DEPARTMENT":
        return same_dept
    if scope == "ORGANIZATION":
        return True
    return same_branch and same_dept


def _is_active(employee):
    return bool(employee and employee.is_active and employee.employment_status == "ACTIVE")


def _same_timing(a, b):
    return a.id == b.id or (a.start_time == b.start_time and a.end_time == b.end_time
                            and a.crosses_midnight == b.crosses_midnight)


def _shift_start(shift, swap_date, attendance_settings):
    from .services import get_shift_datetimes
    return get_shift_datetimes(shift, swap_date, attendance_settings)[0]


def _working_day(organization, swap_date, shift, employee=None):
    from app.calendar_app.services import get_calendar_day
    return get_calendar_day(organization=organization, target_date=swap_date, shift=shift,
                            employee=employee)["day_type"] == "WORKING_DAY"


def _leave_employee_ids(organization, employee_ids, swap_date):
    from app.leave.models import LeaveApplication
    return set(
        LeaveApplication.objects.filter(
            organization=organization, employee_id__in=employee_ids,
            status__in=("PENDING", "APPROVED"),
            start_date__lte=swap_date, end_date__gte=swap_date,
        ).values_list("employee_id", flat=True)
    )


def _record_employee_ids(organization, employee_ids, swap_date):
    return set(
        AttendanceRecord.objects.filter(
            organization=organization, employee_id__in=employee_ids, work_date=swap_date,
        ).values_list("employee_id", flat=True)
    )


def _busy_employee_ids(organization, employee_ids, swap_date, exclude_swap_id=None):
    qs = ShiftSwapRequest.objects.filter(
        organization=organization, swap_date=swap_date,
        status__in=ShiftSwapRequest.ACTIVE_STATUSES,
    ).filter(Q(requester_id__in=employee_ids) | Q(peer_id__in=employee_ids))
    if exclude_swap_id:
        qs = qs.exclude(id=exclude_swap_id)
    busy = set()
    for r, p in qs.values_list("requester_id", "peer_id"):
        busy.update((r, p))
    return busy & set(employee_ids)


def _name(employee):
    return f"{employee.first_name} {employee.last_name or ''}".strip()


def evaluate_pair(organization, requester, peer, swap_date, *, exclude_swap_id=None,
                  expected_shift_ids=None, now=None):
    """
    All swap rules. Returns (requester_shift, peer_shift) or raises SwapError.
    expected_shift_ids: (requester_shift_id, peer_shift_id) snapshotted on an
    existing request; a changed assignment invalidates the request.
    """
    from .services import get_assigned_shift

    now = now or timezone.now()
    today = timezone.localdate(now)
    st = _settings(organization)

    if not st.shift_swap_enabled:
        raise SwapError("Shift swap is turned off for this organization.")
    if requester.id == peer.id:
        raise SwapError("You cannot swap a shift with yourself.")
    if requester.organization_id != organization.id or peer.organization_id != organization.id:
        raise SwapError("Both employees must belong to this organization.")
    if not _is_active(requester) or not _is_active(peer):
        raise SwapError("Both employees must be active.")
    if not in_peer_scope(st, requester, peer):
        raise SwapError("This colleague is outside the allowed swap group "
                        "(same branch / department rule of your organization).")
    if swap_date < today:
        raise SwapError("swap_date is in the past.")
    if swap_date > today + timedelta(days=MAX_DAYS_AHEAD):
        raise SwapError(f"swap_date can be at most {MAX_DAYS_AHEAD} days ahead.")

    r_shift = get_assigned_shift(requester, organization, swap_date)
    p_shift = get_assigned_shift(peer, organization, swap_date)
    if r_shift is None or p_shift is None:
        who = _name(requester) if r_shift is None else _name(peer)
        raise SwapError(f"{who} has no shift assigned on {swap_date}.")
    if expected_shift_ids and (r_shift.id, p_shift.id) != tuple(expected_shift_ids):
        raise SwapError("A shift assignment changed after this request was made. "
                        "Please create a new request.")
    if _same_timing(r_shift, p_shift):
        raise SwapError("Both employees have the same shift timing on this date; nothing to swap.")

    if not (_working_day(organization, swap_date, r_shift, requester) and _working_day(organization, swap_date, p_shift, peer)
            and _working_day(organization, swap_date, p_shift, requester) and _working_day(organization, swap_date, r_shift, peer)):
        raise SwapError(f"{swap_date} is a holiday or weekly off for one of the shifts. "
                        "Only working days can be swapped.")

    ids = [requester.id, peer.id]
    on_leave = _leave_employee_ids(organization, ids, swap_date)
    if on_leave:
        who = _name(requester) if requester.id in on_leave else _name(peer)
        raise SwapError(f"{who} has a pending or approved leave on {swap_date}.")
    if _record_employee_ids(organization, ids, swap_date):
        raise SwapError(f"Attendance already exists for {swap_date}; the swap can no longer change it.")
    busy = _busy_employee_ids(organization, ids, swap_date, exclude_swap_id)
    if busy:
        who = _name(requester) if requester.id in busy else _name(peer)
        raise SwapError(f"{who} already has another shift swap on {swap_date}.")

    first_start = min(_shift_start(r_shift, swap_date, st), _shift_start(p_shift, swap_date, st))
    if now >= first_start:
        raise SwapError("One of the shifts has already started; it can no longer be swapped.")

    return r_shift, p_shift


def _lock_employees(*employee_ids):
    return {
        e.id: e for e in Employee.objects.select_for_update()
        .filter(id__in=employee_ids).order_by("id")
    }


def expire_stale(organization):
    """Pending requests whose date has passed become EXPIRED."""
    return ShiftSwapRequest.objects.filter(
        organization=organization, status__in=ShiftSwapRequest.PENDING_STATUSES,
        swap_date__lt=timezone.localdate(),
    ).update(status="EXPIRED", updated_at=timezone.now())


# =========================================================
# STATE CHANGES
# =========================================================

@transaction.atomic
def create_swap(organization, requester, peer_id, swap_date, reason, user):
    locked = _lock_employees(requester.id, peer_id)
    peer = locked.get(peer_id)
    if peer is None or peer.organization_id != organization.id:
        raise SwapError("Colleague not found.")
    requester = locked[requester.id]
    r_shift, p_shift = evaluate_pair(organization, requester, peer, swap_date)
    return ShiftSwapRequest.objects.create(
        organization=organization, requester=requester, peer=peer, swap_date=swap_date,
        requester_shift=r_shift, peer_shift=p_shift, reason=reason or "",
        status="PENDING_PEER", created_by=user,
    )


def _locked_swap(swap_id, organization):
    swap = (
        ShiftSwapRequest.objects.select_for_update()
        .filter(id=swap_id, organization=organization).first()
    )
    if swap is None:
        raise SwapError("Shift swap request not found.")
    return swap


def _recheck(swap, organization):
    locked = _lock_employees(swap.requester_id, swap.peer_id)
    evaluate_pair(
        organization, locked[swap.requester_id], locked[swap.peer_id], swap.swap_date,
        exclude_swap_id=swap.id, expected_shift_ids=(swap.requester_shift_id, swap.peer_shift_id),
    )


@transaction.atomic
def respond_swap(organization, swap_id, peer_employee, accept, note, user):
    swap = _locked_swap(swap_id, organization)
    if swap.peer_id != peer_employee.id:
        raise SwapError("Only the colleague asked for the swap can respond.")
    if swap.status != "PENDING_PEER":
        raise SwapError(f"This request is already {swap.get_status_display().lower()}.")
    now = timezone.now()
    swap.peer_responded_at, swap.peer_note = now, note or ""
    if not accept:
        swap.status, swap.rejected_by_role = "REJECTED", "PEER"
    else:
        _recheck(swap, organization)
        if _settings(organization).shift_swap_requires_approval:
            swap.status = "PENDING_APPROVAL"
        else:
            swap.status, swap.reviewed_at = "APPROVED", now
    swap.save()
    return swap


@transaction.atomic
def review_swap(organization, swap_id, user, approve, note):
    swap = _locked_swap(swap_id, organization)
    if swap.status != "PENDING_APPROVAL":
        raise SwapError("Only requests waiting for approval can be reviewed.")
    if approve:
        _recheck(swap, organization)
        swap.status = "APPROVED"
    else:
        swap.status, swap.rejected_by_role = "REJECTED", "APPROVER"
    swap.reviewed_by, swap.reviewed_at, swap.review_note = user, timezone.now(), note or ""
    swap.save()
    return swap


@transaction.atomic
def cancel_swap_by_employee(organization, swap_id, employee, reason, user):
    swap = _locked_swap(swap_id, organization)
    if employee.id not in (swap.requester_id, swap.peer_id):
        raise SwapError("Shift swap request not found.")
    if swap.status == "PENDING_PEER" and employee.id != swap.requester_id:
        raise SwapError("Reject the request instead of cancelling it.")
    if swap.status not in ShiftSwapRequest.PENDING_STATUSES:
        raise SwapError("Only pending requests can be cancelled. "
                        "Ask your manager to revoke an approved swap.")
    swap.status = "CANCELLED"
    swap.cancelled_by, swap.cancelled_at, swap.cancel_reason = user, timezone.now(), reason or ""
    swap.save()
    return swap


@transaction.atomic
def revoke_swap(organization, swap_id, user, reason):
    """Admin cancel: any pending request, or an APPROVED one before it takes effect."""
    swap = _locked_swap(swap_id, organization)
    if swap.status not in ShiftSwapRequest.ACTIVE_STATUSES:
        raise SwapError(f"This request is already {swap.get_status_display().lower()}.")
    if swap.status == "APPROVED":
        _lock_employees(swap.requester_id, swap.peer_id)
        if _record_employee_ids(organization, [swap.requester_id, swap.peer_id], swap.swap_date):
            raise SwapError("Attendance already exists for this date; the swap can no longer be revoked. "
                            "Use attendance correction instead.")
        st = _settings(organization)
        first_start = min(_shift_start(swap.requester_shift, swap.swap_date, st),
                          _shift_start(swap.peer_shift, swap.swap_date, st))
        if timezone.now() >= first_start:
            raise SwapError("The swapped shift has already started; it can no longer be revoked.")
    swap.status = "CANCELLED"
    swap.cancelled_by, swap.cancelled_at, swap.cancel_reason = user, timezone.now(), reason or ""
    swap.save()
    return swap


# =========================================================
# PEER PICKER
# =========================================================

def eligible_peers(organization, requester, swap_date, search=None, now=None):
    """
    Colleagues the requester can swap with on swap_date: active, in the swap
    group, on a different shift timing, working that day on both shifts, no
    leave / attendance / other swap that day, both shifts not started.
    Returns (requester_shift, [dict, ...]); raises SwapError when the
    requester themself cannot swap that day.
    """
    from app.calendar_app.services import get_calendar_day
    from .services import get_assigned_shift

    now = now or timezone.now()
    today = timezone.localdate(now)
    st = _settings(organization)
    if not st.shift_swap_enabled:
        raise SwapError("Shift swap is turned off for this organization.")
    if swap_date < today or swap_date > today + timedelta(days=MAX_DAYS_AHEAD):
        raise SwapError(f"swap_date must be between today and {MAX_DAYS_AHEAD} days ahead.")

    my_shift = get_assigned_shift(requester, organization, swap_date)
    if my_shift is None:
        raise SwapError(f"You have no shift assigned on {swap_date}.")
    if not _working_day(organization, swap_date, my_shift, requester):
        raise SwapError(f"{swap_date} is a holiday or weekly off for you.")
    me = [requester.id]
    if _leave_employee_ids(organization, me, swap_date):
        raise SwapError(f"You have a pending or approved leave on {swap_date}.")
    if _record_employee_ids(organization, me, swap_date):
        raise SwapError(f"Your attendance for {swap_date} already exists.")
    if _busy_employee_ids(organization, me, swap_date):
        raise SwapError(f"You already have a shift swap on {swap_date}.")
    my_start = _shift_start(my_shift, swap_date, st)
    if now >= my_start:
        raise SwapError("Your shift has already started.")

    candidates = Employee.objects.filter(
        organization=organization, is_active=True, employment_status="ACTIVE",
    ).exclude(id=requester.id).select_related("branch", "department_ref", "designation_ref")
    scope = st.shift_swap_peer_scope
    if scope in ("BRANCH", "BRANCH_DEPARTMENT"):
        candidates = candidates.filter(branch_id=requester.branch_id) if requester.branch_id \
            else candidates.filter(branch__isnull=True)
    if scope in ("DEPARTMENT", "BRANCH_DEPARTMENT"):
        candidates = candidates.filter(department_ref_id=requester.department_ref_id) if requester.department_ref_id \
            else candidates.filter(department_ref__isnull=True)
    if search:
        candidates = candidates.filter(
            Q(first_name__icontains=search) | Q(last_name__icontains=search) | Q(employee_code__codecontains=search)
        )
    candidates = list(candidates.order_by("first_name", "last_name", "id"))
    ids = [c.id for c in candidates]
    if not ids:
        return my_shift, []

    shift_of = {}
    for a in (
        EmployeeShiftAssignment.objects.filter(
            organization=organization, employee_id__in=ids, shift__is_active=True,
            effective_from__lte=swap_date,
        ).filter(Q(effective_to__isnull=True) | Q(effective_to__gte=swap_date))
        .select_related("shift").order_by("-effective_from")
    ):
        shift_of.setdefault(a.employee_id, a.shift)     # newest first, like get_assigned_shift

    excluded = (_leave_employee_ids(organization, ids, swap_date)
                | _record_employee_ids(organization, ids, swap_date)
                | _busy_employee_ids(organization, ids, swap_date))

    shift_ok = {}

    def usable(shift, colleague):
        key = (shift.id, colleague.branch_id)
        if key not in shift_ok:
            day = get_calendar_day(organization=organization, target_date=swap_date, shift=shift, employee=colleague)
            shift_ok[key] = day["day_type"] == "WORKING_DAY" and now < _shift_start(shift, swap_date, st)
        return shift_ok[key]

    out = []
    for c in candidates:
        s = shift_of.get(c.id)
        if s is None or c.id in excluded or _same_timing(s, my_shift) or not usable(s, c) \
                or not _working_day(organization, swap_date, my_shift, c):
            continue
        out.append({
            "id": c.id,
            "employee_code": c.employee_code,
            "name": _name(c),
            "department": c.department_ref.name if c.department_ref_id else c.department,
            "designation": c.designation_ref.name if c.designation_ref_id else c.designation,
            "branch": c.branch.name if c.branch_id else None,
            "shift": {"id": s.id, "name": s.name, "start_time": s.start_time.strftime("%H:%M"),
                      "end_time": s.end_time.strftime("%H:%M"), "crosses_midnight": s.crosses_midnight},
        })
    return my_shift, out
