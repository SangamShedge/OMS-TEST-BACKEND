"""
Punch reminders (batch 48). One company switch: AttendanceSettings.punch_reminders_enabled (default on).

Every 5 minutes (app.attendance.tasks.punch_reminder_task):
  IN   shift start + 30 min has passed, the shift has not ended, no punch-in yet  -> "Did you forget to punch in?"
  OUT  punched in, no punch-out, shift end + 30 min has passed (within 4 h, before the session is flagged)
                                                                                    -> "Did you forget to punch out?"
Each at most once per employee and work date (PunchReminder row).
Only employees with a shift that day: no shift, holiday, weekly off, leave (day ON_LEAVE), before joining,
inactive or not ACTIVE -> nothing. Today and yesterday are checked, so night shifts work.
"""
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

REMIND_AFTER = timedelta(minutes=30)
OUT_WINDOW = timedelta(hours=4)          # same as the stale-session grace in tasks.py


def _fmt(dt):
    return timezone.localtime(dt).strftime("%I:%M %p").lstrip("0")


def _claim(organization, employee, work_date, kind):
    from .models import PunchReminder
    try:
        with transaction.atomic():
            PunchReminder.objects.create(organization=organization, employee=employee, work_date=work_date, kind=kind)
        return True
    except IntegrityError:
        return False


def send_punch_reminders(now=None, organization_ids=None):
    from app.calendar_app.services import get_calendar_day
    from app.communications.notification_service import notify
    from app.employees.models import Employee

    from .models import AttendanceRecord, AttendanceSettings, PunchReminder
    from .services import get_employee_shift, get_shift_datetimes

    now = now or timezone.now()
    today = timezone.localdate(now)
    dates = (today - timedelta(days=1), today)
    sent_in = sent_out = checked = 0

    settings_qs = AttendanceSettings.objects.filter(punch_reminders_enabled=True, organization__is_active=True)
    if organization_ids is not None:
        settings_qs = settings_qs.filter(organization_id__in=organization_ids)
    for st in settings_qs.select_related("organization"):
        org = st.organization
        employees = list(Employee.objects.filter(organization=org, is_active=True, employment_status="ACTIVE",
                                                 user__isnull=False, user__is_active=True).select_related("user"))
        if not employees:
            continue
        ids = [e.id for e in employees]
        done = set(PunchReminder.objects.filter(organization=org, work_date__in=dates, employee_id__in=ids)
                   .values_list("employee_id", "work_date", "kind"))
        records = {(r.employee_id, r.work_date): r for r in AttendanceRecord.objects.filter(
            organization=org, employee_id__in=ids, work_date__in=dates)}
        for e in employees:
            for d in dates:
                if e.joining_date and d < e.joining_date:
                    continue
                rec = records.get((e.id, d))
                need_in = (e.id, d, "IN") not in done and (
                    rec is None or (not rec.check_in and rec.status in ("INCOMPLETE", "ABSENT")))
                need_out = ((e.id, d, "OUT") not in done and rec is not None and rec.check_in
                            and not rec.check_out and rec.status == "INCOMPLETE")
                if not (need_in or need_out):
                    continue
                checked += 1
                shift = get_employee_shift(e, org, d)
                if shift is None:
                    continue
                if need_out:
                    end = rec.scheduled_end or get_shift_datetimes(shift, d, st)[1]
                    window = timedelta(hours=int(getattr(st, "checkout_window_hours", 4) or 4))   # batch 67
                    if end + REMIND_AFTER <= now < end + window and _claim(org, e, d, "OUT"):
                        transaction.on_commit(lambda u=e.user, t=_fmt(end), rid=rec.id: notify(
                            users=u, event_code="PUNCH_OUT_REMINDER", title="Did you forget to punch out?",
                            body=f"Your shift ended at {t}. Punch out in the app.",
                            reference_type="attendance_record", reference_id=rid))
                        sent_out += 1
                    continue
                start, end = get_shift_datetimes(shift, d, st)
                if not (start + REMIND_AFTER <= now < end):
                    continue
                day = get_calendar_day(organization=org, target_date=d, shift=shift, employee=e)
                if not day.get("is_working_day"):
                    continue
                if _claim(org, e, d, "IN"):
                    transaction.on_commit(lambda u=e.user, t=_fmt(start): notify(
                        users=u, event_code="PUNCH_IN_REMINDER", title="Did you forget to punch in?",
                        body=f"Your shift started at {t}. Punch in in the app.",
                        reference_type="attendance", reference_id=None))
                    sent_in += 1
    return {"checked": checked, "punch_in_reminders": sent_in, "punch_out_reminders": sent_out}


def purge_old(days=30):
    from .models import PunchReminder
    return PunchReminder.objects.filter(work_date__lt=timezone.localdate() - timedelta(days=days)).delete()[0]
