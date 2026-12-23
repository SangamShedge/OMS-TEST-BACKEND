"""
Batch 59: attendance marked by HR / managers (no punch).

bulk_mark_present()  many employees x a date range, status PRESENT | HALF_DAY
manual_sheet()       the grid to fill for one date (who is on leave, holiday, existing entries)
manual_save()        one date, many rows {employee_id, status P | HD | A, in_time?, out_time?, note?}
manual_undo()        remove MANUAL / BULK days for employees x a date range (punched days never touched)

In / out times
  not given -> from that day's shift (assigned shift, approved swap wins; company default times when the
               employee has no shift and the row is entered by hand): PRESENT = shift start to shift end,
               HALF_DAY = shift start to the middle of the shift. Late / early / overtime = 0.
  given     -> used as they are; late, early leaving and overtime worked out like a punch. The status stays the
               one chosen.
Rules
  - no future dates; never before joining or after the resignation date; active employees only
  - weekly off / holiday / approved leave days are skipped (leave and holidays are never overwritten)
  - bulk present skips employees with no shift on the day (weekly offs come from the shift); the manual
    register may mark them (company default times)
  - a day with punches, an existing manual entry or an absent mark is kept unless overwrite=true + reason
  - a day with a pending correction / swap request is kept
  - months whose payroll is FINALIZED are locked; a DRAFT / GENERATED payroll gives a "regenerate" warning
Every changed day gets entry_source MANUAL / BULK, created_by / updated_by and manual_note.
"""
from datetime import datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

from .models import AttendanceRecord
from .services import (calculate_attendance, get_attendance_settings, get_employee_shift, get_shift_datetimes,
                       unpaid_break_overlap_minutes)

MAX_DAYS = 62
MAX_CELLS = 20000
STATUS_ALIASES = {"P": "PRESENT", "PRESENT": "PRESENT", "HD": "HALF_DAY", "HALF_DAY": "HALF_DAY",
                  "A": "ABSENT", "ABSENT": "ABSENT"}
REASONS = {
    "FUTURE": "Future date",
    "NOT_EMPLOYED": "Before joining / after resignation date",
    "INACTIVE": "Employee is not active",
    "PAYROLL_FINALIZED": "Payroll of this month is finalized",
    "HOLIDAY": "Holiday",
    "WEEKLY_OFF": "Weekly off",
    "ON_LEAVE": "Approved leave",
    "NO_SHIFT": "No shift assigned (assign a shift first: weekly offs come from the shift)",
    "PUNCHED": "Employee punched this day (send overwrite + reason to replace)",
    "ALREADY_MARKED": "Already marked by hand (send overwrite + reason to replace)",
    "ABSENT_MARKED": "Already marked absent (send overwrite + reason to replace)",
    "PENDING_REQUEST": "A correction / swap request is pending for this day",
    "SAME": "Already the same",
    "NOT_MANUAL": "Not a manual entry (punched / automatic days are not undone)",
    "HAS_PUNCHES": "Has punches (fix it with a correction)",
    "NOTHING": "No entry",
}


class ManualError(Exception):
    def __init__(self, message, errors=None):
        super().__init__(message)
        self.message, self.errors = message, errors or {}


# ---------------------------------------------------------------- helpers
def parse_status(value, allow_absent=True):
    s = STATUS_ALIASES.get(str(value or "").strip().upper())
    if s is None or (s == "ABSENT" and not allow_absent):
        raise ManualError("Validation failed.", {"status": ["Use P (present), HD (half day)"
                                                            + (" or A (absent)." if allow_absent else ".")]})
    return s


def parse_time(value, field):
    if value in (None, ""):
        return None
    try:
        return time.fromisoformat(str(value).strip()[:8])
    except ValueError:
        raise ManualError("Validation failed.", {field: ["Use HH:MM (24-hour), e.g. 09:30."]})


def payroll_state(organization, from_date, to_date):
    """({finalized dates}, [draft runs]) for the range."""
    from app.payroll.models import PayrollRun
    runs = PayrollRun.objects.filter(organization=organization, period_start__lte=to_date,
                                     period_end__gte=from_date)
    locked, drafts = set(), []
    for r in runs:
        if r.status == "FINALIZED":
            d = max(r.period_start, from_date)
            while d <= min(r.period_end, to_date):
                locked.add(d)
                d += timedelta(days=1)
        else:
            drafts.append({"id": r.id, "period_start": r.period_start, "period_end": r.period_end,
                           "status": r.status})
    return locked, drafts


