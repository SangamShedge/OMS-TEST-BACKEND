from datetime import timedelta

from celery import shared_task
from django.db import transaction
from django.utils import timezone

from app.calendar_app.services import get_calendar_day
from app.employees.models import Employee

from .models import AttendanceRecord, AttendanceSettings
from .services import (
    get_employee_shift,
    get_shift_datetimes,
    mark_employee_absent,
)


# An employee may check out up to the check-out window after the scheduled end (batch 67: attendance setting
# checkout_window_hours, default 4; this constant is only the old default).
# For overnight shifts, scheduled_end is on the following calendar day.
STALE_CHECKOUT_GRACE_HOURS = 4

# Fallback only when an attendance record has no scheduled_end.
STALE_CHECKOUT_FALLBACK_HOURS = 18


# =========================================================
# AUTO MARK ABSENT
# Scheduled in config/settings.py CELERY_BEAT_SCHEDULE (every 5 minutes).
# Needs a running worker + beat:  celery -A config worker -l info
#                                 celery -A config beat -l info
# =========================================================

@shared_task(name="app.attendance.tasks.auto_mark_absent_task")
def auto_mark_absent_task():
    """
    Mark employees absent after their configured cutoff.

    Rules (batch 20: one rule with bulk-mark-absent, services.apply_auto_absent):
    - Only organizations with AttendanceSettings.auto_mark_absent = True.
    - Today plus a catch-up of the previous ATTENDANCE_AUTO_ABSENT_CATCHUP_DAYS
      days (default 7), so days missed while Celery / the server was down
      are still marked.
    - Active employees (employment_status ACTIVE or ON_LEAVE) with a shift
      that day; holidays, weekly offs and days before joining are skipped.
    - Today: only after shift start + absent_after_minutes.
    - Never overwrites a check-in, leave, other attendance or a pending
      correction / missed-day request. An empty INCOMPLETE record (e.g. a
      cancelled leave day) becomes ABSENT.
    - An ABSENT with no punch on a day that became a holiday / weekly off is
      removed.
    """
    from django.conf import settings as django_settings

    from .services import AUTO_ABSENT_EMPLOYMENT_STATUSES, apply_auto_absent

    now = timezone.now()
    today = timezone.localdate(now)
    catchup = max(int(getattr(django_settings, "ATTENDANCE_AUTO_ABSENT_CATCHUP_DAYS", 7)), 0)
    first_day = today - timedelta(days=catchup)

    organizations_checked = 0
    employees_checked = 0
    employees_marked_absent = 0
    employees_skipped = 0
    absents_cleared = 0

    settings_list = (
        AttendanceSettings.objects
        .filter(auto_mark_absent=True, organization__is_active=True)
        .select_related("organization")
    )

    for attendance_settings in settings_list:
        organization = attendance_settings.organization
        organizations_checked += 1

        employees = list(
            Employee.objects.filter(
                organization=organization,
                is_active=True,
                employment_status__in=AUTO_ABSENT_EMPLOYMENT_STATUSES,
            )
        )
        records = {
            (r.employee_id, r.work_date): r
            for r in AttendanceRecord.objects.filter(
                organization=organization,
                employee_id__in=[e.id for e in employees],
                work_date__range=(first_day, today),
            )
        }

        for employee in employees:
            employees_checked += 1
            day = first_day
            while day <= today:
                record = records.get((employee.id, day))
                # Fast path: real attendance / leave already there.
                if record is not None and record.status not in ("INCOMPLETE", "ABSENT"):
                    day += timedelta(days=1)
                    continue
                if record is not None and record.status == "INCOMPLETE" and record.check_in:
                    day += timedelta(days=1)
                    continue
                try:
                    outcome = apply_auto_absent(
                        organization, employee, day, attendance_settings,
                        record=record, now=now, use_cutoff=(day == today),
                    )
                except Exception:
                    outcome = "ERROR"
                if outcome == "ABSENT":
                    employees_marked_absent += 1
                elif outcome == "CLEARED":
                    absents_cleared += 1
                elif outcome in ("NON_WORKING", "ERROR"):
                    employees_skipped += 1
                day += timedelta(days=1)

    return {
        "status": "completed",
        "work_date": str(today),
        "from_date": str(first_day),
        "organizations_checked": organizations_checked,
        "employees_checked": employees_checked,
        "employees_marked_absent": employees_marked_absent,
        "employees_skipped": employees_skipped,
        "absents_cleared": absents_cleared,
    }


# =========================================================
# FLAG STALE ATTENDANCE
# =========================================================

@shared_task(name="app.attendance.tasks.flag_stale_attendance_task")
def flag_stale_attendance_task():
    """
    Move check-ins without a check-out to PENDING_REVIEW once the checkout
    window has passed (scheduled end + 4 h, or check-in + 18 h when there is
    no schedule). Never invents a checkout time; overtime is cleared.
    The same rule already runs on the employee's next punch; this task makes
    it visible to managers without waiting for that punch.
    """
    now = timezone.now()
    records_checked = 0
    records_flagged = 0

    open_ids = (
        AttendanceRecord.objects.filter(
            check_in__isnull=False,
            check_out__isnull=True,
            status="INCOMPLETE",
            organization__is_active=True,       # batch 50: skip stopped companies
        )
        .order_by("pk")
        .values_list("pk", flat=True)
        .iterator(chunk_size=500)
    )

    for attendance_id in open_ids:
        records_checked += 1

        with transaction.atomic():
            attendance = (
                AttendanceRecord.objects.select_for_update()
                .filter(pk=attendance_id)
                .first()
            )
            if (
                attendance is None
                or attendance.check_in is None
                or attendance.check_out is not None
                or attendance.status != "INCOMPLETE"
            ):
                continue

            if attendance.scheduled_end is not None:
                from .services import checkout_window                           # batch 67: company setting
                deadline = attendance.scheduled_end + checkout_window(attendance.organization)
            else:
                deadline = attendance.check_in + timedelta(hours=STALE_CHECKOUT_FALLBACK_HOURS)
            if now <= deadline:
                continue

            attendance.status = "PENDING_REVIEW"
            attendance.net_work_minutes = 0
            attendance.overtime_minutes = 0
            attendance.save(update_fields=["status", "net_work_minutes", "overtime_minutes", "updated_at"])
            records_flagged += 1

    return {
        "status": "completed",
        "checked_at": now.isoformat(),
        "records_checked": records_checked,
        "records_flagged_for_review": records_flagged,
    }


# =========================================================
# BATCH 48: PUNCH REMINDERS (every 5 minutes)
# =========================================================

@shared_task(name="app.attendance.tasks.punch_reminder_task")
def punch_reminder_task():
    """Remind employees 30 min after shift start (no punch-in) / shift end (still punched in). See reminders.py."""
    from .reminders import purge_old, send_punch_reminders
    result = send_punch_reminders()
    result["old_reminders_removed"] = purge_old()
    return result


@shared_task
def face_signature_task(employee_id):
    """Batch 63: (re)build one employee's face signature for the face-only kiosk."""
    from app.employees.models import Employee
    from .face.identify import build
    e = Employee.objects.filter(pk=employee_id).first()
    if e is None:
        return None
    row = build(e)
    return row.status if row else "REMOVED"


@shared_task
def face_index_task(organization_id, only_missing=False):
    """Batch 63: build every signature of a company (admin "Build face index")."""
    from app.accounts.models import Organization
    from .face.identify import build_index
    org = Organization.objects.filter(pk=organization_id).first()
    return build_index(org, only_missing=only_missing) if org else None
