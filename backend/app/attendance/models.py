from decimal import Decimal
from django.db import models
from django.conf import settings
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db.models import Q


# =========================================================
# ATTENDANCE SETTINGS
# =========================================================

class AttendanceSettings(models.Model):

    organization = models.OneToOneField(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="attendance_settings",
    )

    # Photo and location verification
    photo_required = models.BooleanField(default=True)
    location_required = models.BooleanField(default=True)
    allowed_radius_meters = models.PositiveIntegerField(default=100)
    max_gps_accuracy_meters = models.PositiveIntegerField(default=1000)

    # Face verification threshold (0-100)
    face_match_threshold = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=35.00,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )

    # Default shift timings
    default_start_time = models.TimeField(default="09:00")
    default_end_time = models.TimeField(default="18:00")

    # Late and early departure
    late_grace_minutes = models.PositiveIntegerField(default=15)
    early_departure_grace_minutes = models.PositiveIntegerField(default=0)

    # Half-day rules (organization-wise)
    
    # Minimum net working minutes required to avoid half-day based on work duration.
    half_day_threshold_minutes = models.PositiveIntegerField(default=240, validators=[MinValueValidator(0)])

    # Early departure minutes beyond this threshold can trigger half-day.
    early_departure_half_day_threshold_minutes = models.PositiveIntegerField(default=120, validators=[MinValueValidator(0)])

    # Late arrival minutes beyond this threshold can trigger half-day.
    late_half_day_threshold_minutes = models.PositiveIntegerField(default=120, validators=[MinValueValidator(0)])

    # Batch 44: net working minutes below this = ABSENT (0 = off: any finished day is at least a half day).
    # Must stay below half_day_threshold_minutes.
    absent_threshold_minutes = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0)])

    # Batch 48: remind the employee 30 min after shift start (no punch-in) and 30 min after shift end
    # (still punched in). Only people with a shift that day.
    punch_reminders_enabled = models.BooleanField(default=True)

    # Overtime rules
    overtime_minimum_minutes = models.PositiveIntegerField(default=0, validators=[MinValueValidator(0)])
    overtime_include_threshold = models.BooleanField(default=True)
    # Batch 67: overtime policy. Order each day: extra minutes (after shift end, + before shift start when
    # overtime_count_early_arrival) -> minimum -> rounding (down) -> daily maximum (the rest is kept as
    # overtime_excess_minutes, not counted). checkout_window_hours = how long after the shift end a check-out is
    # still accepted (was fixed at 4).
    OT_ROUNDING_CHOICES = [(0, "None"), (15, "Down to 15 minutes"), (30, "Down to 30 minutes")]
    checkout_window_hours = models.PositiveSmallIntegerField(default=4, validators=[MinValueValidator(1),
                                                                                    MaxValueValidator(16)])
    overtime_max_minutes_per_day = models.PositiveIntegerField(default=240, validators=[MaxValueValidator(1440)])
    overtime_rounding_minutes = models.PositiveSmallIntegerField(default=0, choices=OT_ROUNDING_CHOICES)
    overtime_count_early_arrival = models.BooleanField(default=False)

    # Automatic absent/finalization settings
    auto_mark_absent = models.BooleanField(default=False)
    absent_after_minutes = models.PositiveIntegerField(default=30)

    # Shift swap (batch 25): employees exchange shifts for one date.
    SHIFT_SWAP_SCOPE_CHOICES = [
        ("BRANCH_DEPARTMENT", "Same branch and same department"),
        ("BRANCH", "Same branch"),
        ("DEPARTMENT", "Same department"),
        ("ORGANIZATION", "Anyone in the organization"),
    ]
    shift_swap_enabled = models.BooleanField(default=True)
    shift_swap_requires_approval = models.BooleanField(default=True)
    shift_swap_peer_scope = models.CharField(
        max_length=20, choices=SHIFT_SWAP_SCOPE_CHOICES, default="BRANCH_DEPARTMENT",
    )

    # Batch 29: take unpaid shift breaks off net_work_minutes (only the part
    # of a break the employee was actually present for). Off = display only.
    deduct_unpaid_breaks = models.BooleanField(default=False)

    # Batch 59: how attendance is taken.
    #   PUNCH  employees punch (app / kiosk / device); HR may still fill days by hand
    #   MANUAL punching off; HR / managers mark attendance (manual register, bulk present)
    #   BOTH   same as PUNCH, named for companies that use both on purpose
    ATTENDANCE_MODE_CHOICES = [("PUNCH", "Punch"), ("MANUAL", "Manual entry"), ("BOTH", "Punch and manual")]
    attendance_mode = models.CharField(max_length=10, choices=ATTENDANCE_MODE_CHOICES, default="PUNCH")
    # Batch 63: imported device / register files on a day that already has app punches.
    #   MERGE        earliest in and latest out of both
    #   KEEP_APP     the app punches stay, the file's day is skipped
    #   DEVICE_WINS  the file's in / out replace the app's
    DEVICE_IMPORT_MERGE_CHOICES = [("MERGE", "Merge (earliest in, latest out)"), ("KEEP_APP", "Keep app punches"),
                                   ("DEVICE_WINS", "Device file wins")]
    device_import_merge = models.CharField(max_length=12, choices=DEVICE_IMPORT_MERGE_CHOICES, default="MERGE")
    # Batch 63: face-only kiosk (no employee code; the face picks the person). Off by default.
    KIOSK_SCOPE_CHOICES = [("BRANCH", "The device's branch (company when the device has none)"),
                           ("COMPANY", "Whole company")]
    kiosk_face_identify = models.BooleanField(default=False)
    kiosk_match_scope = models.CharField(max_length=8, choices=KIOSK_SCOPE_CHOICES, default="BRANCH")
    kiosk_liveness_required = models.BooleanField(default=True)       # the kiosk app checks blink / head turn
    kiosk_code_fallback = models.BooleanField(default=True)           # typing the employee code still works
    kiosk_identify_threshold = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("45.00"),
                                                   validators=[MinValueValidator(30), MaxValueValidator(90)])
    kiosk_identify_margin = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("6.00"),
                                                validators=[MinValueValidator(0), MaxValueValidator(30)])
    kiosk_undo_seconds = models.PositiveSmallIntegerField(default=30, validators=[MaxValueValidator(120)])
    # Batch 68: kiosk offline mode + group capture (company caps; each device sets its own within these).
    kiosk_offline_enabled = models.BooleanField(default=False)
    kiosk_offline_max_hours = models.PositiveSmallIntegerField(default=24, validators=[MinValueValidator(1),
                                                                                       MaxValueValidator(24)])
    kiosk_sync_deadline_days = models.PositiveSmallIntegerField(default=7, validators=[MinValueValidator(1),
                                                                                       MaxValueValidator(30)])
    kiosk_group_enabled = models.BooleanField(default=False)
    kiosk_group_max_faces = models.PositiveSmallIntegerField(default=5, validators=[MinValueValidator(2),
                                                                                    MaxValueValidator(10)])
    kiosk_session_max_faces = models.PositiveSmallIntegerField(default=15, validators=[MinValueValidator(2),
                                                                                       MaxValueValidator(25)])

    # Batch 29: work on a weekly off / holiday can earn comp-off leave (on
    # request, approved through the approval engine). Never together with
    # PayrollSettings.weekly_off_work_adjustment_enabled.
    comp_off_enabled = models.BooleanField(default=False)
    comp_off_expiry_days = models.PositiveSmallIntegerField(default=60)
    comp_off_request_window_days = models.PositiveSmallIntegerField(default=30)

    # Batch 29: optional holidays an employee may take per calendar year.
    max_optional_holidays_per_year = models.PositiveSmallIntegerField(default=2)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_settings_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_settings_updated",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Attendance Settings - {self.organization}"