def _leave_days(employees, from_date, to_date):
    from app.leave.models import LeaveApplication
    out = set()
    for app in LeaveApplication.objects.filter(employee__in=employees, status="APPROVED", start_date__lte=to_date,
                                               end_date__gte=from_date):
        d = max(app.start_date, from_date)
        while d <= min(app.end_date, to_date):
            out.add((app.employee_id, d))
            d += timedelta(days=1)
    return out


def _times_for(shift, day, settings, status, in_time=None, out_time=None):
    """(check_in, check_out, scheduled_start, scheduled_end, auto)"""
    s_start, s_end = get_shift_datetimes(shift, day, settings)
    if status == "ABSENT":
        return None, None, s_start, s_end, True
    if in_time or out_time:
        if not (in_time and out_time):
            raise ManualError("Validation failed.", {"in_time": ["Give both in_time and out_time, or neither."]})
        tz = s_start.tzinfo
        ci = datetime.combine(day, in_time).replace(tzinfo=tz)
        co = datetime.combine(day, out_time).replace(tzinfo=tz)
        if co <= ci:
            co += timedelta(days=1)          # overnight
        if co - ci > timedelta(hours=20):
            raise ManualError("Validation failed.", {"out_time": ["In / out are more than 20 hours apart."]})
        return ci, co, s_start, s_end, False
    if status == "PRESENT":
        return s_start, s_end, s_start, s_end, True
    half = (s_end - s_start) / 2
    return s_start, s_start + half, s_start, s_end, True


