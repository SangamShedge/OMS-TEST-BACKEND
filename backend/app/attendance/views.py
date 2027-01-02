from common.pagination import page_or_cap
from django.db.models.functions import Length  # batch 51: QS999 before QS1000
from datetime import date, datetime, timedelta

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone

from rest_framework import status
from rest_framework.parsers import (
    JSONParser,
    FormParser,
    MultiPartParser,
)
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.throttling import AnonRateThrottle

from common.services import get_user_organization
from common.permissions import (
    RequiredPermsMixin, has_perm, resolve_scope, own_request_denied, out_of_scope_denied,
    get_approver_users,
)
from app.audit.services import log_activity

from app.employees.models import Employee

from .models import (
    AttendanceSettings,
    Shift,
    EmployeeShiftAssignment,
    AttendanceRecord,
    AttendancePunch,
    AttendanceCorrection,
    AttendanceDevice,
)

from .serializers import (
    AttendanceSettingsSerializer,
    ShiftSerializer,
    EmployeeShiftAssignmentSerializer,
    AttendancePunchSerializer,
    AttendancePunchRequestSerializer,
    AttendanceRecordSerializer,
    AttendanceCorrectionSerializer,
    MyShiftAssignmentSerializer,
    AttendanceDeviceSerializer,
    AttendanceDeviceWriteSerializer,
    KioskLoginSerializer,
    KioskPunchRequestSerializer,
)
from .services import create_missed_day_request, withdraw_attendance_correction

from .services import (
    get_attendance_settings,
    get_employee_for_user,
    get_employee_for_organization,
    process_attendance_punch,
    create_attendance_correction,
    review_attendance_correction,
    bulk_assign_shift,
    bulk_assign_shift_pattern,
    bulk_mark_absent,
    calculate_attendance,
)
from .face.service import (
    FaceVerificationError,
    verify_employee_face,
)
from app.communications.notification_service import notify


# =========================================================
# SHARED HELPERS
# =========================================================