# =========================================================
# SHIFT
# =========================================================

class Shift(models.Model):

    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="attendance_shifts",
    )

    name = models.CharField(max_length=100)
    start_time = models.TimeField()
    end_time = models.TimeField()

    crosses_midnight = models.BooleanField(default=False)


    late_grace_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
    )
    early_departure_grace_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
    )

    is_active = models.BooleanField(default=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_shifts_created",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["start_time"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name"],
                name="unique_attendance_shift_name_per_org",
            )
        ]

    def __str__(self):
        return f"{self.name} ({self.start_time} - {self.end_time})"


# =========================================================
# EMPLOYEE SHIFT ASSIGNMENT
# =========================================================

class EmployeeShiftAssignment(models.Model):

    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="employee_shift_assignments",
    )

    employee = models.ForeignKey(
        "employees.Employee",
        on_delete=models.CASCADE,
        related_name="shift_assignments",
    )

    shift = models.ForeignKey(
        Shift,
        on_delete=models.PROTECT,
        related_name="employee_assignments",
    )

    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)

    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="employee_shifts_assigned",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-effective_from"]
        indexes = [
            models.Index(
                fields=["organization", "employee", "effective_from"]
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(effective_to__isnull=True)
                    | Q(effective_to__gte=models.F("effective_from"))
                ),
                name="valid_employee_shift_date_range",
            )
        ]

    def __str__(self):
        return f"{self.employee} - {self.shift.name}"