def _write(record, employee, organization, day, shift, settings, status, times, source, note, user):
    ci, co, s_start, s_end, auto = times
    created = record is None
    if created:
        record = AttendanceRecord(organization=organization, employee=employee, work_date=day, created_by=user)
    grace_l = shift.late_grace_minutes if shift and shift.late_grace_minutes is not None else settings.late_grace_minutes
    grace_e = (shift.early_departure_grace_minutes if shift and shift.early_departure_grace_minutes is not None
               else settings.early_departure_grace_minutes)
    record.shift, record.scheduled_start, record.scheduled_end = shift, s_start, s_end
    record.late_grace_minutes, record.early_departure_grace_minutes = grace_l, grace_e
    record.check_in, record.check_out = ci, co
    record.entry_source, record.manual_note, record.updated_by = source, (note or "")[:255], user
    if status == "ABSENT":
        record.net_work_minutes = record.late_minutes = record.early_departure_minutes = 0
        record.overtime_minutes = record.break_minutes_deducted = 0
        record.status = "ABSENT"
        record.save()
        return record, created
    if auto:
        minutes = int((co - ci).total_seconds() // 60)
        taken = 0
        if settings.deduct_unpaid_breaks and shift is not None:
            taken = min(unpaid_break_overlap_minutes(shift, s_start, ci, co), minutes)
        record.net_work_minutes, record.break_minutes_deducted = minutes - taken, taken
        record.late_minutes = record.early_departure_minutes = record.overtime_minutes = 0
        record.status = status
        record.save()
        return record, created
    record.save()
    calculate_attendance(record)                 # late / early / overtime from the given times
    if record.status != status:
        record.status = status
        record.save(update_fields=["status", "updated_at"])
    return record, created


def _has_pending(record):
    if record is None:
        return False
    if record.corrections.filter(status="PENDING").exists():
        return True
    return False


def _existing_reason(record, overwrite):
    """None = may write; else a skip code."""
    if record is None:
        return None
    if record.status == "ON_LEAVE":
        return "ON_LEAVE"
    if _has_pending(record):
        return "PENDING_REQUEST"
    has_punch = bool(record.check_in or record.check_out) and record.entry_source == "PUNCH"
    if has_punch or (record.entry_source == "PUNCH" and record.punches.exists()):
        return None if overwrite else "PUNCHED"
    if record.entry_source in ("MANUAL", "BULK"):
        return None if overwrite else "ALREADY_MARKED"
    if record.status == "ABSENT":
        return None if overwrite else "ABSENT_MARKED"
    return None                               # empty INCOMPLETE record (e.g. cancelled leave)


def _day_kind(organization, employee, day, shift):
    from app.calendar_app.services import get_calendar_day
    cal = get_calendar_day(organization=organization, target_date=day, shift=shift, employee=employee)
    t = cal.get("day_type")
    if t == "HOLIDAY":
        return "HOLIDAY" if cal.get("pay_type") != "UNPAID" else "WORKING"
    if t == "WEEKLY_OFF":
        return "WEEKLY_OFF"
    if t == "NO_SHIFT_ASSIGNED":
        return "NO_SHIFT"
    return "WORKING"


def _employed(employee, day):
    if employee.joining_date and day < employee.joining_date:
        return False
    if employee.resignation_date and day > employee.resignation_date:
        return False
    return True


def _check_range(from_date, to_date, allow_today=True):
    if from_date is None or to_date is None:
        raise ManualError("from_date and to_date are required (YYYY-MM-DD).")
    if from_date > to_date:
        raise ManualError("from_date cannot be after to_date.")
    if (to_date - from_date).days >= MAX_DAYS:
        raise ManualError(f"Up to {MAX_DAYS} days per call.")
    today = timezone.localdate()
    if to_date > today or (not allow_today and to_date >= today):
        raise ManualError("Future dates cannot be marked.")


def _summary(rows, preview, drafts):
    from collections import Counter
    done = Counter(r["result"] for r in rows)
    skipped = Counter(r["reason"] for r in rows if r["result"] == "SKIPPED")
    return {"preview": preview,
            "counts": {"created": done.get("CREATED", 0), "updated": done.get("UPDATED", 0),
                       "removed": done.get("REMOVED", 0), "skipped": done.get("SKIPPED", 0)},
            "skipped_by_reason": [{"reason": k, "label": REASONS.get(k, k), "days": v} for k, v in skipped.items()],
            "regenerate_payroll": drafts,
            "warnings": ([f"Payroll {d['period_start']} to {d['period_end']} is {d['status'].lower()}: regenerate it "
                          f"for these employees to use the new attendance." for d in drafts]
                         if any(r["result"] in ("CREATED", "UPDATED", "REMOVED") for r in rows) else []),
            "rows": rows}


# ---------------------------------------------------------------- bulk present
def bulk_mark_present(organization, employees, from_date, to_date, status="PRESENT", in_time=None, out_time=None,
                      overwrite=False, reason="", preview=True, user=None):
    _check_range(from_date, to_date)
    status = parse_status(status, allow_absent=False)
    if overwrite and not str(reason or "").strip():
        raise ManualError("Validation failed.", {"reason": ["A reason is required to overwrite existing days."]})
    days = (to_date - from_date).days + 1
    if len(employees) * days > MAX_CELLS:
        raise ManualError(f"Too many employee-days ({len(employees) * days}); narrow the employees or dates.")
    settings = get_attendance_settings(organization)
    locked, drafts = payroll_state(organization, from_date, to_date)
    leave = _leave_days(employees, from_date, to_date)
    records = {(r.employee_id, r.work_date): r for r in AttendanceRecord.objects.filter(
        organization=organization, employee__in=employees, work_date__range=(from_date, to_date))}
    from .shift_swaps import swapped_shift_map
    swap_map = swapped_shift_map(organization, [e.id for e in employees], from_date, to_date)
    rows = []
    note = str(reason or "").strip() or "Bulk mark present"
    with transaction.atomic():
        for e in employees:
            d = from_date
            while d <= to_date:
                row = {"employee_id": e.id, "employee_code": e.employee_code, "date": d}
                rec = records.get((e.id, d))
                code = None
                if not e.is_active:
                    code = "INACTIVE"
                elif not _employed(e, d):
                    code = "NOT_EMPLOYED"
                elif d in locked:
                    code = "PAYROLL_FINALIZED"
                elif (e.id, d) in leave:
                    code = "ON_LEAVE"
                shift = None
                if code is None:
                    shift = get_employee_shift(e, organization, d, swap_map=swap_map)
                    kind = _day_kind(organization, e, d, shift)
                    if kind != "WORKING":
                        code = kind
                if code is None:
                    code = _existing_reason(rec, overwrite)
                if code is None and rec is not None and rec.status == status and rec.entry_source in ("MANUAL", "BULK") \
                        and not (in_time or out_time):
                    code = "SAME"
                if code:
                    rows.append({**row, "result": "SKIPPED", "reason": code, "reason_label": REASONS.get(code, code)})
                else:
                    times = _times_for(shift, d, settings, status, in_time, out_time)
                    if not preview:
                        _write(rec, e, organization, d, shift, settings, status, times, "BULK", note, user)
                    rows.append({**row, "result": "UPDATED" if rec else "CREATED", "status": status,
                                 "check_in": times[0], "check_out": times[1], "auto_times": times[4]})
                d += timedelta(days=1)
        if preview:
            transaction.set_rollback(True)
    return _summary(rows, preview, drafts)


# ---------------------------------------------------------------- manual register
def manual_sheet(organization, employees, day):
    if day > timezone.localdate():
        raise ManualError("Future dates cannot be marked.")
    locked, drafts = payroll_state(organization, day, day)
    leave = _leave_days(employees, day, day)
    records = {r.employee_id: r for r in AttendanceRecord.objects.filter(organization=organization,
                                                                          employee__in=employees, work_date=day)}
    from .shift_swaps import swapped_shift_map
    swap_map = swapped_shift_map(organization, [e.id for e in employees], day, day)
    settings = get_attendance_settings(organization)
    out = []
    for e in employees:
        rec = records.get(e.id)
        shift = get_employee_shift(e, organization, day, swap_map=swap_map)
        kind = _day_kind(organization, e, day, shift)
        s_start, s_end = get_shift_datetimes(shift, day, settings)
        editable, why = True, None
        if not _employed(e, day):
            editable, why = False, "NOT_EMPLOYED"
        elif day in locked:
            editable, why = False, "PAYROLL_FINALIZED"
        elif (e.id, day) in leave or (rec and rec.status == "ON_LEAVE"):
            editable, why = False, "ON_LEAVE"
        elif kind in ("HOLIDAY", "WEEKLY_OFF"):
            editable, why = False, kind
        elif _has_pending(rec):
            editable, why = False, "PENDING_REQUEST"
        out.append({
            "employee_id": e.id, "employee_code": e.employee_code,
            "name": f"{e.first_name} {e.last_name or ''}".strip(),
            "department": getattr(getattr(e, "department_ref", None), "name", None) or e.department,
            "shift": {"id": shift.id, "name": shift.name} if shift else None,
            "shift_start": timezone.localtime(s_start).strftime("%H:%M"),
            "shift_end": timezone.localtime(s_end).strftime("%H:%M"),
            "day_type": kind,
            "current": ({"status": rec.status, "entry_source": rec.entry_source,
                         "check_in": rec.check_in and timezone.localtime(rec.check_in).strftime("%H:%M"),
                         "check_out": rec.check_out and timezone.localtime(rec.check_out).strftime("%H:%M"),
                         "net_work_minutes": rec.net_work_minutes, "note": rec.manual_note}
                        if rec and not (rec.status == "INCOMPLETE" and not rec.check_in) else None),
            "punched": bool(rec and rec.entry_source == "PUNCH" and (rec.check_in or rec.check_out)),
            "editable": editable, "locked_reason": why, "locked_label": REASONS.get(why) if why else None,
        })
    return {"date": day, "rows": out, "regenerate_payroll": drafts,
            "attendance_mode": settings.attendance_mode}


def manual_save(organization, day, rows, employees_by_id, overwrite=False, reason="", preview=False, user=None):
    if day > timezone.localdate():
        raise ManualError("Future dates cannot be marked.")
    if not isinstance(rows, list) or not rows:
        raise ManualError("Validation failed.", {"rows": ["Send at least one row."]})
    if len(rows) > 2000:
        raise ManualError("Validation failed.", {"rows": ["Up to 2000 rows per call."]})
    if overwrite and not str(reason or "").strip():
        raise ManualError("Validation failed.", {"reason": ["A reason is required to overwrite existing days."]})
    parsed, errors = [], {}
    for i, r in enumerate(rows):
        try:
            eid = int(r.get("employee_id"))
        except (TypeError, ValueError, AttributeError):
            errors[f"rows[{i}].employee_id"] = ["Required."]
            continue
        if eid not in employees_by_id:
            errors[f"rows[{i}].employee_id"] = ["Not in your scope or not an employee of this company."]
            continue
        try:
            st = parse_status(r.get("status"))
            ti, to = parse_time(r.get("in_time"), "in_time"), parse_time(r.get("out_time"), "out_time")
            if st == "ABSENT" and (ti or to):
                raise ManualError("Validation failed.", {"in_time": ["No times for absent."]})
            if bool(ti) != bool(to):
                raise ManualError("Validation failed.", {"in_time": ["Give both in_time and out_time, or neither."]})
        except ManualError as exc:
            for k, v in exc.errors.items():
                errors[f"rows[{i}].{k}"] = v
            continue
        parsed.append((employees_by_id[eid], st, ti, to, str(r.get("note") or "")[:255]))
    if errors:
        raise ManualError("Validation failed.", errors)
    if len({p[0].id for p in parsed}) != len(parsed):
        raise ManualError("Validation failed.", {"rows": ["Each employee once per call."]})

    settings = get_attendance_settings(organization)
    locked, drafts = payroll_state(organization, day, day)
    emps = [p[0] for p in parsed]
    leave = _leave_days(emps, day, day)
    records = {r.employee_id: r for r in AttendanceRecord.objects.filter(organization=organization,
                                                                          employee__in=emps, work_date=day)}
    from .shift_swaps import swapped_shift_map
    swap_map = swapped_shift_map(organization, [e.id for e in emps], day, day)
    out = []
    with transaction.atomic():
        for e, st, ti, to, note in parsed:
            row = {"employee_id": e.id, "employee_code": e.employee_code, "date": day}
            rec = records.get(e.id)
            code = None
            if not e.is_active:
                code = "INACTIVE"
            elif not _employed(e, day):
                code = "NOT_EMPLOYED"
            elif day in locked:
                code = "PAYROLL_FINALIZED"
            elif (e.id, day) in leave:
                code = "ON_LEAVE"
            shift = get_employee_shift(e, organization, day, swap_map=swap_map)
            if code is None:
                kind = _day_kind(organization, e, day, shift)
                if kind in ("HOLIDAY", "WEEKLY_OFF"):
                    code = kind
            if code is None:
                code = _existing_reason(rec, overwrite)
            if code is None and rec is not None and rec.entry_source in ("MANUAL", "BULK") and rec.status == st \
                    and not (ti or to) and (note or "") == (rec.manual_note or ""):
                code = "SAME"
            # the register may update its own entries without overwrite
            if code == "ALREADY_MARKED":
                code = None
            if code:
                out.append({**row, "result": "SKIPPED", "reason": code, "reason_label": REASONS.get(code, code)})
                continue
            times = _times_for(shift, day, settings, st, ti, to)
            if not preview:
                _write(rec, e, organization, day, shift, settings, st, times, "MANUAL",
                       note or (str(reason).strip() if overwrite else ""), user)
            out.append({**row, "result": "UPDATED" if rec else "CREATED", "status": st,
                        "check_in": times[0], "check_out": times[1], "auto_times": times[4]})
        if preview:
            transaction.set_rollback(True)
    return _summary(out, preview, drafts)


# ---------------------------------------------------------------- undo
def manual_undo(organization, employees, from_date, to_date, preview=True, user=None):
    _check_range(from_date, to_date)
    locked, drafts = payroll_state(organization, from_date, to_date)
    rows = []
    with transaction.atomic():
        qs = AttendanceRecord.objects.filter(organization=organization, employee__in=employees,
                                             work_date__range=(from_date, to_date)).select_related("employee")
        for rec in qs.order_by("employee_id", "work_date"):
            row = {"employee_id": rec.employee_id, "employee_code": rec.employee.employee_code,
                   "date": rec.work_date, "status": rec.status, "entry_source": rec.entry_source}
            if rec.entry_source not in ("MANUAL", "BULK"):
                continue                                   # punched / automatic days are not listed
            code = None
            if rec.work_date in locked:
                code = "PAYROLL_FINALIZED"
            elif rec.punches.exists():
                code = "HAS_PUNCHES"
            elif _has_pending(rec):
                code = "PENDING_REQUEST"
            if code:
                rows.append({**row, "result": "SKIPPED", "reason": code, "reason_label": REASONS.get(code, code)})
                continue
            if not preview:
                rec.delete()
            rows.append({**row, "result": "REMOVED"})
        if preview:
            transaction.set_rollback(True)
    return _summary(rows, preview, drafts)
