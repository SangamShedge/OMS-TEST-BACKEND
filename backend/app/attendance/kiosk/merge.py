"""
Batch 68: put one offline kiosk punch into the day. A day keeps ONE check-in and ONE check-out:
the earliest time is the check-in, the latest the check-out (same as device files "Merge").

  - no record that day                      -> created, this time is the check-in
  - within 2 minutes of a time the day has  -> DUPLICATE (nothing changes)
  - between the day's in and out            -> DUPLICATE (kept in the sync history only)
  - earlier than the day's check-in         -> becomes the check-in; the old check-in turns into the check-out when
                                               the day had none (e.g. the mobile punch at 18:00 saved as check-in),
                                               otherwise it is replaced (its data kept in the sync history)
  - later than the day's check-out          -> becomes the check-out (the old one kept in the sync history)
Review (nothing changes): payroll finalised for the day, approved leave, a pending request, a day entered or
corrected by hand (HR wins). Rejected: punching off, not employed on that day.
HR approving a review applies it anyway, except: payroll finalised, leave, pending request, not employed.
The employee is told when a sync changes a day that already had times.
"""
import logging
from datetime import datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)
SAME_SECONDS = 120
HARD = ("PAYROLL_FINALIZED", "ON_LEAVE", "PENDING_REQUEST", "NOT_EMPLOYED", "PUNCH_OFF")
LABELS = {
    "APPLIED": "Applied to the day.",
    "SAME_TIME": "The day already has this time (within 2 minutes).",
    "MIDDLE_PUNCH": "Between the day's check-in and check-out; kept in the sync history only.",
    "PAYROLL_FINALIZED": "Payroll for this day is finalised.",
    "ON_LEAVE": "The employee is on approved leave that day.",
    "PENDING_REQUEST": "The day has a pending attendance request.",
    "MANUAL_DAY": "HR entered or corrected this day by hand.",
    "NOT_EMPLOYED": "Not employed on that day.",
    "PUNCH_OFF": "Punching is switched off for the company.",
    "UNKNOWN_EMPLOYEE": "Employee not found.",
    "CLOCK_UNVERIFIED": "The kiosk restarted while offline, so its clock could not be checked.",
    "CLOCK_SUSPECT": "The punch time is in the future: the kiosk clock looks changed.",
    "OUTSIDE_OFFLINE_WINDOW": "Taken after the kiosk's offline time limit.",
    "LATE_SYNC": "Reached the server later than the company's sync deadline.",
    "NO_PHOTO": "No photo to check the face.",
    "NO_LIVENESS": "The kiosk's liveness check did not pass.",
    "FACE_MISMATCH": "The server matched the photo to someone else.",
    "FACE_NOT_CONFIRMED": "The server could not confirm the face.",
    "FACE_SERVICE_DOWN": "Face check was not available on the server.",
    "GROUP_LIMIT": "More faces than this kiosk's group limit.",
}


def work_date_for(employee, organization, when, st):
    """Yesterday when `when` falls in yesterday's overnight shift (up to the check-out window), else the date."""
    from ..services import checkout_window, get_employee_shift, get_shift_datetimes
    day = timezone.localtime(when).date()
    prev = day - timedelta(days=1)
    shift = get_employee_shift(employee, organization, prev)
    if shift and shift.crosses_midnight:
        start, end = get_shift_datetimes(shift, prev, st)
        if start <= when <= end + checkout_window(attendance_settings=st):
            return prev
    return day


def guard(employee, organization, work_date, rec, st):
    """(status, reason) that stops the punch, or None."""
    from app.leave.models import LeaveApplication
    from ..manual import payroll_state
    if getattr(st, "attendance_mode", "PUNCH") == "MANUAL":
        return "REJECTED", "PUNCH_OFF"
    if (employee.joining_date and work_date < employee.joining_date) or \
            (employee.resignation_date and work_date > employee.resignation_date) or \
            (not employee.is_active and not employee.resignation_date):
        return "REJECTED", "NOT_EMPLOYED"
    if work_date in payroll_state(organization, work_date, work_date)[0]:
        return "REVIEW", "PAYROLL_FINALIZED"
    if (rec is not None and rec.status == "ON_LEAVE") or LeaveApplication.objects.filter(
            employee=employee, status="APPROVED", start_date__lte=work_date, end_date__gte=work_date).exists():
        return "REVIEW", "ON_LEAVE"
    if rec is not None:
        if rec.corrections.filter(status="PENDING").exists():
            return "REVIEW", "PENDING_REQUEST"
        if rec.entry_source in ("MANUAL", "BULK") or rec.corrections.filter(status__in=("APPROVED", "APPLIED"),
                                                                           field_name__in=("CHECK_IN", "CHECK_OUT")
                                                                           ).exists():
            return "REVIEW", "MANUAL_DAY"
    return None


def _snap_punch(p):
    return {"id": p.id, "punch_type": p.punch_type, "punched_at": p.punched_at.isoformat(),
            "selfie": p.selfie.name if p.selfie else None, "source": (p.verification_details or {}).get("source"),
            "latitude": str(p.latitude) if p.latitude is not None else None,
            "longitude": str(p.longitude) if p.longitude is not None else None}


def _hm(dt):
    return timezone.localtime(dt).strftime("%H:%M") if dt else "-"