# =========================================================
# ATTENDANCE RECORD
# =========================================================

class AttendanceRecord(models.Model):

    STATUS_CHOICES = [
        ("PRESENT", "Present"),
        ("HALF_DAY", "Half Day"),
        ("INCOMPLETE", "Incomplete"),
        ("PENDING_REVIEW", "Pending Review"),
        ("ABSENT", "Absent"),
        ("ON_LEAVE", "On Leave"),
        ("WEEKLY_OFF", "Weekly Off"),
        ("HOLIDAY", "Holiday"),
    ]

    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="attendance_records",
    )

    employee = models.ForeignKey(
        "employees.Employee",
        on_delete=models.CASCADE,
        related_name="attendance_records",
    )

    shift = models.ForeignKey(
        Shift,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_records",
    )

    work_date = models.DateField()

    # Scheduled shift snapshot
    scheduled_start = models.DateTimeField(null=True, blank=True)
    scheduled_end = models.DateTimeField(null=True, blank=True)

    late_grace_minutes = models.PositiveIntegerField(default=15)
    early_departure_grace_minutes = models.PositiveIntegerField(default=0)

    # Check-in and check-out
    check_in = models.DateTimeField(null=True, blank=True)
    check_out = models.DateTimeField(null=True, blank=True)

    # Calculated attendance minutes
    net_work_minutes = models.PositiveIntegerField(default=0)

    late_minutes = models.PositiveIntegerField(default=0)
    early_departure_minutes = models.PositiveIntegerField(default=0)

    # Actual overtime: minutes after the scheduled shift end
    overtime_minutes = models.PositiveIntegerField(default=0)
    # Batch 67: extra time above the daily overtime maximum (recorded, not counted / paid)
    overtime_excess_minutes = models.PositiveIntegerField(default=0)

    # Batch 29: unpaid break minutes taken off net_work_minutes (0 when the
    # organization does not deduct breaks).
    break_minutes_deducted = models.PositiveIntegerField(default=0)

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="INCOMPLETE",
    )

    # Batch 59: where the day came from. PUNCH = punches / corrections / automatic absent (as before);
    # MANUAL = manual register; BULK = bulk mark present. Only MANUAL / BULK days can be undone in bulk.
    ENTRY_SOURCE_CHOICES = [("PUNCH", "Punch"), ("MANUAL", "Manual register"), ("BULK", "Bulk mark present"),
                            ("DEVICE", "Device / register import")]                       # batch 63
    entry_source = models.CharField(max_length=10, choices=ENTRY_SOURCE_CHOICES, default="PUNCH", db_index=True)
    manual_note = models.CharField(max_length=255, blank=True, default="")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_records_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_records_updated",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-work_date", "employee"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "employee", "work_date"],
                name="unique_employee_attendance_per_day",
            )
        ]
        indexes = [
            models.Index(fields=["organization", "work_date"]),
            models.Index(fields=["employee", "work_date"]),
            models.Index(fields=["organization", "status", "work_date"]),
        ]

    def __str__(self):
        return f"{self.employee} - {self.work_date} - {self.status}"


