import math
from datetime import date, datetime, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from app.employees.models import Employee

from common.s3_utils import upload_to_s3

from .models import (
    AttendanceSettings,
    Shift,
    EmployeeShiftAssignment,
    AttendanceRecord,
    AttendancePunch,
    AttendanceCorrection,
)

from .face_recognition_service import (
    FaceVerificationError,
    verify_employee_face,
)

# =========================================================
# SETTINGS
# =========================================================

def get_attendance_settings(organization):
    settings_obj, created = AttendanceSettings.objects.get_or_create(
        organization=organization
    )
    if created:
        # Batch 32 fix: a new row keeps its string defaults ("09:00") until reloaded,
        # which broke shift times for employees without a shift.
        settings_obj.refresh_from_db()
    return settings_obj


# =========================================================
# EMPLOYEE
# =========================================================

def get_employee_for_user(user, organization):
    return Employee.objects.filter(
        user=user,
        organization=organization,
        is_active=True,
        employment_status="ACTIVE",
    ).first()


def get_employee_for_organization(employee_id, organization):
    return Employee.objects.filter(
        id=employee_id,
        organization=organization,
        is_active=True,
        employment_status="ACTIVE",
    ).first()


# =========================================================
# LOCATION VERIFICATION
# =========================================================

def calculate_distance_meters(lat1, lon1, lat2, lon2):
    earth_radius = 6371000

    lat1 = math.radians(float(lat1))
    lon1 = math.radians(float(lon1))
    lat2 = math.radians(float(lat2))
    lon2 = math.radians(float(lon2))

    dlat = lat2 - lat1
    dlon = lon2 - lon1

    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(lat1)
        * math.cos(lat2)
        * math.sin(dlon / 2) ** 2
    )

    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return earth_radius * c


def resolve_attendance_location(organization, attendance_settings, employee=None):
    """
    Geofence for a punch (batch 2):
      1. the employee's active branch, when it has coordinates
         (radius = branch.allowed_radius_meters or the attendance setting);
      2. otherwise the organization's coordinates + attendance setting radius.
    Returns (latitude, longitude, radius_meters, branch_or_None).
    """
    branch = getattr(employee, "branch", None) if employee is not None else None
    if (
        branch is not None
        and branch.is_active
        and branch.organization_id == organization.id
        and branch.latitude is not None
        and branch.longitude is not None
    ):
        radius = branch.allowed_radius_meters or attendance_settings.allowed_radius_meters
        return branch.latitude, branch.longitude, radius, branch
    return (
        organization.latitude,
        organization.longitude,
        attendance_settings.allowed_radius_meters,
        None,
    )


def verify_office_location(
    organization,
    latitude,
    longitude,
    gps_accuracy_meters,
    attendance_settings,
    employee=None,
):
    office_lat, office_lng, allowed_radius, branch = resolve_attendance_location(
        organization, attendance_settings, employee,
    )
    branch_info = {"id": branch.id, "name": branch.name} if branch else None

    if not attendance_settings.location_required:
        # Batch 59: no check, but the distance is still worked out for the record when possible.
        distance = None
        if None not in (latitude, longitude, office_lat, office_lng):
            try:
                distance = round(calculate_distance_meters(office_lat, office_lng, latitude, longitude), 2)
            except (TypeError, ValueError):
                distance = None
        return {
            "verified": True,
            "distance_meters": distance,
            "branch": branch_info,
            "message": "Location verification is disabled.",
        }

    # Remote / work-from-home employee: any location is accepted. The
    # distance is still worked out (for the record) when possible.
    if employee is not None and getattr(employee, "attendance_location_exempt", False):
        distance = None
        if None not in (latitude, longitude, office_lat, office_lng):
            distance = round(calculate_distance_meters(office_lat, office_lng, latitude, longitude), 2)
        return {
            "verified": True,
            "distance_meters": distance,
            "allowed_radius_meters": None,
            "branch": branch_info,
            "location_exempt": True,
            "message": "Location check skipped: remote work allowed.",
        }

    if latitude is None or longitude is None:
        return {
            "verified": False,
            "distance_meters": None,
            "message": "GPS coordinates are required.",
        }

    if office_lat is None or office_lng is None:
        return {
            "verified": False,
            "distance_meters": None,
            "message": "Company office coordinates are not configured.",
            "branch": branch_info,
        }

    # Validate GPS accuracy only when provided.
    if gps_accuracy_meters is not None:
        if (
            gps_accuracy_meters
            > attendance_settings.max_gps_accuracy_meters
        ):
            return {
                "verified": False,
                "distance_meters": None,
                "message": "GPS accuracy is insufficient.",
            }

    distance = calculate_distance_meters(
        office_lat,
        office_lng,
        latitude,
        longitude,
    )

    return {
        "verified": distance <= allowed_radius,
        "distance_meters": round(distance, 2),
        "allowed_radius_meters": allowed_radius,
        "branch": branch_info,
        "message": (
            "Location verified."
            if distance <= allowed_radius
            else "You are outside the permitted attendance location."
        ),
    }


# =========================================================
# SHIFT AND SCHEDULE
# =========================================================

def get_employee_shift(employee, organization, work_date, swap_map=None):
    """
    Shift the employee works on work_date. An APPROVED shift swap for that
    date (batch 25) wins over the assignment; otherwise the assignment.
    swap_map: optional preloaded {(employee_id, date): Shift} from
    shift_swaps.swapped_shift_map() for loops over many days.
    """
    if swap_map is not None:
        swapped = swap_map.get((employee.id, work_date))
    else:
        from .shift_swaps import get_swapped_shift
        swapped = get_swapped_shift(employee, organization, work_date)
    if swapped is not None:
        return swapped
    return get_assigned_shift(employee, organization, work_date)


def get_assigned_shift(employee, organization, work_date):
    """Shift from the employee's shift assignment only (no swap)."""
    assignment = (
        EmployeeShiftAssignment.objects.filter(
            organization=organization,
            employee=employee,
            shift__organization=organization,
            shift__is_active=True,
            effective_from__lte=work_date,
        )
        .filter(
            models_q_effective_to(work_date)
        )
        .select_related("shift")
        .order_by("-effective_from")
        .first()
    )

    return assignment.shift if assignment else None


def models_q_effective_to(work_date):
    from django.db.models import Q

    return Q(effective_to__isnull=True) | Q(
        effective_to__gte=work_date
    )


# def get_shift_datetimes(shift, work_date, attendance_settings):
#     if shift:
#         start_time = shift.start_time
#         end_time = shift.end_time
#     else:
#         start_time = attendance_settings.default_start_time
#         end_time = attendance_settings.default_end_time

#     scheduled_start = timezone.make_aware(
#         datetime.combine(work_date, start_time),
#         timezone.get_current_timezone(),
#     )

#     crosses_midnight = (
#         shift.crosses_midnight
#         if shift
#         else end_time < start_time
#     )

#     end_date = (
#         work_date + timedelta(days=1)
#         if crosses_midnight or end_time < start_time
#         else work_date
#     )

#     scheduled_end = timezone.make_aware(
#         datetime.combine(end_date, end_time),
#         timezone.get_current_timezone(),
#     )

#     return scheduled_start, scheduled_end


from zoneinfo import ZoneInfo
from django.conf import settings