@transaction.atomic
def apply(employee, organization, when, *, punch_fields=None, details=None, force=False, st=None):
    """-> {status, reason, work_date, attendance, punch, changes}. Nothing is saved unless status is APPLIED."""
    from ..models import AttendancePunch, AttendanceRecord
    from ..services import calculate_attendance, checkout_window, get_attendance_settings, get_or_create_attendance
    st = st or get_attendance_settings(organization)
    work_date = work_date_for(employee, organization, when, st)
    out = {"status": None, "reason": "", "work_date": work_date, "attendance": None, "punch": None, "changes": {}}
    rec = AttendanceRecord.objects.select_for_update().filter(organization=organization, employee=employee,
                                                              work_date=work_date).first()
    stop = guard(employee, organization, work_date, rec, st)
    if stop and (not force or stop[1] in HARD):
        out["status"], out["reason"] = stop
        out["attendance"] = rec
        return out
    created = rec is None
    if created:
        rec = get_or_create_attendance(employee, organization, work_date)
    out["attendance"] = rec
    old_in, old_out = rec.check_in, rec.check_out
    had_times = bool(old_in or old_out)
    times = [t for t in (old_in, old_out) if t]
    if any(abs((t - when).total_seconds()) <= SAME_SECONDS for t in times):
        out["status"], out["reason"] = "DUPLICATE", "SAME_TIME"
        return out
    allt = sorted(times + [when])
    new_in, new_out = allt[0], (allt[-1] if len(allt) > 1 else None)
    if new_in == old_in and new_out == old_out:
        out["status"], out["reason"] = "DUPLICATE", "MIDDLE_PUNCH"
        return out

    def role(t):
        return "CHECK_IN" if t == new_in else "CHECK_OUT" if t == new_out else None

    rows = {p.punch_type: p for p in rec.punches.select_for_update()}
    superseded, moved = [], []
    for old_type, t in (("CHECK_IN", old_in), ("CHECK_OUT", old_out)):
        if not t:
            continue
        r = role(t)
        row = rows.get(old_type)
        if r is None:
            if row is not None:
                superseded.append(_snap_punch(row))
                row.delete()
        elif r != old_type and row is not None:
            moved.append((row, r))
    for row, r in moved:
        details_ = dict(row.verification_details or {})
        details_["reordered_by_kiosk_sync"] = {"was": row.punch_type, "now": r}
        row.punch_type, row.verification_details = r, details_
        row.save(update_fields=["punch_type", "verification_details"])
    new_role = role(when)
    fields = dict(punch_fields or {})
    selfie = fields.pop("selfie_name", None)
    punch = AttendancePunch(attendance=rec, punch_type=new_role, punched_at=when, verification_status="VERIFIED",
                            is_manual=False, verification_details=details or {}, **fields)
    if selfie:
        punch.selfie.name = selfie
    punch.save()
    rec.check_in, rec.check_out = new_in, new_out
    note = ""
    if moved or superseded:
        note = f"Reordered by kiosk sync (offline punch at {_hm(when)})."
    elif rec.status == "ABSENT":
        note = f"Marked absent, then punched in at {_hm(when)} (kiosk offline)."
    if note:
        rec.manual_note = note[:255]
    if created:
        rec.entry_source = "PUNCH"
    if rec.status in ("PENDING_REVIEW", "ABSENT"):
        rec.status = "INCOMPLETE"
    rec.save()
    now = timezone.now()
    if rec.check_out is None:
        deadline = (rec.scheduled_end + checkout_window(attendance_settings=st)) if rec.scheduled_end else \
            timezone.make_aware(datetime.combine(work_date + timedelta(days=1), time.min),
                                timezone.get_current_timezone())
        if now > deadline:                       # one punch on a finished day: HR fixes the missing time
            rec.status = "PENDING_REVIEW"
            rec.net_work_minutes = rec.overtime_minutes = rec.late_minutes = rec.early_departure_minutes = 0
            rec.save()
        else:
            calculate_attendance(rec)
    else:
        calculate_attendance(rec)
    changes = {"before": {"check_in": old_in.isoformat() if old_in else None,
                          "check_out": old_out.isoformat() if old_out else None},
               "after": {"check_in": rec.check_in.isoformat() if rec.check_in else None,
                         "check_out": rec.check_out.isoformat() if rec.check_out else None},
               "punch_type": new_role, "created_day": created,
               "moved": [{"id": r.id, "to": t} for r, t in moved], "superseded": superseded}
    out.update(status="APPLIED", reason="APPLIED", punch=punch, changes=changes)
    if had_times:
        _tell_employee(employee, rec)
    return out


def _tell_employee(employee, rec):
    if not employee.user_id:
        return
    try:
        from app.communications.notification_service import notify
        user = employee.user
        text = (f"Attendance for {rec.work_date:%d %b} updated from kiosk: In {_hm(rec.check_in)}, "
                f"Out {_hm(rec.check_out)}.")
        transaction.on_commit(lambda: notify(users=[user], event_code="ATTENDANCE_KIOSK_SYNC",
                                             title="Attendance updated", body=text,
                                             reference_type="attendance", reference_id=rec.id))
    except Exception:                                          # noqa: BLE001
        logger.exception("Kiosk sync notice failed")