# =========================================================
# ATTENDANCE PUNCH (PHOTO + LOCATION)
# =========================================================

class AttendancePunch(models.Model):

    PUNCH_TYPE_CHOICES = [
        ("CHECK_IN", "Check In"),
        ("CHECK_OUT", "Check Out"),
    ]

    VERIFICATION_STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("VERIFIED", "Verified"),
        ("FAILED", "Failed"),
        ("MANUAL", "Manual"),
    ]

    attendance = models.ForeignKey(
        AttendanceRecord,
        on_delete=models.CASCADE,
        related_name="punches",
    )

    punch_type = models.CharField(
        max_length=20,
        choices=PUNCH_TYPE_CHOICES,
    )

    punched_at = models.DateTimeField()

    latitude = models.DecimalField(
        max_digits=10,
        decimal_places=7,
        null=True,
        blank=True,
    )
    longitude = models.DecimalField(
        max_digits=10,
        decimal_places=7,
        null=True,
        blank=True,
    )

    gps_accuracy_meters = models.FloatField(null=True, blank=True)
    office_distance_meters = models.FloatField(null=True, blank=True)

    location_verified = models.BooleanField(default=False)

    selfie = models.ImageField(
        upload_to="attendance/selfies/%Y/%m/",
        null=True,
        blank=True,
    )

    face_similarity = models.FloatField(null=True, blank=True)
    face_verified = models.BooleanField(default=False)

    verification_status = models.CharField(
        max_length=20,
        choices=VERIFICATION_STATUS_CHOICES,
        default="PENDING",
    )

    verification_details = models.JSONField(default=dict, blank=True)

    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_punches_recorded",
    )

    is_manual = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["punched_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["attendance", "punch_type"],
                name="unique_attendance_punch_type",
            )
        ]

    def __str__(self):
        return f"{self.attendance.employee} - {self.punch_type} - {self.punched_at}"


# =========================================================
# ATTENDANCE CORRECTION
# =========================================================

class AttendanceCorrection(models.Model):

    FIELD_CHOICES = [
        ("CHECK_IN", "Check In"),
        ("CHECK_OUT", "Check Out"),
        ("STATUS", "Attendance Status"),
    ]

    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("APPROVED", "Approved"),
        ("REJECTED", "Rejected"),
        ("APPLIED", "Applied"),
    ]

    attendance = models.ForeignKey(
        AttendanceRecord,
        on_delete=models.CASCADE,
        related_name="corrections",
    )

    punch = models.ForeignKey(
        AttendancePunch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="corrections",
    )

    field_name = models.CharField(
        max_length=20,
        choices=FIELD_CHOICES,
    )

    old_value = models.JSONField(null=True, blank=True)
    new_value = models.JSONField()

    reason = models.TextField()

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="PENDING",
    )

    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="attendance_corrections_requested",
    )

    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_corrections_reviewed",
    )

    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "created_at"]),
        ]

    def __str__(self):
        return f"Correction #{self.pk} - {self.field_name} - {self.status}"


# =========================================================
# ATTENDANCE DEVICE (kiosk tablet / computer)
# A registered device that records punches for employees of its
# organization. It is not a user: it logs in with device_code + password
# and gets a random token (only its SHA-256 fingerprint is stored here).
# =========================================================

