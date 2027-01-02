from rest_framework import serializers
from app.approvals.engine import ApprovalBlockMixin
from datetime import date
from django.db.models import Q
from django.utils import timezone
from datetime import date
from .services import get_attendance_settings

from .models import (
    AttendanceSettings,
    Shift,
    EmployeeShiftAssignment,
    AttendanceRecord,
    AttendancePunch,
    AttendanceCorrection,
    AttendanceDevice,
    ShiftSwapRequest,
    ShiftBreak,
)


# =========================================================
# SHARED HELPERS
# =========================================================

def get_employee_full_name(employee):
    parts = [
        employee.first_name,
        employee.middle_name,
        employee.last_name,
    ]
    return " ".join(part for part in parts if part)


# =========================================================
# ATTENDANCE SETTINGS
# =========================================================

class AttendanceSettingsSerializer(serializers.ModelSerializer):
    payroll_off_day_options = serializers.SerializerMethodField()

    class Meta:
        model = AttendanceSettings
        fields = [
            "id",
            "organization",
            "photo_required",
            "location_required",
            "allowed_radius_meters",
            "max_gps_accuracy_meters",
            "face_match_threshold",
            "default_start_time",
            "default_end_time",
            "late_grace_minutes",
            "early_departure_grace_minutes",
            "half_day_threshold_minutes",
            "absent_threshold_minutes",
            "punch_reminders_enabled",
            "early_departure_half_day_threshold_minutes",
            "late_half_day_threshold_minutes",
            "overtime_minimum_minutes",
            "overtime_include_threshold",
            "checkout_window_hours",            # batch 67
            "overtime_max_minutes_per_day",     # batch 67 (0 = no limit)
            "overtime_rounding_minutes",        # batch 67: 0 / 15 / 30
            "overtime_count_early_arrival",     # batch 67
            "auto_mark_absent",
            "absent_after_minutes",
            "shift_swap_enabled",
            "shift_swap_requires_approval",
            "shift_swap_peer_scope",
            "deduct_unpaid_breaks",
            "attendance_mode",
            "device_import_merge",  # batch 63
            "kiosk_face_identify",
            "kiosk_match_scope",
            "kiosk_liveness_required",
            "kiosk_code_fallback",
            "kiosk_identify_threshold",
            "kiosk_identify_margin",
            "kiosk_undo_seconds",
            "kiosk_offline_enabled",            # batch 68
            "kiosk_offline_max_hours",          # batch 68: 1-24
            "kiosk_sync_deadline_days",         # batch 68: 1-30 (later -> review)
            "kiosk_group_enabled",              # batch 68
            "kiosk_group_max_faces",            # batch 68: 2-10
            "kiosk_session_max_faces",          # batch 68: 2-25
            "comp_off_enabled",
            "comp_off_expiry_days",
            "comp_off_request_window_days",
            "max_optional_holidays_per_year",
            "payroll_off_day_options",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        ]

    def get_payroll_off_day_options(self, obj):
        """Batch 44 (read-only): what payroll settings have on. The comp-off switch is disabled only while
        weekly_off_work_adjustment_enabled is on (extra pay may be on together with comp-off)."""
        from app.payroll.models import PayrollSettings
        ps = PayrollSettings.objects.filter(organization=obj.organization).first() if obj and obj.organization_id \
            else None
        return {"weekly_off_work_adjustment_enabled": bool(ps and ps.weekly_off_work_adjustment_enabled),
                "off_day_extra_pay_enabled": bool(ps and getattr(ps, "off_day_extra_pay_enabled", False))}

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if attrs.get("comp_off_enabled"):
            from app.payroll.models import PayrollSettings
            org = getattr(self.instance, "organization", None)
            ps = PayrollSettings.objects.filter(organization=org).first() if org else None
            if ps and ps.weekly_off_work_adjustment_enabled:
                raise serializers.ValidationError({"comp_off_enabled": [
                    "Payroll already credits weekly-off work against absences "
                    "(weekly_off_work_adjustment_enabled). Turn that off first: one day is credited one way only."]})
            # Batch 44b: comp-off and payroll extra pay may both be on (the employee chooses per day).
        # Batch 44: absent threshold below the half-day threshold (0 = off).
        absent = attrs.get("absent_threshold_minutes", getattr(self.instance, "absent_threshold_minutes", 0) or 0)
        half = attrs.get("half_day_threshold_minutes", getattr(self.instance, "half_day_threshold_minutes", 240))
        if absent and absent >= half:
            raise serializers.ValidationError({"absent_threshold_minutes": [
                f"Must be below the half-day threshold ({half} minutes), or 0 to turn it off."]})
        if absent > 1440:
            raise serializers.ValidationError({"absent_threshold_minutes": ["At most 1440 minutes."]})
        for f in ("comp_off_expiry_days", "comp_off_request_window_days"):
            if f in attrs and not (1 <= attrs[f] <= 365):
                raise serializers.ValidationError({f: ["Between 1 and 365."]})
        # Batch 68: offline / group capture need face identification (the phone matches faces itself).
        face = attrs.get("kiosk_face_identify", getattr(self.instance, "kiosk_face_identify", False))
        for f in ("kiosk_offline_enabled", "kiosk_group_enabled"):
            if attrs.get(f) and not face:
                raise serializers.ValidationError({f: ["Turn on face identification (kiosk_face_identify) first."]})
        return attrs