class AttendanceBaseAPIView(RequiredPermsMixin, APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser, FormParser, MultiPartParser]

    def get_organization(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return None, error_response

        return organization, None

    def success(self, message, data=None, http_status=status.HTTP_200_OK, extra=None):
        response_data = {
            "status": True,
            "message": message,
        }

        if data is not None:
            response_data["data"] = data

        if extra:
            response_data.update(extra)

        return Response(response_data, status=http_status)

    def failure(self, message, http_status=status.HTTP_400_BAD_REQUEST):
        return Response(
            {
                "status": False,
                "message": message,
            },
            status=http_status,
        )

    def parse_date(self, value, field_name):
        if not value:
            return None

        try:
            return date.fromisoformat(str(value))
        except (TypeError, ValueError):
            raise ValueError(
                f"{field_name} must use YYYY-MM-DD format."
            )

    def get_scoped_attendance(self, organization, attendance_id):
        return get_object_or_404(
            AttendanceRecord,
            id=attendance_id,
            organization=organization,
        )

    def audit(self, **kwargs):
        try:
            log_activity(**kwargs)
        except Exception:
            pass

    def attendance_scope(self, request, organization, requested=None):
        """self | team | all for attendance data (batch 2)."""
        return resolve_scope(
            request, organization, requested,
            self_code="attendance.view_self",
            team_code="attendance.view_team",
            all_code="attendance.view_all",
        )


# =========================================================
# ATTENDANCE SETTINGS
# =========================================================

class AttendanceSettingsAPIView(AttendanceBaseAPIView):
    required_perms = ("settings.manage",)

    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        settings_obj = get_attendance_settings(organization)

        serializer = AttendanceSettingsSerializer(
            settings_obj,
            data=request.data,
            partial=True,
            context={
                "request": request,
                "organization": organization,
            },
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Invalid attendance settings.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        was_face = bool(getattr(settings_obj, "kiosk_face_identify", False))
        serializer.save(updated_by=request.user)
        if not was_face and serializer.instance.kiosk_face_identify:       # batch 63: build the face index once
            from .tasks import face_index_task
            org_id = organization.id

            def go():
                try:
                    face_index_task.delay(org_id, True)
                except Exception:                              # noqa: BLE001
                    face_index_task(org_id, True)
            transaction.on_commit(go)

        return self.success(
            "Attendance settings retrieved/updated successfully.",
            serializer.data,
        )


# =========================================================
# SHIFT LIST
# =========================================================

class ShiftListAPIView(AttendanceBaseAPIView):
    required_perms = ("settings.manage", "attendance.view_all", "attendance.view_team", "attendance.correct")

    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        queryset = Shift.objects.filter(
            organization=organization,
        )

        is_active = request.data.get("is_active")

        if is_active is not None:
            if str(is_active).lower() in ("true", "1"):
                queryset = queryset.filter(is_active=True)
            elif str(is_active).lower() in ("false", "0"):
                queryset = queryset.filter(is_active=False)
            else:
                return self.failure(
                    "is_active must be true or false."
                )

        serializer = ShiftSerializer(queryset, many=True)

        return self.success(
            "Shifts fetched successfully.",
            serializer.data,
        )


# =========================================================
# SHIFT CREATE
# =========================================================

class ShiftCreateAPIView(AttendanceBaseAPIView):
    required_perms = ("settings.manage",)

    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        serializer = ShiftSerializer(
            data=request.data,
            context={
                "request": request,
                "organization": organization,
            },
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Invalid shift data.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        shift = serializer.save(
            organization=organization,
            created_by=request.user,
        )

        self.audit(
            request=request,
            action="CREATE",
            module="ATTENDANCE",
            object_type="Shift",
            object_id=shift.id,
            description=f"Shift created: {shift.name}.",
            new_data=ShiftSerializer(shift).data,
        )

        return self.success(
            "Shift created successfully.",
            ShiftSerializer(shift).data,
            status.HTTP_201_CREATED,
        )


# =========================================================
# SHIFT UPDATE
# =========================================================

class ShiftUpdateAPIView(AttendanceBaseAPIView):
    required_perms = ("settings.manage",)

    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        shift_id = request.data.get("shift_id")

        if not shift_id:
            return self.failure("shift_id is required.")

        shift = get_object_or_404(
            Shift,
            id=shift_id,
            organization=organization,
        )

        serializer = ShiftSerializer(
            shift,
            data=request.data,
            partial=True,
            context={
                "request": request,
                "organization": organization,
            },
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Invalid shift data.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_data = ShiftSerializer(shift).data

        serializer.save()

        self.audit(
            request=request,
            action="UPDATE",
            module="ATTENDANCE",
            object_type="Shift",
            object_id=shift.id,
            description=f"Shift updated: {shift.name}.",
            old_data=old_data,
            new_data=serializer.data,
        )

        return self.success(
            "Shift updated successfully.",
            serializer.data,
        )


# =========================================================
# SHIFT DEACTIVATE
# =========================================================

class ShiftDeactivateAPIView(AttendanceBaseAPIView):
    required_perms = ("settings.manage",)

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response

        shift_id = request.data.get("shift_id")
        if not shift_id:
            return self.failure("shift_id is required.")

        shift = get_object_or_404(
            Shift, id=shift_id, organization=organization,
        )

        today = timezone.localdate()

        # --- GUARD: block if the shift still has an active/future assignment ---
        blocking = (
            EmployeeShiftAssignment.objects
            .filter(
                organization=organization,
                shift=shift,
            )
            .filter(
                Q(effective_to__isnull=True) | Q(effective_to__gte=today)
            )
            .select_related("employee")
            .order_by("employee_id")
        )

        blocking_list = list(blocking)
        if blocking_list:
            names = ", ".join(
                f"{a.employee.employee_code} "
                f"({a.effective_from} → {a.effective_to or 'open'})"
                for a in blocking_list[:5]
            )
            more = "" if len(blocking_list) <= 5 else f" and {len(blocking_list) - 5} more"
            return self.failure(
                f"Cannot deactivate shift '{shift.name}': "
                f"{len(blocking_list)} employee(s) still assigned — "
                f"{names}{more}. Reassign or close those assignments first."
            )

        shift.is_active = False
        shift.save(update_fields=["is_active", "updated_at"])

        self.audit(
            request=request,
            action="UPDATE",
            module="ATTENDANCE",
            object_type="Shift",
            object_id=shift.id,
            description=f"Shift deactivated: {shift.name}.",
            new_data={"is_active": False},
        )

        return self.success("Shift deactivated successfully.")


# =========================================================
# EMPLOYEE SHIFT ASSIGNMENT LIST
# =========================================================

class EmployeeShiftAssignmentListAPIView(AttendanceBaseAPIView):
    required_perms = ("settings.manage", "attendance.view_all", "attendance.view_team", "attendance.correct")

    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        queryset = EmployeeShiftAssignment.objects.filter(
            organization=organization,
        ).select_related("employee", "shift")

        employee_id = request.data.get("employee_id")
        shift_id = request.data.get("shift_id")
        effective_from = request.data.get("effective_from")

        if employee_id:
            queryset = queryset.filter(employee_id=employee_id)

        if shift_id:
            queryset = queryset.filter(shift_id=shift_id)

        if effective_from:
            try:
                parsed_date = self.parse_date(
                    effective_from,
                    "effective_from",
                )
            except ValueError as exc:
                return self.failure(str(exc))

            queryset = queryset.filter(
                effective_from__lte=parsed_date,
            ).filter(
                models_q_assignment_active_on(parsed_date)
            )

        _rows, _pagination = page_or_cap(request, queryset)  # batch 52: page / safety cap
        serializer = EmployeeShiftAssignmentSerializer(
            _rows,
            many=True,
            context={"organization": organization},
        )

        _resp = self.success(
            "Shift assignments fetched successfully.",
            serializer.data,
        )
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp


def models_q_assignment_active_on(target_date):
    from django.db.models import Q

    return Q(effective_to__isnull=True) | Q(
        effective_to__gte=target_date
    )


# =========================================================
# EMPLOYEE SHIFT ASSIGNMENT CREATE
# =========================================================

class EmployeeShiftAssignmentCreateAPIView(AttendanceBaseAPIView):
    required_perms = ("settings.manage",)

    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        serializer = EmployeeShiftAssignmentSerializer(
            data=request.data,
            context={
                "request": request,
                "organization": organization,
            },
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Invalid shift assignment.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        assignment = serializer.save(
            organization=organization,
            assigned_by=request.user,
        )

        self.audit(
            request=request,
            action="CREATE",
            module="ATTENDANCE",
            object_type="EmployeeShiftAssignment",
            object_id=assignment.id,
            description=(
                f"Shift '{assignment.shift.name}' assigned to "
                f"employee {assignment.employee.employee_code}."
            ),
            new_data=EmployeeShiftAssignmentSerializer(
                assignment, context={"organization": organization},
            ).data,
        )

        # ---- Notify employee of shift assignment ----
        if assignment.employee.user_id:
            transaction.on_commit(lambda: notify(
                users=assignment.employee.user,
                event_code="ATTENDANCE_SHIFT_ASSIGNED",
                title="New shift assigned",
                body=(
                    f"You have been assigned to '{assignment.shift.name}' "
                    f"starting {assignment.effective_from}."
                ),
                reference_type="employee_shift_assignment",
                reference_id=assignment.id,
                priority="NORMAL",
            ))

        return self.success(
            "Shift assigned successfully.",
            EmployeeShiftAssignmentSerializer(
                assignment,
                context={"organization": organization},
            ).data,
            status.HTTP_201_CREATED,
        )


# =========================================================
# EMPLOYEE SHIFT ASSIGNMENT UPDATE
# =========================================================

class EmployeeShiftAssignmentUpdateAPIView(AttendanceBaseAPIView):
    required_perms = ("settings.manage",)

    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        assignment_id = request.data.get("assignment_id")

        if not assignment_id:
            return self.failure("assignment_id is required.")

        assignment = get_object_or_404(
            EmployeeShiftAssignment,
            id=assignment_id,
            organization=organization,
        )

        serializer = EmployeeShiftAssignmentSerializer(
            assignment,
            data=request.data,
            partial=True,
            context={
                "request": request,
                "organization": organization,
            },
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Invalid shift assignment.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_data = EmployeeShiftAssignmentSerializer(
            assignment, context={"organization": organization},
        ).data

        assignment = serializer.save()

        self.audit(
            request=request,
            action="UPDATE",
            module="ATTENDANCE",
            object_type="EmployeeShiftAssignment",
            object_id=assignment.id,
            description=(
                f"Shift assignment updated for "
                f"employee {assignment.employee.employee_code}."
            ),
            old_data=old_data,
            new_data=EmployeeShiftAssignmentSerializer(
                assignment, context={"organization": organization},
            ).data,
        )

        return self.success(
            "Shift assignment updated successfully.",
            EmployeeShiftAssignmentSerializer(
                assignment,
                context={"organization": organization},
            ).data,
        )


# =========================================================
# BULK ASSIGN ONE SHIFT TO MULTIPLE EMPLOYEES
# =========================================================

class EmployeeShiftAssignmentBulkAPIView(AttendanceBaseAPIView):
    required_perms = ("settings.manage",)

    @transaction.atomic
    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        employee_ids = request.data.get("employee_ids")
        shift_id = request.data.get("shift_id")
        effective_from = request.data.get("effective_from")
        effective_to = request.data.get("effective_to")

        if not isinstance(employee_ids, list) or not employee_ids:
            return self.failure(
                "employee_ids must be a non-empty list."
            )

        if not shift_id:
            return self.failure("shift_id is required.")

        try:
            effective_from = self.parse_date(
                effective_from, "effective_from"
            )
            effective_to = (
                self.parse_date(effective_to, "effective_to")
                if effective_to else None
            )

            if not effective_from:
                return self.failure("effective_from is required.")

            assignments = bulk_assign_shift(
                organization=organization,
                employee_ids=employee_ids,
                shift_id=shift_id,
                effective_from=effective_from,
                effective_to=effective_to,
                assigned_by=request.user,
            )

        except ValueError as exc:
            return self.failure(str(exc))

        serializer = EmployeeShiftAssignmentSerializer(
            assignments,
            many=True,
            context={"organization": organization},
        )

        self.audit(
            request=request,
            action="CREATE",
            module="ATTENDANCE",
            object_type="EmployeeShiftAssignment",
            object_id=None,
            description=(
                f"Bulk shift assign: {len(assignments)} employee(s) "
                f"to shift id {shift_id}."
            ),
            new_data={
                "created_count": len(assignments),
                "shift_id": shift_id,
                "effective_from": str(effective_from),
                "effective_to": (
                    str(effective_to) if effective_to else None
                ),
            },
        )

        # ---- Notify each employee of shift assignment ----
        recipient_users = []
        for a in assignments:
            if a.employee.user_id:
                recipient_users.append(a.employee.user)

        if recipient_users:
            transaction.on_commit(lambda: notify(
                users=recipient_users,
                event_code="ATTENDANCE_SHIFT_ASSIGNED",
                title="New shift assigned",
                body=(
                    f"You have been assigned to a new shift "
                    f"starting {effective_from}."
                ),
                reference_type="employee_shift_assignment_bulk",
                reference_id=None,
                priority="NORMAL",
            ))

        return self.success(
            "Shift assigned to employees successfully.",
            serializer.data,
            status.HTTP_201_CREATED,
        )


# =========================================================
# BULK ASSIGN A ROTATING SHIFT PATTERN
# =========================================================

class EmployeeShiftAssignmentPatternAPIView(AttendanceBaseAPIView):
    required_perms = ("settings.manage",)

    @transaction.atomic
    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        employee_ids = request.data.get("employee_ids")
        start_date = request.data.get("start_date")
        pattern = request.data.get("pattern")
        repetitions = request.data.get("repetitions", 1)
        auto_close_prior = request.data.get("auto_close_prior", False)

        if not isinstance(employee_ids, list) or not employee_ids:
            return self.failure(
                "employee_ids must be a non-empty list."
            )

        if not isinstance(pattern, list) or not pattern:
            return self.failure(
                "pattern must be a non-empty list."
            )

        if not isinstance(auto_close_prior, bool):
            return self.failure(
                "auto_close_prior must be true or false."
            )

        try:
            start_date = self.parse_date(start_date, "start_date")

            if not start_date:
                return self.failure("start_date is required.")

            if isinstance(repetitions, bool):
                return self.failure(
                    "repetitions must be a positive integer."
                )

            repetitions = int(repetitions)

            assignments = bulk_assign_shift_pattern(
                organization=organization,
                employee_ids=employee_ids,
                start_date=start_date,
                pattern=pattern,
                repetitions=repetitions,
                assigned_by=request.user,
                auto_close_prior=auto_close_prior,
            )

        except (ValueError, TypeError) as exc:
            return self.failure(str(exc))

        serializer = EmployeeShiftAssignmentSerializer(
            assignments,
            many=True,
            context={"organization": organization},
        )

        self.audit(
            request=request,
            action="CREATE",
            module="ATTENDANCE",
            object_type="EmployeeShiftAssignment",
            object_id=None,
            description=(
                f"Bulk rotating shift pattern assigned: "
                f"{len(assignments)} assignment(s)."
            ),
            new_data={
                "created_count": len(assignments),
                "start_date": str(start_date),
                "repetitions": repetitions,
                "pattern": pattern,
            },
        )

        # ---- Notify each employee of rotating shift pattern ----
        recipient_users = []
        for a in assignments:
            if a.employee.user_id:
                recipient_users.append(a.employee.user)

        if recipient_users:
            transaction.on_commit(lambda: notify(
                users=recipient_users,
                event_code="ATTENDANCE_SHIFT_ASSIGNED",
                title="New shift pattern assigned",
                body=(
                    f"You have been assigned a rotating shift pattern "
                    f"starting {start_date}."
                ),
                reference_type="employee_shift_assignment_pattern",
                reference_id=None,
                priority="NORMAL",
            ))

        return self.success(
            "Rotating shift pattern assigned successfully.",
            serializer.data,
            status.HTTP_201_CREATED,
        )


# =========================================================
# BULK CLOSE SHIFT ASSIGNMENTS
# =========================================================

class EmployeeShiftAssignmentBulkCloseAPIView(AttendanceBaseAPIView):
    required_perms = ("settings.manage",)

    @transaction.atomic
    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        assignment_ids = request.data.get("assignment_ids")
        effective_to = request.data.get("effective_to")

        if not isinstance(assignment_ids, list) or not assignment_ids:
            return self.failure(
                "assignment_ids must be a non-empty list."
            )

        try:
            effective_to = self.parse_date(
                effective_to, "effective_to"
            )

            if not effective_to:
                return self.failure("effective_to is required.")

        except ValueError as exc:
            return self.failure(str(exc))

        assignments = list(
            EmployeeShiftAssignment.objects.filter(
                organization=organization,
                id__in=assignment_ids,
            ).select_related("employee", "shift")
        )

        if len(assignments) != len(set(assignment_ids)):
            return self.failure(
                "One or more assignment IDs were not found "
                "in this organization."
            )

        # Validate every assignment before updating any of them.
        for assignment in assignments:
            if effective_to < assignment.effective_from:
                return self.failure(
                    f"End date cannot be before the start date for "
                    f"assignment {assignment.id}."
                )

            # CHANGED: Closing an open-ended assignment must not overlap
            # another assignment belonging to the same employee.
            if assignment.effective_to is None:
                other_conflict = EmployeeShiftAssignment.objects.filter(
                    organization=organization,
                    employee=assignment.employee,
                    effective_from__lte=effective_to,
                ).filter(
                    Q(effective_to__isnull=True)
                    | Q(effective_to__gte=assignment.effective_from)
                ).exclude(
                    id=assignment.id
                ).first()

                if other_conflict:
                    return self.failure(
                        f"Cannot close assignment {assignment.id} to "
                        f"{effective_to}: it would overlap assignment "
                        f"{other_conflict.id}."
                    )

            if (
                assignment.effective_to is not None
                and effective_to > assignment.effective_to
            ):
                return self.failure(
                    f"Assignment {assignment.id} already ends on "
                    f"{assignment.effective_to}; it cannot be extended "
                    "by this close operation."
                )

            attendance_exists = AttendanceRecord.objects.filter(
                organization=organization,
                employee=assignment.employee,
                shift=assignment.shift,
                work_date__gt=effective_to,
            ).exists()

            if attendance_exists:
                return self.failure(
                    f"Cannot close assignment {assignment.id}: "
                    "attendance records already exist after the "
                    "requested end date for this employee and shift."
                )

        for assignment in assignments:
            assignment.effective_to = effective_to
            assignment.save(
                update_fields=["effective_to", "updated_at"]
            )

        serializer = EmployeeShiftAssignmentSerializer(
            assignments,
            many=True,
            context={"organization": organization},
        )

        self.audit(
            request=request,
            action="UPDATE",
            module="ATTENDANCE",
            object_type="EmployeeShiftAssignment",
            object_id=None,
            description=(
                f"Bulk shift close: {len(assignments)} assignment(s) "
                f"closed as of {effective_to}."
            ),
            new_data={
                "closed_count": len(assignments),
                "effective_to": str(effective_to),
            },
        )

        return self.success(
            "Shift assignments closed successfully.",
            serializer.data,
        )


# =========================================================
# ATTENDANCE PUNCH
# Automatically checks in or checks out.
# organization_id is optional when the user has one
# active organization membership.
# =========================================================

class AttendancePunchAPIView(AttendanceBaseAPIView):

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        employee = get_employee_for_user(
            request.user,
            organization,
        )

        if not employee:
            return self.failure(
                "No active employee profile is linked to this user.",
                status.HTTP_404_NOT_FOUND,
            )

        serializer = AttendancePunchRequestSerializer(
            data=request.data,
            context={"organization": organization},
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Invalid attendance punch data.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            attendance, punch = process_attendance_punch(
                employee=employee,
                organization=organization,
                latitude=serializer.validated_data.get("latitude"),
                longitude=serializer.validated_data.get("longitude"),
                gps_accuracy_meters=(
                    serializer.validated_data.get(
                        "gps_accuracy_meters"
                    )
                ),
                selfie_file=serializer.validated_data.get("selfie"),
                recorded_by=request.user,
            )

        except ValueError as exc:
            return self.failure(str(exc))

        except Exception:
            # Log the exception in your production logging system.
            return self.failure(
                "Unable to process attendance punch. Please try again.",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        self.audit(
            request=request,
            action="CREATE",
            module="ATTENDANCE",
            object_type="AttendancePunch",
            object_id=punch.id,
            description=(
                f"{punch.punch_type} recorded for "
                f"employee {employee.employee_code} on "
                f"{attendance.work_date}."
            ),
            new_data={
                "punch_type": punch.punch_type,
                "punched_at": str(punch.punched_at),
                "attendance_id": attendance.id,
                "work_date": str(attendance.work_date),
            },
        )

        return self.success(
            (
                "Check-in recorded successfully."
                if punch.punch_type == "CHECK_IN"
                else "Check-out recorded successfully."
            ),
            {
                "punch": AttendancePunchSerializer(punch).data,
                "attendance": AttendanceRecordSerializer(
                    attendance
                ).data,
            },
            status.HTTP_201_CREATED,
        )


# =========================================================
# ATTENDANCE LIST
# Supports date, employee and status filters.
# =========================================================

class AttendanceListAPIView(AttendanceBaseAPIView):

    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        scope, error_response = self.attendance_scope(
            request, organization, request.data.get("scope"),
        )

        if error_response:
            return error_response

        queryset = scope.filter(AttendanceRecord.objects.filter(
            organization=organization,
        ).select_related(
            "employee",
            "shift",
        ).prefetch_related("punches"))

        employee_id = request.data.get("employee_id")
        status_filter = request.data.get("status")
        work_date = request.data.get("work_date")
        from_date = request.data.get("from_date")
        to_date = request.data.get("to_date")

        if employee_id:
            queryset = queryset.filter(employee_id=employee_id)

        if status_filter:
            queryset = queryset.filter(status=status_filter)

        try:
            if work_date:
                parsed_date = self.parse_date(work_date, "work_date")
                queryset = queryset.filter(work_date=parsed_date)

            if from_date:
                parsed_from = self.parse_date(from_date, "from_date")
                queryset = queryset.filter(work_date__gte=parsed_from)

            if to_date:
                parsed_to = self.parse_date(to_date, "to_date")
                queryset = queryset.filter(work_date__lte=parsed_to)

        except ValueError as exc:
            return self.failure(str(exc))

        if from_date and to_date and parsed_from > parsed_to:
            return self.failure(
                "from_date cannot be later than to_date."
            )

        # Batch 29: optional pagination (only when "page" is sent).
        from common.pagination import PaginationError, paginate
        try:
            queryset, pagination = paginate(request, queryset)
        except PaginationError as exc:
            return self.failure(str(exc))

        serializer = AttendanceRecordSerializer(
            queryset,
            many=True,
        )

        extra = {"scope_applied": scope.scope}
        if pagination:
            extra["pagination"] = pagination
        return self.success(
            "Attendance records fetched successfully.",
            serializer.data,
            extra=extra,
        )


# =========================================================
# MY ATTENDANCE
# Returns attendance belonging to the logged-in employee.
# =========================================================

class MyAttendanceListAPIView(AttendanceBaseAPIView):

    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        employee = get_employee_for_user(
            request.user,
            organization,
        )

        if not employee:
            return self.failure(
                "No active employee profile is linked to this user.",
                status.HTTP_404_NOT_FOUND,
            )

        queryset = AttendanceRecord.objects.filter(
            organization=organization,
            employee=employee,
        ).select_related(
            "shift",
        ).prefetch_related(
            "punches",
        )

        try:
            work_date = request.data.get("work_date")
            from_date = request.data.get("from_date")
            to_date = request.data.get("to_date")

            if work_date:
                queryset = queryset.filter(
                    work_date=self.parse_date(
                        work_date,
                        "work_date",
                    )
                )

            if from_date:
                queryset = queryset.filter(
                    work_date__gte=self.parse_date(
                        from_date,
                        "from_date",
                    )
                )

            if to_date:
                queryset = queryset.filter(
                    work_date__lte=self.parse_date(
                        to_date,
                        "to_date",
                    )
                )

            if from_date and to_date:
                parsed_from = self.parse_date(
                    from_date,
                    "from_date",
                )
                parsed_to = self.parse_date(
                    to_date,
                    "to_date",
                )

                if parsed_from > parsed_to:
                    return self.failure(
                        "from_date cannot be later than to_date."
                    )

        except ValueError as exc:
            return self.failure(str(exc))

        _rows, _pagination = page_or_cap(request, queryset)  # batch 52: page / safety cap
        serializer = AttendanceRecordSerializer(
            _rows,
            many=True,
        )

        _resp = self.success(
            "Your attendance fetched successfully.",
            serializer.data,
        )
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp


# =========================================================
# ATTENDANCE DETAIL
# Employees can view only their own attendance.
# Authorized organization managers can view organization records
# through the project's permission system.
# =========================================================

class AttendanceDetailAPIView(AttendanceBaseAPIView):

    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        attendance_id = request.data.get("attendance_id")

        if not attendance_id:
            return self.failure(
                "attendance_id is required.",
                status.HTTP_400_BAD_REQUEST,
            )

        attendance = get_object_or_404(
            AttendanceRecord.objects.select_related(
                "employee",
                "shift",
            ).prefetch_related(
                "punches",
            ),
            id=attendance_id,
            organization=organization,
        )

        # Own record, or a record inside the caller's team / organization
        # scope (attendance.view_team / attendance.view_all).
        scope, _error = self.attendance_scope(request, organization)

        if scope is None or not scope.allows(attendance.employee_id):
            return self.failure(
                "You do not have permission to view this attendance record.",
                status.HTTP_403_FORBIDDEN,
            )

        return self.success(
            "Attendance details fetched successfully.",
            AttendanceRecordSerializer(attendance).data,
        )


# =========================================================
# CREATE ATTENDANCE CORRECTION
# Employees can request corrections to their own attendance.
# Authorized managers may use this endpoint for their
# organization, subject to the project's permission system.
# =========================================================

class AttendanceCorrectionCreateAPIView(AttendanceBaseAPIView):

    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        attendance_id = request.data.get("attendance")

        if not attendance_id:
            return self.failure(
                "attendance is required.",
                status.HTTP_400_BAD_REQUEST,
            )

        attendance = get_object_or_404(
            AttendanceRecord.objects.select_related("employee"),
            id=attendance_id,
            organization=organization,
        )

        employee = get_employee_for_user(
            request.user,
            organization,
        )

        # Employees can only request corrections to their own attendance,
        # unless they hold attendance.correct (HR).
        if (
            employee
            and attendance.employee_id != employee.id
            and not has_perm(request, organization, "attendance.correct")
        ):
            return self.failure(
                "You can only request corrections to your own attendance.",
                status.HTTP_403_FORBIDDEN,
            )

        serializer = AttendanceCorrectionSerializer(
            data=request.data,
            context={
                "request": request,
                "organization": organization,
            },
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Invalid correction request.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Ensure the serializer resolved the same attendance record
        # that was validated against the organization above.
        validated_attendance = serializer.validated_data.get(
            "attendance"
        )

        if (
            validated_attendance is None
            or validated_attendance.id != attendance.id
        ):
            return self.failure(
                "Invalid attendance record.",
                status.HTTP_400_BAD_REQUEST,
            )

        try:
            correction = create_attendance_correction(
                attendance=attendance,
                field_name=serializer.validated_data["field_name"],
                new_value=serializer.validated_data["new_value"],
                reason=serializer.validated_data["reason"],
                requested_by=request.user,
                punch=serializer.validated_data.get("punch"),
            )

        except ValueError as exc:
            return self.failure(str(exc))

        self.audit(
            request=request,
            action="CREATE",
            module="ATTENDANCE",
            object_type="AttendanceCorrection",
            object_id=correction.id,
            description=(
                f"Correction submitted for "
                f"{attendance.employee.employee_code} on "
                f"{attendance.work_date} (field: {correction.field_name})."
            ),
            new_data={
                "field_name": correction.field_name,
                "new_value": correction.new_value,
                "attendance_id": attendance.id,
            },
        )

        # ---- Notify the people who can approve it (batch 4.2) ----
        approvers = get_approver_users(
            organization, attendance.employee, "attendance.approve_correction",
            team_code="attendance.view_team", all_code="attendance.view_all",
        )

        if approvers:
            transaction.on_commit(lambda: notify(
                users=approvers,
                event_code="ATTENDANCE_CORRECTION_SUBMITTED",
                title="Attendance correction request",
                body=(
                    f"{attendance.employee.employee_code} requested a "
                    f"correction for {attendance.work_date} "
                    f"(field: {correction.field_name})."
                ),
                reference_type="attendance_correction",
                reference_id=correction.id,
                priority="HIGH",
            ))

        return self.success(
            "Attendance correction submitted successfully.",
            AttendanceCorrectionSerializer(
                correction,
                context={
                    "organization": organization,
                },
            ).data,
            status.HTTP_201_CREATED,
        )


# =========================================================
# LIST CORRECTIONS BY DATE / EMPLOYEE / STATUS
# =========================================================

class AttendanceCorrectionListAPIView(AttendanceBaseAPIView):

    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        # queryset = AttendanceCorrection.objects.filter(
        #     attendance__organization=organization,
        # ).select_related(
        #     "attendance",
        #     "attendance__employee",
        #     "punch",
        # )

        scope, error_response = self.attendance_scope(
            request, organization, request.data.get("scope"),
        )

        if error_response:
            return error_response

        queryset = AttendanceCorrection.objects.filter(
            attendance__organization=organization,
        ).exclude(
            status="APPLIED",
            reviewed_by__isnull=True,
        )
        queryset = scope.filter(queryset, "attendance__employee_id").select_related(
            "attendance",
            "attendance__employee",
            "punch",
        )

        employee_id = request.data.get("employee_id")
        correction_status = request.data.get("status")
        work_date = request.data.get("work_date")
        from_date = request.data.get("from_date")
        to_date = request.data.get("to_date")

        if employee_id:
            queryset = queryset.filter(
                attendance__employee_id=employee_id
            )

        if correction_status:
            queryset = queryset.filter(status=correction_status)

        try:
            if work_date:
                queryset = queryset.filter(
                    attendance__work_date=self.parse_date(
                        work_date,
                        "work_date",
                    )
                )

            if from_date:
                queryset = queryset.filter(
                    attendance__work_date__gte=self.parse_date(
                        from_date,
                        "from_date",
                    )
                )

            if to_date:
                queryset = queryset.filter(
                    attendance__work_date__lte=self.parse_date(
                        to_date,
                        "to_date",
                    )
                )

        except ValueError as exc:
            return self.failure(str(exc))

        _rows, _pagination = page_or_cap(request, queryset)  # batch 52: page / safety cap
        serializer = AttendanceCorrectionSerializer(
            _rows,
            many=True,
            context={"organization": organization},
        )

        _resp = self.success(
            "Attendance corrections fetched successfully.",
            serializer.data,
            extra={"scope_applied": scope.scope},
        )
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp


# =========================================================
# REVIEW CORRECTION
# =========================================================

class AttendanceCorrectionReviewAPIView(AttendanceBaseAPIView):
    # Batch 28: attendance.approve_final for stage 2 when the organization uses 2 levels.
    required_perms = ("attendance.approve_correction", "attendance.approve_final")

    @transaction.atomic
    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        correction_id = request.data.get("correction_id")
        approve = request.data.get("approve")
        review_note = request.data.get("review_note", "")

        if not correction_id:
            return self.failure("correction_id is required.")

        if not isinstance(approve, bool):
            return self.failure(
                "approve must be a boolean: true or false."
            )

        correction = get_object_or_404(
            AttendanceCorrection.objects.select_related(
                "attendance",
                "attendance__employee",
            ),
            id=correction_id,
            attendance__organization=organization,
        )

        scope, error_response = self.attendance_scope(request, organization)

        if error_response:
            return error_response

        if scope.employee and correction.attendance.employee_id == scope.employee.id:
            return own_request_denied()

        if not scope.allows(correction.attendance.employee_id):
            return out_of_scope_denied()

        # Batch 28: approval engine (1 or 2 levels). A missed-day pair is one request.
        from app.approvals import engine as approvals
        from .serializers import correction_approval_key
        sid = transaction.savepoint()
        gate = None
        if correction.status == "PENDING":
            emp = correction.attendance.employee
            try:
                gate = approvals.review_gate(
                    request, organization, "ATTENDANCE_REQUEST", correction_approval_key(correction),
                    employee=emp, approve=approve, note=review_note,
                    summary=f"{emp.employee_code}: {correction.field_name} on {correction.attendance.work_date}",
                )
            except approvals.ApprovalError as exc:
                transaction.savepoint_rollback(sid)
                return self.failure(str(exc), exc.http_status)
            if not gate.final:
                approvals.notify_final_approvers(organization, gate.request, emp)
                return self.success(gate.message, AttendanceCorrectionSerializer(correction).data)

        try:
            correction = review_attendance_correction(
                correction=correction,
                reviewed_by=request.user,
                approve=approve,
                review_note=review_note,
            )
            if gate:
                gate.close()
        except ValueError as exc:
            transaction.savepoint_rollback(sid)
            return self.failure(str(exc))

        self.audit(
            request=request,
            action="UPDATE",
            module="ATTENDANCE",
            object_type="AttendanceCorrection",
            object_id=correction.id,
            description=(
                f"Correction {correction.id} "
                f"{'approved' if approve else 'rejected'} "
                f"(field: {correction.field_name})."
            ),
            old_data={"status": "PENDING"},
            new_data={
                "status": correction.status,
                "review_note": review_note,
            },
        )

        # ---- Notify employee of review outcome ----
        if correction.attendance.employee.user_id:
            if approve:
                notification_title = "Attendance correction approved"
                notification_body = (
                    f"Your correction for "
                    f"{correction.attendance.work_date} was approved."
                )
            else:
                notification_title = "Attendance correction rejected"
                notification_body = (
                    f"Your correction for "
                    f"{correction.attendance.work_date} was rejected."
                )
                if review_note:
                    notification_body += f" Reason: {review_note}"

            transaction.on_commit(lambda: notify(
                users=correction.attendance.employee.user,
                event_code="ATTENDANCE_CORRECTION_REVIEWED",
                title=notification_title,
                body=notification_body,
                reference_type="attendance_correction",
                reference_id=correction.id,
                priority="HIGH",
            ))

        data = AttendanceCorrectionSerializer(
            correction,
            context={"organization": organization},
        ).data
        paired_id = getattr(correction, "paired_correction_id", None)
        if paired_id:
            # Batch 14: missed-day request, the check-in / check-out pair
            # was reviewed together.
            data["paired_correction_id"] = paired_id

        return self.success("Correction reviewed successfully.", data)


# =========================================================
# BULK MARK ABSENT
# =========================================================

class AttendanceBulkMarkAbsentAPIView(AttendanceBaseAPIView):
    required_perms = ("attendance.correct",)

    @transaction.atomic
    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        from_date_raw = request.data.get("from_date")
        to_date_raw = request.data.get("to_date")
        employee_ids = request.data.get("employee_ids")

        try:
            from_date = self.parse_date(from_date_raw, "from_date")
            to_date = self.parse_date(to_date_raw, "to_date")
        except ValueError as exc:
            return self.failure(str(exc))

        if from_date is None or to_date is None:
            return self.failure(
                "from_date and to_date are required (YYYY-MM-DD)."
            )

        if from_date > to_date:
            return self.failure(
                "from_date cannot be after to_date."
            )

        if employee_ids is not None:
            if not isinstance(employee_ids, list) or not employee_ids:
                return self.failure(
                    "employee_ids must be a non-empty list when provided."
                )

        try:
            result = bulk_mark_absent(
                organization=organization,
                from_date=from_date,
                to_date=to_date,
                employee_ids=employee_ids,
                marked_by=request.user,
            )
        except ValueError as exc:
            return self.failure(str(exc))
        except Exception:
            return self.failure(
                "Unable to bulk-mark absent attendance.",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        self.audit(
            request=request,
            action="CREATE",
            module="ATTENDANCE",
            object_type="AttendanceRecord",
            object_id=None,
            description=(
                f"Bulk absent mark: {result['created_count']} created, "
                f"{result['skipped_existing']} existed, "
                f"{result['skipped_non_working']} non-working days."
            ),
            new_data={
                "from_date": str(from_date),
                "to_date": str(to_date),
                "created_count": result["created_count"],
                "employees_processed": result["employees_processed"],
            },
        )

        return self.success(
            (
                f"Bulk absent mark completed: "
                f"{result['created_count']} created, "
                f"{result['skipped_existing']} already existed, "
                f"{result['skipped_non_working']} non-working days."
            ),
            result,
            (
                status.HTTP_201_CREATED
                if result["created_count"] > 0
                else status.HTTP_200_OK
            ),
        )



# =========================================================
# Face Verification
# =========================================================

class FaceRecognitionAPIView(AttendanceBaseAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        employee = get_employee_for_user(
            request.user,
            organization,
        )

        if not employee:
            return self.failure(
                "No active employee profile is linked to this user.",
                status.HTTP_404_NOT_FOUND,
            )

        selfie_file = request.FILES.get("selfie")

        if not selfie_file:
            return self.failure(
                "Upload a selfie using the 'selfie' field.",
                status.HTTP_400_BAD_REQUEST,
            )

        try:
            result = verify_employee_face(
                employee=employee,
                selfie_file=selfie_file,
            )

        except FaceVerificationError as exc:
            return self.failure(
                str(exc),
                status.HTTP_400_BAD_REQUEST,
            )

        if not result["verified"]:
            return self.failure(
                "Face does not match your registered profile photo.",
                status.HTTP_400_BAD_REQUEST,
            )

        self.audit(
            request=request,
            action="OTHER",
            module="ATTENDANCE",
            object_type="FaceVerification",
            object_id=employee.id,
            description=(
                f"Face verification success for "
                f"employee {employee.employee_code}."
            ),
            new_data={
                "similarity": round(result["similarity"], 4),
            },
        )

        return Response(
            {
                "status": True,
                "message": "Face recognized successfully.",
                "data": {
                    "verified": True,
                    "employee_code": employee.employee_code,
                    "similarity": round(
                        result["similarity"], 4
                    ),
                },
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# MY ATTENDANCE DIRECT CORRECTION
# Employee can directly correct their own historical timings.
# =========================================================

class MyAttendanceCorrectionAPIView(AttendanceBaseAPIView):

    @transaction.atomic
    def post(self, request):

        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        employee = get_employee_for_user(
            request.user,
            organization,
        )

        if not employee:
            return self.failure(
                "No active employee profile is linked to this user.",
                status.HTTP_404_NOT_FOUND,
            )

        attendance_id = request.data.get("attendance_id")
        check_in_value = request.data.get("check_in")
        check_out_value = request.data.get("check_out")
        reason = str(request.data.get("reason", "")).strip()

        if not attendance_id:
            return self.failure("attendance_id is required.")

        if check_in_value is None and check_out_value is None:
            return self.failure(
                "Provide check_in or check_out to correct attendance."
            )

        if not reason:
            return self.failure("Correction reason is required.")

        attendance = get_object_or_404(
            AttendanceRecord.objects.select_for_update(),
            id=attendance_id,
            organization=organization,
            employee=employee,
        )

        def parse_datetime(value, field_name):

            if value in (None, ""):
                return None

            try:
                parsed_value = datetime.fromisoformat(
                    str(value).replace("Z", "+00:00")
                )
            except (TypeError, ValueError):
                raise ValueError(
                    f"{field_name} must be a valid ISO 8601 datetime."
                )

            if timezone.is_naive(parsed_value):
                parsed_value = timezone.make_aware(
                    parsed_value,
                    timezone.get_current_timezone(),
                )

            return parsed_value

        try:
            new_check_in = (
                parse_datetime(check_in_value, "check_in")
                if check_in_value is not None
                else attendance.check_in
            )

            new_check_out = (
                parse_datetime(check_out_value, "check_out")
                if check_out_value is not None
                else attendance.check_out
            )

        except ValueError as exc:
            return self.failure(str(exc))

        if new_check_in and new_check_out:
            if new_check_out <= new_check_in:
                return self.failure(
                    "Check-out must be later than check-in."
                )

        corrections = []

        correction_values = [
            (
                "CHECK_IN",
                "check_in",
                attendance.check_in,
                new_check_in,
                check_in_value is not None,
            ),
            (
                "CHECK_OUT",
                "check_out",
                attendance.check_out,
                new_check_out,
                check_out_value is not None,
            ),
        ]

        for field_name, model_field, old_value, new_value, supplied in correction_values:

            if not supplied:
                continue

            if old_value == new_value:
                continue

            if new_value is None:
                return self.failure(
                    f"{model_field} cannot be cleared through this API."
                )

            # Save the correction history as immediately applied.
            correction = AttendanceCorrection.objects.create(
                attendance=attendance,
                field_name=field_name,
                old_value=old_value.isoformat() if old_value else None,
                new_value=new_value.isoformat(),
                reason=reason,
                status="APPLIED",
                requested_by=request.user,
            )

            # Keep the corresponding punch record synchronized.
            punch, _ = AttendancePunch.objects.update_or_create(
                attendance=attendance,
                punch_type=field_name,
                defaults={
                    "punched_at": new_value,
                    "recorded_by": request.user,
                    "is_manual": True,
                    "verification_status": "MANUAL",
                    "verification_details": {
                        "source": "employee_direct_correction",
                        "correction_id": correction.id,
                        "reason": reason,
                    },
                },
            )

            correction.punch = punch
            correction.save(update_fields=["punch", "updated_at"])

            setattr(attendance, model_field, new_value)

            corrections.append({
                "field": field_name,
                "old_value": old_value.isoformat() if old_value else None,
                "new_value": new_value.isoformat(),
                "correction_id": correction.id,
            })

        if not corrections:
            return self.failure(
                "No attendance changes were provided."
            )

        attendance.updated_by = request.user
        attendance.save()

        # Recalculate PRESENT / HALF_DAY using existing attendance rules.
        calculate_attendance(attendance)

        attendance.refresh_from_db()

        self.audit(
            organization=organization,
            user=request.user,
            action="UPDATE",
            module="ATTENDANCE",
            description=(
                f"Employee directly corrected attendance "
                f"for {attendance.work_date}."
            ),
        )

        return self.success(
            "Attendance corrected successfully.",
            {
                "attendance": AttendanceRecordSerializer(
                    attendance,
                    context={"request": request},
                ).data,
                "corrections": corrections,
            },
        )


# =========================================================
# MY SHIFT ASSIGNMENTS (EMPLOYEE)
# =========================================================
class MyShiftAssignmentListAPIView(AttendanceBaseAPIView):

    def post(self, request):
        organization, error_response = self.get_organization(request)

        if error_response:
            return error_response

        employee = get_employee_for_user(
            request.user,
            organization,
        )

        if not employee:
            return self.failure(
                "No active employee profile is linked to this user.",
                status.HTTP_404_NOT_FOUND,
            )

        attendance_settings = get_attendance_settings(organization)
        today = timezone.localdate()

        include_inactive = request.data.get("include_inactive", False)

        if isinstance(include_inactive, str):
            include_inactive = (
                include_inactive.lower() in ("true", "1", "yes")
            )

        queryset = (
            EmployeeShiftAssignment.objects
            .filter(
                organization=organization,
                employee=employee,
            )
            .select_related("shift")
            .order_by("-effective_from")
        )

        if not include_inactive:
            queryset = queryset.filter(
                Q(effective_to__isnull=True)
                | Q(effective_to__gte=today)
            )

        date_from = request.data.get("date_from")
        date_to = request.data.get("date_to")

        try:
            if date_from:
                queryset = queryset.filter(
                    effective_from__gte=self.parse_date(
                        date_from,
                        "date_from",
                    )
                )

            if date_to:
                queryset = queryset.filter(
                    effective_from__lte=self.parse_date(
                        date_to,
                        "date_to",
                    )
                )

        except ValueError as exc:
            return self.failure(str(exc))

        assignments = list(queryset)

        context = {
            "request": request,
            "organization": organization,
            "attendance_settings": attendance_settings,
        }

        serializer = MyShiftAssignmentSerializer(
            assignments,
            many=True,
            context=context,
        )

        # Pick the single row that is active today, if any.
        current_row = next(
            (
                row for row in serializer.data
                if row["is_current"]
            ),
            None,
        )

        return self.success(
            "Your shift assignments fetched successfully.",
            {
                "employee_id": employee.id,
                "employee_code": employee.employee_code,
                "employee_name": (
                    f"{employee.first_name} "
                    f"{employee.middle_name or ''} "
                    f"{employee.last_name}"
                ).replace("  ", " ").strip(),
                "current_shift": current_row,
                "assignments": serializer.data,
                # Batch 25: approved one-day swaps from today on.
                "upcoming_swaps": _upcoming_swaps(organization, employee),
            },
        )


def _upcoming_swaps(organization, employee):
    from .models import ShiftSwapRequest
    from .serializers import ShiftSwapRequestSerializer
    swaps = (
        ShiftSwapRequest.objects.filter(organization=organization, status="APPROVED",
                                        swap_date__gte=timezone.localdate())
        .filter(Q(requester=employee) | Q(peer=employee))
        .select_related("requester", "peer", "requester_shift", "peer_shift",
                        "requester__branch", "peer__branch", "requester__department_ref",
                        "peer__department_ref", "reviewed_by", "cancelled_by")
        .order_by("swap_date")
    )
    rows = []
    for s in swaps:
        mine = s.peer_shift if s.requester_id == employee.id else s.requester_shift
        rows.append({
            "swap_id": s.id,
            "swap_date": s.swap_date,
            "shift": ShiftSwapRequestSerializer._shift(mine),
            "with_employee": ShiftSwapRequestSerializer._employee(s.peer if s.requester_id == employee.id else s.requester),
        })
    return rows


# =========================================================
# =========================================================
# ATTENDANCE DEVICES (kiosk) — admin side
# perm: attendance.device_manage
# =========================================================
# =========================================================

import hashlib
import secrets
import string
from datetime import timedelta

KIOSK_MAX_FAILED_LOGINS = 5
KIOSK_LOCK_MINUTES = 15
_PASSWORD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"   # no 0/O/1/l/I


def generate_device_password():
    """e.g. k8Rm-42Tx-9pQa (12 characters in 3 groups, easy to read and type)."""
    return "-".join("".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(4)) for _ in range(3))


def generate_device_code():
    alphabet = string.ascii_uppercase + string.digits
    while True:
        code = "KSK-" + "".join(secrets.choice(alphabet) for _ in range(6))
        if not AttendanceDevice.objects.filter(device_code=code).exists():
            return code


def hash_device_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return forwarded.split(",")[0].strip()[:45]
    return (request.META.get("REMOTE_ADDR") or "")[:45] or None


class AttendanceDeviceBaseAPIView(AttendanceBaseAPIView):
    required_perms = ("attendance.device_manage",)

    def get_device(self, request, organization, active_only=False):
        device_id = request.data.get("device_id")
        if not device_id:
            return None, self.failure("device_id is required.")
        qs = AttendanceDevice.objects.filter(pk=device_id, organization=organization).select_related("branch")
        if active_only:
            qs = qs.filter(is_active=True)
        device = qs.first()
        if device is None:
            return None, self.failure("Device not found.", status.HTTP_404_NOT_FOUND)
        return device, None

    def resolve_branch(self, organization, data):
        from app.accounts.models import Branch

        value = data.get("branch_id")
        if value in (None, "", "null"):
            return None, None
        branch = Branch.objects.filter(pk=value, organization=organization, is_active=True).first()
        if branch is None:
            return None, Response(
                {"status": False, "message": "Validation failed.",
                 "errors": {"branch_id": ["Active branch not found."]}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return branch, None

    def code_taken(self, code, exclude_id=None):
        qs = AttendanceDevice.objects.filter(device_code__iexact=code)
        if exclude_id:
            qs = qs.exclude(pk=exclude_id)
        return qs.exists()

    def invalid(self, errors):
        return Response({"status": False, "message": "Validation failed.", "errors": errors},
                        status=status.HTTP_400_BAD_REQUEST)


# =========================================================
# DEVICE — CREATE
# =========================================================

class AttendanceDeviceCreateAPIView(AttendanceDeviceBaseAPIView):

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        serializer = AttendanceDeviceWriteSerializer(data=request.data)
        if not serializer.is_valid():
            return self.invalid(serializer.errors)
        data = serializer.validated_data

        branch, error_response = self.resolve_branch(organization, data)
        if error_response:
            return error_response
        code = (data.get("device_code") or "").strip().upper() or generate_device_code()
        if self.code_taken(code):
            return self.invalid({"device_code": ["This device code is already in use."]})

        device = AttendanceDevice.objects.create(
            organization=organization, branch=branch, name=data["name"].strip(), device_code=code,
            password=generate_device_password(), notes=(data.get("notes") or "").strip() or None,
            created_by=request.user, updated_by=request.user,
        )
        self.audit(
            request=request, action="CREATE", module="ATTENDANCE", object_type="AttendanceDevice",
            object_id=device.id, description=f"Attendance device {device.device_code} created.",
            new_data={"name": device.name, "device_code": device.device_code, "branch_id": device.branch_id},
        )
        return self.success("Device created.", AttendanceDeviceSerializer(device).data, status.HTTP_201_CREATED)


# =========================================================
# DEVICE — LIST (password included)
# =========================================================

class AttendanceDeviceListAPIView(AttendanceDeviceBaseAPIView):

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        data = request.data
        qs = AttendanceDevice.objects.filter(organization=organization).select_related("branch")
        if str(data.get("include_inactive", "")).lower() not in ("true", "1", "yes"):
            qs = qs.filter(is_active=True)
        if data.get("branch_id"):
            qs = qs.filter(branch_id=data.get("branch_id"))
        search = (data.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(device_code__icontains=search))
        return self.success("Devices fetched.", AttendanceDeviceSerializer(qs.order_by("name"), many=True).data)


# =========================================================
# DEVICE — UPDATE
# =========================================================

class AttendanceDeviceUpdateAPIView(AttendanceDeviceBaseAPIView):

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        device, error_response = self.get_device(request, organization)
        if error_response:
            return error_response
        serializer = AttendanceDeviceWriteSerializer(data=request.data, partial=True)
        if not serializer.is_valid():
            return self.invalid(serializer.errors)
        data = serializer.validated_data
        old = AttendanceDeviceSerializer(device).data

        if "name" in data:
            device.name = data["name"].strip()
        if "notes" in data:
            device.notes = (data.get("notes") or "").strip() or None
        if "branch_id" in data:
            device.branch, error_response = self.resolve_branch(organization, data)
            if error_response:
                return error_response
        if data.get("device_code"):
            code = data["device_code"].strip().upper()
            if code != device.device_code:
                if self.code_taken(code, exclude_id=device.pk):
                    return self.invalid({"device_code": ["This device code is already in use."]})
                device.device_code = code
                device.token_hash = None          # the tablet must log in with the new code
                device.token_issued_at = None
        if str(request.data.get("is_active", "")).lower() in ("true", "1", "yes"):
            device.is_active = True
        device.updated_by = request.user
        device.save()
        self.audit(
            request=request, action="UPDATE", module="ATTENDANCE", object_type="AttendanceDevice",
            object_id=device.id, description=f"Attendance device {device.device_code} updated.",
            old_data={k: old[k] for k in ("name", "device_code", "branch", "notes", "is_active")},
            new_data={"name": device.name, "device_code": device.device_code, "branch_id": device.branch_id,
                      "is_active": device.is_active},
        )
        return self.success("Device updated.", AttendanceDeviceSerializer(device).data)


# =========================================================
# DEVICE — RESET PASSWORD (also logs the tablet out)
# =========================================================

class AttendanceDeviceResetPasswordAPIView(AttendanceDeviceBaseAPIView):

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        device, error_response = self.get_device(request, organization)
        if error_response:
            return error_response
        device.password = generate_device_password()
        device.token_hash = None
        device.token_issued_at = None
        device.failed_logins = 0
        device.locked_until = None
        device.updated_by = request.user
        device.save()
        self.audit(
            request=request, action="UPDATE", module="ATTENDANCE", object_type="AttendanceDevice",
            object_id=device.id, description=f"Attendance device {device.device_code} password reset.",
        )
        return self.success("Password reset. The device must log in again.", AttendanceDeviceSerializer(device).data)


# =========================================================
# DEVICE — DEACTIVATE (logs the tablet out)
# =========================================================

class AttendanceDeviceDeactivateAPIView(AttendanceDeviceBaseAPIView):

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        device, error_response = self.get_device(request, organization, active_only=True)
        if error_response:
            return error_response
        wipe = str(request.data.get("wipe", "")).lower() in ("true", "1", "yes")      # batch 68: block and wipe
        if wipe:
            device.wipe_token_hash = device.token_hash
            device.wipe_requested_at, device.wiped_at = timezone.now(), None
        device.is_active = False
        device.token_hash = None
        device.token_issued_at = None
        device.updated_by = request.user
        device.save()
        self.audit(
            request=request, action="DELETE", module="ATTENDANCE", object_type="AttendanceDevice",
            object_id=device.id, description=f"Attendance device {device.device_code} deactivated"
                                             + (" (block and wipe)." if wipe else "."),
        )
        return self.success("Device blocked. It deletes its data on its next contact." if wipe
                            else "Device deactivated.")


# =========================================================
# =========================================================
# KIOSK — no user login. Device token in "Authorization: Device <token>"
# =========================================================
# =========================================================

class KioskBaseAPIView(APIView):
    authentication_classes = []        # device token, not a user JWT
    permission_classes = []
    throttle_classes = []              # one tablet = many punches from one IP; device token protects it
    parser_classes = [JSONParser, FormParser, MultiPartParser]

    def fail(self, message, http_status=status.HTTP_400_BAD_REQUEST, errors=None):
        body = {"status": False, "message": message}
        if errors:
            body["errors"] = errors
        return Response(body, status=http_status)

    def get_device(self, request):
        header = request.META.get("HTTP_AUTHORIZATION", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "device" or not token.strip():
            return None, self.fail("Device not logged in.", status.HTTP_401_UNAUTHORIZED)
        device = (
            AttendanceDevice.objects.filter(token_hash=hash_device_token(token.strip()))
            .select_related("organization", "branch").first()
        )
        if device is None:
            # Batch 68: a blocked device (block and wipe) learns it must delete its data.
            hit = AttendanceDevice.objects.filter(wipe_token_hash=hash_device_token(token.strip())).first()
            if hit is not None:
                if request.data.get("wiped") in (True, "true", "1") and not hit.wiped_at:
                    AttendanceDevice.objects.filter(pk=hit.pk).update(wiped_at=timezone.now())
                return None, Response({"status": False, "message": "This kiosk was blocked. Its data must be deleted.",
                                       "data": {"reason": "DEVICE_BLOCKED", "wipe": True}},
                                      status=status.HTTP_401_UNAUTHORIZED)
            return None, self.fail("Device session ended. Log in again.", status.HTTP_401_UNAUTHORIZED)
        if not device.is_active or not getattr(device.organization, "is_active", True):
            return None, self.fail("Device is inactive.", status.HTTP_401_UNAUTHORIZED)
        return device, None

    def service_down(self, service="face", message="Face check is not available right now. Try again shortly."):
        """Batch 68: one shape for 'this feature is down' (the app may switch to offline mode)."""
        return Response({"status": False, "message": message, "data": {"reason": "SERVICE_DOWN", "service": service}},
                        status=status.HTTP_503_SERVICE_UNAVAILABLE)


# =========================================================
# KIOSK — LOGIN
# =========================================================

class KioskLoginThrottle(AnonRateThrottle):
    """Kiosk login only: device password guessing is also locked after 5 tries (423)."""
    scope = "kiosk_login"
    rate = "30/minute"


class KioskLoginAPIView(KioskBaseAPIView):
    throttle_classes = [KioskLoginThrottle]

    def post(self, request):
        serializer = KioskLoginSerializer(data=request.data)
        if not serializer.is_valid():
            return self.fail("Validation failed.", errors=serializer.errors)
        code = serializer.validated_data["device_code"].strip()
        password = serializer.validated_data["password"]
        now = timezone.now()

        with transaction.atomic():
            device = (
                AttendanceDevice.objects.select_for_update()
                .filter(device_code__iexact=code).select_related("organization", "branch").first()
            )
            if device is None:
                return self.fail("Invalid device code or password.")
            if device.locked_until and device.locked_until > now:
                minutes = max(int((device.locked_until - now).total_seconds() // 60) + 1, 1)
                return self.fail(f"Too many attempts. Try again in {minutes} minutes.", status.HTTP_423_LOCKED)
            if not secrets.compare_digest(device.password, password):
                device.failed_logins += 1
                fields = ["failed_logins"]
                if device.failed_logins >= KIOSK_MAX_FAILED_LOGINS:
                    device.locked_until = now + timedelta(minutes=KIOSK_LOCK_MINUTES)
                    device.failed_logins = 0
                    fields.append("locked_until")
                device.save(update_fields=fields)
                return self.fail("Invalid device code or password.")
            if not device.is_active or not getattr(device.organization, "is_active", True):
                return self.fail("Device is inactive.", status.HTTP_403_FORBIDDEN)

            token = "dvc_" + secrets.token_urlsafe(36)
            device.token_hash = hash_device_token(token)
            device.token_issued_at = now
            device.failed_logins = 0
            device.locked_until = None
            device.last_login_at = now
            device.last_seen_at = now
            device.last_ip = client_ip(request)
            device.save(update_fields=["token_hash", "token_issued_at", "failed_logins", "locked_until",
                                       "last_login_at", "last_seen_at", "last_ip", "updated_at"])

        org = device.organization
        logo = None
        try:
            logo = org.logo.url if getattr(org, "logo", None) else None
        except Exception:
            logo = None
        return Response({
            "status": True,
            "message": "Device logged in.",
            "data": {
                "token": token,
                "device": {"id": device.id, "name": device.name, "device_code": device.device_code,
                           "branch": {"id": device.branch_id, "name": device.branch.name} if device.branch else None},
                "organization": {"id": org.id, "name": org.organization_name, "logo": logo},
                "config": kiosk_config(device, request),              # batch 63
            },
        }, status=status.HTTP_200_OK)


# =========================================================
# KIOSK — PUNCH (same rules as the mobile punch)
# =========================================================

class KioskPunchAPIView(KioskBaseAPIView):

    def post(self, request):
        device, error_response = self.get_device(request)
        if error_response:
            return error_response
        organization = device.organization

        serializer = KioskPunchRequestSerializer(data=request.data, context={"organization": organization})
        if not serializer.is_valid():
            return self.fail("Invalid attendance punch data.", errors=serializer.errors)
        data = serializer.validated_data

        # Batch 63: face-only kiosk — no code: the face picks the person
        st = get_attendance_settings(organization)
        code = (data.get("employee_code") or "").strip()
        match = None
        if code:
            if getattr(st, "kiosk_face_identify", False) and not getattr(st, "kiosk_code_fallback", True):
                return self.fail("Typing the employee code is switched off. Look at the camera.",
                                 errors={"reason": ["CODE_NOT_ALLOWED"]})
            employee = Employee.objects.filter(
                organization=organization, employee_code__iexact=code, is_active=True,
            ).first()
        else:
            if not getattr(st, "kiosk_face_identify", False):
                return self.fail("Validation failed.", errors={"employee_code": ["Required."]})
            if not data.get("selfie"):
                return self.fail("Validation failed.", errors={"selfie": ["Take the photo to find who you are."]})
            if getattr(st, "kiosk_liveness_required", True) and not data.get("liveness_passed"):
                return self.fail("Blink or turn your head when the kiosk asks, then try again.",
                                 errors={"reason": ["LIVENESS_REQUIRED"]})
            from .face import identify as _fi
            branch_id = device.branch_id if getattr(st, "kiosk_match_scope", "BRANCH") == "BRANCH" else None
            try:
                emp_id, score, second = _fi.identify(
                    organization, data["selfie"], branch_id=branch_id,
                    threshold=float(st.kiosk_identify_threshold) / 100.0,
                    margin=float(st.kiosk_identify_margin) / 100.0)
            except _fi.NoMatch as exc:
                if exc.reason == "SERVICE_DOWN":                       # batch 68
                    return self.service_down()
                return Response({"status": False, "message": exc.message,
                                 "errors": {"reason": [exc.reason]},
                                 "data": {"code_fallback": bool(getattr(st, "kiosk_code_fallback", True)),
                                          "config_version": kiosk_config_version(st, device)}},
                                status=status.HTTP_422_UNPROCESSABLE_ENTITY)
            employee = Employee.objects.filter(organization=organization, pk=emp_id, is_active=True).first()
            match = {"score": round(score, 4), "second_score": round(second, 4), "by": "FACE"}
        if employee is None:
            return self.fail("Employee not found.", status.HTTP_404_NOT_FOUND)
        before = AttendanceRecord.objects.filter(organization=organization, employee=employee,
                                                 work_date__gte=timezone.localdate() - timedelta(days=1)) \
            .values("id", "work_date", "status", "entry_source", "manual_note").order_by("-work_date").first()

        try:
            with transaction.atomic():     # a rejected punch leaves nothing behind
                attendance, punch = process_attendance_punch(
                    employee=employee,
                    organization=organization,
                    latitude=data.get("latitude"),
                    longitude=data.get("longitude"),
                    gps_accuracy_meters=data.get("gps_accuracy_meters"),
                    selfie_file=data.get("selfie"),
                    recorded_by=None,
                    expected_punch_type=None if data["punch_type"] == "AUTO" else data["punch_type"],
                    extra_details={"source": "KIOSK", "device_id": device.id, "device_name": device.name,
                                   "device_code": device.device_code,
                                   **({"identified_by": "FACE", "identify_score": match["score"]} if match else {})},
                )
        except ValueError as exc:
            return self.fail(str(exc))
        except Exception:
            return self.fail("Unable to process attendance punch. Please try again.",
                             status.HTTP_500_INTERNAL_SERVER_ERROR)

        AttendanceDevice.objects.filter(pk=device.pk).update(last_seen_at=timezone.now(), last_ip=client_ip(request))
        try:
            log_activity(
                request=None, user=None, action="CREATE", module="ATTENDANCE", object_type="AttendancePunch",
                object_id=punch.id,
                description=(f"{punch.punch_type} recorded for employee {employee.employee_code} on "
                             f"{attendance.work_date} at kiosk {device.device_code}."),
                new_data={"punch_type": punch.punch_type, "punched_at": str(punch.punched_at),
                          "attendance_id": attendance.id, "device_id": device.id},
            )
        except Exception:
            pass

        try:
            photo = employee.profile_photo.url if employee.profile_photo else None
        except Exception:
            photo = None
        return Response({
            "status": True,
            "message": ("Check-in recorded successfully." if punch.punch_type == "CHECK_IN"
                        else "Check-out recorded successfully."),
            "data": {
                "employee": {"id": employee.id, "employee_code": employee.employee_code,
                             "name": " ".join(p for p in [employee.first_name, employee.last_name] if p),
                             "photo": photo},
                "punch": AttendancePunchSerializer(punch).data,
                "attendance": AttendanceRecordSerializer(attendance).data,
                # batch 63
                "identified": match,
                "undo_token": kiosk_undo_token(device, punch, attendance, before),
                "undo_seconds": int(getattr(st, "kiosk_undo_seconds", 30) or 0),
                "config_version": kiosk_config_version(st, device),
                "roster_version": _roster_version(device, st),          # batch 68
            },
        }, status=status.HTTP_201_CREATED)


# =========================================================
# =========================================================
# BATCH 14 — MISSED DAY REQUEST / WITHDRAW A PENDING CORRECTION
# =========================================================
# =========================================================

class AttendanceMissedDayRequestAPIView(AttendanceBaseAPIView):
    """
    Employee forgot to punch for a whole day (no check-in, no check-out).
    Creates two PENDING corrections (CHECK_IN + CHECK_OUT) reviewed together
    through corrections/review/. HR with attendance.correct may send
    employee_id for someone else.
    """

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response
        data = request.data

        own = get_employee_for_user(request.user, organization)
        employee = own
        if data.get("employee_id") and (own is None or str(data.get("employee_id")) != str(own.id)):
            if not has_perm(request, organization, "attendance.correct"):
                return self.failure("You can only request attendance for yourself.", status.HTTP_403_FORBIDDEN)
            employee = Employee.objects.filter(
                pk=data.get("employee_id"), organization=organization, is_active=True,
            ).first()
            if employee is None:
                return self.failure("Employee not found.", status.HTTP_404_NOT_FOUND)
        if employee is None:
            return self.failure("No active employee profile is linked to this user.", status.HTTP_404_NOT_FOUND)

        missing = [f for f in ("work_date", "check_in", "check_out", "reason") if not data.get(f)]
        if missing:
            return Response(
                {"status": False, "message": "Validation failed.",
                 "errors": {f: ["This field is required."] for f in missing}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            work_date = self.parse_date(data.get("work_date"), "work_date")
            attendance, corrections = create_missed_day_request(
                employee=employee, organization=organization, work_date=work_date,
                check_in=data.get("check_in"), check_out=data.get("check_out"),
                reason=data.get("reason"), requested_by=request.user,
            )
        except ValueError as exc:
            return self.failure(str(exc))

        self.audit(
            request=request, action="CREATE", module="ATTENDANCE", object_type="AttendanceCorrection",
            object_id=corrections[0].id,
            description=f"Missed-day attendance requested for {employee.employee_code} on {work_date}.",
            new_data={"attendance_id": attendance.id, "correction_ids": [c.id for c in corrections],
                      "check_in": corrections[0].new_value, "check_out": corrections[1].new_value},
        )

        approvers = get_approver_users(
            organization, employee, "attendance.approve_correction",
            team_code="attendance.view_team", all_code="attendance.view_all",
        )
        if approvers:
            first_id = corrections[0].id
            transaction.on_commit(lambda: notify(
                users=approvers,
                event_code="ATTENDANCE_CORRECTION_SUBMITTED",
                title="Missed-day attendance request",
                body=f"{employee.employee_code} requested attendance for {work_date} (no punches that day).",
                reference_type="attendance_correction",
                reference_id=first_id,
                priority="HIGH",
            ))

        return self.success(
            "Missed-day request submitted.",
            {
                "attendance_id": attendance.id,
                "work_date": str(work_date),
                "corrections": AttendanceCorrectionSerializer(
                    corrections, many=True, context={"organization": organization},
                ).data,
            },
            status.HTTP_201_CREATED,
        )


class AttendanceCorrectionCancelAPIView(AttendanceBaseAPIView):
    """Requester withdraws their own PENDING correction (missed-day pair together)."""

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response
        correction_id = request.data.get("correction_id")
        if not correction_id:
            return self.failure("correction_id is required.")
        correction = (
            AttendanceCorrection.objects.select_related("attendance__employee")
            .filter(pk=correction_id, attendance__organization=organization).first()
        )
        if correction is None:
            return self.failure("Correction not found.", status.HTTP_404_NOT_FOUND)
        if correction.requested_by_id != request.user.id:
            return self.failure("You can only withdraw your own requests.", status.HTTP_403_FORBIDDEN)

        employee_code = correction.attendance.employee.employee_code
        work_date = correction.attendance.work_date
        try:
            removed, record_removed = withdraw_attendance_correction(correction)
        except ValueError as exc:
            return self.failure(str(exc))

        self.audit(
            request=request, action="DELETE", module="ATTENDANCE", object_type="AttendanceCorrection",
            object_id=removed[0],
            description=f"Correction request(s) {removed} for {employee_code} on {work_date} withdrawn.",
            old_data={"correction_ids": removed, "attendance_record_removed": record_removed},
        )
        return self.success("Request withdrawn.", {"withdrawn_correction_ids": removed,
                                                    "attendance_record_removed": record_removed})


# =========================================================
# BATCH 16 — EMPLOYEE FILLS OWN MISSED DAY DIRECTLY
# (no approval, no notification; like my-attendance/correct)
# Self-contained: no other code uses this class. To remove it, delete this
# class and its line in urls.py (path + import); nothing else changes.
# =========================================================

class MyAttendanceMissedDayAPIView(AttendanceBaseAPIView):

    @staticmethod
    def _aware(value, field):
        if isinstance(value, datetime):
            parsed = value
        else:
            try:
                parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{field} must be an ISO 8601 datetime, e.g. 2026-11-20T09:30:00.") from exc
        if timezone.is_naive(parsed):
            parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
        return parsed

    def _validate(self, employee, organization, work_date, check_in, check_out, reason):
        from datetime import timedelta

        if not reason or not str(reason).strip():
            raise ValueError("reason is required.")
        if work_date > timezone.localdate():
            raise ValueError("work_date cannot be in the future.")
        joining = getattr(employee, "joining_date", None)
        if joining and work_date < joining:
            raise ValueError("work_date is before the employee's joining date.")

        check_in = self._aware(check_in, "check_in")
        check_out = self._aware(check_out, "check_out")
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
        return existing, check_in, check_out

    def _apply(self, employee, organization, work_date, check_in, check_out, reason, user):
        from .services import calculate_attendance, get_or_create_attendance

        existing, check_in, check_out = self._validate(
            employee, organization, work_date, check_in, check_out, reason,
        )
        attendance = existing or get_or_create_attendance(employee, organization, work_date)
        reason = str(reason).strip()

        corrections = []
        for field, model_field, value in (("CHECK_IN", "check_in", check_in),
                                          ("CHECK_OUT", "check_out", check_out)):
            correction = AttendanceCorrection.objects.create(
                attendance=attendance, field_name=field, old_value=None, new_value=value.isoformat(),
                reason=reason, status="APPLIED", requested_by=user,
            )
            punch, _ = AttendancePunch.objects.update_or_create(
                attendance=attendance,
                punch_type=field,
                defaults={
                    "punched_at": value,
                    "recorded_by": user,
                    "is_manual": True,
                    "verification_status": "MANUAL",
                    "verification_details": {
                        "source": "employee_direct_missed_day",
                        "correction_id": correction.id,
                        "reason": reason,
                    },
                },
            )
            correction.punch = punch
            correction.save(update_fields=["punch", "updated_at"])
            setattr(attendance, model_field, value)
            corrections.append(correction)

        if attendance.status in ("ABSENT", "PENDING_REVIEW"):
            attendance.status = "INCOMPLETE"
        attendance.updated_by = user
        attendance.save()
        calculate_attendance(attendance)
        attendance.refresh_from_db()
        return attendance, corrections

    @transaction.atomic
    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        employee = get_employee_for_user(request.user, organization)
        if not employee:
            return self.failure("No active employee profile is linked to this user.", status.HTTP_404_NOT_FOUND)

        data = request.data
        missing = [f for f in ("work_date", "check_in", "check_out", "reason") if not data.get(f)]
        if missing:
            return Response(
                {"status": False, "message": "Validation failed.",
                 "errors": {f: ["This field is required."] for f in missing}},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            work_date = self.parse_date(data.get("work_date"), "work_date")
            attendance, corrections = self._apply(
                employee, organization, work_date,
                data.get("check_in"), data.get("check_out"), data.get("reason"), request.user,
            )
        except ValueError as exc:
            return self.failure(str(exc))

        self.audit(
            request=request, user=request.user, action="UPDATE", module="ATTENDANCE",
            object_type="AttendanceRecord", object_id=attendance.id,
            description=f"Employee {employee.employee_code} directly filled missed day {work_date}.",
            new_data={"check_in": corrections[0].new_value, "check_out": corrections[1].new_value,
                      "correction_ids": [c.id for c in corrections]},
        )
        return self.success(
            "Attendance recorded successfully.",
            {
                "attendance": AttendanceRecordSerializer(attendance, context={"request": request}).data,
                "corrections": [
                    {"field": c.field_name, "old_value": None, "new_value": c.new_value, "correction_id": c.id}
                    for c in corrections
                ],
            },
        )



# =========================================================
# BATCH 22 — ATTENDANCE REGISTER
# Employee x date grid for the register screen. Same scope as list/
# (self | team | all); cells link to attendance/detail/ via record_id.
# =========================================================

class AttendanceRegisterListAPIView(AttendanceBaseAPIView):
    MAX_DAYS = 62
    MAX_EXPORT_EMPLOYEES = 1000

    def post(self, request):
        from datetime import date as _date

        from .services import build_attendance_register

        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        scope, error_response = self.attendance_scope(request, organization, request.data.get("scope"))
        if error_response:
            return error_response

        data = request.data
        today = timezone.localdate()
        try:
            from_date = self.parse_date(data.get("from_date"), "from_date") if data.get("from_date") \
                else today.replace(day=1)
            to_date = self.parse_date(data.get("to_date"), "to_date") if data.get("to_date") \
                else ((today.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1))
            page = max(int(data.get("page") or 1), 1)
            page_size = min(max(int(data.get("page_size") or 50), 1), 200)
        except (TypeError, ValueError) as exc:
            return self.failure(str(exc) if isinstance(exc, ValueError) and str(exc) else
                                "page and page_size must be numbers.")
        if from_date > to_date:
            return self.failure("from_date cannot be later than to_date.")
        if (to_date - from_date).days + 1 > self.MAX_DAYS:
            return self.failure(f"Date range cannot exceed {self.MAX_DAYS} days.")

        employees = scope.filter(
            Employee.objects.filter(organization=organization, is_active=True), "id",
        ).filter(Q(joining_date__isnull=True) | Q(joining_date__lte=to_date)).select_related("department_ref")
        if data.get("employee_id"):
            employees = employees.filter(id=data.get("employee_id"))
        if data.get("department_id"):
            employees = employees.filter(department_ref_id=data.get("department_id"))
        if data.get("branch_id"):
            employees = employees.filter(branch_id=data.get("branch_id"))
        search = (data.get("search") or "").strip()
        if search:
            employees = employees.filter(
                Q(first_name__icontains=search) | Q(last_name__icontains=search)
                | Q(employee_code__codecontains=search)
            )
        employees = employees.order_by(Length("employee_code"), "employee_code", "id")
        total = employees.count()

        # Batch 23: "format": "xlsx" -> Excel file of every employee in scope
        # (no paging), same filters; JSON response unchanged otherwise.
        if str(data.get("format") or "").lower() == "xlsx":
            from common.exports import xlsx_response

            from .services import register_to_report

            if total > self.MAX_EXPORT_EMPLOYEES:
                return self.failure(
                    f"Too many employees to export ({total}). Narrow the filters "
                    f"(department / branch) to {self.MAX_EXPORT_EMPLOYEES} or fewer."
                )
            register = build_attendance_register(organization, list(employees), from_date, to_date)
            filters = {"scope": scope.scope}
            for key in ("employee_id", "department_id", "branch_id", "search"):
                if data.get(key) not in (None, ""):
                    filters[key] = data.get(key)
            return xlsx_response(register_to_report(register, filters), organization)

        page_rows = list(employees[(page - 1) * page_size: page * page_size])

        register = build_attendance_register(organization, page_rows, from_date, to_date)
        return self.success(
            "Attendance register fetched.",
            register,
            extra={
                "scope_applied": scope.scope,
                "pagination": {"page": page, "page_size": page_size, "total": total,
                               "total_pages": (total + page_size - 1) // page_size if total else 0},
            },
        )


# =========================================================
# =========================================================
# SHIFT SWAP (batch 25)
#   #E  shift-swaps/peers/, create/, my/, respond/, cancel/my/
#   #A  shift-swaps/list/ (scope), review/, cancel/organization/
#       (perm: attendance.approve_correction)
# Rules and state changes: app/attendance/shift_swaps.py
# =========================================================
# =========================================================

from .models import ShiftSwapRequest
from .serializers import ShiftSwapRequestSerializer
from . import shift_swaps as swap_service


class ShiftSwapBaseAPIView(AttendanceBaseAPIView):

    SELECT = ("requester", "peer", "requester_shift", "peer_shift", "requester__branch", "peer__branch",
              "requester__department_ref", "peer__department_ref", "reviewed_by", "cancelled_by")

    def my_employee(self, request, organization):
        employee = get_employee_for_user(request.user, organization)
        if not employee:
            return None, self.failure("No active employee profile is linked to this user.",
                                      status.HTTP_404_NOT_FOUND)
        return employee, None

    def required_date(self, value, field="swap_date"):
        if not value:
            raise ValueError(f"{field} is required.")
        return self.parse_date(value, field)

    def data_for(self, swap, viewer=None):
        swap = ShiftSwapRequest.objects.select_related(*self.SELECT).get(pk=swap.pk)
        return ShiftSwapRequestSerializer(swap, context={"viewer": viewer}).data

    def paged(self, request, queryset, viewer=None):
        data = request.data
        try:
            page = max(int(data.get("page") or 1), 1)
            page_size = min(max(int(data.get("page_size") or 20), 1), 100)
        except (TypeError, ValueError):
            raise ValueError("page and page_size must be numbers.")
        total = queryset.count()
        rows = queryset.select_related(*self.SELECT)[(page - 1) * page_size: page * page_size]
        return (
            ShiftSwapRequestSerializer(rows, many=True, context={"viewer": viewer}).data,
            {"page": page, "page_size": page_size, "total": total,
             "total_pages": (total + page_size - 1) // page_size if total else 0},
        )

    def date_filters(self, request, queryset):
        status_value = request.data.get("status")
        if status_value:
            valid = {c[0] for c in ShiftSwapRequest.STATUS_CHOICES}
            if status_value not in valid:
                raise ValueError("status must be one of: " + ", ".join(sorted(valid)) + ".")
            queryset = queryset.filter(status=status_value)
        from_date = self.parse_date(request.data.get("from_date"), "from_date")
        to_date = self.parse_date(request.data.get("to_date"), "to_date")
        if from_date:
            queryset = queryset.filter(swap_date__gte=from_date)
        if to_date:
            queryset = queryset.filter(swap_date__lte=to_date)
        return queryset

    @staticmethod
    def users_of(*employees):
        return [e.user for e in employees if e.user_id and e.user and e.user.is_active]

    def approvers_for(self, organization, swap):
        a = get_approver_users(organization, swap.requester, "attendance.approve_correction",
                               team_code="attendance.view_team", all_code="attendance.view_all")
        b_ids = {u.id for u in get_approver_users(organization, swap.peer, "attendance.approve_correction",
                                                  team_code="attendance.view_team",
                                                  all_code="attendance.view_all")}
        both = [u for u in a if u.id in b_ids and u.id not in (swap.requester.user_id, swap.peer.user_id)]
        if not both and organization.owner_id and organization.owner_id not in (
                swap.requester.user_id, swap.peer.user_id):
            both = [organization.owner]
        return both

    @staticmethod
    def send(users, event, title, body, swap, priority="NORMAL"):
        users = [u for u in users if u]
        if users:
            transaction.on_commit(lambda: notify(
                users=users, event_code=event, title=title, body=body,
                reference_type="shift_swap", reference_id=swap.id, priority=priority,
            ))

    @staticmethod
    def label(swap):
        return f"{swap.swap_date} ({swap.requester_shift.name} <-> {swap.peer_shift.name})"

    def log(self, request, swap, description, old_status=None):
        self.audit(
            request=request, action="CREATE" if old_status is None else "UPDATE",
            module="ATTENDANCE", object_type="ShiftSwapRequest", object_id=swap.id,
            description=description,
            old_data={"status": old_status} if old_status else None,
            new_data={"status": swap.status, "swap_date": str(swap.swap_date),
                      "requester_id": swap.requester_id, "peer_id": swap.peer_id},
        )


class ShiftSwapPeerListAPIView(ShiftSwapBaseAPIView):
    """#E Colleagues the caller can swap with on swap_date (picker)."""

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        employee, error_response = self.my_employee(request, organization)
        if error_response:
            return error_response
        try:
            swap_date = self.required_date(request.data.get("swap_date"))
            my_shift, peers = swap_service.eligible_peers(
                organization, employee, swap_date, search=(request.data.get("search") or "").strip() or None,
            )
        except ValueError as exc:
            return self.failure(str(exc))
        return self.success("Colleagues available for a shift swap fetched successfully.", {
            "swap_date": swap_date,
            "my_shift": ShiftSwapRequestSerializer._shift(my_shift),
            "peers": peers,
        })


class ShiftSwapCreateAPIView(ShiftSwapBaseAPIView):
    """#E Ask a colleague to swap shifts on one date."""

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        employee, error_response = self.my_employee(request, organization)
        if error_response:
            return error_response
        peer_id = request.data.get("peer_id")
        reason = (request.data.get("reason") or "").strip()
        try:
            peer_id = int(peer_id)
        except (TypeError, ValueError):
            return self.failure("peer_id is required.")
        if len(reason) > 1000:
            return self.failure("reason can be at most 1000 characters.")
        try:
            swap_date = self.required_date(request.data.get("swap_date"))
            swap = swap_service.create_swap(organization, employee, peer_id, swap_date, reason, request.user)
        except ValueError as exc:
            return self.failure(str(exc))

        self.log(request, swap, f"Shift swap requested for {self.label(swap)}.")
        self.send(self.users_of(swap.peer), "SHIFT_SWAP_REQUESTED", "Shift swap request",
                  f"{employee.first_name} asked to swap shifts with you on {self.label(swap)}.", swap, "HIGH")
        return self.success("Shift swap request sent.", self.data_for(swap, employee), status.HTTP_201_CREATED)


class MyShiftSwapListAPIView(ShiftSwapBaseAPIView):
    """#E Requests I sent or received."""

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        employee, error_response = self.my_employee(request, organization)
        if error_response:
            return error_response
        swap_service.expire_stale(organization)

        direction = (request.data.get("direction") or "ALL").upper()
        queryset = ShiftSwapRequest.objects.filter(organization=organization)
        if direction == "SENT":
            queryset = queryset.filter(requester=employee)
        elif direction == "RECEIVED":
            queryset = queryset.filter(peer=employee)
        elif direction == "ALL":
            queryset = queryset.filter(Q(requester=employee) | Q(peer=employee))
        else:
            return self.failure("direction must be SENT, RECEIVED or ALL.")
        try:
            queryset = self.date_filters(request, queryset).order_by("-swap_date", "-id")
            rows, pagination = self.paged(request, queryset, employee)
        except ValueError as exc:
            return self.failure(str(exc))
        return self.success("Your shift swap requests fetched successfully.", rows,
                            extra={"pagination": pagination})


class ShiftSwapRespondAPIView(ShiftSwapBaseAPIView):
    """#E The colleague accepts or rejects."""

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        employee, error_response = self.my_employee(request, organization)
        if error_response:
            return error_response
        accept = request.data.get("accept")
        if not isinstance(accept, bool):
            return self.failure("accept must be a boolean: true or false.")
        swap_service.expire_stale(organization)
        try:
            swap = swap_service.respond_swap(organization, request.data.get("swap_id"), employee, accept,
                                             (request.data.get("note") or "").strip(), request.user)
        except ValueError as exc:
            return self.failure(str(exc))

        self.log(request, swap, f"Shift swap {self.label(swap)} {'accepted' if accept else 'rejected'} by colleague.",
                 "PENDING_PEER")
        name = employee.first_name
        if swap.status == "REJECTED":
            body = f"{name} declined your shift swap for {self.label(swap)}."
            if swap.peer_note:
                body += f" Note: {swap.peer_note}"
            self.send(self.users_of(swap.requester), "SHIFT_SWAP_REJECTED", "Shift swap declined", body, swap)
        elif swap.status == "PENDING_APPROVAL":
            self.send(self.users_of(swap.requester), "SHIFT_SWAP_ACCEPTED", "Shift swap accepted",
                      f"{name} accepted your shift swap for {self.label(swap)}. Waiting for approval.", swap)
            self.send(self.approvers_for(organization, swap), "SHIFT_SWAP_SUBMITTED", "Shift swap to approve",
                      f"{swap.requester.employee_code} and {swap.peer.employee_code} want to swap shifts on "
                      f"{self.label(swap)}.", swap, "HIGH")
        else:
            self.send(self.users_of(swap.requester, swap.peer), "SHIFT_SWAP_APPROVED", "Shift swap confirmed",
                      f"Shift swap for {self.label(swap)} is confirmed.", swap, "HIGH")
        return self.success("Response saved.", self.data_for(swap, employee))


class MyShiftSwapCancelAPIView(ShiftSwapBaseAPIView):
    """#E Requester (or the colleague after accepting) withdraws a pending request."""

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        employee, error_response = self.my_employee(request, organization)
        if error_response:
            return error_response
        try:
            before = ShiftSwapRequest.objects.filter(
                id=request.data.get("swap_id"), organization=organization).values_list("status", flat=True).first()
            swap = swap_service.cancel_swap_by_employee(organization, request.data.get("swap_id"), employee,
                                                        (request.data.get("reason") or "").strip(), request.user)
        except (ValueError, TypeError) as exc:
            return self.failure(str(exc) if isinstance(exc, ValueError) else "swap_id is required.")

        self.log(request, swap, f"Shift swap {self.label(swap)} cancelled by {employee.employee_code}.", before)
        other = swap.peer if employee.id == swap.requester_id else swap.requester
        self.send(self.users_of(other), "SHIFT_SWAP_CANCELLED", "Shift swap cancelled",
                  f"{employee.first_name} cancelled the shift swap for {self.label(swap)}.", swap)
        return self.success("Shift swap request cancelled.", self.data_for(swap, employee))


class ShiftSwapListAPIView(ShiftSwapBaseAPIView):
    """#A Requests where the requester or the colleague is in the caller's scope."""

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        scope, error_response = self.attendance_scope(request, organization, request.data.get("scope"))
        if error_response:
            return error_response
        swap_service.expire_stale(organization)

        queryset = ShiftSwapRequest.objects.filter(organization=organization)
        if scope.employee_ids is not None:
            queryset = queryset.filter(Q(requester_id__in=scope.employee_ids) | Q(peer_id__in=scope.employee_ids))
        employee_id = request.data.get("employee_id")
        if employee_id:
            queryset = queryset.filter(Q(requester_id=employee_id) | Q(peer_id=employee_id))
        try:
            queryset = self.date_filters(request, queryset).order_by("-swap_date", "-id")
            rows, pagination = self.paged(request, queryset)
        except ValueError as exc:
            return self.failure(str(exc))
        return self.success("Shift swap requests fetched successfully.", rows,
                            extra={"scope_applied": scope.scope, "pagination": pagination})


class ShiftSwapReviewAPIView(ShiftSwapBaseAPIView):
    """#A Approve / reject a request both colleagues agreed on."""
    # Batch 28: attendance.approve_final for stage 2 when the organization uses 2 levels.
    required_perms = ("attendance.approve_correction", "attendance.approve_final")

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        approve = request.data.get("approve")
        if not isinstance(approve, bool):
            return self.failure("approve must be a boolean: true or false.")
        swap = ShiftSwapRequest.objects.filter(
            id=request.data.get("swap_id") or 0, organization=organization).first()
        if swap is None:
            return self.failure("Shift swap request not found.", status.HTTP_404_NOT_FOUND)
        scope, error_response = self.attendance_scope(request, organization)
        if error_response:
            return error_response
        if scope.employee and scope.employee.id in (swap.requester_id, swap.peer_id):
            return own_request_denied()
        if not (scope.allows(swap.requester_id) and scope.allows(swap.peer_id)):
            return out_of_scope_denied()
        swap_service.expire_stale(organization)
        from app.approvals import engine as approvals
        note = (request.data.get("review_note") or "").strip()
        try:
            with transaction.atomic():
                gate = None
                swap.refresh_from_db()
                if swap.status == "PENDING_APPROVAL":
                    gate = approvals.review_gate(
                        request, organization, "SHIFT_SWAP", swap.id, employee=swap.requester, approve=approve,
                        note=note, summary=f"Shift swap {swap.requester.employee_code} <-> "
                                           f"{swap.peer.employee_code} on {swap.swap_date}",
                    )
                    if not gate.final:
                        approvals.notify_final_approvers(organization, gate.request, swap.requester)
                        return self.success(gate.message, self.data_for(swap))
                swap = swap_service.review_swap(organization, swap.id, request.user, approve, note)
                if gate:
                    gate.close()
        except approvals.ApprovalError as exc:
            return self.failure(str(exc), exc.http_status)
        except ValueError as exc:
            return self.failure(str(exc))

        self.log(request, swap, f"Shift swap {self.label(swap)} {'approved' if approve else 'rejected'}.",
                 "PENDING_APPROVAL")
        if approve:
            self.send(self.users_of(swap.requester, swap.peer), "SHIFT_SWAP_APPROVED", "Shift swap approved",
                      f"Your shift swap for {self.label(swap)} was approved.", swap, "HIGH")
        else:
            body = f"Your shift swap for {self.label(swap)} was rejected."
            if swap.review_note:
                body += f" Reason: {swap.review_note}"
            self.send(self.users_of(swap.requester, swap.peer), "SHIFT_SWAP_REJECTED", "Shift swap rejected",
                      body, swap, "HIGH")
        return self.success("Shift swap reviewed successfully.", self.data_for(swap))


class ShiftSwapRevokeAPIView(ShiftSwapBaseAPIView):
    """#A Cancel any pending request, or an approved one before its shift starts."""
    required_perms = ("attendance.approve_correction",)

    def post(self, request):
        organization, error_response = self.get_organization(request)
        if error_response:
            return error_response
        swap = ShiftSwapRequest.objects.filter(
            id=request.data.get("swap_id") or 0, organization=organization).first()
        if swap is None:
            return self.failure("Shift swap request not found.", status.HTTP_404_NOT_FOUND)
        scope, error_response = self.attendance_scope(request, organization)
        if error_response:
            return error_response
        if scope.employee and scope.employee.id in (swap.requester_id, swap.peer_id):
            return own_request_denied()
        if not (scope.allows(swap.requester_id) and scope.allows(swap.peer_id)):
            return out_of_scope_denied()
        reason = (request.data.get("reason") or "").strip()
        if not reason:
            return self.failure("reason is required.")
        before = swap.status
        try:
            swap = swap_service.revoke_swap(organization, swap.id, request.user, reason)
        except ValueError as exc:
            return self.failure(str(exc))

        self.log(request, swap, f"Shift swap {self.label(swap)} revoked.", before)
        self.send(self.users_of(swap.requester, swap.peer), "SHIFT_SWAP_CANCELLED", "Shift swap cancelled",
                  f"The shift swap for {self.label(swap)} was cancelled. Reason: {reason}", swap, "HIGH")
        return self.success("Shift swap cancelled.", self.data_for(swap))


# =========================================================
# Batch 32: reporting-manager rights (#RM). A reporting manager without a role
# has these codes on these endpoints only, for their own team (common.permissions).
# =========================================================
AttendanceCorrectionListAPIView.rm_codes = ('attendance.view_team',)
AttendanceCorrectionReviewAPIView.rm_codes = ('attendance.view_team', 'attendance.approve_correction')
ShiftSwapListAPIView.rm_codes = ('attendance.view_team',)
ShiftSwapReviewAPIView.rm_codes = ('attendance.view_team', 'attendance.approve_correction')


# =========================================================
# BATCH 59: BULK MARK PRESENT, MANUAL REGISTER, UNDO
# perm attendance.correct; employees limited to the caller's attendance scope (team / all).
# The caller's own attendance is never marked here (owner excepted).
# =========================================================

from .manual import ManualError  # noqa: E402  batch 59


class _ManualAttendanceBase(AttendanceBaseAPIView):
    required_perms = ("attendance.correct",)

    def _ctx(self, request):
        organization, err = self.get_organization(request)
        if err:
            return None, None, err
        scope, err = self.attendance_scope(request, organization, "all")
        if err:
            return None, None, err
        return organization, scope, None

    def _employees(self, request, organization, scope, from_date=None, to_date=None):
        """Selected employees in scope: employee_ids, or filters department_id / branch_id / shift_id, or all."""
        from app.employees.models import Employee
        from common.permissions import is_org_owner
        from common.services import data_list
        d = request.data
        qs = scope.filter(Employee.objects.filter(organization=organization, is_active=True), "id")
        ids = data_list(d, "employee_ids")
        if ids:
            try:
                ids = [int(x) for x in ids]
            except (TypeError, ValueError):
                return None, self.failure("employee_ids must be a list of numbers.")
            found = set(qs.filter(id__in=ids).values_list("id", flat=True))
            missing = sorted(set(ids) - found)
            if missing:
                return None, Response({"status": False, "message": "Some employees are not in your scope.",
                                       "errors": {"employee_ids": [f"Not allowed or not active: {missing}"]}},
                                      status=status.HTTP_400_BAD_REQUEST)
            qs = qs.filter(id__in=ids)
        if d.get("department_id"):
            qs = qs.filter(department_ref_id=d.get("department_id"))
        if d.get("branch_id"):
            qs = qs.filter(branch_id=d.get("branch_id"))
        if d.get("shift_id"):
            start, end = from_date or timezone.localdate(), to_date or timezone.localdate()
            qs = qs.filter(id__in=EmployeeShiftAssignment.objects.filter(
                organization=organization, shift_id=d.get("shift_id"), effective_from__lte=end,
            ).filter(Q(effective_to__isnull=True) | Q(effective_to__gte=start)).values("employee_id"))
        own = None
        if not is_org_owner(request.user, organization):
            own = get_employee_for_user(request.user, organization)
            if own is not None:
                qs = qs.exclude(id=own.id)
        emps = list(qs.select_related("department_ref").order_by("employee_code"))
        return emps, None

    def _dates(self, request, *names):
        out = []
        for n in names:
            try:
                out.append(self.parse_date(request.data.get(n), n))
            except ValueError as exc:
                raise ManualError(str(exc))
        return out

    def _flag(self, name, default=False):
        v = self.request.data.get(name, default)
        return str(v).strip().lower() in ("1", "true", "yes") if isinstance(v, str) else bool(v)

    def _fail(self, exc):
        return Response({"status": False, "message": exc.message, **({"errors": exc.errors} if exc.errors else {})},
                        status=status.HTTP_400_BAD_REQUEST)

    def _log(self, request, organization, what, result):
        if result["preview"]:
            return
        c = result["counts"]
        self.audit(request=request, organization=organization, action="UPDATE", module="ATTENDANCE",
                   object_type="AttendanceRecord", object_id=None,
                   description=f"{what}: {c['created']} created, {c['updated']} updated, {c['removed']} removed, "
                               f"{c['skipped']} skipped")


class AttendanceBulkMarkPresentAPIView(_ManualAttendanceBase):
    """#A perm attendance.correct {from_date, to_date, status P|HD, employee_ids? | department_id? | branch_id? |
    shift_id?, in_time?, out_time?, overwrite?, reason?, preview?}"""

    def post(self, request):
        from .manual import ManualError as _E, bulk_mark_present, parse_time
        organization, scope, err = self._ctx(request)
        if err:
            return err
        try:
            from_date, to_date = self._dates(request, "from_date", "to_date")
            emps, err = self._employees(request, organization, scope, from_date, to_date)
            if err:
                return err
            if not emps:
                return self.failure("No employees match.")
            result = bulk_mark_present(
                organization, emps, from_date, to_date, status=request.data.get("status") or "PRESENT",
                in_time=parse_time(request.data.get("in_time"), "in_time"),
                out_time=parse_time(request.data.get("out_time"), "out_time"),
                overwrite=self._flag("overwrite"), reason=request.data.get("reason") or "",
                preview=self._flag("preview"), user=request.user)
        except _E as exc:
            return self._fail(exc)
        self._log(request, organization, f"Bulk mark present {from_date} to {to_date}", result)
        c = result["counts"]
        verb = "Would mark" if result["preview"] else "Marked"
        return self.success(f"{verb} {c['created'] + c['updated']} day(s); {c['skipped']} skipped.", result)


class AttendanceManualSheetAPIView(_ManualAttendanceBase):
    """#A perm attendance.correct {date, employee_ids? | department_id? | branch_id? | shift_id?, search?}"""

    def post(self, request):
        from .manual import ManualError as _E, manual_sheet
        organization, scope, err = self._ctx(request)
        if err:
            return err
        try:
            (day,) = self._dates(request, "date")
            if day is None:
                raise _E("date is required (YYYY-MM-DD).")
            emps, err = self._employees(request, organization, scope, day, day)
            if err:
                return err
            search = str(request.data.get("search") or "").strip().lower()
            if search:
                emps = [e for e in emps if search in f"{e.employee_code} {e.first_name} {e.last_name or ''}".lower()]
            emps = [e for e in emps if not e.joining_date or e.joining_date <= day]
            if len(emps) > 1000:
                raise _E("More than 1000 employees: filter by department / branch / shift.")
            result = manual_sheet(organization, emps, day)
        except _E as exc:
            return self._fail(exc)
        return self.success("Attendance sheet fetched.", result)


class AttendanceManualSaveAPIView(_ManualAttendanceBase):
    """#A perm attendance.correct {date, rows: [{employee_id, status P|HD|A, in_time?, out_time?, note?}],
    overwrite?, reason?, preview?}"""

    def post(self, request):
        from .manual import ManualError as _E, manual_save
        organization, scope, err = self._ctx(request)
        if err:
            return err
        try:
            (day,) = self._dates(request, "date")
            if day is None:
                raise _E("date is required (YYYY-MM-DD).")
            rows = request.data.get("rows")
            ids = []
            for r in rows if isinstance(rows, list) else []:
                try:
                    ids.append(int((r or {}).get("employee_id")))
                except (TypeError, ValueError, AttributeError):
                    pass
            from app.employees.models import Employee
            from common.permissions import is_org_owner
            qs = scope.filter(Employee.objects.filter(organization=organization, id__in=ids), "id")
            if not is_org_owner(request.user, organization):
                own = get_employee_for_user(request.user, organization)
                if own is not None:
                    qs = qs.exclude(id=own.id)
            by_id = {e.id: e for e in qs}
            result = manual_save(organization, day, rows, by_id, overwrite=self._flag("overwrite"),
                                 reason=request.data.get("reason") or "", preview=self._flag("preview"),
                                 user=request.user)
        except _E as exc:
            return self._fail(exc)
        self._log(request, organization, f"Manual attendance {day}", result)
        c = result["counts"]
        verb = "Would save" if result["preview"] else "Saved"
        return self.success(f"{verb} {c['created'] + c['updated']} row(s); {c['skipped']} skipped.", result)


class AttendanceManualUndoAPIView(_ManualAttendanceBase):
    """#A perm attendance.correct {from_date, to_date, employee_ids? | department_id? | branch_id? | shift_id?,
    preview?} removes MANUAL / BULK days only."""

    def post(self, request):
        from .manual import ManualError as _E, manual_undo
        organization, scope, err = self._ctx(request)
        if err:
            return err
        try:
            from_date, to_date = self._dates(request, "from_date", "to_date")
            emps, err = self._employees(request, organization, scope, from_date, to_date)
            if err:
                return err
            if not emps:
                return self.failure("No employees match.")
            result = manual_undo(organization, emps, from_date, to_date, preview=self._flag("preview"),
                                 user=request.user)
        except _E as exc:
            return self._fail(exc)
        self._log(request, organization, f"Undo manual attendance {from_date} to {to_date}", result)
        c = result["counts"]
        verb = "Would remove" if result["preview"] else "Removed"
        return self.success(f"{verb} {c['removed']} manual day(s); {c['skipped']} kept.", result)


# =========================================================
# Batch 63: late rule summary ("late 2 of 3 free this period")
# =========================================================
def late_summary(employee, organization, reference=None):
    """The payroll period's late picture for one employee (same counting as payroll)."""
    from app.payroll.models import PayrollSettings
    from app.payroll.services.attendance import compute_attendance_counts
    from app.payroll.services.common import compute_cycle_period
    from app.payroll.services.computation import offset_late_with_overtime
    ps = PayrollSettings.objects.filter(organization=organization).first()
    mode = getattr(ps, "late_penalty_mode", "NONE") if ps else "NONE"
    covers = bool(getattr(ps, "overtime_covers_late", False)) if ps else False
    basis = (getattr(ps, "late_ot_basis", "PERIOD") or "PERIOD") if ps else "PERIOD"
    start, end = compute_cycle_period(ps.cycle_start_day if ps else 1, reference)
    out = {"period_start": start, "period_end": end, "mode": mode,
           "late_free_count": getattr(ps, "late_free_count", 3) if ps else 3,
           "late_penalty": getattr(ps, "late_penalty", "HALF_DAY") if ps else "HALF_DAY",
           "overtime_covers_late": covers, "late_ot_basis": basis if covers else None}
    late_days = list(AttendanceRecord.objects.filter(organization=organization, employee=employee,
                                                     work_date__range=(start, min(end, timezone.localdate())),
                                                     late_minutes__gt=0)
                     .order_by("work_date").values("work_date", "late_minutes", "status", "overtime_minutes"))
    out["late_minutes"] = sum(r["late_minutes"] or 0 for r in late_days)
    out["days"] = late_days
    # batch 64: overtime always shown next to late (whole period so far, not only late days)
    from django.db.models import Sum
    out["overtime_minutes"] = AttendanceRecord.objects.filter(
        organization=organization, employee=employee, work_date__range=(start, min(end, timezone.localdate())),
    ).aggregate(t=Sum("overtime_minutes"))["t"] or 0
    cover_note = ""
    if ps is not None and (mode != "NONE" or covers):
        att = compute_attendance_counts(employee, organization, start, end, ps)
        lo = offset_late_with_overtime(ps, att.get("late_minutes", 0), att.get("overtime_minutes", 0), att)
        out["overtime_minutes"] = lo["overtime_minutes"]
        out["overtime_used_for_late"] = lo["adjusted_minutes"]
        out["late_minutes_after_overtime"] = lo["late_minutes_after_adjustment"]
        out["overtime_minutes_paid"] = lo["overtime_minutes_after_adjustment"]
        where = "that day's" if basis == "SAME_DAY" else "this pay period's"
        if mode == "COUNT_RULE":
            info = att.get("late_rule") or {}
            free = int(info.get("free", out["late_free_count"]) or 0)
            block = free + 1
            counted = len(info.get("late_days", []))
            penalties = info.get("penalty_days", [])
            covered = info.get("covered_by_overtime", [])
            until_next = block - (counted % block)
            out.update({"counted_late_days": counted, "penalty_count": len(penalties), "penalty_days": penalties,
                        "covered_by_overtime": covered, "block_size": block, "free_left": until_next - 1,
                        "next_late_is_penalty": until_next == 1})
            if covered:
                cover_note = (f" {_times(len(covered), 'late day')} cancelled by {where} overtime "
                              f"({_times(lo['adjusted_minutes'], 'minute')}).")
            out["message"] = late_message(counted, len(penalties), until_next, free, out["late_penalty"]) + cover_note
            if covers and basis == "PERIOD":
                out["message"] += " Overtime later in this pay period can still cancel late days."
            return out
        if covers and lo["adjusted_minutes"]:
            cover_note = f" {_times(lo['adjusted_minutes'], 'minute')} cancelled by {where} overtime."
    if mode == "PER_MINUTE":
        if late_days:
            left = out.get("late_minutes_after_overtime", out["late_minutes"])
            out["message"] = (f"You were late {_times(len(late_days))} this pay period ({_times(out['late_minutes'], 'minute')})."
                              + cover_note + f" {_times(left, 'late minute')} will be deducted from your salary.")
        else:
            out["message"] = "No late marks this pay period."
    else:
        out["message"] = (f"You were late {_times(len(late_days))} this pay period." + cover_note if late_days
                          else "No late marks this pay period.")
    return out


def _times(n, word="time"):
    return f"{n} {word}" + ("" if n == 1 else "s")


def late_message(counted, penalties, until_next, free, penalty):
    """Batch 63: plain words for the employee app (COUNT_RULE)."""
    what = "a half day" if penalty == "HALF_DAY" else "an absent day"
    noun = "half day" if penalty == "HALF_DAY" else "absent day"
    if counted == 0:
        if not free:
            return f"No late marks this pay period. Every late day counts as {what}."
        return (f"No late marks this pay period. You can be late {_times(free)}; "
                f"the late day after that counts as {what}.")
    done = f"You were late {_times(counted)} this pay period"
    done += f" ({penalties} counted as {_times(penalties, noun)[len(str(penalties)) + 1:]})." if penalties else "."
    if until_next == 1:
        return f"{done} Your next late day will count as {what}."
    left = until_next - 1
    return f"{done} {_times(left, 'more late day')} allowed before the next one counts as {what}."


class MyLateSummaryAPIView(AttendanceBaseAPIView):
    """#E {reference? 'YYYY-MM' (the period that starts in that month) | 'current'} -> my late days this payroll
    period: counted, free used / left, days that will count as half / full day, days covered by overtime."""

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err
        employee = get_employee_for_user(request.user, organization)
        if not employee:
            return self.failure("No active employee profile is linked to this user.", status.HTTP_404_NOT_FOUND)
        try:
            data = late_summary(employee, organization, request.data.get("reference") or None)
        except ValueError as exc:
            return self.failure(str(exc))
        return self.success("Late summary fetched.", data)


class LateSummaryAPIView(AttendanceBaseAPIView):
    """#A #RM {employee_id, reference?} same for one employee in scope (attendance.view_team / view_all)."""
    rm_codes = ("attendance.view_team",)

    def post(self, request):
        from app.employees.models import Employee
        organization, err = self.get_organization(request)
        if err:
            return err
        scope, err = self.attendance_scope(request, organization)
        if err:
            return err
        emp = Employee.objects.filter(organization=organization, is_active=True,
                                      id=request.data.get("employee_id") if str(request.data.get("employee_id") or "")
                                      .isdigit() else 0).first()
        if emp is None:
            return self.failure("Employee not found.", status.HTTP_404_NOT_FOUND)
        if not scope.allows(emp.id):
            return self.failure("This employee is outside your scope.", status.HTTP_403_FORBIDDEN)
        try:
            data = late_summary(emp, organization, request.data.get("reference") or None)
        except ValueError as exc:
            return self.failure(str(exc))
        return self.success("Late summary fetched.", data)


# =========================================================
# Batch 63: attendance file import (any device / register). perm attendance.correct.
#   import/inspect/  multipart {file} -> headers, sample, guessed matching, saved profiles
#   import/preview/  multipart {file, profile_id? | shape + mapping + date_order? + match_by?, overwrite?, reason?,
#                    save_profile_name?} -> import job (PREVIEW). Confirm / list / detail / result file / cancel:
#                    imports/confirm|list|detail|result-file|cancel ({job_id}).
#   import/undo/     {job_id}
#   import/profiles/ {} list | {action: save, id?, name, shape, mapping, date_order?, match_by?} | {action: delete, id}
#   import/link-ids/ {links: [{device_id, employee_id}]}  (unmatched IDs -> Employee.biometric_id)
# =========================================================
class _ImportBase(AttendanceBaseAPIView):
    required_perms = ("attendance.correct",)

    def json_value(self, request, key, default=None):
        import json as _j
        v = request.data.get(key, default)
        if isinstance(v, str) and v.strip()[:1] in ("{", "["):
            try:
                return _j.loads(v)
            except ValueError:
                return default
        return v

    def fail_import(self, exc):
        return Response({"status": False, "message": exc.message, **({"errors": exc.errors} if exc.errors else {})},
                        status=status.HTTP_400_BAD_REQUEST)


class AttendanceImportInspectAPIView(_ImportBase):
    def post(self, request):
        from . import device_import as di
        organization, err = self.get_organization(request)
        if err:
            return err
        upload = request.FILES.get("file")
        if upload is None:
            return Response({"status": False, "message": "Validation failed.", "errors": {"file": ["Upload the file."]}},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            data = di.inspect(organization, upload)
        except di.DeviceImportError as exc:
            return self.fail_import(exc)
        return self.success("File read. Check the column matching, then preview.", data)


class AttendanceImportPreviewAPIView(_ImportBase):
    def post(self, request):
        from app.data_import import services as dsvc
        from . import device_import as di
        from .models import AttendanceImportProfile
        organization, err = self.get_organization(request)
        if err:
            return err
        upload = request.FILES.get("file")
        if upload is None:
            return Response({"status": False, "message": "Validation failed.", "errors": {"file": ["Upload the file."]}},
                            status=status.HTTP_400_BAD_REQUEST)
        cfg = {}
        prof = None
        if request.data.get("profile_id") not in (None, ""):
            prof = AttendanceImportProfile.objects.filter(organization=organization,
                                                          id=request.data.get("profile_id")).first()
            if prof is None:
                return self.failure("Import profile not found.", status.HTTP_404_NOT_FOUND)
            cfg = {"shape": prof.shape, "mapping": prof.mapping, "date_order": prof.date_order,
                   "match_by": prof.match_by, "profile_id": prof.id}
        for k in ("shape", "date_order", "match_by"):
            if request.data.get(k):
                cfg[k] = str(request.data.get(k)).upper()
        mapping = self.json_value(request, "mapping")
        if isinstance(mapping, dict) and mapping:
            cfg["mapping"] = mapping
        if not cfg.get("mapping") or not cfg.get("shape"):
            return Response({"status": False, "message": "Validation failed.",
                             "errors": {"mapping": ["Send profile_id, or shape + mapping from import/inspect/."]}},
                            status=status.HTTP_400_BAD_REQUEST)
        if cfg.get("date_order", "DMY") not in ("DMY", "MDY", "YMD") or \
                cfg.get("match_by", "AUTO") not in ("AUTO", "DEVICE_ID", "EMPLOYEE_CODE"):
            return Response({"status": False, "message": "Validation failed.",
                             "errors": {"date_order": ["DMY | MDY | YMD"], "match_by": ["AUTO | DEVICE_ID | EMPLOYEE_CODE"]}},
                            status=status.HTTP_400_BAD_REQUEST)
        cfg["overwrite"] = bool(self.parse_bool(request.data.get("overwrite"))) if hasattr(self, "parse_bool") else \
            str(request.data.get("overwrite")).lower() in ("1", "true", "yes")
        cfg["reason"] = request.data.get("reason") or ""
        try:
            with transaction.atomic():
                job = di.preview(organization, upload, request.user, cfg)
                name = str(request.data.get("save_profile_name") or "").strip()[:80]
                if name:
                    p, _c = AttendanceImportProfile.objects.update_or_create(
                        organization=organization, name=name,
                        defaults={"shape": cfg["shape"], "mapping": cfg["mapping"],
                                  "date_order": cfg.get("date_order") or "DMY",
                                  "match_by": cfg.get("match_by") or "AUTO", "created_by": request.user})
                    job.options = {**job.options, "profile_id": p.id}
                    job.save(update_fields=["options"])
        except di.DeviceImportError as exc:
            return self.fail_import(exc)
        s = job.options.get("summary") or {}
        msg = (f"{job.valid_rows} day(s) ready ({s.get('ADD', 0)} new, {s.get('MERGE', 0)} merged, "
               f"{s.get('ABSENT', 0) + s.get('REPLACE', 0)} other); {job.error_rows} skipped"
               + (f"; {s['UNMATCHED']} row(s) with unknown IDs" if s.get("UNMATCHED") else "")
               + ". Nothing is saved until you confirm.")
        return self.success(msg, dsvc.job_row(job, full=True), http_status=status.HTTP_201_CREATED)


class AttendanceImportUndoAPIView(_ImportBase):
    def post(self, request):
        from app.data_import import services as dsvc
        from app.data_import.models import ImportJob
        from . import device_import as di
        organization, err = self.get_organization(request)
        if err:
            return err
        job = ImportJob.objects.filter(organization=organization, kind="ATTENDANCE",
                                       id=request.data.get("job_id") or 0).first()
        if job is None:
            return self.failure("Import not found.", status.HTTP_404_NOT_FOUND)
        try:
            out = di.undo(job, request.user)
        except di.DeviceImportError as exc:
            return self.fail_import(exc)
        self.audit(request=request, organization=organization, action="UPDATE", module="ATTENDANCE",
                   object_type="ImportJob", object_id=job.id,
                   description=f"Attendance import #{job.id} undone ({out['undone']} days).")
        return self.success(f"{out['undone']} day(s) put back; {len(out['skipped'])} could not be.",
                            {**out, "job": dsvc.job_row(job)})


class AttendanceImportProfilesAPIView(_ImportBase):
    def post(self, request):
        from . import device_import as di
        from .models import AttendanceImportProfile
        organization, err = self.get_organization(request)
        if err:
            return err
        action = str(request.data.get("action") or "").lower()
        if action == "delete":
            n = AttendanceImportProfile.objects.filter(organization=organization, id=request.data.get("id") or 0) \
                .delete()[0]
            if not n:
                return self.failure("Import profile not found.", status.HTTP_404_NOT_FOUND)
        elif action == "save":
            mapping = self.json_value(request, "mapping") or {}
            name = str(request.data.get("name") or "").strip()[:80]
            shape = str(request.data.get("shape") or "").upper()
            errs = {}
            if not name:
                errs["name"] = ["Required."]
            if shape not in ("PUNCH_LOG", "DAILY_SUMMARY"):
                errs["shape"] = ["PUNCH_LOG | DAILY_SUMMARY"]
            if not isinstance(mapping, dict) or "person" not in mapping:
                errs["mapping"] = ["{field: column name}; person is required."]
            elif set(mapping) - set(di.FIELDS):
                errs["mapping"] = ["Fields: " + ", ".join(di.FIELDS)]
            do = str(request.data.get("date_order") or "DMY").upper()
            mb = str(request.data.get("match_by") or "AUTO").upper()
            if do not in ("DMY", "MDY", "YMD"):
                errs["date_order"] = ["DMY | MDY | YMD"]
            if mb not in ("AUTO", "DEVICE_ID", "EMPLOYEE_CODE"):
                errs["match_by"] = ["AUTO | DEVICE_ID | EMPLOYEE_CODE"]
            if errs:
                return Response({"status": False, "message": "Validation failed.", "errors": errs},
                                status=status.HTTP_400_BAD_REQUEST)
            p = AttendanceImportProfile.objects.filter(organization=organization, id=request.data.get("id") or 0).first()
            if request.data.get("id") and p is None:
                return self.failure("Import profile not found.", status.HTTP_404_NOT_FOUND)
            if AttendanceImportProfile.objects.filter(organization=organization, name__iexact=name) \
                    .exclude(pk=getattr(p, "pk", None)).exists():
                return Response({"status": False, "message": "Validation failed.",
                                 "errors": {"name": ["A profile with this name exists."]}},
                                status=status.HTTP_400_BAD_REQUEST)
            p = p or AttendanceImportProfile(organization=organization, created_by=request.user)
            p.name, p.shape, p.mapping, p.date_order, p.match_by = name, shape, mapping, do, mb
            p.preset = str(request.data.get("preset") or "")[:40]
            p.save()
        rows = [di.profile_row(p) for p in AttendanceImportProfile.objects.filter(organization=organization)]
        return self.success("Import profiles.", rows)


class AttendanceImportLinkIdsAPIView(_ImportBase):
    """Also needs employee.update (it changes the employee's device ID)."""

    def post(self, request):
        from common.permissions import has_perm
        from . import device_import as di
        organization, err = self.get_organization(request)
        if err:
            return err
        if not has_perm(request, organization, "employee.update"):
            return self.failure("You do not have permission to change employees.", status.HTTP_403_FORBIDDEN)
        links = self.json_value(request, "links", [])
        if not isinstance(links, list) or not links or len(links) > 1000:
            return Response({"status": False, "message": "Validation failed.",
                             "errors": {"links": ["1 to 1000 {device_id, employee_id}."]}},
                            status=status.HTTP_400_BAD_REQUEST)
        done, errors = di.link_ids(organization, links)
        return self.success(f"{len(done)} device ID(s) saved.", {"done": done, "errors": errors})


# =========================================================
# Batch 63: kiosk config, undo ("Not you?"), face index
# =========================================================
def kiosk_config_version(st, device=None):
    """Batch 68: moved to kiosk/config.py (device settings are part of it now)."""
    from .kiosk.config import config_version
    return config_version(st, device)


def kiosk_config(device, request=None):
    from .kiosk.config import kiosk_config as _cfg
    return _cfg(device, request)


def kiosk_undo_token(device, punch, attendance, before):
    from django.core import signing
    prev = before if before and before["id"] == attendance.id else None
    if prev:
        prev = {"status": prev["status"], "entry_source": prev["entry_source"], "manual_note": prev["manual_note"]}
    return signing.dumps({"p": punch.id, "d": device.id, "a": attendance.id, "prev": prev}, salt="kiosk-undo",
                         compress=True)


class KioskConfigAPIView(KioskBaseAPIView):
    """#KIOSK what this kiosk should do (call on start and whenever config_version in an answer changes)."""

    def post(self, request):
        device, err = self.get_device(request)
        if err:
            return err
        AttendanceDevice.objects.filter(pk=device.pk).update(last_seen_at=timezone.now(), last_ip=client_ip(request))
        return Response({"status": True, "message": "Kiosk settings.", "data": kiosk_config(device, request)})


class KioskUndoAPIView(KioskBaseAPIView):
    """#KIOSK {undo_token} within undo_seconds of the punch ("Not you?"): the punch is taken back."""

    def post(self, request):
        from django.core import signing
        device, err = self.get_device(request)
        if err:
            return err
        st = get_attendance_settings(device.organization)
        secs = int(getattr(st, "kiosk_undo_seconds", 30) or 0)
        if secs <= 0:
            return self.fail("Undo is switched off.")
        try:
            tok = signing.loads(str(request.data.get("undo_token") or ""), salt="kiosk-undo", max_age=secs + 5)
        except signing.SignatureExpired:
            return self.fail("Too late to undo. Ask HR to correct it.", status.HTTP_410_GONE)
        except signing.BadSignature:
            return self.fail("Validation failed.", errors={"undo_token": ["Invalid."]})
        if tok.get("d") != device.id:
            return self.fail("This punch was made on another kiosk.", status.HTTP_403_FORBIDDEN)
        with transaction.atomic():
            punch = AttendancePunch.objects.select_related("attendance").select_for_update().filter(
                pk=tok.get("p"), attendance_id=tok.get("a"), attendance__organization=device.organization).first()
            if punch is None:
                return self.fail("Already undone.", status.HTTP_410_GONE)
            rec = punch.attendance
            if rec.punches.filter(punched_at__gt=punch.punched_at).exists():
                return self.fail("A later punch exists; ask HR to correct it.", status.HTTP_409_CONFLICT)
            who = rec.employee
            ptype = punch.punch_type
            punch.delete()
            if ptype == "CHECK_OUT":
                rec.check_out = None
                rec.status = "INCOMPLETE"
                rec.save()
                calculate_attendance(rec)
            elif tok.get("prev") is None and not rec.punches.exists():
                rec.delete()
                rec = None
            else:
                prev = tok.get("prev") or {}
                rec.check_in = None
                rec.net_work_minutes = rec.late_minutes = rec.early_departure_minutes = rec.overtime_minutes = 0
                rec.status = prev.get("status") or "INCOMPLETE"
                rec.entry_source = prev.get("entry_source") or rec.entry_source
                rec.manual_note = prev.get("manual_note") or ""
                rec.save()
        try:
            log_activity(request=None, user=None, action="DELETE", module="ATTENDANCE", object_type="AttendancePunch",
                         object_id=tok.get("p"),
                         description=f"{ptype} for {who.employee_code} undone at kiosk {device.device_code} (Not you?).")
        except Exception:
            pass
        return Response({"status": True, "message": "Punch taken back. Try again.",
                         "data": {"punch_type": ptype, "employee_code": who.employee_code,
                                  "attendance_id": rec.id if rec else None}})


class FaceIndexAPIView(AttendanceBaseAPIView):
    """#A perm settings.manage | attendance.correct  {} state | {action: build, only_missing?} (background)."""

    def post(self, request):
        from common.permissions import has_any_perm
        from .face import identify as _fi
        organization, err = self.get_organization(request)
        if err:
            return err
        if not has_any_perm(request, organization, ("settings.manage", "attendance.correct")):
            return self.failure("You do not have permission to perform this action.", status.HTTP_403_FORBIDDEN)
        if str(request.data.get("action") or "").lower() == "build":
            only = str(request.data.get("only_missing") or "").lower() in ("1", "true", "yes")
            from .tasks import face_index_task
            org_id = organization.id

            def go():
                try:
                    face_index_task.delay(org_id, only)
                except Exception:                              # noqa: BLE001
                    face_index_task(org_id, only)
            transaction.on_commit(go)
            return self.success("Building face signatures in the background. Refresh in a minute.",
                                _fi.status(organization))
        return self.success("Face index.", _fi.status(organization))


# =========================================================
# =========================================================
# BATCH 68 — kiosk offline / device settings / health / group capture
# =========================================================
# =========================================================

def _roster_version(device, st=None):
    try:
        from .kiosk.config import roster_version
        return roster_version(device, st)
    except Exception:                                          # noqa: BLE001
        return None


def _file_url(f):
    try:
        return f.url if f else None
    except Exception:                                          # noqa: BLE001
        return None


def _kiosk_notices(device):
    try:
        from app.subscriptions.maintenance import status as maint_status
        return maint_status("KIOSK", device.organization_id)
    except Exception:                                          # noqa: BLE001
        return {"active": [], "upcoming": []}


class KioskHeartbeatAPIView(KioskBaseAPIView):
    """#KIOSK every heartbeat_seconds (5 min): health in; versions, offline limit, maintenance out.
    {app_version?, pending_count?, oldest_pending_at?, storage_free_mb?, phone_model?, os_version?, face_ms?,
    camera_mp?, offline_since?, battery?}"""

    def post(self, request):
        from .kiosk.config import heartbeat
        device, err = self.get_device(request)
        if err:
            return err
        data = heartbeat(device, request.data, client_ip(request))
        data["maintenance"] = _kiosk_notices(device)
        return Response({"status": True, "message": "OK", "data": data})


class KioskRosterAPIView(KioskBaseAPIView):
    """#KIOSK {since? (cursor from the last answer), model_version?}: staff list for matching on the phone —
    changes only after the first call; "ids" = everyone who belongs on this kiosk (remove the rest)."""

    def post(self, request):
        from .kiosk.roster import RosterError, roster
        device, err = self.get_device(request)
        if err:
            return err
        try:
            data = roster(device, request.data.get("since"), request.data.get("model_version"))
        except RosterError as exc:
            return self.fail(exc.message, exc.http_status, errors={"reason": [exc.reason]})
        AttendanceDevice.objects.filter(pk=device.pk).update(last_seen_at=timezone.now(), last_ip=client_ip(request))
        return Response({"status": True, "message": "Staff list.", "data": data})


class KioskSyncAPIView(KioskBaseAPIView):
    """#KIOSK offline punches (up to 50). JSON {items: [...]} or multipart items=<JSON text> + selfie_<client_id>
    + group_<group_client_id> files. Each item gets a final result; see kiosk/sync.py."""

    def post(self, request):
        import json
        from .kiosk.sync import intake
        device, err = self.get_device(request)
        if err:
            return err
        st = get_attendance_settings(device.organization)
        if getattr(st, "attendance_mode", "PUNCH") == "MANUAL":
            return self.fail("Punching is switched off for the company.", errors={"reason": ["PUNCH_OFF"]})
        items = request.data.get("items")
        if isinstance(items, str):
            try:
                items = json.loads(items or "[]")
            except ValueError:
                return self.fail("Validation failed.", errors={"items": ["Must be a JSON list."]})
        try:
            data = intake(device, items, request.FILES)
        except ValueError as exc:
            return self.fail("Validation failed.", errors={"items": [str(exc)]})
        data.update(server_time=timezone.now(), config_version=kiosk_config_version(st, device),
                    roster_version=_roster_version(device, st))
        return Response({"status": True, "message": "Synced.", "data": data})


class KioskSettingsAPIView(KioskBaseAPIView):
    """#KIOSK kiosk admin screen {pin, ...device fields?}: same fields and checks as device/settings/ on the
    admin website (kiosk_mode, max_faces, session_seconds, session_max_faces, offline_enabled, offline_hours).
    Wrong PIN 5 times -> locked 15 minutes (423). The PIN itself is set on the admin website only."""

    def post(self, request):
        from .kiosk.config import SettingsError, check_pin, device_settings, update_device_settings
        device, err = self.get_device(request)
        if err:
            return err
        try:
            check_pin(device, request.data.get("pin"))
            changes = update_device_settings(device, request.data)
        except SettingsError as exc:
            return self.fail(exc.message, exc.http_status, errors=exc.errors)
        if changes:
            try:
                log_activity(request=None, user=None, action="UPDATE", module="ATTENDANCE",
                             object_type="AttendanceDevice", object_id=device.id,
                             description=f"Kiosk {device.device_code} settings changed on the kiosk.",
                             new_data={k: v[1] for k, v in changes.items()}, organization=device.organization)
            except Exception:                                  # noqa: BLE001
                pass
        data = device_settings(device)
        data["config_version"] = kiosk_config_version(get_attendance_settings(device.organization), device)
        return Response({"status": True, "message": "Settings saved." if changes else "Kiosk settings.",
                         "data": data})


class KioskPunchGroupAPIView(KioskBaseAPIView):
    """#KIOSK online group photo / group session (multipart): mode, photo, faces=<JSON>, face_<index> crops,
    latitude?, longitude?. A result per person; see face/group.py."""

    def post(self, request):
        from .face.group import GroupError, punch_group
        device, err = self.get_device(request)
        if err:
            return err
        st = get_attendance_settings(device.organization)

        def undo(punch, att):
            return kiosk_undo_token(device, punch, att, None)
        try:
            grp, results, ok = punch_group(device, request.data, request.FILES, undo)
        except GroupError as exc:
            if exc.http_status == 503:
                return self.service_down()
            return self.fail(exc.message, exc.http_status, errors=exc.errors)
        AttendanceDevice.objects.filter(pk=device.pk).update(last_seen_at=timezone.now(), last_ip=client_ip(request))
        return Response({"status": True, "message": f"{ok} of {len(results)} recorded.",
                         "data": {"group_id": grp.id, "results": results, "recorded": ok,
                                  "undo_seconds": int(getattr(st, "kiosk_undo_seconds", 30) or 0),
                                  "config_version": kiosk_config_version(st, device),
                                  "roster_version": _roster_version(device, st)}},
                        status=status.HTTP_201_CREATED)


class AttendanceDeviceSettingsAPIView(AttendanceDeviceBaseAPIView):
    """#A perm attendance.device_manage {device_id, ...fields?, admin_pin? ("" removes)}: view / change the
    device's kiosk settings — the same fields the kiosk admin screen shows."""

    def post(self, request):
        from .kiosk.config import SettingsError, device_settings, update_device_settings
        organization, err = self.get_organization(request)
        if err:
            return err
        device, err = self.get_device(request, organization)
        if err:
            return err
        try:
            changes = update_device_settings(device, request.data, allow_pin=True)
        except SettingsError as exc:
            return self.invalid(exc.errors)
        if changes:
            device.updated_by = request.user
            device.save(update_fields=["updated_by", "updated_at"])
            self.audit(request=request, action="UPDATE", module="ATTENDANCE", object_type="AttendanceDevice",
                       object_id=device.id, description=f"Kiosk {device.device_code} settings changed.",
                       new_data={k: v[1] for k, v in changes.items()})
        return self.success("Settings saved." if changes else "Device settings.", device_settings(device))


def offline_row(r, urls=True):
    emp = r.employee
    return {
        "id": r.id, "client_id": r.client_id, "status": r.status, "status_label": r.get_status_display(),
        "reason": r.reason or None, "message": r.message, "flags": r.flags or [],
        "device": {"id": r.device_id, "name": r.device.name, "device_code": r.device.device_code} if r.device else None,
        "employee": {"id": emp.id, "employee_code": emp.employee_code,
                     "name": f"{emp.first_name} {emp.last_name or ''}".strip()} if emp else None,
        "employee_code": r.employee_code, "identified_by": r.identified_by,
        "taken_at": r.taken_at, "device_time": r.device_time, "received_at": r.received_at, "work_date": r.work_date,
        "device_score": r.device_score, "server_score": r.server_score, "liveness_passed": r.liveness_passed,
        "selfie": _file_url(r.selfie) if urls else None, "group_id": r.group_id,
        "attendance_id": r.attendance_id, "punch_id": r.punch_id, "changes": (r.details or {}).get("changes"),
        "reviewed_by": (r.reviewed_by.get_full_name() or r.reviewed_by.username) if r.reviewed_by_id else None,
        "reviewed_at": r.reviewed_at, "review_note": r.review_note or None,
    }


class KioskSyncListAPIView(AttendanceBaseAPIView):
    """#A perm attendance.correct | attendance.view_all  sync history and review list
    {status? (REVIEW for the review list), device_id?, employee_id?, reason?, from_date?, to_date?, page?}"""
    required_perms = ("attendance.correct", "attendance.view_all")

    def post(self, request):
        from datetime import datetime as _dt, time as _t
        from .models import KioskOfflinePunch
        organization, err = self.get_organization(request)
        if err:
            return err
        d = request.data
        qs = KioskOfflinePunch.objects.filter(organization=organization).select_related("device", "employee",
                                                                                        "reviewed_by")
        if d.get("status"):
            qs = qs.filter(status=str(d.get("status")).upper())
        for key, field in (("device_id", "device_id"), ("employee_id", "employee_id"), ("group_id", "group_id")):
            if d.get(key):
                qs = qs.filter(**{field: d.get(key)})
        if d.get("reason"):
            qs = qs.filter(reason=str(d.get("reason")).upper())
        try:
            f, t = self.parse_date(d.get("from_date"), "from_date"), self.parse_date(d.get("to_date"), "to_date")
        except ValueError as exc:
            return self.failure(str(exc))
        tz = timezone.get_current_timezone()
        if f:
            qs = qs.filter(taken_at__gte=timezone.make_aware(_dt.combine(f, _t.min), tz))
        if t:
            qs = qs.filter(taken_at__lt=timezone.make_aware(_dt.combine(t + timedelta(days=1), _t.min), tz))
        counts = {s: 0 for s, _ in KioskOfflinePunch.STATUS_CHOICES}
        for row in KioskOfflinePunch.objects.filter(organization=organization).values("status").annotate(
                n=models_count("id")):
            counts[row["status"]] = row["n"]
        rows, pagination = page_or_cap(request, qs.order_by("-taken_at", "-id"))
        from .kiosk.merge import LABELS
        return self.success("Kiosk sync.", [offline_row(r) for r in rows],
                            extra={"counts": counts, "reasons": LABELS,
                                   **({"pagination": pagination} if pagination else {})})


def models_count(field):
    from django.db.models import Count
    return Count(field)


class KioskSyncDecideAPIView(AttendanceBaseAPIView):
    """#A perm attendance.correct {ids: [..] | id, action: APPROVE | REJECT, note?}: approve applies the punch
    with the same merge rules (not when payroll is finalised, on leave, a pending request, not employed)."""
    required_perms = ("attendance.correct",)

    def post(self, request):
        from common.services import data_list
        from .kiosk.sync import decide
        from .models import KioskOfflinePunch
        organization, err = self.get_organization(request)
        if err:
            return err
        action = str(request.data.get("action") or "").upper()
        if action not in ("APPROVE", "REJECT"):
            return Response({"status": False, "message": "Validation failed.",
                             "errors": {"action": ["APPROVE or REJECT."]}}, status=status.HTTP_400_BAD_REQUEST)
        ids = data_list(request.data, "ids") or ([request.data.get("id")] if request.data.get("id") else [])
        try:
            ids = [int(i) for i in ids][:200]
        except (TypeError, ValueError):
            return self.failure("ids must be numbers.")
        if not ids:
            return self.failure("Send id or ids.")
        note = str(request.data.get("note") or "")
        if action == "REJECT" and not note.strip():
            return Response({"status": False, "message": "Validation failed.",
                             "errors": {"note": ["Give a reason to reject."]}}, status=status.HTTP_400_BAD_REQUEST)
        out = []
        for r in KioskOfflinePunch.objects.filter(organization=organization, id__in=ids).select_related(
                "employee", "device", "organization"):
            ok, msg = decide(r, action == "APPROVE", request.user, note)
            out.append({"id": r.id, "ok": ok, "message": msg, "status": r.status})
            if ok:
                self.audit(request=request, action="UPDATE", module="ATTENDANCE", object_type="KioskOfflinePunch",
                           object_id=r.id, description=f"Offline kiosk punch {action.lower()}d: {msg}")
        missing = set(ids) - {o["id"] for o in out}
        out += [{"id": i, "ok": False, "message": "Not found.", "status": None} for i in sorted(missing)]
        done = sum(1 for o in out if o["ok"])
        return self.success(f"{done} of {len(out)} done.", out)


class KioskGroupDetailAPIView(AttendanceBaseAPIView):
    """#A perm attendance.view_all | attendance.correct {group_id}: the full group photo with a box per face and the
    matched names (employees only ever see their own face crop on their punch)."""
    required_perms = ("attendance.view_all", "attendance.correct")

    def post(self, request):
        from .models import KioskGroupCapture
        organization, err = self.get_organization(request)
        if err:
            return err
        g = KioskGroupCapture.objects.select_related("device").filter(
            organization=organization, id=request.data.get("group_id") or 0).first()
        if g is None:
            return self.failure("Group capture not found.", status.HTTP_404_NOT_FOUND)
        ids = {f.get("employee_id") for f in (g.faces or []) if f.get("employee_id")}
        names = {e.id: (e.employee_code, f"{e.first_name} {e.last_name or ''}".strip())
                 for e in Employee.objects.filter(organization=organization, id__in=ids)}
        faces = []
        for f in g.faces or []:
            n = names.get(f.get("employee_id"))
            faces.append({"index": f.get("index"), "box": f.get("box"), "status": f.get("status"),
                          "reason": f.get("reason"), "score": f.get("score"), "punch_type": f.get("punch_type"),
                          "employee": {"id": f["employee_id"], "employee_code": n[0], "name": n[1]} if n else None})
        return self.success("Group capture.", {
            "id": g.id, "mode": g.mode, "offline": g.offline, "captured_at": g.captured_at,
            "device": {"id": g.device_id, "name": g.device.name, "device_code": g.device.device_code} if g.device else None,
            "photo": _file_url(g.photo), "faces": faces,
            "recorded": sum(1 for f in faces if f["status"] in ("OK", "APPLIED"))})