class AttendanceDevice(models.Model):
    organization = models.ForeignKey(
        "accounts.Organization",
        on_delete=models.CASCADE,
        related_name="attendance_devices",
    )
    branch = models.ForeignKey(
        "accounts.Branch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_devices",
    )
    name = models.CharField(max_length=150)
    device_code = models.CharField(max_length=50, unique=True, db_index=True)
    # Plain text on purpose: shown to device managers in the list; reset any time.
    password = models.CharField(max_length=50)
    notes = models.TextField(blank=True, null=True)
    is_active = models.BooleanField(default=True, db_index=True)

    # Current login (one per device). Cleared by reset-password / deactivate.
    token_hash = models.CharField(max_length=64, unique=True, null=True, blank=True)
    token_issued_at = models.DateTimeField(null=True, blank=True)

    failed_logins = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    last_login_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_ip = models.CharField(max_length=45, null=True, blank=True)

    # Batch 68: device settings (admin website and the kiosk's admin screen edit the same fields; company caps in
    # attendance settings), PIN for the kiosk admin screen, health from the heartbeat, block and wipe.
    KIOSK_MODE_CHOICES = [("SINGLE", "One person at a time"), ("WALK_PAST", "Walk-past (no button)"),
                          ("GROUP_PHOTO", "Group photo"), ("GROUP_SESSION", "Group session")]
    kiosk_mode = models.CharField(max_length=14, choices=KIOSK_MODE_CHOICES, default="SINGLE")
    max_faces = models.PositiveSmallIntegerField(default=5, validators=[MinValueValidator(1), MaxValueValidator(10)])
    session_seconds = models.PositiveSmallIntegerField(default=12, validators=[MinValueValidator(5),
                                                                               MaxValueValidator(30)])
    session_max_faces = models.PositiveSmallIntegerField(default=15, validators=[MinValueValidator(1),
                                                                                 MaxValueValidator(25)])
    offline_enabled = models.BooleanField(default=True)          # used only when the company allows offline
    offline_hours = models.PositiveSmallIntegerField(default=24, validators=[MinValueValidator(1),
                                                                             MaxValueValidator(24)])
    admin_pin_hash = models.CharField(max_length=128, blank=True, default="")
    pin_failed = models.PositiveSmallIntegerField(default=0)
    pin_locked_until = models.DateTimeField(null=True, blank=True)
    settings_changed_at = models.DateTimeField(null=True, blank=True)
    health = models.JSONField(default=dict, blank=True)           # last heartbeat: version, waiting, storage, ...
    last_heartbeat_at = models.DateTimeField(null=True, blank=True)
    last_sync_at = models.DateTimeField(null=True, blank=True)
    suggested_faces = models.PositiveSmallIntegerField(null=True, blank=True)
    wipe_token_hash = models.CharField(max_length=64, null=True, blank=True, db_index=True)
    wipe_requested_at = models.DateTimeField(null=True, blank=True)
    wiped_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_devices_created",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="attendance_devices_updated",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "attendance_devices"
        ordering = ["name"]

    def __str__(self):
        return f"{self.device_code} - {self.name}"


# =========================================================
# SHIFT SWAP REQUEST (batch 25)
# =========================================================

class ShiftSwapRequest(models.Model):
    """
    Two employees exchange their shifts for ONE date. Shift assignments are
    never edited: while APPROVED the request is a one-day override read by
    get_employee_shift() (requester works peer_shift, peer works
    requester_shift). Shifts are snapshotted at request time.
    """

    STATUS_CHOICES = [
        ("PENDING_PEER", "Waiting for colleague"),
        ("PENDING_APPROVAL", "Waiting for approval"),
        ("APPROVED", "Approved"),
        ("REJECTED", "Rejected"),
        ("CANCELLED", "Cancelled"),
        ("EXPIRED", "Expired"),
    ]
    PENDING_STATUSES = ("PENDING_PEER", "PENDING_APPROVAL")
    ACTIVE_STATUSES = ("PENDING_PEER", "PENDING_APPROVAL", "APPROVED")

    organization = models.ForeignKey(
        "accounts.Organization", on_delete=models.CASCADE, related_name="shift_swap_requests",
    )
    requester = models.ForeignKey(
        "employees.Employee", on_delete=models.CASCADE, related_name="shift_swaps_requested",
    )
    peer = models.ForeignKey(
        "employees.Employee", on_delete=models.CASCADE, related_name="shift_swaps_received",
    )
    swap_date = models.DateField(db_index=True)
    requester_shift = models.ForeignKey(Shift, on_delete=models.PROTECT, related_name="+")
    peer_shift = models.ForeignKey(Shift, on_delete=models.PROTECT, related_name="+")
    reason = models.TextField(blank=True)

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING_PEER", db_index=True)

    peer_responded_at = models.DateTimeField(null=True, blank=True)
    peer_note = models.TextField(blank=True)

    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="shift_swaps_reviewed",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)

    rejected_by_role = models.CharField(max_length=10, blank=True)   # PEER / APPROVER

    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="shift_swaps_cancelled",
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancel_reason = models.TextField(blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="shift_swaps_created",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "attendance_shift_swap_requests"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["organization", "swap_date", "status"], name="swap_org_date_status_idx"),
            models.Index(fields=["requester", "swap_date"], name="swap_requester_date_idx"),
            models.Index(fields=["peer", "swap_date"], name="swap_peer_date_idx"),
        ]

    def __str__(self):
        return f"Swap {self.swap_date}: {self.requester_id} <-> {self.peer_id} ({self.status})"