def get_shift_datetimes(shift, work_date, attendance_settings):
    if shift:
        start_time = shift.start_time
        end_time = shift.end_time
    else:
        start_time = attendance_settings.default_start_time
        end_time = attendance_settings.default_end_time

    # 1. Get the local timezone (Asia/Kolkata)
    tz = ZoneInfo(settings.TIME_ZONE)

    # 2. Combine Date and Time
    naive_start = datetime.combine(work_date, start_time)
    naive_end = datetime.combine(work_date, end_time)

    # 3. Explicitly make them aware in Asia/Kolkata
    scheduled_start = naive_start.replace(tzinfo=tz)

    crosses_midnight = (
        shift.crosses_midnight
        if shift
        else end_time < start_time
    )

    end_date = (
        work_date + timedelta(days=1)
        if crosses_midnight or end_time < start_time
        else work_date
    )

    naive_scheduled_end = datetime.combine(end_date, end_time)
    scheduled_end = naive_scheduled_end.replace(tzinfo=tz)

    return scheduled_start, scheduled_end


# =========================================================
# CREATE ATTENDANCE RECORD
# =========================================================

def get_or_create_attendance(employee, organization, work_date):
    attendance_settings = get_attendance_settings(organization)

    shift = get_employee_shift(
        employee,
        organization,
        work_date,
    )

    scheduled_start, scheduled_end = get_shift_datetimes(
        shift,
        work_date,
        attendance_settings,
    )

    if shift:
        late_grace_minutes = (
            shift.late_grace_minutes
            if shift.late_grace_minutes is not None
            else attendance_settings.late_grace_minutes
        )

        early_departure_grace_minutes = (
            shift.early_departure_grace_minutes
            if shift.early_departure_grace_minutes is not None
            else attendance_settings.early_departure_grace_minutes
        )
    else:
        late_grace_minutes = attendance_settings.late_grace_minutes
        early_departure_grace_minutes = (
            attendance_settings.early_departure_grace_minutes
        )

    attendance, created = AttendanceRecord.objects.get_or_create(
        organization=organization,
        employee=employee,
        work_date=work_date,
        defaults={
            "shift": shift,
            "scheduled_start": scheduled_start,
            "scheduled_end": scheduled_end,
            "late_grace_minutes": late_grace_minutes,
            "early_departure_grace_minutes": early_departure_grace_minutes,
            "status": "INCOMPLETE",
        },
    )

    return attendance


# =========================================================
# CALCULATE ATTENDANCE
# =========================================================


def _minute_of(t):
    return t.hour * 60 + t.minute


def break_offsets(shift_start, brk_start, brk_end):
    """(minutes after shift start, duration) of a break; handles midnight."""
    off = (_minute_of(brk_start) - _minute_of(shift_start)) % 1440
    dur = (_minute_of(brk_end) - _minute_of(brk_start)) % 1440
    return off, dur


def validate_shift_breaks(shift_start, shift_end, breaks):
    """Breaks inside the shift and not overlapping each other. Returns an error text or None."""
    length = (_minute_of(shift_end) - _minute_of(shift_start)) % 1440 or 1440
    spans = []
    for b in breaks:
        name = b.get("name") or "break"
        if b["start_time"] == b["end_time"]:
            return f"{name}: start and end cannot be the same."
        off, dur = break_offsets(shift_start, b["start_time"], b["end_time"])
        if off + dur > length:
            return f"{name}: must be inside the shift ({shift_start:%H:%M}-{shift_end:%H:%M})."
        spans.append((off, off + dur, name))
    spans.sort()
    for (s1, e1, n1), (s2, e2, n2) in zip(spans, spans[1:]):
        if s2 < e1:
            return f"{n1} and {n2} overlap."
    return None


def shift_break_windows(shift, scheduled_start):
    """[(start_dt, end_dt, ShiftBreak)] for a shift whose start is scheduled_start."""
    out = []
    for b in shift.breaks.all():
        off, dur = break_offsets(shift.start_time, b.start_time, b.end_time)
        start = scheduled_start + timedelta(minutes=off)
        out.append((start, start + timedelta(minutes=dur), b))
    return out


def unpaid_break_overlap_minutes(shift, scheduled_start, check_in, check_out):
    total = 0
    for start, end, b in shift_break_windows(shift, scheduled_start):
        if b.is_paid:
            continue
        overlap = (min(end, check_out) - max(start, check_in)).total_seconds() // 60
        if overlap > 0:
            total += int(overlap)
    return total