# =========================================================
# SHIFT
# =========================================================

class ShiftBreakSerializer(serializers.ModelSerializer):
    class Meta:
        model = ShiftBreak
        fields = ["id", "name", "break_type", "start_time", "end_time", "is_paid"]
        read_only_fields = ["id"]


class ShiftSerializer(serializers.ModelSerializer):
    # Batch 29: optional list; sent = replaces the shift's breaks, [] removes all.
    breaks = ShiftBreakSerializer(many=True, required=False)

    class Meta:
        model = Shift
        fields = [
            "breaks",
            "id",
            "organization",
            "name",
            "start_time",
            "end_time",
            "crosses_midnight",
            "late_grace_minutes",
            "early_departure_grace_minutes",
            "is_active",
            "created_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            "created_by",
            "created_at",
            "updated_at",
        ]

    def validate(self, attrs):
        start_time = attrs.get(
            "start_time",
            getattr(self.instance, "start_time", None),
        )
        end_time = attrs.get(
            "end_time",
            getattr(self.instance, "end_time", None),
        )
        crosses_midnight = attrs.get(
            "crosses_midnight",
            getattr(self.instance, "crosses_midnight", False),
        )

        if start_time and end_time:
            if start_time == end_time:
                raise serializers.ValidationError({
                    "end_time": "Start and end times cannot be identical."
                })

            if end_time < start_time and not crosses_midnight:
                raise serializers.ValidationError({
                    "crosses_midnight": (
                        "Enable this for a shift ending the next day."
                    )
                })

            if end_time > start_time and crosses_midnight:
                raise serializers.ValidationError({
                    "crosses_midnight": (
                        "Disable this for a shift ending on the same day."
                    )
                })

        breaks = attrs.get("breaks")
        if breaks is not None and start_time and end_time:
            from .services import validate_shift_breaks
            problem = validate_shift_breaks(start_time, end_time, breaks)
            if problem:
                raise serializers.ValidationError({"breaks": problem})
        elif breaks is None and self.instance is not None and ("start_time" in attrs or "end_time" in attrs):
            from .services import validate_shift_breaks
            existing = [{"name": b.name, "start_time": b.start_time, "end_time": b.end_time}
                        for b in self.instance.breaks.all()]
            problem = validate_shift_breaks(start_time, end_time, existing)
            if problem:
                raise serializers.ValidationError({
                    "breaks": "The new shift times leave a break outside the shift: " + problem
                })

        return attrs