# =========================================================
# SHIFT BREAKS (batch 29)
# =========================================================

class ShiftBreak(models.Model):
    """A planned break inside a shift (lunch, tea ...). Times are clock times;
    for a shift that crosses midnight a break after midnight is on the next day."""

    TYPE_CHOICES = [("LUNCH", "Lunch"), ("TEA", "Tea"), ("OTHER", "Other")]

    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="breaks")
    name = models.CharField(max_length=60)
    break_type = models.CharField(max_length=10, choices=TYPE_CHOICES, default="OTHER")
    start_time = models.TimeField()
    end_time = models.TimeField()
    is_paid = models.BooleanField(default=True)

    class Meta:
        db_table = "attendance_shift_breaks"
        ordering = ["start_time", "id"]

    def __str__(self):
        return f"{self.shift_id} {self.name} {self.start_time}-{self.end_time}"


class PunchReminder(models.Model):
    """Batch 48: one reminder per employee, work date and kind (sent once)."""

    KIND_CHOICES = [("IN", "Punch-in reminder"), ("OUT", "Punch-out reminder")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="+")
    employee = models.ForeignKey("employees.Employee", on_delete=models.CASCADE, related_name="punch_reminders")
    work_date = models.DateField()
    kind = models.CharField(max_length=3, choices=KIND_CHOICES)
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "attendance_punch_reminders"
        constraints = [models.UniqueConstraint(fields=["employee", "work_date", "kind"],
                                               name="unique_punch_reminder_per_day")]
        indexes = [models.Index(fields=["organization", "work_date"])]


# =========================================================
# Batch 63: saved column matching for attendance files (one per device / register layout)
# =========================================================
class AttendanceImportProfile(models.Model):
    SHAPE_CHOICES = [("PUNCH_LOG", "One row per punch"), ("DAILY_SUMMARY", "One row per person per day")]
    MATCH_CHOICES = [("AUTO", "Device ID, then employee code"), ("DEVICE_ID", "Device ID"),
                     ("EMPLOYEE_CODE", "Employee code")]
    DATE_ORDER_CHOICES = [("DMY", "Day / month / year"), ("MDY", "Month / day / year"), ("YMD", "Year-month-day")]

    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE,
                                     related_name="attendance_import_profiles")
    name = models.CharField(max_length=80)
    shape = models.CharField(max_length=15, choices=SHAPE_CHOICES)
    mapping = models.JSONField(default=dict)           # {field: header text}
    date_order = models.CharField(max_length=3, choices=DATE_ORDER_CHOICES, default="DMY")
    match_by = models.CharField(max_length=15, choices=MATCH_CHOICES, default="AUTO")
    preset = models.CharField(max_length=40, blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "attendance_import_profiles"
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["organization", "name"], name="uniq_att_import_profile_name")]