def overtime_for(attendance, attendance_settings):
    """Batch 67: (counted overtime minutes, excess above the daily maximum) for a finished day.
    extra (after shift end, + before shift start when early arrival counts) -> minimum -> rounding down -> daily max."""
    extra = max(0, int((attendance.check_out - attendance.scheduled_end).total_seconds() // 60))
    if getattr(attendance_settings, "overtime_count_early_arrival", False) and attendance.scheduled_start \
            and attendance.check_in and attendance.check_in < attendance.scheduled_start:
        extra += int((attendance.scheduled_start - attendance.check_in).total_seconds() // 60)
    minimum = attendance_settings.overtime_minimum_minutes or 0
    if extra < minimum or extra <= 0:
        return 0, 0
    ot = extra if attendance_settings.overtime_include_threshold else extra - minimum
    step = int(getattr(attendance_settings, "overtime_rounding_minutes", 0) or 0)
    if step:
        ot = (ot // step) * step
    cap = int(getattr(attendance_settings, "overtime_max_minutes_per_day", 0) or 0)
    if cap and ot > cap:
        return cap, ot - cap
    return ot, 0


def checkout_window(organization=None, attendance_settings=None):
    """Batch 67: how long after the shift end a check-out is accepted (attendance settings, default 4 h)."""
    s = attendance_settings or (get_attendance_settings(organization) if organization else None)
    return timedelta(hours=int(getattr(s, "checkout_window_hours", 4) or 4))


def calculate_attendance(attendance):
    """Update simple attendance facts after a check-in/out or correction.

    - No break deductions.
    - Late/early minutes exclude configured grace periods.
    - Overtime is time after scheduled_end, and is recorded only after checkout.
    - An unfinished or overdue record never gets a fabricated checkout.
    """
    now = timezone.now()
    attendance_settings = get_attendance_settings(attendance.organization)

    if not attendance.check_in:
        attendance.net_work_minutes = 0
        attendance.break_minutes_deducted = 0
        attendance.late_minutes = 0
        attendance.early_departure_minutes = 0
        attendance.overtime_minutes = 0
        attendance.status = "INCOMPLETE"
        attendance.save()
        return attendance

    # Keep overdue attendance pending until a correction supplies the real checkout.
    if attendance.status == "PENDING_REVIEW" and not attendance.check_out:
        attendance.net_work_minutes = 0
        attendance.late_minutes = 0
        attendance.early_departure_minutes = 0
        attendance.overtime_minutes = 0
        attendance.save()
        return attendance

    end_time = attendance.check_out or now
    if end_time < attendance.check_in:
        attendance.status = "PENDING_REVIEW"
        attendance.net_work_minutes = 0
        attendance.overtime_minutes = 0
        attendance.save()
        return attendance

    # Actual elapsed time. For incomplete records this value is temporary;
    # overtime and final status wait for checkout.
    attendance.net_work_minutes = int(
        (end_time - attendance.check_in).total_seconds() // 60
    )
    # Batch 29: unpaid shift breaks the employee was present for (setting).
    attendance.break_minutes_deducted = 0
    if attendance_settings.deduct_unpaid_breaks and attendance.shift_id and attendance.scheduled_start:
        taken = unpaid_break_overlap_minutes(attendance.shift, attendance.scheduled_start,
                                             attendance.check_in, end_time)
        taken = min(taken, attendance.net_work_minutes)
        attendance.break_minutes_deducted = taken
        attendance.net_work_minutes -= taken

    attendance.late_minutes = 0
    if attendance.scheduled_start:
        late_by = int(
            (attendance.check_in - attendance.scheduled_start).total_seconds() // 60
        )
        attendance.late_minutes = max(0, late_by - attendance.late_grace_minutes)

    attendance.early_departure_minutes = 0
    if attendance.check_out and attendance.scheduled_end:
        early_by = int(
            (attendance.scheduled_end - attendance.check_out).total_seconds() // 60
        )
        attendance.early_departure_minutes = max(
            0, early_by - attendance.early_departure_grace_minutes
        )

    # Calculate overtime only after the actual checkout is available (batch 67: policy in overtime_for()).
    attendance.overtime_minutes, attendance.overtime_excess_minutes = 0, 0
    if attendance.check_out and attendance.scheduled_end:
        attendance.overtime_minutes, attendance.overtime_excess_minutes = overtime_for(attendance, attendance_settings)

    absent_below = getattr(attendance_settings, "absent_threshold_minutes", 0) or 0
    if not attendance.check_out:
        if attendance.status != "PENDING_REVIEW":
            attendance.status = "INCOMPLETE"
    elif absent_below and attendance.net_work_minutes < absent_below:
        # Batch 44: too little work to count as a half day.
        attendance.status = "ABSENT"
    elif (
        attendance.net_work_minutes < attendance_settings.half_day_threshold_minutes
        or attendance.late_minutes >= attendance_settings.late_half_day_threshold_minutes
        or attendance.early_departure_minutes
        >= attendance_settings.early_departure_half_day_threshold_minutes
    ):
        attendance.status = "HALF_DAY"
    else:
        attendance.status = "PRESENT"

    attendance.save()
    return attendance


# =========================================================
# PROCESS CHECK-IN / CHECK-OUT
# =========================================================



def get_attendance_work_date(employee, organization, now):
    """
    Attribute an after-midnight check-in to yesterday when
    yesterday's assigned overnight shift is still in progress.
    """
    current_date = timezone.localtime(now).date()
    previous_date = current_date - timedelta(days=1)

    attendance_settings = get_attendance_settings(organization)

    previous_shift = get_employee_shift(
        employee,
        organization,
        previous_date,
    )

    if not previous_shift or not previous_shift.crosses_midnight:
        return current_date

    scheduled_start, scheduled_end = get_shift_datetimes(
        previous_shift,
        previous_date,
        attendance_settings,
    )

    if not (scheduled_start <= now < scheduled_end):
        return current_date

    previous_attendance = AttendanceRecord.objects.filter(
        organization=organization,
        employee=employee,
        work_date=previous_date,
    ).first()

    # Do not create a second attendance record for the same shift date.
    if previous_attendance and previous_attendance.check_in:
        return current_date

    return previous_date



@transaction.atomic
def process_attendance_punch(
    employee,
    organization,
    latitude=None,
    longitude=None,
    gps_accuracy_meters=None,
    selfie_file=None,
    recorded_by=None,
    expected_punch_type=None,
    extra_details=None,
):
    """
    expected_punch_type: kiosk buttons ("CHECK_IN" / "CHECK_OUT"); when the
    automatic punch type differs, nothing is saved and a clear error is raised.
    extra_details: merged into the punch's verification_details (e.g. kiosk
    source / device). Both default to None = the normal mobile punch.
    """
    now = timezone.now()
    current_date = timezone.localdate(now)

    attendance_settings = get_attendance_settings(organization)

    # Batch 59: punching switched off (attendance marked by HR / managers).
    if getattr(attendance_settings, "attendance_mode", "PUNCH") == "MANUAL":
        raise ValueError("Punching is switched off for your company. Your attendance is marked by HR.")

    face_result = {"verified": False, "similarity": None, "threshold": None}
    if attendance_settings.photo_required and not selfie_file:
        raise ValueError("A selfie is required for face verification.")

    # Batch 59: photo_required = verify the face. When it is off, a photo the app sends is only kept for the
    # record (no face check, never refused).
    if selfie_file and attendance_settings.photo_required:
        try:
            face_result = verify_employee_face(
                employee=employee,
                selfie_file=selfie_file,
            )
        except FaceVerificationError as exc:
            raise ValueError(str(exc)) from exc

        if not face_result["verified"]:
            raise ValueError(
                "Face does not match your registered profile photo."
            )

    location_result = verify_office_location(
        organization=organization,
        latitude=latitude,
        longitude=longitude,
        gps_accuracy_meters=gps_accuracy_meters,
        attendance_settings=attendance_settings,
        employee=employee,
    )

    if not location_result["verified"]:
        raise ValueError(location_result["message"])

    # Find the latest unfinished attendance, including overdue sessions.
    open_attendance = (
        AttendanceRecord.objects.select_for_update()
        .filter(
            organization=organization,
            employee=employee,
            check_in__isnull=False,
            check_out__isnull=True,
            status="INCOMPLETE",
        )
        .order_by("-check_in")
        .first()
    )

    attendance = None
    punch_type = "CHECK_IN"

    if open_attendance:
        deadline = (
            open_attendance.scheduled_end + checkout_window(open_attendance.organization)      # batch 67
            if open_attendance.scheduled_end
            else open_attendance.check_in + timedelta(hours=18)
        )

        is_same_work_date = open_attendance.work_date == current_date
        is_overnight_checkout_window = bool(
            open_attendance.shift
            and open_attendance.shift.crosses_midnight
            and now <= deadline
        )

        # Same-day punches may check out after shift end. An overnight shift may
        # also check out on the next calendar day, up to the check-out window (batch 67: setting, default 4 h)
        # after its scheduled end. A regular previous-day record never consumes today's punch.
        if now <= deadline and (is_same_work_date or is_overnight_checkout_window):
            attendance = open_attendance
            punch_type = "CHECK_OUT"

        else:
            # A same-date second punch cannot create a second attendance row.
            # Raise before changing anything so the atomic transaction is clean.
            if open_attendance.work_date == current_date:
                raise ValueError(
                    "Your attendance is still open for today. Use the correction "
                    "API if you forgot to check out."
                )

            # Previous work date: flag it for correction, then allow today's check-in.
            # Never fabricate a checkout time or keep accumulating overtime.
            open_attendance.status = "PENDING_REVIEW"
            open_attendance.net_work_minutes = 0
            open_attendance.overtime_minutes = 0
            open_attendance.updated_by = recorded_by
            open_attendance.save(
                update_fields=[
                    "status", "net_work_minutes", "overtime_minutes",
                    "updated_by", "updated_at",
                ]
            )

    if expected_punch_type and expected_punch_type != punch_type:
        if expected_punch_type == "CHECK_OUT":
            raise ValueError("No open check-in to check out from. Check in first.")
        raise ValueError("Already checked in. Use check-out.")

    was_marked_absent = False                                     # batch 63
    # If there is no active checkout, determine the correct shift date.
    if punch_type == "CHECK_IN":
        work_date = get_attendance_work_date(
            employee,
            organization,
            now,
        )

        attendance = get_or_create_attendance(
            employee,
            organization,
            work_date,
        )

        if attendance.check_in:
            raise ValueError(
                "Attendance already exists for this work date. "
                "Use the attendance correction request if it is incorrect."
            )
        # Batch 63: a day marked absent (register / bulk / auto) and the person turns up: the punch wins.
        was_marked_absent = attendance.pk is not None and attendance.status == "ABSENT"

        if attendance.scheduled_end and now >= attendance.scheduled_end:
            raise ValueError(
                "This shift has already ended. Contact your manager "
                "if you need an attendance correction."
            )

    elif attendance.check_out:
        raise ValueError("You have already checked out.")

    # Upload the selfie only after verification and timing checks.
    selfie_path = (
        upload_to_s3(file=selfie_file, folder="attendance/selfies")
        if selfie_file
        else None
    )

    punch = AttendancePunch(
        attendance=attendance,
        punch_type=punch_type,
        punched_at=now,
        latitude=latitude,
        longitude=longitude,
        gps_accuracy_meters=gps_accuracy_meters,
        office_distance_meters=location_result["distance_meters"],
        location_verified=location_result["verified"],
        face_verified=bool(face_result["verified"]),
        face_similarity=face_result["similarity"],
        verification_status="VERIFIED",
        verification_details={
            "location_message": location_result["message"],
            "branch": location_result.get("branch"),
            "allowed_radius_meters": location_result.get("allowed_radius_meters"),
            "location_exempt": bool(location_result.get("location_exempt")),
            "photo_provided": bool(selfie_file),
            "face_verification": (
                "Verified" if face_result["verified"]
                else "Not checked (photo check off, photo kept for the record)" if selfie_file
                else "Skipped"
            ),
            "face_model": "OpenCV SFace" if face_result["verified"] else None,
            "face_similarity": face_result["similarity"],
            "face_threshold": face_result["threshold"],
            **(extra_details or {}),
        },
        recorded_by=recorded_by,
        is_manual=False,
    )

    if selfie_path:
        punch.selfie.name = selfie_path
    punch.save()

    marked_absent = punch_type == "CHECK_IN" and was_marked_absent
    if punch_type == "CHECK_IN":
        attendance.check_in = now
        attendance.created_by = recorded_by
        if marked_absent:                                         # batch 63
            old_source = attendance.entry_source
            attendance.entry_source = "PUNCH"
            attendance.manual_note = (f"Marked absent ({old_source.lower()}), then punched in at "
                                      f"{timezone.localtime(now):%H:%M}.")[:255]
    else:
        attendance.check_out = now

    attendance.updated_by = recorded_by
    attendance.save()

    calculate_attendance(attendance)
    if marked_absent:
        _tell_absent_then_punched(employee, organization, attendance, now)

    return attendance, punch


def _tell_absent_then_punched(employee, organization, attendance, when):
    """Batch 63: HR (attendance.correct holders + owner) and the reporting manager hear about it."""
    try:
        from app.approvals.engine import _users_with_code
        from app.communications.notification_service import notify
        users = {u.id: u for u in _users_with_code(organization, "attendance.correct")}
        mgr = employee.reports_to if employee.reports_to_id else None
        if mgr is not None and mgr.is_active and mgr.user_id:
            users[mgr.user_id] = mgr.user
        users.pop(employee.user_id, None)
        if not users:
            return
        name = f"{employee.first_name} {employee.last_name or ''}".strip()
        transaction.on_commit(lambda: notify(
            users=list(users.values()), event_code="ATTENDANCE_ABSENT_THEN_PUNCHED",
            title="Marked absent, then punched in",
            body=f"{name} ({employee.employee_code}) was marked absent on {attendance.work_date:%d %b} and punched "
                 f"in at {timezone.localtime(when):%H:%M}. The day now follows the punches.",
            reference_type="attendance", reference_id=attendance.id))
    except Exception:                                          # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("Absent-then-punch notice failed")


# =========================================================
# ATTENDANCE CORRECTION
# =========================================================

@transaction.atomic
def create_attendance_correction(
    attendance,
    field_name,
    new_value,
    reason,
    requested_by,
    punch=None,
):
    allowed_fields = {
        "CHECK_IN",
        "CHECK_OUT",
        "STATUS",
    }

    if field_name not in allowed_fields:
        raise ValueError("Invalid attendance correction field.")

    if punch and punch.attendance_id != attendance.id:
        raise ValueError(
            "The selected punch does not belong to this attendance record."
        )

    field_mapping = {
        "CHECK_IN": "check_in",
        "CHECK_OUT": "check_out",
        "STATUS": "status",
    }

    model_field = field_mapping[field_name]
    old_value = getattr(attendance, model_field)

    if isinstance(old_value, datetime):
        old_value = old_value.isoformat()

    correction = AttendanceCorrection.objects.create(
        attendance=attendance,
        punch=punch,
        field_name=field_name,
        old_value=old_value,
        new_value=new_value,
        reason=reason,
        requested_by=requested_by,
        status="PENDING",
    )

    return correction



def get_missed_day_sibling(correction):
    """
    Batch 14: a missed-day request is two PENDING corrections (CHECK_IN +
    CHECK_OUT) on a record that has no check-in and no check-out yet. They
    are reviewed together. Returns the other one, or None.
    """
    if correction.field_name not in ("CHECK_IN", "CHECK_OUT") or correction.status != "PENDING":
        return None
    attendance = correction.attendance
    if attendance.check_in or attendance.check_out:
        return None
    other = "CHECK_OUT" if correction.field_name == "CHECK_IN" else "CHECK_IN"
    return (
        AttendanceCorrection.objects.filter(
            attendance=attendance, field_name=other, status="PENDING",
            requested_by_id=correction.requested_by_id,
        ).exclude(pk=correction.pk).order_by("-id").first()
    )


@transaction.atomic
def review_attendance_correction(
    correction,
    reviewed_by,
    approve,
    review_note="",
):
    """
    Review one correction. For a missed-day request (batch 14) the paired
    check-in / check-out correction is reviewed with it: approved together
    (check-in applied first) or rejected together; a rejected missed day
    with no punches becomes ABSENT.
    """
    sibling = get_missed_day_sibling(correction)
    if sibling is None:
        return _review_single_correction(correction, reviewed_by, approve, review_note)

    first, second = (correction, sibling) if correction.field_name == "CHECK_IN" else (sibling, correction)
    _review_single_correction(first, reviewed_by, approve, review_note)
    second.attendance.refresh_from_db()
    _review_single_correction(second, reviewed_by, approve, review_note)

    attendance = correction.attendance
    attendance.refresh_from_db()
    if not approve and not attendance.check_in and not attendance.check_out \
            and attendance.status in ("INCOMPLETE", "PENDING_REVIEW"):
        attendance.status = "ABSENT"
        attendance.updated_by = reviewed_by
        attendance.save(update_fields=["status", "updated_by", "updated_at"])

    correction.refresh_from_db()
    correction.paired_correction_id = sibling.id
    return correction


def _review_single_correction(
    correction,
    reviewed_by,
    approve,
    review_note="",
):
    if correction.status != "PENDING":
        raise ValueError("This correction has already been reviewed.")

    correction.reviewed_by = reviewed_by
    correction.reviewed_at = timezone.now()
    correction.review_note = review_note

    if not approve:
        correction.status = "REJECTED"
        correction.save()
        return correction

    attendance = correction.attendance

    field_mapping = {
        "CHECK_IN": "check_in",
        "CHECK_OUT": "check_out",
        "STATUS": "status",
    }

    field_name = correction.field_name

    if field_name not in field_mapping:
        raise ValueError("Invalid correction field.")

    model_field = field_mapping[field_name]
    value = correction.new_value

    if field_name in {"CHECK_IN", "CHECK_OUT"}:
        try:
            value = datetime.fromisoformat(str(value))
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "The corrected time must be a valid ISO 8601 datetime."
            ) from exc

        if timezone.is_naive(value):
            value = timezone.make_aware(
                value,
                timezone.get_current_timezone(),
            )

        # Validate against the other attendance timestamp.
        if field_name == "CHECK_OUT":
            effective_check_in = attendance.check_in

            if effective_check_in and value < effective_check_in:
                raise ValueError(
                    "Check-out cannot be earlier than check-in."
                )

        elif field_name == "CHECK_IN":
            effective_check_out = attendance.check_out

            if effective_check_out and value > effective_check_out:
                raise ValueError(
                    "Check-in cannot be later than check-out."
                )

    elif field_name == "STATUS":
        valid_statuses = {
            choice[0] for choice in AttendanceRecord.STATUS_CHOICES
        }

        if value not in valid_statuses:
            raise ValueError("Invalid attendance status.")

    setattr(attendance, model_field, value)
    attendance.updated_by = reviewed_by

    # If check-in is corrected while a pending-review record still has no
    # checkout, return it to INCOMPLETE so its attendance facts are recalculated.
    if (
        field_name == "CHECK_IN"
        and attendance.check_out is None
        and attendance.status == "PENDING_REVIEW"
    ):
        attendance.status = "INCOMPLETE"

    attendance.save()

    # Recalculate after a time correction, including an overdue session.
    if field_name in {"CHECK_IN", "CHECK_OUT"}:
        calculate_attendance(attendance)

    correction.status = "APPLIED"
    correction.save()

    return correction


# =========================================================
# MARK ABSENT
# Call from a scheduled task after the shift's start/grace period.
# =========================================================

@transaction.atomic
def mark_employee_absent(employee, organization, work_date):
    attendance = get_or_create_attendance(
        employee,
        organization,
        work_date,
    )

    if attendance.check_in:
        return attendance

    if attendance.status in {"ON_LEAVE", "WEEKLY_OFF", "HOLIDAY"}:
        return attendance

    attendance.status = "ABSENT"
    attendance.save(
        update_fields=[
            "status",
            "updated_at",
        ]
    )

    return attendance



# =========================================================
# SHIFT ASSIGNMENT HELPERS
# =========================================================

def validate_shift_assignment_range(
    organization,
    employee,
    shift,
    effective_from,
    effective_to,
    exclude_assignment_id=None,
):
    """Reject overlapping assignments for the same employee."""

    if employee.organization_id != organization.id:
        raise ValueError(
            f"Employee {employee.id} does not belong to this organization."
        )

    if not employee.is_active or employee.employment_status != "ACTIVE":
        raise ValueError(
            f"Employee {employee.id} is not active."
        )

    if shift.organization_id != organization.id:
        raise ValueError(
            f"Shift {shift.id} does not belong to this organization."
        )

    if not shift.is_active:
        raise ValueError(f"Shift '{shift.name}' is inactive.")

    if effective_to and effective_to < effective_from:
        raise ValueError("End date cannot be before start date.")

    conflicts = EmployeeShiftAssignment.objects.filter(
        organization=organization,
        employee=employee,
        effective_from__lte=effective_to or date.max,
    ).filter(
        Q(effective_to__isnull=True)
        | Q(effective_to__gte=effective_from)
    )

    if exclude_assignment_id is not None:
        conflicts = conflicts.exclude(pk=exclude_assignment_id)

    conflict = conflicts.select_related("shift").first()

    if conflict:
        raise ValueError(
            f"Employee {employee.id} already has shift "
            f"'{conflict.shift.name}' assigned from "
            f"{conflict.effective_from} to "
            f"{conflict.effective_to or 'open-ended'}."
        )


def validate_common_weekly_offs(
    organization,
    shifts,
    date_from,
    date_to,
):
    """
    Rotation shifts must have the same weekly-off behavior
    throughout the requested date range.
    Organization-wide holidays apply equally to all shifts.
    """

    from app.calendar_app.services import get_calendar_day

    if len(shifts) <= 1:
        return

    current_date = date_from

    while current_date <= date_to:
        day_results = [
            get_calendar_day(
                organization=organization,
                target_date=current_date,
                shift=shift,
            )
            for shift in shifts
        ]

        # Holidays are organization-wide, so they do not create
        # a difference between the shifts' weekly-off schedules.
        if all(
            result["day_type"] == "HOLIDAY"
            for result in day_results
        ):
            current_date += timedelta(days=1)
            continue

        weekly_off_statuses = [
            result["day_type"] == "WEEKLY_OFF"
            for result in day_results
        ]

        if len(set(weekly_off_statuses)) > 1:
            raise ValueError(
                "Rotation shifts must share the same weekly-off "
                f"schedule. The schedules differ on {current_date}."
            )

        current_date += timedelta(days=1)


# =========================================================
# BULK ASSIGN ONE SHIFT TO MULTIPLE EMPLOYEES
# =========================================================

@transaction.atomic
def bulk_assign_shift(
    organization,
    employee_ids,
    shift_id,
    effective_from,
    effective_to=None,
    assigned_by=None,
):
    employees = list(
        Employee.objects.select_for_update().filter(
            id__in=employee_ids,
            organization=organization,
        ).order_by("id")
    )

    if len(employees) != len(set(employee_ids)):
        raise ValueError(
            "One or more employees do not belong to this organization "
            "or do not exist."
        )

    shift = Shift.objects.filter(
        id=shift_id,
        organization=organization,
        is_active=True,
    ).first()

    if not shift:
        raise ValueError("Active shift not found in this organization.")

    # Validate everyone before creating any assignment.
    for employee in employees:
        validate_shift_assignment_range(
            organization=organization,
            employee=employee,
            shift=shift,
            effective_from=effective_from,
            effective_to=effective_to,
        )

    assignments = [
        EmployeeShiftAssignment(
            organization=organization,
            employee=employee,
            shift=shift,
            effective_from=effective_from,
            effective_to=effective_to,
            assigned_by=assigned_by,
        )
        for employee in employees
    ]

    return EmployeeShiftAssignment.objects.bulk_create(assignments)


# =========================================================
# BULK ASSIGN A ROTATING SHIFT PATTERN
# =========================================================

@transaction.atomic
def bulk_assign_shift_pattern(
    organization,
    employee_ids,
    start_date,
    pattern,
    repetitions=1,
    assigned_by=None,
    auto_close_prior=False,
):
    """
    Example pattern:
    [
        {"shift_id": 1, "duration_days": 7},
        {"shift_id": 2, "duration_days": 7},
    ]

    Each duration is inclusive. A 7-day block occupies seven
    calendar dates, and the next block starts the following day.
    """

    if not employee_ids:
        raise ValueError("Select at least one employee.")

    if not pattern:
        raise ValueError("Provide at least one shift pattern block.")

    if repetitions < 1:
        raise ValueError("Repetitions must be at least 1.")

    # CHANGED: reject duplicate employee IDs up front.
    if len(employee_ids) != len(set(employee_ids)):
        raise ValueError("employee_ids contains duplicate IDs.")

    # Validate pattern and collect its shifts.
    shift_ids = []
    total_days = 0

    for block in pattern:
        shift_id = block.get("shift_id")
        duration_days = block.get("duration_days")

        if not shift_id:
            raise ValueError("Every pattern block needs a shift_id.")

        # CHANGED: reject booleans (JSON true/false) as durations.
        if (
            isinstance(duration_days, bool)
            or not isinstance(duration_days, int)
            or duration_days < 1
        ):
            raise ValueError(
                "duration_days must be a positive integer."
            )

        shift_ids.append(shift_id)
        total_days += duration_days

    shifts = {
        shift.id: shift
        for shift in Shift.objects.filter(
            organization=organization,
            id__in=set(shift_ids),
            is_active=True,
        )
    }

    if len(shifts) != len(set(shift_ids)):
        raise ValueError(
            "One or more shifts are missing, inactive, or belong "
            "to another organization."
        )

    # CHANGED: added select_for_update() to lock employee rows
    employees = list(
        Employee.objects.select_for_update().filter(
            id__in=employee_ids,
            organization=organization,
        ).order_by("id")
    )

    if len(employees) != len(set(employee_ids)):
        raise ValueError(
            "One or more employees do not belong to this organization "
            "or do not exist."
        )

    # Generate all date blocks first. No database writes yet.
    blocks = []
    current_date = start_date

    for _ in range(repetitions):
        for item in pattern:
            block_start = current_date
            block_end = (
                block_start
                + timedelta(days=item["duration_days"] - 1)
            )

            blocks.append({
                "shift": shifts[item["shift_id"]],
                "effective_from": block_start,
                "effective_to": block_end,
            })

            current_date = block_end + timedelta(days=1)

    final_date = blocks[-1]["effective_to"]

    # Validate weekly-off behavior before creating assignments.
    validate_common_weekly_offs(
        organization=organization,
        shifts=list(shifts.values()),
        date_from=start_date,
        date_to=final_date,
    )

    # CHANGED: validate every employee fully BEFORE modifying any prior
    # assignment. prior assignments are locked and cached here, then closed
    # only after all checks pass.
    prior_assignments_by_employee = {}
    for employee in employees:
        prior_open_assignments = list(
            EmployeeShiftAssignment.objects.select_for_update().filter(
                organization=organization,
                employee=employee,
                effective_from__lt=start_date,
                effective_to__isnull=True,
            ).select_related("shift")
        )

        prior_assignments_by_employee[employee.id] = (
            prior_open_assignments
        )

        if prior_open_assignments and not auto_close_prior:
            raise ValueError(
                f"Employee {employee.id} has an existing "
                "open-ended shift assignment. Set auto_close_prior "
                "to true to close it before the new pattern."
            )

        # Validate that prior assignments can safely be closed.
        for prior in prior_open_assignments:
            has_conflicting_attendance = (
                AttendanceRecord.objects.filter(
                    organization=organization,
                    employee=employee,
                    shift=prior.shift,
                    work_date__gte=start_date,
                ).exists()
            )

            if has_conflicting_attendance:
                raise ValueError(
                    f"Cannot close the previous assignment for "
                    f"employee {employee.id}: attendance records "
                    f"already exist on or after {start_date} for "
                    f"shift '{prior.shift.name}'."
                )

        # Reject any other assignment overlapping the requested period.
        overlapping = EmployeeShiftAssignment.objects.filter(
            organization=organization,
            employee=employee,
            effective_from__lte=final_date,
        ).filter(
            Q(effective_to__isnull=True)
            | Q(effective_to__gte=start_date)
        )

        # CHANGED: exclude the open-ended assignments we intend to close
        # (auto_close_prior) so genuine conflicts are still detected.
        prior_ids = [assignment.id for assignment in prior_open_assignments]
        if prior_ids:
            overlapping = overlapping.exclude(id__in=prior_ids)

        conflict = overlapping.select_related("shift").first()

        if conflict:
            raise ValueError(
                f"Employee {employee.id} already has an assignment "
                f"for shift '{conflict.shift.name}' overlapping "
                f"{start_date} to {final_date}."
            )

    # CHANGED: all validations passed — now safely close prior open-ended
    # assignments that were validated above.
    for employee in employees:
        for prior in prior_assignments_by_employee[employee.id]:
            prior.effective_to = start_date - timedelta(days=1)
            prior.save(update_fields=["effective_to", "updated_at"])

    # All checks passed. Create every block for every employee.
    assignments = []

    for employee in employees:
        for block in blocks:
            assignments.append(
                EmployeeShiftAssignment(
                    organization=organization,
                    employee=employee,
                    shift=block["shift"],
                    effective_from=block["effective_from"],
                    effective_to=block["effective_to"],
                    assigned_by=assigned_by,
                )
            )

    return EmployeeShiftAssignment.objects.bulk_create(assignments)


# =========================================================
# BULK MARK ABSENT
# Creates ABSENT AttendanceRecord rows for every eligible employee
# who has no record on a working day in the given range.
# =========================================================

@transaction.atomic
def bulk_mark_absent(
    organization,
    from_date,
    to_date,
    employee_ids=None,
    marked_by=None,
):
    """
    Create ABSENT records for every eligible employee who has no
    AttendanceRecord on a working day in [from_date, to_date].

    Rules (batch 20: same as the auto-absent task, see apply_auto_absent):
      - Only runs when AttendanceSettings.auto_mark_absent is True.
      - Only active employees with employment_status in
        (ACTIVE, ON_LEAVE) belonging to `organization`.
      - Skips non-working days (HOLIDAY / WEEKLY_OFF / NO_SHIFT_ASSIGNED)
        and days before the joining date.
      - Never overwrites attendance, leave or a pending request. An empty
        INCOMPLETE record (no punch, nothing pending, e.g. cancelled leave)
        counts as missing and becomes ABSENT.
      - An ABSENT with no punch on a day that is now a holiday / weekly off
        is removed (counted in skipped_non_working).
      - Date range capped at MAX_DAYS (safety net).
    """
    from app.calendar_app.services import get_calendar_day
    from app.employees.models import Employee

    MAX_DAYS = 62  # safety net — change to your required number

    if from_date > to_date:
        raise ValueError("from_date cannot be after to_date.")

    # Batch 4: today is still running (late check-ins, auto-absent task).
    if to_date >= timezone.localdate():
        raise ValueError("to_date must be yesterday or earlier.")

    if (to_date - from_date).days > MAX_DAYS:
        raise ValueError(
            f"Date range cannot exceed {MAX_DAYS} days."
        )

    attendance_settings = get_attendance_settings(organization)

    if not attendance_settings.auto_mark_absent:
        raise ValueError(
            "Auto-mark-absent is disabled for this organization."
        )

    employees_qs = Employee.objects.filter(
        organization=organization,
        is_active=True,
        employment_status__in=AUTO_ABSENT_EMPLOYMENT_STATUSES,
    ).order_by("id")

    if employee_ids:
        employees_qs = employees_qs.filter(id__in=employee_ids)
        employees = list(employees_qs)
        matched_ids = {e.id for e in employees}
        missing_ids = sorted(set(employee_ids) - matched_ids)
        if missing_ids:
            raise ValueError(
                f"These employee IDs are not active or do not belong to "
                f"this organization: {missing_ids}."
            )
    else:
        employees = list(employees_qs)

    if not employees:
        return {
            "created_count": 0,
            "skipped_existing": 0,
            "skipped_non_working": 0,
            "employees_processed": 0,
            "from_date": str(from_date),
            "to_date": str(to_date),
        }

    # Batch 20: same rule as the auto-absent task (apply_auto_absent):
    # empty records (e.g. cancelled leave) count as missing, pending
    # requests and joining date respected, stale ABSENT on a holiday /
    # weekly off is cleared.
    records = {
        (r.employee_id, r.work_date): r
        for r in AttendanceRecord.objects.filter(
            organization=organization,
            employee_id__in=[e.id for e in employees],
            work_date__range=(from_date, to_date),
        )
    }

    created_count = 0
    skipped_existing = 0
    skipped_non_working = 0

    current_date = from_date
    while current_date <= to_date:
        for employee in employees:
            record = records.get((employee.id, current_date))
            if record is not None and record.status not in ("INCOMPLETE", "ABSENT"):
                skipped_existing += 1
                continue
            outcome = apply_auto_absent(
                organization, employee, current_date, attendance_settings,
                record=record, marked_by=marked_by, use_cutoff=False,
            )
            if outcome == "ABSENT":
                created_count += 1
            elif outcome in ("NON_WORKING", "CLEARED"):
                skipped_non_working += 1
            else:
                skipped_existing += 1

        current_date += timedelta(days=1)

    return {
        "created_count": created_count,
        "skipped_existing": skipped_existing,
        "skipped_non_working": skipped_non_working,
        "employees_processed": len(employees),
        "from_date": str(from_date),
        "to_date": str(to_date),
    }


# =========================================================
# BATCH 14 — MISSED DAY REQUEST / WITHDRAW A CORRECTION
# =========================================================

def _parse_aware(value, field):
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field} must be an ISO 8601 datetime, e.g. 2026-11-20T09:30:00.") from exc
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


@transaction.atomic
def create_missed_day_request(employee, organization, work_date, check_in, check_out, reason, requested_by):
    """
    For a day with no punches: creates (or reuses) the attendance record and
    two PENDING corrections, CHECK_IN and CHECK_OUT. Reviewed together.
    Returns (attendance, [check_in_correction, check_out_correction]).
    """
    if not reason or not str(reason).strip():
        raise ValueError("reason is required.")
    today = timezone.localdate()
    if work_date > today:
        raise ValueError("work_date cannot be in the future.")
    joining = getattr(employee, "joining_date", None)
    if joining and work_date < joining:
        raise ValueError("work_date is before the employee's joining date.")

    check_in = _parse_aware(check_in, "check_in")
    check_out = _parse_aware(check_out, "check_out")
    if timezone.localdate(check_in) != work_date:
        raise ValueError("check_in must be on work_date.")
    if check_out <= check_in:
        raise ValueError("check_out must be after check_in.")
    if timezone.localdate(check_out) > work_date + timedelta(days=1):
        raise ValueError("check_out can be at most the next day (overnight shift).")
    if check_out > timezone.now():
        raise ValueError("check_out cannot be in the future.")

    existing = (
        AttendanceRecord.objects.select_for_update()
        .filter(organization=organization, employee=employee, work_date=work_date).first()
    )
    if existing and (existing.check_in or existing.check_out):
        raise ValueError(
            "Attendance already has a check-in or check-out for this day. "
            "Use corrections/create/ to change it."
        )
    if existing and existing.corrections.filter(status="PENDING").exists():
        raise ValueError("A correction request for this day is already pending.")

    attendance = existing or get_or_create_attendance(employee, organization, work_date)
    corrections = [
        AttendanceCorrection.objects.create(
            attendance=attendance, field_name=field, old_value=None, new_value=value.isoformat(),
            reason=str(reason).strip(), requested_by=requested_by, status="PENDING",
        )
        for field, value in (("CHECK_IN", check_in), ("CHECK_OUT", check_out))
    ]
    return attendance, corrections


@transaction.atomic
def withdraw_attendance_correction(correction):
    """
    Delete a PENDING correction (and its missed-day pair). A record that was
    created only for the missed-day request (no punches, still INCOMPLETE,
    nothing else attached) is removed too. Returns the ids removed.
    """
    if correction.status != "PENDING":
        raise ValueError("Only pending corrections can be withdrawn.")
    attendance = correction.attendance
    sibling = get_missed_day_sibling(correction)
    removed = [correction.id] + ([sibling.id] if sibling else [])
    AttendanceCorrection.objects.filter(id__in=removed).delete()

    record_removed = False
    if (
        sibling is not None
        and not attendance.check_in and not attendance.check_out
        and attendance.status == "INCOMPLETE"
        and not attendance.corrections.exists()
        and not attendance.punches.exists()
    ):
        attendance.delete()
        record_removed = True
    return removed, record_removed


# =========================================================
# BATCH 20 — ONE ABSENT RULE FOR THE TASK AND THE BULK API
# =========================================================

AUTO_ABSENT_EMPLOYMENT_STATUSES = ("ACTIVE", "ON_LEAVE")


def is_empty_attendance(record):
    """
    True for a record that holds nothing: no check-in / check-out, status
    INCOMPLETE, no punches and no pending correction (e.g. the days of a
    cancelled leave). Such a day is treated like a day without a record.
    """
    if record is None:
        return True
    if record.check_in or record.check_out or record.status != "INCOMPLETE":
        return False
    if record.punches.exists():
        return False
    return not record.corrections.filter(status="PENDING").exists()


def apply_auto_absent(organization, employee, work_date, attendance_settings, record=None,
                      now=None, marked_by=None, use_cutoff=True):
    """
    Decide one employee-day for auto-absent (task) and bulk-mark-absent.
    Returns one of:
      "ABSENT"       marked absent now
      "EXISTING"     day already has attendance / leave / a pending request
      "NON_WORKING"  holiday, weekly off, no shift, or before joining
      "CLEARED"      an ABSENT with no punch on a holiday / weekly off was
                     removed (holiday or weekly off set after it was marked)
      "NOT_DUE"      today, before shift start + absent_after_minutes
    """
    from app.calendar_app.services import get_calendar_day

    now = now or timezone.now()
    if record is not None and not is_empty_attendance(record) and record.status != "ABSENT":
        return "EXISTING"

    joining = getattr(employee, "joining_date", None)
    shift = get_employee_shift(employee, organization, work_date)
    calendar_day = get_calendar_day(organization=organization, target_date=work_date, shift=shift,
                                    employee=employee)
    working = (
        shift is not None
        and bool(calendar_day.get("is_working_day"))
        and not (joining and work_date < joining)
    )

    if record is not None and record.status == "ABSENT":
        # Keep a real absent; clear it only when the day turned into a
        # holiday / weekly off afterwards and nothing else is attached.
        if (
            calendar_day.get("day_type") in ("HOLIDAY", "WEEKLY_OFF")
            and not record.check_in and not record.check_out
            and not record.punches.exists() and not record.corrections.exists()
        ):
            record.delete()
            return "CLEARED"
        return "EXISTING"

    if not working:
        return "NON_WORKING"

    if use_cutoff:
        scheduled_start, _ = get_shift_datetimes(shift, work_date, attendance_settings)
        if now < scheduled_start + timedelta(minutes=attendance_settings.absent_after_minutes):
            return "NOT_DUE"

    attendance = record or get_or_create_attendance(employee, organization, work_date)
    if not is_empty_attendance(attendance):
        return "EXISTING"
    attendance.status = "ABSENT"
    fields = ["status", "updated_at"]
    if marked_by is not None:
        if record is None:
            attendance.created_by = marked_by
            fields.append("created_by")
        attendance.updated_by = marked_by
        fields.append("updated_by")
    attendance.save(update_fields=fields)
    return "ABSENT"


# =========================================================
# BATCH 22 — ATTENDANCE REGISTER (employee x date grid)
# =========================================================

REGISTER_TOTAL_KEYS = ("PRESENT", "HALF_DAY", "ABSENT", "ON_LEAVE", "INCOMPLETE",
                       "PENDING_REVIEW", "WEEKLY_OFF", "HOLIDAY")
# Batch 64: late / overtime for the range, at the end of each row (not in the day cells) and in "summary"
REGISTER_TIME_KEYS = ("late_days", "late_minutes", "overtime_days", "overtime_minutes")


def _with_times(totals):
    from app.payroll.services.payslip import format_minutes
    return {**totals, "late_time": format_minutes(totals.get("late_minutes", 0)),
            "overtime_time": format_minutes(totals.get("overtime_minutes", 0))}


def build_attendance_register(organization, employees, from_date, to_date):
    """
    One row per employee, one cell per day that has something:
      saved record      -> its status (+ in / out, record_id, manual, leave_type,
                           day_off when worked on a holiday / weekly off)
      no record         -> HOLIDAY (org-wide) or WEEKLY_OFF (employee's shift
                           rules, same logic as calendar_app.get_calendar_day)
      nothing / before joining / no shift -> no cell
    Bulk-loaded: a fixed number of queries for any number of employees / days.
    """
    from django.db.models import Prefetch, Q

    from app.calendar_app.models import CalendarHoliday, WeeklyOffRule
    from app.leave.models import LeaveApplication

    employee_ids = [e.id for e in employees]
    days = []
    d = from_date
    while d <= to_date:
        days.append(d)
        d += timedelta(days=1)

    # Batch 29: holidays per employee (branch + approved optional holidays).
    from app.calendar_app.services import holiday_lookup
    holiday_for = holiday_lookup(organization, from_date, to_date, employees)
    records = {}
    for r in (
        AttendanceRecord.objects.filter(organization=organization, employee_id__in=employee_ids,
                                        work_date__range=(from_date, to_date))
        .prefetch_related(Prefetch("punches", queryset=AttendancePunch.objects.filter(is_manual=True),
                                   to_attr="manual_punches"))
    ):
        records[(r.employee_id, r.work_date)] = r

    assignments = {}
    for a in (
        EmployeeShiftAssignment.objects.filter(
            organization=organization, employee_id__in=employee_ids, shift__is_active=True,
            effective_from__lte=to_date,
        ).filter(Q(effective_to__isnull=True) | Q(effective_to__gte=from_date))
        .select_related("shift").order_by("-effective_from")
    ):
        assignments.setdefault(a.employee_id, []).append(a)
    # Batch 25: approved shift swaps override the assignment for their date.
    from .shift_swaps import swapped_shift_map
    swaps = swapped_shift_map(organization, employee_ids, from_date, to_date)
    shift_ids = {a.shift_id for rows in assignments.values() for a in rows} | {s.id for s in swaps.values()}
    rules = {}
    for rule in WeeklyOffRule.objects.filter(shift_id__in=shift_ids, is_active=True, effective_from__lte=to_date) \
            .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=from_date)):
        rules.setdefault(rule.shift_id, []).append(rule)

    leave_types = {}
    for app in LeaveApplication.objects.filter(
        organization=organization, employee_id__in=employee_ids, status="APPROVED",
        start_date__lte=to_date, end_date__gte=from_date,
    ).select_related("leave_type"):
        d = max(app.start_date, from_date)
        while d <= min(app.end_date, to_date):
            leave_types[(app.employee_id, d)] = app.leave_type.name
            d += timedelta(days=1)

    def shift_on(employee_id, day):
        if (employee_id, day) in swaps:
            return swaps[(employee_id, day)]
        for a in assignments.get(employee_id, ()):          # newest first, like get_employee_shift
            if a.effective_from <= day and (a.effective_to is None or a.effective_to >= day):
                return a.shift
        return None

    def is_weekly_off(shift, day):
        occurrence = ((day.day - 1) // 7) + 1
        for rule in rules.get(shift.id, ()):
            if (rule.day_of_week == day.weekday() and rule.effective_from <= day
                    and (rule.effective_to is None or rule.effective_to >= day)
                    and (rule.week_of_month is None or rule.week_of_month == occurrence)):
                return True
        return False

    def hhmm(value):
        return timezone.localtime(value).strftime("%H:%M") if value else None

    rows = []
    summary = {k: 0 for k in REGISTER_TOTAL_KEYS + REGISTER_TIME_KEYS}     # batch 64: everyone together
    for employee in employees:
        cells = {}
        totals = {k: 0 for k in REGISTER_TOTAL_KEYS + REGISTER_TIME_KEYS}
        for day in days:
            key = str(day)
            shift = shift_on(employee.id, day)
            off = None
            h = holiday_for(employee, day)
            if h is not None:
                off = "HOLIDAY"
            elif shift is not None and is_weekly_off(shift, day):
                off = "WEEKLY_OFF"
            record = records.get((employee.id, day))
            if record is not None:
                cell = {"status": record.status, "record_id": record.id,
                        "in": hhmm(record.check_in), "out": hhmm(record.check_out)}
                if record.manual_punches:
                    cell["manual"] = True
                if record.status == "ON_LEAVE":
                    cell["leave_type"] = leave_types.get((employee.id, day))
                if off:
                    cell["day_off"] = off
                cells[key] = cell
                if record.status in totals:
                    totals[record.status] += 1
                if record.late_minutes:                                  # batch 64
                    totals["late_days"] += 1
                    totals["late_minutes"] += record.late_minutes
                if record.overtime_minutes:
                    totals["overtime_days"] += 1
                    totals["overtime_minutes"] += record.overtime_minutes
                continue
            if employee.joining_date and day < employee.joining_date:
                continue
            if off == "HOLIDAY":
                cells[key] = {"status": "HOLIDAY", "holiday_name": h.name, "pay_type": h.pay_type}
                totals["HOLIDAY"] += 1
            elif off == "WEEKLY_OFF":
                cells[key] = {"status": "WEEKLY_OFF"}
                totals["WEEKLY_OFF"] += 1
        rows.append({
            "employee_id": employee.id,
            "employee_code": employee.employee_code,
            "name": " ".join(p for p in [employee.first_name, employee.last_name] if p),
            "department": employee.department_ref.name if getattr(employee, "department_ref_id", None) else None,
            "days": cells,
            "totals": _with_times(totals),
        })
        for k in summary:
            summary[k] += totals[k]

    return {
        "from_date": str(from_date),
        "to_date": str(to_date),
        "dates": [str(d) for d in days],
        "employees": rows,
        "summary": {**_with_times(summary), "employees": len(rows)},     # batch 64: footer row
        "holidays": [
            {"date": str(h.date), "name": h.name, "pay_type": h.pay_type, "is_optional": h.is_optional,
             "branch_ids": [b.id for b in h.branches.all()]}
            for h in holiday_for.holidays
        ],
    }


# =========================================================
# BATCH 23 — ATTENDANCE REGISTER EXCEL EXPORT
# =========================================================

REGISTER_CODES = {
    "PRESENT": "P", "HALF_DAY": "HD", "ABSENT": "A", "ON_LEAVE": "L",
    "WEEKLY_OFF": "WO", "HOLIDAY": "H", "INCOMPLETE": "I", "PENDING_REVIEW": "PR",
}
REGISTER_CODE_LEGEND = ("P = Present, HD = Half day, A = Absent, L = Leave, WO = Weekly off, "
                        "H = Holiday, I = Incomplete, PR = Pending review, * = manual entry, "
                        "blank = nothing recorded")


def register_to_report(register, filters=None):
    """
    Turn build_attendance_register() data into the report shape that
    common.exports.xlsx_response writes: one row per employee, one column per
    date (short codes), then the totals per status.
    """
    from datetime import date as _date

    columns = [
        {"key": "employee_code", "label": "Emp code", "type": "text"},
        {"key": "name", "label": "Name", "type": "text"},
        {"key": "department", "label": "Department", "type": "text"},
    ]
    for d in register["dates"]:
        day = _date.fromisoformat(d)
        columns.append({"key": d, "label": day.strftime("%d %a"), "type": "text"})
    for status, code in REGISTER_CODES.items():
        columns.append({"key": f"total_{code}", "label": code, "type": "number"})
    time_cols = (("late_days", "Late days"), ("late_minutes", "Late (min)"),       # batch 64
                 ("overtime_days", "OT days"), ("overtime_minutes", "OT (min)"))
    for key, label in time_cols:
        columns.append({"key": key, "label": label, "type": "number"})

    rows = []
    totals = {f"total_{code}": 0 for code in REGISTER_CODES.values()}
    totals.update({key: 0 for key, _l in time_cols})
    for emp in register["employees"]:
        row = {"employee_code": emp["employee_code"], "name": emp["name"], "department": emp["department"]}
        for d in register["dates"]:
            cell = emp["days"].get(d)
            if not cell:
                row[d] = ""
                continue
            code = REGISTER_CODES.get(cell["status"], cell["status"])
            if cell.get("manual"):
                code += "*"
            row[d] = code
        for status, code in REGISTER_CODES.items():
            value = emp["totals"].get(status, 0)
            row[f"total_{code}"] = value
            totals[f"total_{code}"] += value
        for key, _l in time_cols:
            value = emp["totals"].get(key, 0)
            row[key] = value
            totals[key] += value
        rows.append(row)

    return {
        "report": "attendance_register",
        "title": f"Attendance register {register['from_date']} to {register['to_date']}",
        "filters": {**(filters or {}), "from_date": register["from_date"], "to_date": register["to_date"],
                    "codes": REGISTER_CODE_LEGEND},
        "columns": columns,
        "rows": rows,
        "totals": totals,
    }