# =========================================================
# EMPLOYEE SHIFT ASSIGNMENT
# =========================================================

    def create(self, validated_data):
        breaks = validated_data.pop("breaks", None)
        shift = super().create(validated_data)
        if breaks:
            ShiftBreak.objects.bulk_create([ShiftBreak(shift=shift, **b) for b in breaks])
        return shift

    def update(self, instance, validated_data):
        breaks = validated_data.pop("breaks", None)
        shift = super().update(instance, validated_data)
        if breaks is not None:
            shift.breaks.all().delete()
            ShiftBreak.objects.bulk_create([ShiftBreak(shift=shift, **b) for b in breaks])
        return shift


class EmployeeShiftAssignmentSerializer(serializers.ModelSerializer):

    employee_name = serializers.SerializerMethodField()
    employee_code = serializers.CharField(
        source="employee.employee_code",
        read_only=True,
    )
    shift_name = serializers.CharField(
        source="shift.name",
        read_only=True,
    )
    # Batch 29: the shift's breaks, read-only.
    shift_breaks = serializers.SerializerMethodField()

    class Meta:
        model = EmployeeShiftAssignment
        fields = [
            "shift_breaks",
            "id",
            "organization",
            "employee",
            "employee_code",
            "employee_name",
            "shift",
            "shift_name",
            "effective_from",
            "effective_to",
            "assigned_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "organization",
            "assigned_by",
            "created_at",
            "updated_at",
        ]

    def get_employee_name(self, obj):
        return get_employee_full_name(obj.employee)

    def validate(self, attrs):
        employee = attrs.get(
            "employee",
            getattr(self.instance, "employee", None),
        )
        shift = attrs.get(
            "shift",
            getattr(self.instance, "shift", None),
        )
        effective_from = attrs.get(
            "effective_from",
            getattr(self.instance, "effective_from", None),
        )
        effective_to = attrs.get(
            "effective_to",
            getattr(self.instance, "effective_to", None),
        )

        organization = self.context.get("organization")

        if organization is None and self.instance:
            organization = self.instance.organization

        if organization is None:
            raise serializers.ValidationError(
                "Organization context is required."
            )

        # Validate employee and shift status.
        if employee:
            if employee.organization_id != organization.id:
                raise serializers.ValidationError({
                    "employee": "Employee does not belong to this organization."
                })

            if not employee.is_active or employee.employment_status != "ACTIVE":
                raise serializers.ValidationError({
                    "employee": "Only active employees can be assigned shifts."
                })

        if shift:
            if shift.organization_id != organization.id:
                raise serializers.ValidationError({
                    "shift": "Shift does not belong to this organization."
                })

            if not shift.is_active:
                raise serializers.ValidationError({
                    "shift": "Cannot assign an inactive shift."
                })

        if effective_from and effective_to and effective_to < effective_from:
            raise serializers.ValidationError({
                "effective_to": "End date cannot be before start date."
            })

        # Prevent overlapping assignments for the same employee.
        if employee and effective_from:
            overlapping = EmployeeShiftAssignment.objects.filter(
                organization=organization,
                employee=employee,
                effective_from__lte=effective_to or date.max,
            ).filter(
                Q(effective_to__isnull=True)
                | Q(effective_to__gte=effective_from)
            )

            # Important: only exclude an existing row when updating.
            # Do not use exclude(pk=None) on create.
            if self.instance:
                overlapping = overlapping.exclude(pk=self.instance.pk)

            conflict = overlapping.select_related("shift").first()

            if conflict:
                raise serializers.ValidationError({
                    "employee": (
                        f"Employee already has a shift assignment for "
                        f"'{conflict.shift.name}' from "
                        f"{conflict.effective_from} to "
                        f"{conflict.effective_to or 'open-ended'}. "
                        "Assignment date ranges cannot overlap."
                    )
                })

        return attrs


# =========================================================
# ATTENDANCE PUNCH
# =========================================================

    def get_shift_breaks(self, obj):
        return ShiftBreakSerializer(obj.shift.breaks.all(), many=True).data if obj.shift_id else []