# =========================================================
# Batch 63: face signatures for the face-only kiosk (OpenCV SFace, 128 numbers per person; no photo stored here)
# =========================================================
class FaceEmbedding(models.Model):
    STATUS_CHOICES = [("OK", "Ready"), ("NO_FACE", "No face in the photo"), ("MANY_FACES", "More than one face"),
                      ("ERROR", "Could not read the photo")]
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="+")
    employee = models.OneToOneField("employees.Employee", on_delete=models.CASCADE, related_name="face_embedding")
    vector = models.BinaryField(null=True, blank=True)            # float32 x 128, unit length
    photo_name = models.CharField(max_length=500, blank=True, default="")
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="OK")
    message = models.CharField(max_length=255, blank=True, default="")
    engine = models.CharField(max_length=20, default="opencv-sface")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "attendance_face_embeddings"
        indexes = [models.Index(fields=["organization", "status"])]


# =========================================================
# Batch 68: kiosk offline punches (every one the kiosk sends is kept with its result) and group captures
# =========================================================
class KioskGroupCapture(models.Model):
    """One group photo / group session: the photo is kept once; each person's own crop is on their punch."""
    MODE_CHOICES = [("GROUP_PHOTO", "Group photo"), ("GROUP_SESSION", "Group session")]
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="+")
    device = models.ForeignKey(AttendanceDevice, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    client_id = models.CharField(max_length=64, null=True, blank=True)        # offline groups: the kiosk's id
    mode = models.CharField(max_length=14, choices=MODE_CHOICES, default="GROUP_PHOTO")
    offline = models.BooleanField(default=False)
    photo = models.ImageField(upload_to="attendance/kiosk/groups/%Y/%m/", null=True, blank=True)
    captured_at = models.DateTimeField()
    faces = models.JSONField(default=list, blank=True)      # [{index, box, employee_id, score, status, message}]
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "attendance_kiosk_groups"
        ordering = ["-captured_at"]
        constraints = [models.UniqueConstraint(fields=["device", "client_id"], name="uniq_kiosk_group_client_id")]


class KioskOfflinePunch(models.Model):
    STATUS_CHOICES = [("APPLIED", "Applied"), ("DUPLICATE", "Duplicate / not needed"), ("REVIEW", "Needs review"),
                      ("REJECTED", "Rejected")]
    organization = models.ForeignKey("accounts.Organization", on_delete=models.CASCADE, related_name="+")
    device = models.ForeignKey(AttendanceDevice, on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="offline_punches")
    client_id = models.CharField(max_length=64)
    employee = models.ForeignKey("employees.Employee", on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="+")
    employee_code = models.CharField(max_length=50, blank=True, default="")
    identified_by = models.CharField(max_length=10, default="FACE")             # FACE | CODE
    taken_at = models.DateTimeField()                     # the time used (clock-checked)
    device_time = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(auto_now_add=True)
    work_date = models.DateField(null=True, blank=True)
    group = models.ForeignKey(KioskGroupCapture, on_delete=models.SET_NULL, null=True, blank=True,
                              related_name="offline_punches")
    device_score = models.FloatField(null=True, blank=True)
    server_score = models.FloatField(null=True, blank=True)
    liveness_passed = models.BooleanField(default=False)
    selfie = models.ImageField(upload_to="attendance/kiosk/offline/%Y/%m/", null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, db_index=True)
    reason = models.CharField(max_length=30, blank=True, default="")
    message = models.CharField(max_length=255, blank=True, default="")
    flags = models.JSONField(default=list, blank=True)
    details = models.JSONField(default=dict, blank=True)  # clock facts, what changed on the day, superseded punch
    attendance = models.ForeignKey(AttendanceRecord, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="+")
    punch = models.ForeignKey(AttendancePunch, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        db_table = "attendance_kiosk_offline_punches"
        ordering = ["-taken_at"]
        constraints = [models.UniqueConstraint(fields=["device", "client_id"], name="uniq_kiosk_offline_client_id")]
        indexes = [models.Index(fields=["organization", "status", "taken_at"]),
                   models.Index(fields=["employee", "taken_at"])]
