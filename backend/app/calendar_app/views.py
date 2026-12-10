from django.db import transaction, IntegrityError
from django.db.models import Q
from django.utils.dateparse import parse_date
from datetime import date, datetime

from openpyxl import load_workbook

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from common.permissions import RequiredPermsMixin

from common.services import get_user_organization
from app.audit.services import log_activity
from app.attendance.models import Shift
from app.attendance.services import get_employee_for_user

from .models import WeeklyOffRule, CalendarHoliday
from .serializers import (
    WeeklyOffRuleSerializer,
    CalendarHolidaySerializer,
    CalendarHolidayWriteSerializer,
    EmployeeCalendarRequestSerializer,
    EmployeeCalendarDaySerializer,
)
from .services import get_employee_calendar


# =========================================================
# WEEKLY OFF RULE LIST
# =========================================================

class WeeklyOffRuleListAPIView(RequiredPermsMixin, APIView):
    required_perms = ("calendar.manage", "settings.manage", "attendance.view_all", "attendance.view_team")
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        rules = WeeklyOffRule.objects.filter(
            shift__organization=organization,
            is_active=True,
        ).select_related("shift")

        shift_id = request.data.get("shift_id")

        if shift_id:
            rules = rules.filter(shift_id=shift_id)

        serializer = WeeklyOffRuleSerializer(
            rules.order_by(
                "shift__name",
                "day_of_week",
                "week_of_month",
                "-effective_from",
            ),
            many=True,
            context={"organization": organization},
        )

        return Response(
            {
                "status": True,
                "message": "Weekly-off rules fetched successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# WEEKLY OFF RULE CREATE
# =========================================================

class WeeklyOffRuleCreateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("calendar.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        data = request.data.copy()
        data.pop("organization_id", None)

        serializer = WeeklyOffRuleSerializer(
            data=data,
            context={"organization": organization},
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        rule = serializer.save(
            created_by=request.user,
            updated_by=request.user,
        )

        log_activity(
            request=request,
            action="CREATE",
            module="CALENDAR",
            object_type="WeeklyOffRule",
            object_id=rule.id,
            description=(
                f"Weekly-off rule created for shift {rule.shift.name}."
            ),
            new_data={
                "shift_id": rule.shift_id,
                "day_of_week": rule.day_of_week,
                "week_of_month": rule.week_of_month,
                "effective_from": str(rule.effective_from),
                "effective_to": (
                    str(rule.effective_to)
                    if rule.effective_to else None
                ),
            },
        )

        return Response(
            {
                "status": True,
                "message": "Weekly-off rule created successfully.",
                "data": WeeklyOffRuleSerializer(
                    rule,
                    context={"organization": organization},
                ).data,
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# CREATE THE SAME WEEKLY-OFF RULE FOR ALL ACTIVE SHIFTS
# =========================================================

class WeeklyOffRuleBulkCreateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("calendar.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        shifts = list(
            Shift.objects.filter(
                organization=organization,
                is_active=True,
            ).order_by("id")
        )

        if not shifts:
            return Response(
                {
                    "status": False,
                    "message": "No active shifts found.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        data = request.data.copy()
        data.pop("organization_id", None)
        data.pop("shift", None)
        data.pop("shift_id", None)

        # Validate the rule for every shift before creating any rows.
        serializers_to_save = []

        for shift in shifts:
            shift_data = data.copy()
            shift_data["shift"] = shift.id

            serializer = WeeklyOffRuleSerializer(
                data=shift_data,
                context={"organization": organization},
            )

            if not serializer.is_valid():
                return Response(
                    {
                        "status": False,
                        "message": (
                            "Weekly-off rule validation failed. "
                            "No rules were created."
                        ),
                        "shift_id": shift.id,
                        "shift_name": shift.name,
                        "errors": serializer.errors,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            serializers_to_save.append(serializer)

        created_rules = []

        for serializer in serializers_to_save:
            rule = serializer.save(
                created_by=request.user,
                updated_by=request.user,
            )
            created_rules.append(rule)

        result_serializer = WeeklyOffRuleSerializer(
            created_rules,
            many=True,
            context={"organization": organization},
        )

        return Response(
            {
                "status": True,
                "message": (
                    "Weekly-off rule created for all active shifts."
                ),
                "data": result_serializer.data,
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# WEEKLY OFF RULE UPDATE
# =========================================================

class WeeklyOffRuleUpdateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("calendar.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        rule_id = request.data.get("rule_id")

        if not rule_id:
            return Response(
                {
                    "status": False,
                    "message": "rule_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        rule = WeeklyOffRule.objects.filter(
            id=rule_id,
            shift__organization=organization,
            is_active=True,
        ).select_related("shift").first()

        if not rule:
            return Response(
                {
                    "status": False,
                    "message": "Weekly-off rule not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        old_data = {
            "shift_id": rule.shift_id,
            "day_of_week": rule.day_of_week,
            "week_of_month": rule.week_of_month,
            "effective_from": str(rule.effective_from),
            "effective_to": (
                str(rule.effective_to)
                if rule.effective_to else None
            ),
        }

        data = request.data.copy()
        data.pop("rule_id", None)
        data.pop("organization_id", None)

        serializer = WeeklyOffRuleSerializer(
            rule,
            data=data,
            partial=True,
            context={"organization": organization},
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        rule = serializer.save(updated_by=request.user)

        new_data = {
            "shift_id": rule.shift_id,
            "day_of_week": rule.day_of_week,
            "week_of_month": rule.week_of_month,
            "effective_from": str(rule.effective_from),
            "effective_to": (
                str(rule.effective_to)
                if rule.effective_to else None
            ),
        }

        log_activity(
            request=request,
            action="UPDATE",
            module="CALENDAR",
            object_type="WeeklyOffRule",
            object_id=rule.id,
            description=(
                f"Weekly-off rule updated for shift {rule.shift.name}."
            ),
            old_data=old_data,
            new_data=new_data,
        )

        return Response(
            {
                "status": True,
                "message": "Weekly-off rule updated successfully.",
                "data": WeeklyOffRuleSerializer(
                    rule,
                    context={"organization": organization},
                ).data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# WEEKLY OFF RULE DEACTIVATE
# =========================================================

class WeeklyOffRuleDeactivateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("calendar.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        rule_id = request.data.get("rule_id")

        if not rule_id:
            return Response(
                {
                    "status": False,
                    "message": "rule_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        rule = WeeklyOffRule.objects.filter(
            id=rule_id,
            shift__organization=organization,
            is_active=True,
        ).select_related("shift").first()

        if not rule:
            return Response(
                {
                    "status": False,
                    "message": "Weekly-off rule not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # Close the rule instead of disabling it, so historical dates
        # can still resolve against this rule.
        effective_to_value = request.data.get("effective_to")

        if not effective_to_value:
            return Response(
                {
                    "status": False,
                    "message": (
                        "effective_to is required to close a weekly-off "
                        "rule while preserving historical calendar data."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        effective_to = parse_date(str(effective_to_value))

        if not effective_to:
            return Response(
                {
                    "status": False,
                    "message": "effective_to must use YYYY-MM-DD format.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if effective_to < rule.effective_from:
            return Response(
                {
                    "status": False,
                    "message": (
                        "effective_to cannot be before effective_from."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_data = {
            "effective_to": (
                str(rule.effective_to)
                if rule.effective_to else None
            ),
        }

        rule.effective_to = effective_to
        rule.updated_by = request.user
        rule.save(
            update_fields=[
                "effective_to",
                "updated_by",
                "updated_at",
            ]
        )

        log_activity(
            request=request,
            action="UPDATE",
            module="CALENDAR",
            object_type="WeeklyOffRule",
            object_id=rule.id,
            description=(
                f"Weekly-off rule closed for shift {rule.shift.name}."
            ),
            old_data=old_data,
            new_data={"effective_to": str(effective_to)},
        )

        return Response(
            {
                "status": True,
                "message": "Weekly-off rule closed successfully.",
                "data": {
                    "rule_id": rule.id,
                    "effective_to": str(rule.effective_to),
                },
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# HOLIDAY LIST
# =========================================================

class CalendarHolidayListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        holidays = CalendarHoliday.objects.filter(
            organization=organization,
            is_active=True,
        )

        date_from = request.data.get("date_from")
        date_to = request.data.get("date_to")
        search = request.data.get("search")

        if date_from:
            date_from = parse_date(str(date_from))

            if not date_from:
                return Response(
                    {
                        "status": False,
                        "message": (
                            "date_from must use YYYY-MM-DD format."
                        ),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            holidays = holidays.filter(date__gte=date_from)

        if date_to:
            date_to = parse_date(str(date_to))

            if not date_to:
                return Response(
                    {
                        "status": False,
                        "message": "date_to must use YYYY-MM-DD format.",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            holidays = holidays.filter(date__lte=date_to)

        if date_from and date_to and date_to < date_from:
            return Response(
                {
                    "status": False,
                    "message:": "date_to cannot be earlier than date_from.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if search:
            search = search.strip()
            holidays = holidays.filter(
                Q(name__icontains=search)
                | Q(description__icontains=search)
            )

        serializer = CalendarHolidaySerializer(
            holidays.order_by("date"),
            many=True,
        )

        return Response(
            {
                "status": True,
                "message": "Holidays fetched successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# HOLIDAY CREATE
# =========================================================

class CalendarHolidayCreateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("calendar.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        data = request.data.copy()
        data.pop("organization_id", None)

        serializer = CalendarHolidayWriteSerializer(
            data=data,
            context={"organization": organization},
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        holiday = serializer.save(
            organization=organization,
            created_by=request.user,
            updated_by=request.user,
        )

        log_activity(
            request=request,
            action="CREATE",
            module="CALENDAR",
            object_type="CalendarHoliday",
            object_id=holiday.id,
            description=f"Holiday {holiday.name} created.",
            new_data={
                "date": str(holiday.date),
                "name": holiday.name,
                "holiday_type": holiday.holiday_type,
                "pay_type": holiday.pay_type,
                "is_optional": holiday.is_optional,
            },
        )

        return Response(
            {
                "status": True,
                "message": "Holiday created successfully.",
                "data": CalendarHolidaySerializer(holiday).data,
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# HOLIDAY UPDATE
# =========================================================

class CalendarHolidayUpdateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("calendar.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        holiday_id = request.data.get("holiday_id")

        if not holiday_id:
            return Response(
                {
                    "status": False,
                    "message": "holiday_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        holiday = CalendarHoliday.objects.filter(
            id=holiday_id,
            organization=organization,
            is_active=True,
        ).first()

        if not holiday:
            return Response(
                {
                    "status": False,
                    "message": "Holiday not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        old_data = {
            "date": str(holiday.date),
            "name": holiday.name,
            "holiday_type": holiday.holiday_type,
            "pay_type": holiday.pay_type,
            "is_optional": holiday.is_optional,
            "description": holiday.description,
        }

        data = request.data.copy()
        data.pop("holiday_id", None)
        data.pop("organization_id", None)

        serializer = CalendarHolidayWriteSerializer(
            holiday,
            data=data,
            partial=True,
            context={"organization": organization},
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        holiday = serializer.save(updated_by=request.user)

        new_data = {
            "date": str(holiday.date),
            "name": holiday.name,
            "holiday_type": holiday.holiday_type,
            "pay_type": holiday.pay_type,
            "is_optional": holiday.is_optional,
            "description": holiday.description,
        }

        log_activity(
            request=request,
            action="UPDATE",
            module="CALENDAR",
            object_type="CalendarHoliday",
            object_id=holiday.id,
            description=f"Holiday {holiday.name} updated.",
            old_data=old_data,
            new_data=new_data,
        )

        return Response(
            {
                "status": True,
                "message": "Holiday updated successfully.",
                "data": CalendarHolidaySerializer(holiday).data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# HOLIDAY DEACTIVATE
# =========================================================

class CalendarHolidayDeactivateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("calendar.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        holiday_id = request.data.get("holiday_id")

        if not holiday_id:
            return Response(
                {
                    "status": False,
                    "message": "holiday_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        holiday = CalendarHoliday.objects.filter(
            id=holiday_id,
            organization=organization,
            is_active=True,
        ).first()

        if not holiday:
            return Response(
                {
                    "status": False,
                    "message": "Holiday not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        old_data = {"is_active": holiday.is_active}

        holiday.is_active = False
        holiday.updated_by = request.user
        holiday.save(
            update_fields=["is_active", "updated_by", "updated_at"]
        )

        log_activity(
            request=request,
            action="DELETE",
            module="CALENDAR",
            object_type="CalendarHoliday",
            object_id=holiday.id,
            description=f"Holiday {holiday.name} deactivated.",
            old_data=old_data,
            new_data={"is_active": False},
        )

        return Response(
            {
                "status": True,
                "message": "Holiday deactivated successfully.",
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# HOLIDAY BULK IMPORT FROM EXCEL
# =========================================================

class CalendarHolidayBulkImportAPIView(RequiredPermsMixin, APIView):
    required_perms = ("calendar.manage",)
    permission_classes = [IsAuthenticated]

    MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 MB
    MAX_ROWS = 1000

    REQUIRED_COLUMNS = {
        "date",
        "name",
        "holiday_type",
        "pay_type",
    }

    ALLOWED_COLUMNS = {
        "date",
        "name",
        "holiday_type",
        "pay_type",
        "is_optional",
        "description",
    }

    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        uploaded_file = request.FILES.get("file")

        if not uploaded_file:
            return Response(
                {
                    "status": False,
                    "message": "Please upload an Excel file using the 'file' field.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if uploaded_file.size > self.MAX_FILE_SIZE:
            return Response(
                {
                    "status": False,
                    "message": "File size cannot exceed 5 MB.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not uploaded_file.name.lower().endswith(".xlsx"):
            return Response(
                {
                    "status": False,
                    "message": "Only .xlsx Excel files are supported.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            workbook = load_workbook(
                uploaded_file,
                read_only=True,
                data_only=True,
            )
        except Exception:
            return Response(
                {
                    "status": False,
                    "message": "The uploaded Excel file could not be read.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            if "Holidays" in workbook.sheetnames:
                worksheet = workbook["Holidays"]
            else:
                worksheet = workbook.active

            rows = worksheet.iter_rows(values_only=True)
            header_row = next(rows, None)

            if not header_row:
                return Response(
                    {
                        "status": False,
                        "message": "The Excel sheet is empty.",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            headers = [
                str(value).strip().lower() if value is not None else ""
                for value in header_row
            ]

            if len(headers) != len(set(headers)):
                return Response(
                    {
                        "status": False,
                        "message": "The Excel file contains duplicate column headers.",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            missing_columns = self.REQUIRED_COLUMNS - set(headers)

            if missing_columns:
                return Response(
                    {
                        "status": False,
                        "message": "Required Excel columns are missing.",
                        "errors": {
                            "missing_columns": sorted(missing_columns),
                        },
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            unknown_columns = set(headers) - self.ALLOWED_COLUMNS

            if unknown_columns:
                return Response(
                    {
                        "status": False,
                        "message": "The Excel file contains unsupported columns.",
                        "errors": {
                            "unknown_columns": sorted(unknown_columns),
                        },
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            column_indexes = {
                name: index
                for index, name in enumerate(headers)
            }

            def get_value(row, column_name):
                index = column_indexes.get(column_name)

                if index is None or index >= len(row):
                    return None

                return row[index]

            def parse_holiday_date(value):
                if isinstance(value, datetime):
                    return value.date()

                if isinstance(value, date):
                    return value

                if isinstance(value, str):
                    return parse_date(value.strip())

                return None

            def parse_optional(value):
                if value is None or value == "":
                    return False

                if isinstance(value, bool):
                    return value

                if isinstance(value, int) and value in (0, 1):
                    return bool(value)

                if isinstance(value, str):
                    normalized = value.strip().lower()

                    if normalized in {"true", "yes", "1"}:
                        return True

                    if normalized in {"false", "no", "0"}:
                        return False

                raise ValueError(
                    "is_optional must be TRUE or FALSE."
                )

            prepared_rows = []
            errors = []
            seen_dates = set()

            for row_number, row in enumerate(rows, start=2):
                if not row or all(
                    value is None or (
                        isinstance(value, str)
                        and not value.strip()
                    )
                    for value in row
                ):
                    continue

                if len(prepared_rows) >= self.MAX_ROWS:
                    errors.append({
                        "row": row_number,
                        "errors": (
                            f"Maximum {self.MAX_ROWS} holiday rows "
                            "are allowed per import."
                        ),
                    })
                    break

                holiday_date = parse_holiday_date(
                    get_value(row, "date")
                )

                if holiday_date is None:
                    errors.append({
                        "row": row_number,
                        "errors": {
                            "date": "Enter a valid date in YYYY-MM-DD format."
                        },
                    })
                    continue

                if holiday_date in seen_dates:
                    errors.append({
                        "row": row_number,
                        "errors": {
                            "date": (
                                "This date appears more than once "
                                "in the uploaded file."
                            )
                        },
                    })
                    continue

                seen_dates.add(holiday_date)

                raw_name = get_value(row, "name")
                name = (
                    str(raw_name).strip()
                    if raw_name is not None
                    else ""
                )

                raw_description = get_value(row, "description")
                description = (
                    str(raw_description).strip()
                    if raw_description is not None
                    else ""
                )

                try:
                    is_optional = parse_optional(
                        get_value(row, "is_optional")
                    )
                except ValueError as exc:
                    errors.append({
                        "row": row_number,
                        "errors": {
                            "is_optional": str(exc),
                        },
                    })
                    continue

                data = {
                    "date": holiday_date,
                    "name": name,
                    "holiday_type": (
                        str(get_value(row, "holiday_type") or "")
                        .strip()
                        .upper()
                    ),
                    "pay_type": (
                        str(get_value(row, "pay_type") or "")
                        .strip()
                        .upper()
                    ),
                    "is_optional": is_optional,
                    "description": description,
                }

                serializer = CalendarHolidayWriteSerializer(
                    data=data,
                    context={
                        "organization": organization,
                    },
                )

                if not serializer.is_valid():
                    errors.append({
                        "row": row_number,
                        "errors": serializer.errors,
                    })
                    continue

                prepared_rows.append({
                    "row_number": row_number,
                    "serializer": serializer,
                })

            if not prepared_rows and not errors:
                errors.append({
                    "row": None,
                    "errors": "The Excel file contains no holiday records.",
                })

            # Validate the entire file before writing anything.
            if errors:
                return Response(
                    {
                        "status": False,
                        "message": (
                            "Holiday import failed. No holidays were imported."
                        ),
                        "errors": errors,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            created_holidays = []

            try:
                # The nested transaction lets us catch database conflicts
                # and return a response without partially saving the file.
                with transaction.atomic():
                    for item in prepared_rows:
                        holiday = item["serializer"].save(
                            organization=organization,
                            created_by=request.user,
                            updated_by=request.user,
                        )

                        created_holidays.append(holiday)

                        log_activity(
                            request=request,
                            action="CREATE",
                            module="CALENDAR",
                            object_type="CalendarHoliday",
                            object_id=holiday.id,
                            description=(
                                f"Holiday {holiday.name} created "
                                "through Excel import."
                            ),
                            new_data={
                                "date": str(holiday.date),
                                "name": holiday.name,
                                "holiday_type": holiday.holiday_type,
                                "pay_type": holiday.pay_type,
                                "is_optional": holiday.is_optional,
                            },
                        )

            except IntegrityError:
                return Response(
                    {
                        "status": False,
                        "message": (
                            "Import failed because one or more holiday "
                            "dates already exist. No holidays were imported."
                        ),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            return Response(
                {
                    "status": True,
                    "message": "Holidays imported successfully.",
                    "data": {
                        "created_count": len(created_holidays),
                        "holidays": CalendarHolidaySerializer(
                            created_holidays,
                            many=True,
                        ).data,
                    },
                },
                status=status.HTTP_201_CREATED,
            )

        finally:
            workbook.close()


# =========================================================
# EMPLOYEE COMBINED CALENDAR
# =========================================================

class EmployeeCalendarAPIView(APIView):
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
            return Response({
                "status": False,
                "message": "No active employee record found for this organization.",
                "data": None,
            }, status=status.HTTP_404_NOT_FOUND)

        request_serializer = EmployeeCalendarRequestSerializer(
            data=request.data
        )

        if not request_serializer.is_valid():
            return Response({
                "status": False,
                "message": "Invalid request data.",
                "errors": request_serializer.errors,
            }, status=status.HTTP_400_BAD_REQUEST)

        date_from = request_serializer.validated_data["date_from"]
        date_to = request_serializer.validated_data["date_to"]

        calendar_data = get_employee_calendar(
            organization=organization,
            employee=employee,
            date_from=date_from,
            date_to=date_to,
        )

        calendar_serializer = EmployeeCalendarDaySerializer(
            calendar_data,
            many=True,
        )

        return Response({
            "status": True,
            "message": "Employee calendar fetched successfully.",
            "data": {
                "employee_id": employee.id,
                "date_from": date_from,
                "date_to": date_to,
                "calendar": calendar_serializer.data,
            },
        }, status=status.HTTP_200_OK)


# =========================================================
# =========================================================
# OPTIONAL HOLIDAYS (batch 29)
#   #E optional-holidays/available/  request/  my/  cancel/
#   #A optional-holidays/list/ (scope leave.view_*)  review/ (approval engine OPTIONAL_HOLIDAY)
# A holiday with is_optional=true is a working day for an employee unless
# their request for it is APPROVED. Quota: attendance settings
# max_optional_holidays_per_year (pending + approved count).
# =========================================================
# =========================================================

from common.permissions import OrgAPIView, resolve_scope, own_request_denied, out_of_scope_denied  # noqa: E402
from .models import OptionalHolidaySelection  # noqa: E402


def _opt_row(sel):
    from app.approvals.engine import describe_for
    h, e = sel.holiday, sel.employee
    return {
        "id": sel.id, "status": sel.status, "reason": sel.reason,
        "holiday": {"id": h.id, "date": h.date, "name": h.name, "holiday_type": h.holiday_type},
        "employee": {"id": e.id, "employee_code": e.employee_code,
                     "name": f"{e.first_name} {e.last_name or ''}".strip()},
        "reviewed_by_name": (sel.reviewed_by.get_full_name() or sel.reviewed_by.username) if sel.reviewed_by else None,
        "reviewed_at": sel.reviewed_at, "review_note": sel.review_note,
        "approval": describe_for(sel.organization, "OPTIONAL_HOLIDAY", sel.id, pending=sel.status == "PENDING"),
        "created_at": sel.created_at,
    }


class OptionalHolidayBase(OrgAPIView):
    def ctx(self, request, need_employee=True):
        organization, err = get_user_organization(request)
        if err:
            return None, None, err
        employee = get_employee_for_user(request.user, organization)
        if need_employee and not employee:
            return organization, None, self.fail("No active employee profile is linked to this user.",
                                                 http_status=status.HTTP_404_NOT_FOUND)
        return organization, employee, None

    @staticmethod
    def quota(organization, employee, year):
        from app.attendance.services import get_attendance_settings
        limit = get_attendance_settings(organization).max_optional_holidays_per_year
        used = OptionalHolidaySelection.objects.filter(organization=organization, employee=employee,
                                                       holiday__date__year=year,
                                                       status__in=("PENDING", "APPROVED")).count()
        return limit, used


class OptionalHolidayAvailableAPIView(OptionalHolidayBase):
    """#E Optional holidays of a year that apply to my branch, with my request status."""

    def post(self, request):
        organization, employee, err = self.ctx(request)
        if err:
            return err
        try:
            year = int(request.data.get("year") or date.today().year)
        except (TypeError, ValueError):
            return self.fail("year must be a number.")
        mine = {s.holiday_id: s for s in OptionalHolidaySelection.objects.filter(
            employee=employee, holiday__date__year=year).exclude(status="CANCELLED")}
        rows = []
        for h in CalendarHoliday.objects.filter(organization=organization, is_active=True, is_optional=True,
                                                date__year=year).prefetch_related("branches").order_by("date"):
            ids = [b.id for b in h.branches.all()]
            if ids and employee.branch_id not in ids:
                continue
            sel = mine.get(h.id)
            rows.append({"holiday_id": h.id, "date": h.date, "name": h.name, "holiday_type": h.holiday_type,
                         "request_id": sel.id if sel else None, "request_status": sel.status if sel else None})
        limit, used = self.quota(organization, employee, year)
        body = self.ok("Optional holidays fetched successfully.", rows)
        body.data["quota"] = {"year": year, "allowed": limit, "used": used, "left": max(limit - used, 0)}
        return body


class OptionalHolidayRequestAPIView(OptionalHolidayBase):
    """#E Ask for an optional holiday."""

    @transaction.atomic
    def post(self, request):
        organization, employee, err = self.ctx(request)
        if err:
            return err
        h = CalendarHoliday.objects.filter(id=request.data.get("holiday_id") or 0, organization=organization,
                                           is_active=True, is_optional=True).prefetch_related("branches").first()
        if h is None:
            return self.fail("Optional holiday not found.", http_status=status.HTTP_404_NOT_FOUND)
        ids = [b.id for b in h.branches.all()]
        if ids and employee.branch_id not in ids:
            return self.fail("This holiday is not for your branch.")
        if h.date < date.today():
            return self.fail("This holiday is already over.")
        if OptionalHolidaySelection.objects.filter(employee=employee, holiday=h,
                                                   status__in=("PENDING", "APPROVED")).exists():
            return self.fail("You already requested this holiday.")
        from app.employees.models import Employee
        Employee.objects.select_for_update().filter(pk=employee.pk).first()
        limit, used = self.quota(organization, employee, h.date.year)
        if used >= limit:
            return self.fail(f"You can take {limit} optional holiday(s) in {h.date.year}; none left.")
        sel = OptionalHolidaySelection.objects.create(organization=organization, employee=employee, holiday=h,
                                                      reason=(request.data.get("reason") or "").strip())
        from common.permissions import get_approver_users
        from app.communications.notification_service import notify
        users = get_approver_users(organization, employee, "leave.approve", team_code="leave.view_team",
                                   all_code="leave.view_all")
        if users:
            transaction.on_commit(lambda: notify(
                users=users, event_code="OPTIONAL_HOLIDAY_REQUESTED", title="Optional holiday request",
                body=f"{employee.employee_code} asks for {h.name} ({h.date}).",
                reference_type="optional_holiday", reference_id=sel.id))
        return self.ok("Optional holiday requested.", _opt_row(sel), status.HTTP_201_CREATED)


class MyOptionalHolidayListAPIView(OptionalHolidayBase):
    """#E My optional holiday requests."""

    def post(self, request):
        organization, employee, err = self.ctx(request)
        if err:
            return err
        qs = OptionalHolidaySelection.objects.filter(organization=organization, employee=employee) \
            .select_related("holiday", "employee", "reviewed_by")
        if request.data.get("year"):
            qs = qs.filter(holiday__date__year=request.data.get("year"))
        return self.ok("Your optional holiday requests fetched successfully.", [_opt_row(s) for s in qs[:200]])


class OptionalHolidayCancelAPIView(OptionalHolidayBase):
    """#E Cancel a PENDING request, or an APPROVED one before the day."""

    @transaction.atomic
    def post(self, request):
        from app.approvals.engine import cancel_open
        organization, employee, err = self.ctx(request)
        if err:
            return err
        sel = OptionalHolidaySelection.objects.select_related("holiday", "employee").filter(
            id=request.data.get("request_id") or 0, organization=organization, employee=employee).first()
        if sel is None:
            return self.fail("Request not found.", http_status=status.HTTP_404_NOT_FOUND)
        if sel.status not in ("PENDING", "APPROVED") or sel.holiday.date <= date.today():
            return self.fail("Only pending requests, or approved ones before the day, can be cancelled.")
        sel.status = "CANCELLED"
        sel.save(update_fields=["status", "updated_at"])
        cancel_open(organization, "OPTIONAL_HOLIDAY", sel.id, request.user, "Cancelled by the employee.")
        return self.ok("Optional holiday request cancelled.", _opt_row(sel))


class OptionalHolidayListAPIView(OptionalHolidayBase):
    """#A Requests in my leave scope."""

    def post(self, request):
        organization, _employee, err = self.ctx(request, need_employee=False)
        if err:
            return err
        scope, err = resolve_scope(request, organization, request.data.get("scope"), self_code="leave.apply",
                                   team_code="leave.view_team", all_code="leave.view_all")
        if err:
            return err
        qs = scope.filter(OptionalHolidaySelection.objects.filter(organization=organization)
                          .select_related("holiday", "employee", "reviewed_by"))
        if request.data.get("status"):
            qs = qs.filter(status=request.data.get("status"))
        if request.data.get("year"):
            qs = qs.filter(holiday__date__year=request.data.get("year"))
        from common.pagination import PaginationError, paginate
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        body = self.ok("Optional holiday requests fetched successfully.", [_opt_row(s) for s in rows])
        body.data["scope_applied"] = scope.scope
        if pagination:
            body.data["pagination"] = pagination
        return body


class OptionalHolidayReviewAPIView(RequiredPermsMixin, OptionalHolidayBase):
    """#A Approve / reject (approval engine OPTIONAL_HOLIDAY)."""
    required_perms = ("leave.approve", "leave.approve_final")

    @transaction.atomic
    def post(self, request):
        from app.approvals import engine as approvals
        from django.utils import timezone
        organization, _employee, err = self.ctx(request, need_employee=False)
        if err:
            return err
        approve = request.data.get("approve")
        if not isinstance(approve, bool):
            return self.fail("approve must be true or false.")
        sel = OptionalHolidaySelection.objects.select_related("holiday", "employee").filter(
            id=request.data.get("request_id") or 0, organization=organization).first()
        if sel is None:
            return self.fail("Request not found.", http_status=status.HTTP_404_NOT_FOUND)
        scope, err = resolve_scope(request, organization, None, self_code="leave.apply",
                                   team_code="leave.view_team", all_code="leave.view_all")
        if err:
            return err
        if scope.employee and scope.employee.id == sel.employee_id:
            return own_request_denied()
        if not scope.allows(sel.employee_id):
            return out_of_scope_denied()
        if sel.status != "PENDING":
            return self.fail(f"This request is already {sel.status.lower()}.")
        note = (request.data.get("review_note") or "").strip()
        try:
            gate = approvals.review_gate(request, organization, "OPTIONAL_HOLIDAY", sel.id, employee=sel.employee,
                                         approve=approve, note=note,
                                         summary=f"{sel.employee.employee_code}: {sel.holiday.name} {sel.holiday.date}")
        except approvals.ApprovalError as exc:
            return self.fail(str(exc), http_status=exc.http_status)
        if not gate.final:
            approvals.notify_final_approvers(organization, gate.request, sel.employee)
            return self.ok(gate.message, _opt_row(sel))
        sel.status = "APPROVED" if approve else "REJECTED"
        sel.reviewed_by, sel.reviewed_at, sel.review_note = request.user, timezone.now(), note
        sel.save()
        gate.close()
        if sel.employee.user_id:
            from app.communications.notification_service import notify
            transaction.on_commit(lambda: notify(
                users=sel.employee.user, event_code=f"OPTIONAL_HOLIDAY_{sel.status}",
                title=f"Optional holiday {sel.status.lower()}",
                body=f"{sel.holiday.name} ({sel.holiday.date}) was {sel.status.lower()}. {note}".strip(),
                reference_type="optional_holiday", reference_id=sel.id))
        return self.ok(f"Optional holiday {sel.status.lower()}.", _opt_row(sel))


# =========================================================
# Batch 32: reporting-manager rights (#RM). A reporting manager without a role
# has these codes on these endpoints only, for their own team (common.permissions).
# =========================================================
OptionalHolidayListAPIView.rm_codes = ('leave.view_team',)
OptionalHolidayReviewAPIView.rm_codes = ('leave.view_team', 'leave.approve')