class AttendancePunchSerializer(serializers.ModelSerializer):

    class Meta:
        model = AttendancePunch
        fields = [
            "id",
            "attendance",
            "punch_type",
            "punched_at",
            "latitude",
            "longitude",
            "gps_accuracy_meters",
            "office_distance_meters",
            "location_verified",
            "selfie",
            "face_similarity",
            "face_verified",
            "verification_status",
            "verification_details",
            "recorded_by",
            "is_manual",
            "created_at",
        ]
        read_only_fields = fields


# =========================================================
# EMPLOYEE CHECK-IN / CHECK-OUT REQUEST
# =========================================================


class AttendancePunchRequestSerializer(serializers.Serializer):

    latitude = serializers.DecimalField(
        max_digits=10,
        decimal_places=7,
        required=False,
        allow_null=True,
    )

    longitude = serializers.DecimalField(
        max_digits=10,
        decimal_places=7,
        required=False,
        allow_null=True,
    )

    gps_accuracy_meters = serializers.FloatField(
        required=False,
        allow_null=True,
        min_value=0,
    )

    selfie = serializers.ImageField(
        required=False,
        allow_null=True,
    )

    def validate(self, attrs):

        organization = self.context.get("organization")

        attendance_settings = (
            AttendanceSettings.objects.filter(
                organization=organization
            ).first()
            if organization
            else None
        )

        # Default to requiring location if settings do not exist.
        location_required = (
            attendance_settings.location_required
            if attendance_settings
            else True
        )

        latitude = attrs.get("latitude")
        longitude = attrs.get("longitude")

        if location_required:
            if latitude is None or longitude is None:
                raise serializers.ValidationError({
                    "location": (
                        "Both latitude and longitude are required "
                        "because location verification is enabled."
                    )
                })

        # Validate any coordinates that were supplied.
        if latitude is not None and not -90 <= latitude <= 90:
            raise serializers.ValidationError({
                "latitude": "Latitude must be between -90 and 90."
            })

        if longitude is not None and not -180 <= longitude <= 180:
            raise serializers.ValidationError({
                "longitude": "Longitude must be between -180 and 180."
            })

        return attrs


# =========================================================
# ATTENDANCE RECORD
# =========================================================

class AttendanceRecordSerializer(serializers.ModelSerializer):

    employee_name = serializers.SerializerMethodField()
    employee_code = serializers.CharField(
        source="employee.employee_code",
        read_only=True,
    )
    shift_name = serializers.CharField(
        source="shift.name",
        read_only=True,
        allow_null=True,
    )
    punches = AttendancePunchSerializer(many=True, read_only=True)

    class Meta:
        model = AttendanceRecord
        fields = [
            "id",
            "organization",
            "employee",
            "employee_code",
            "employee_name",
            "shift",
            "shift_name",
            "work_date",
            "scheduled_start",
            "scheduled_end",
            "late_grace_minutes",
            "early_departure_grace_minutes",
            "check_in",
            "check_out",
            "net_work_minutes",
            "break_minutes_deducted",
            "overtime_minutes",
            "overtime_excess_minutes",          # batch 67: above the daily maximum, not counted
            "late_minutes",
            "early_departure_minutes",
            "status",
            "entry_source",
            "manual_note",
            "punches",
            "created_by",
            "updated_by",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def get_employee_name(self, obj):
        return get_employee_full_name(obj.employee)


# =========================================================
# ATTENDANCE CORRECTION
# =========================================================

class AttendanceCorrectionSerializer(ApprovalBlockMixin, serializers.ModelSerializer):
    # Batch 28: approval block (levels / current stage / stages).
    approval_module = "ATTENDANCE_REQUEST"
    approval = serializers.SerializerMethodField()

    def approval_org(self, obj):
        return obj.attendance.organization

    def approval_key(self, obj):
        return correction_approval_key(obj)

    employee_name = serializers.SerializerMethodField()
    employee_code = serializers.CharField(
        source="attendance.employee.employee_code",
        read_only=True,
    )
    work_date = serializers.DateField(
        source="attendance.work_date",
        read_only=True,
    )
    # Batch 53: the other half of a missed-day request (check-in + check-out sent together).
    paired_correction_id = serializers.SerializerMethodField()

    def get_paired_correction_id(self, obj):
        return missed_day_pair_id(obj)

    def to_representation(self, instance):
        # Batch 53: the key is present only for a missed-day pair (as review/ has done since batch 14).
        data = super().to_representation(instance)
        if data.get("paired_correction_id") is None:
            data.pop("paired_correction_id", None)
        return data

    class Meta:
        model = AttendanceCorrection
        fields = [
            "approval",
            "id",
            "attendance",
            "work_date",
            "employee_code",
            "employee_name",
            "punch",
            "field_name",
            "old_value",
            "new_value",
            "reason",
            "status",
            "requested_by",
            "reviewed_by",
            "reviewed_at",
            "review_note",
            "created_at",
            "updated_at",
            "paired_correction_id",
        ]
        read_only_fields = [
            "id",
            "work_date",
            "employee_code",
            "employee_name",
            "old_value",
            "status",
            "requested_by",
            "reviewed_by",
            "reviewed_at",
            "review_note",
            "created_at",
            "updated_at",
        ]

    def get_employee_name(self, obj):
        return get_employee_full_name(obj.attendance.employee)

    def validate(self, attrs):
        attendance = attrs.get(
            "attendance",
            getattr(self.instance, "attendance", None),
        )
        punch = attrs.get(
            "punch",
            getattr(self.instance, "punch", None),
        )

        organization = self.context.get("organization")

        if organization is None and self.instance:
            organization = self.instance.attendance.organization

        if organization is None:
            raise serializers.ValidationError(
                "Organization context is required."
            )

        if attendance and attendance.organization_id != organization.id:
            raise serializers.ValidationError({
                "attendance": (
                    "Attendance record does not belong to this organization."
                )
            })

        if punch and attendance and punch.attendance_id != attendance.id:
            raise serializers.ValidationError({
                "punch": (
                    "The selected punch does not belong to this attendance record."
                )
            })

        return attrs


# =========================================================
# MY SHIFT ASSIGNMENT SERIALIZER (EMPLOYEE)
# =========================================================
class MyShiftAssignmentSerializer(serializers.ModelSerializer):

    assignment_id = serializers.IntegerField(source="id", read_only=True)
    shift_id = serializers.IntegerField(source="shift.id", read_only=True)
    shift_name = serializers.CharField(source="shift.name", read_only=True)
    start_time = serializers.TimeField(source="shift.start_time", read_only=True)
    end_time = serializers.TimeField(source="shift.end_time", read_only=True)
    crosses_midnight = serializers.BooleanField(source="shift.crosses_midnight", read_only=True)

    late_grace_minutes = serializers.SerializerMethodField()
    early_departure_grace_minutes = serializers.SerializerMethodField()
    is_current = serializers.SerializerMethodField()
    is_future = serializers.SerializerMethodField()
    is_past = serializers.SerializerMethodField()

    class Meta:
        model = EmployeeShiftAssignment
        fields = [
            "assignment_id",
            "shift_id",
            "shift_name",
            "start_time",
            "end_time",
            "crosses_midnight",
            "late_grace_minutes",
            "early_departure_grace_minutes",
            "effective_from",
            "effective_to",
            "is_current",
            "is_future",
            "is_past",
        ]

    def _attendance_settings(self):
        return self.context.get("attendance_settings")

    def get_late_grace_minutes(self, obj):
        if obj.shift.late_grace_minutes is not None:
            return obj.shift.late_grace_minutes
        settings = self._attendance_settings()
        return settings.late_grace_minutes if settings else 0

    def get_early_departure_grace_minutes(self, obj):
        if obj.shift.early_departure_grace_minutes is not None:
            return obj.shift.early_departure_grace_minutes
        settings = self._attendance_settings()
        return settings.early_departure_grace_minutes if settings else 0

    def _today(self):
        # return date.today()
        return timezone.localdate()

    def get_is_past(self, obj):
        today = self._today()
        return obj.effective_to is not None and obj.effective_to < today

    def get_is_future(self, obj):
        return obj.effective_from > self._today()

    def get_is_current(self, obj):
        today = self._today()
        return (
            obj.effective_from <= today
            and (obj.effective_to is None or obj.effective_to >= today)
        )
    

# =========================================================
# ATTENDANCE DEVICES (kiosk)
# =========================================================

class AttendanceDeviceSerializer(serializers.ModelSerializer):
    """Device managers see everything, including the plain password."""

    branch = serializers.SerializerMethodField()
    logged_in = serializers.SerializerMethodField()
    # Batch 68: settings summary + health from the heartbeat
    effective = serializers.SerializerMethodField()
    pin_set = serializers.SerializerMethodField()
    review_count = serializers.SerializerMethodField()
    offline_since = serializers.SerializerMethodField()

    class Meta:
        model = AttendanceDevice
        fields = [
            "id", "name", "device_code", "password", "branch", "notes", "is_active",
            "logged_in", "token_issued_at", "locked_until", "last_login_at", "last_seen_at", "last_ip",
            "created_at", "updated_at",
            "kiosk_mode", "max_faces", "session_seconds", "session_max_faces", "offline_enabled", "offline_hours",
            "effective", "pin_set", "health", "last_heartbeat_at", "last_sync_at", "suggested_faces",
            "offline_since", "review_count", "wipe_requested_at", "wiped_at",
        ]

    def get_effective(self, obj):
        from .kiosk.config import effective
        try:
            return effective(obj)
        except Exception:                                      # noqa: BLE001
            return None

    def get_pin_set(self, obj):
        return bool(obj.admin_pin_hash)

    def get_review_count(self, obj):
        return obj.offline_punches.filter(status="REVIEW").count()

    def get_offline_since(self, obj):
        return (obj.health or {}).get("offline_since")

    def get_branch(self, obj):
        return {"id": obj.branch_id, "name": obj.branch.name} if obj.branch else None

    def get_logged_in(self, obj):
        return bool(obj.token_hash)


class AttendanceDeviceWriteSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=150)
    device_code = serializers.RegexField(
        r"^[A-Za-z0-9_-]{3,50}$", required=False, allow_blank=True, allow_null=True,
        error_messages={"invalid": "Use 3-50 letters, digits, '-' or '_'."},
    )
    branch_id = serializers.IntegerField(required=False, allow_null=True)
    notes = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class KioskLoginSerializer(serializers.Serializer):
    device_code = serializers.CharField(max_length=50)
    password = serializers.CharField(max_length=50)


class KioskPunchRequestSerializer(AttendancePunchRequestSerializer):
    """Same fields and checks as the mobile punch + who / which button."""

    # Batch 63: AUTO = the server decides in / out (face-only kiosks); employee_code optional when the company uses
    # the face-only kiosk (the face picks the person); liveness_passed = the app's blink / head-turn check passed.
    punch_type = serializers.ChoiceField(choices=["CHECK_IN", "CHECK_OUT", "AUTO"])
    employee_code = serializers.CharField(max_length=50, required=False, allow_blank=True)
    liveness_passed = serializers.BooleanField(required=False, default=False)


# =========================================================
# SHIFT SWAP (batch 25)
# =========================================================

class ShiftSwapRequestSerializer(ApprovalBlockMixin, serializers.ModelSerializer):
    # Batch 28: approval block (levels / current stage / stages).
    approval_module = "SHIFT_SWAP"
    approval = serializers.SerializerMethodField()
    """
    context: "viewer" = Employee of the caller (adds direction / can_* flags
    for the employee screens), optional.
    """
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    requester = serializers.SerializerMethodField()
    peer = serializers.SerializerMethodField()
    requester_shift = serializers.SerializerMethodField()
    peer_shift = serializers.SerializerMethodField()
    reviewed_by_name = serializers.SerializerMethodField()
    cancelled_by_name = serializers.SerializerMethodField()
    direction = serializers.SerializerMethodField()
    can_respond = serializers.SerializerMethodField()
    can_cancel = serializers.SerializerMethodField()

    class Meta:
        model = ShiftSwapRequest
        fields = [
            "approval",
            "id", "swap_date", "status", "status_display",
            "requester", "peer", "requester_shift", "peer_shift",
            "reason", "peer_note", "peer_responded_at",
            "review_note", "reviewed_by_name", "reviewed_at", "rejected_by_role",
            "cancel_reason", "cancelled_by_name", "cancelled_at",
            "direction", "can_respond", "can_cancel",
            "created_at", "updated_at",
        ]

    @staticmethod
    def _employee(e):
        return {
            "id": e.id,
            "employee_code": e.employee_code,
            "name": f"{e.first_name} {e.last_name or ''}".strip(),
            "department": e.department_ref.name if e.department_ref_id else e.department,
            "branch": e.branch.name if e.branch_id else None,
        }

    @staticmethod
    def _shift(s):
        return {"id": s.id, "name": s.name, "start_time": s.start_time.strftime("%H:%M"),
                "end_time": s.end_time.strftime("%H:%M"), "crosses_midnight": s.crosses_midnight}

    @staticmethod
    def _user_name(u):
        if not u:
            return None
        return (u.get_full_name() if hasattr(u, "get_full_name") else "") or u.username

    def get_requester(self, obj):
        return self._employee(obj.requester)

    def get_peer(self, obj):
        return self._employee(obj.peer)

    def get_requester_shift(self, obj):
        return self._shift(obj.requester_shift)

    def get_peer_shift(self, obj):
        return self._shift(obj.peer_shift)

    def get_reviewed_by_name(self, obj):
        return self._user_name(obj.reviewed_by)

    def get_cancelled_by_name(self, obj):
        return self._user_name(obj.cancelled_by)

    def _viewer_id(self):
        viewer = self.context.get("viewer")
        return viewer.id if viewer else None

    def get_direction(self, obj):
        vid = self._viewer_id()
        if vid == obj.requester_id:
            return "SENT"
        if vid == obj.peer_id:
            return "RECEIVED"
        return None

    def get_can_respond(self, obj):
        return obj.status == "PENDING_PEER" and self._viewer_id() == obj.peer_id

    def get_can_cancel(self, obj):
        vid = self._viewer_id()
        if obj.status == "PENDING_PEER":
            return vid == obj.requester_id
        if obj.status == "PENDING_APPROVAL":
            return vid in (obj.requester_id, obj.peer_id)
        return False


def correction_approval_key(correction):
    """Batch 28: a missed-day pair (no punches yet) shares one approval request."""
    att = correction.attendance
    if correction.field_name in ("CHECK_IN", "CHECK_OUT") and not att.check_in and not att.check_out:
        return f"A{att.id}"
    return str(correction.pk)


def missed_day_pair_id(correction):
    """Batch 53: id of the other correction sent in the same missed-day request, or None.
    Works for pending and decided requests (same day, same person, same reason, sent together)."""
    from datetime import timedelta
    from .models import AttendanceCorrection
    if correction.field_name not in ("CHECK_IN", "CHECK_OUT") or correction.old_value not in (None, ""):
        return None
    other = "CHECK_OUT" if correction.field_name == "CHECK_IN" else "CHECK_IN"
    qs = AttendanceCorrection.objects.filter(
        attendance_id=correction.attendance_id, field_name=other, requested_by_id=correction.requested_by_id,
        reason=correction.reason, old_value__isnull=True).exclude(pk=correction.pk)
    if correction.created_at:
        qs = qs.filter(created_at__gte=correction.created_at - timedelta(seconds=10),
                       created_at__lte=correction.created_at + timedelta(seconds=10))
    return qs.order_by("-id").values_list("id", flat=True).first()
