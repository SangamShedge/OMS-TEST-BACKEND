from collections import defaultdict
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from app.employees.models import Employee

from .models import (
    LeaveType,
    EmployeeLeaveBalance,
    LeaveApplication,
    LeaveBalanceTransaction,
)


ZERO = Decimal("0.00")
ONE = Decimal("1.00")


# =========================================================
# COMMON HELPERS
# =========================================================

def create_leave_transaction(
    balance,
    transaction_type,
    days,
    created_by=None,
    leave_application=None,
    remarks="",
):
    return LeaveBalanceTransaction.objects.create(
        organization=balance.organization,
        employee=balance.employee,
        leave_type=balance.leave_type,
        leave_balance=balance,
        leave_application=leave_application,
        transaction_type=transaction_type,
        days=days,
        remarks=remarks,
        created_by=created_by,
    )


def get_employee_for_leave(employee_id, organization):
    employee = Employee.objects.filter(
        id=employee_id,
        organization=organization,
        is_active=True,
        employment_status="ACTIVE",
    ).first()

    if not employee:
        raise ValueError("Employee not found or inactive.")

    return employee


# =========================================================
# LEAVE BALANCE
# =========================================================

def annual_allocation_for(employee, leave_type, leave_year):
    """
    Days granted when a balance is created (batch 25).
    leave_type.prorate_for_joiners and the employee joined during leave_year:
    only the months left, the joining month counted when joined on or before
    the 15th, rounded to the nearest 0.5 day. Joined after leave_year: 0.
    Returns (days, remark suffix).
    """
    annual = leave_type.annual_allocation or ZERO
    joined = getattr(employee, "joining_date", None)
    if not getattr(leave_type, "prorate_for_joiners", False) or not joined or annual <= ZERO:
        return annual, ""
    if joined.year < leave_year:
        return annual, ""
    if joined.year > leave_year:
        return ZERO, f" Pro-rated: joined {joined} (after {leave_year})."
    months = 12 - joined.month + (1 if joined.day <= 15 else 0)
    days = (annual * Decimal(months) / Decimal(12) * 2).quantize(Decimal("1"), rounding=ROUND_HALF_UP) / 2
    days = min(days.quantize(Decimal("0.01")), annual)
    return days, f" Pro-rated: joined {joined}, {months}/12 months."


def leave_type_applies(leave_type, employee):
    """Batch 46: LeaveType.employment_types empty = everyone; comp-off always applies."""
    types = getattr(leave_type, "employment_types", None) or []
    if not types or getattr(leave_type, "code", "") == "COMP_OFF":
        return True
    return getattr(employee, "employment_type", "FULL_TIME") in types


@transaction.atomic
def get_or_create_leave_balance(
    employee,
    leave_type,
    leave_year,
    created_by=None,
):
    if employee.organization_id != leave_type.organization_id:
        raise ValueError(
            "Employee and leave type must belong to the same organization."
        )

    allocation, prorate_note = annual_allocation_for(employee, leave_type, leave_year)

    balance, created = EmployeeLeaveBalance.objects.get_or_create(
        organization=employee.organization,
        employee=employee,
        leave_type=leave_type,
        leave_year=leave_year,
        defaults={
            "opening_balance": ZERO,
            "allocated_days": allocation,
            "used_days": ZERO,
            "pending_days": ZERO,
        },
    )

    if created and allocation > ZERO:
        create_leave_transaction(
            balance=balance,
            transaction_type="ALLOCATION",
            days=allocation,
            created_by=created_by,
            remarks=f"Annual allocation for {leave_year}.{prorate_note}",
        )

    return balance, created 


@transaction.atomic
def initialize_leave_balances(
    organization,
    leave_year,
    leave_type_ids=None,
    created_by=None,
    employee_ids=None,
):
    # 1. Convert to list() so they can be iterated multiple times safely
    # Batch 25: employee_ids limits it to those employees (ACTIVE or ON_LEAVE);
    # without it every ACTIVE employee, as before.
    if employee_ids:
        employees = list(Employee.objects.filter(
            organization=organization,
            is_active=True,
            employment_status__in=("ACTIVE", "ON_LEAVE"),
            id__in=employee_ids,
        ))
    else:
        employees = list(Employee.objects.filter(
            organization=organization,
            is_active=True,
            employment_status="ACTIVE",
        ))

    leave_types = list(LeaveType.objects.filter(
        organization=organization,
        is_active=True,
    ))

    if leave_type_ids:
        leave_types = [lt for lt in leave_types if lt.id in leave_type_ids]

    created_count = 0
    existing_count = 0

    # Now iterate over the lists safely
    for employee in employees:
        for leave_type in leave_types:
            if not leave_type_applies(leave_type, employee):      # batch 46
                continue
            _, created = get_or_create_leave_balance(
                employee=employee,
                leave_type=leave_type,
                leave_year=leave_year,
                created_by=created_by,
            )

            if created:
                created_count += 1
            else:
                existing_count += 1

    return {
        "created": created_count,
        "existing": existing_count,
    }


# =========================================================
# CALCULATE LEAVE DAYS
# =========================================================

def calculate_leave_days(
    employee,
    organization,
    start_date,
    end_date,
):
    """
    Count only working days.

    Existing Calendar service determines holidays and weekly offs.
    Existing Attendance service determines the employee's assigned shift.

    Employees without an assigned shift are treated as working
    unless an active organization holiday exists.
    """

    from app.attendance.services import get_employee_shift
    from app.calendar_app.services import get_calendar_day
    from app.calendar_app.models import CalendarHoliday

    yearly_days = defaultdict(lambda: ZERO)

    current_date = start_date

    while current_date <= end_date:

        shift = get_employee_shift(
            employee=employee,
            organization=organization,
            work_date=current_date,
        )

        # No shift assigned: working day unless it is a holiday.
        if shift is None:

            from app.calendar_app.services import find_holiday
            is_holiday = find_holiday(organization, current_date, employee) is not None

            if not is_holiday:
                yearly_days[current_date.year] += ONE

            current_date += timedelta(days=1)
            continue

        calendar_day = get_calendar_day(
            organization=organization,
            target_date=current_date,
            shift=shift,
            employee=employee,
        )

        if calendar_day.get("is_working_day"):
            yearly_days[current_date.year] += ONE

        current_date += timedelta(days=1)

    total_days = sum(yearly_days.values(), ZERO)

    if total_days <= ZERO:
        raise ValueError(
            "The selected date range does not contain any working days."
        )

    return dict(yearly_days)


# =========================================================
# CREATE LEAVE APPLICATION
# =========================================================

@transaction.atomic
def payroll_closed_period(employee, start_date, end_date):
    """Batch 42: the finalised payroll run covering any of these dates for this employee, or None."""
    from app.payroll.models import PayrollRecord
    rec = (PayrollRecord.objects.filter(employee=employee, generation_status="GENERATED",
                                        payroll_run__status="FINALIZED",
                                        payroll_run__period_start__lte=end_date,
                                        payroll_run__period_end__gte=start_date)
           .select_related("payroll_run").order_by("payroll_run__period_start").first())
    return rec.payroll_run if rec else None


def earliest_start_date(leave_type, today=None):
    """Batch 42: first date an employee may apply from for this leave type."""
    today = today or timezone.localdate()
    return today - timedelta(days=leave_type.backdate_days or 0)


# def create_leave_application(
#     employee,
#     organization,
#     leave_type,
#     start_date,
#     end_date,
#     reason,
#     created_by=None,
#     on_behalf=False,
# ):
#     if employee.organization_id != organization.id:
#         raise ValueError("Employee does not belong to this organization.")

#     if leave_type.organization_id != organization.id:
#         raise ValueError("Leave type does not belong to this organization.")

#     if not employee.is_active or employee.employment_status != "ACTIVE":
#         raise ValueError("Only active employees can apply for leave.")

#     if not leave_type.is_active:
#         raise ValueError("This leave type is inactive.")

#     if end_date < start_date:
#         raise ValueError("End date cannot be before start date.")

#     # Cross-year applications are not allowed.
#     if start_date.year != end_date.year:
#         raise ValueError(
#             "Leave applications cannot span multiple calendar years. "
#             "Please submit separate applications for each year."
#         )

#     # Batch 42: past dates only within the leave type's backdate_days (HR on behalf: any date this year),
#     # and never into a period whose payroll is already finalised.
#     today = timezone.localdate()
#     if start_date < today and not on_behalf:
#         if not leave_type.backdate_days:
#             raise ValueError("Leave cannot be applied for past dates.")
#         earliest = earliest_start_date(leave_type, today)
#         if start_date < earliest:
#             raise ValueError(
#                 f"{leave_type.name} can be applied at most {leave_type.backdate_days} day(s) back "
#                 f"(from {earliest:%d %b %Y}). Ask HR for older dates."
#             )
#     if start_date < today:
#         closed = payroll_closed_period(employee, start_date, min(end_date, today))
#         if closed:
#             raise ValueError(
#                 f"Payroll for {closed.period_start:%d %b} - {closed.period_end:%d %b %Y} is already finalised; "
#                 "leave cannot be applied for those dates. Ask HR / payroll."
#             )

#     if not reason or not reason.strip():
#         raise ValueError("Leave reason is required.")

#     # Prevent overlapping pending or approved applications.
#     overlapping = LeaveApplication.objects.filter(
#         organization=organization,
#         employee=employee,
#         status__in=["PENDING", "APPROVED"],
#         start_date__lte=end_date,
#         end_date__gte=start_date,
#     ).exists()

#     if overlapping:
#         raise ValueError(
#             "You already have a pending or approved leave application "
#             "for some dates in this range."
#         )

#     # Prevent leave application for dates with existing attendance.
#     from app.attendance.models import AttendanceRecord

#     existing_attendance = AttendanceRecord.objects.filter(
#         organization=organization,
#         employee=employee,
#         work_date__range=(start_date, end_date),
#         check_in__isnull=False,
#     ).exists()

#     if existing_attendance:
#         raise ValueError(
#             "Attendance already exists for one or more dates in this range."
#         )

#     # Calculate working days.
#     yearly_days = calculate_leave_days(
#         employee=employee,
#         organization=organization,
#         start_date=start_date,
#         end_date=end_date,
#     )

#     total_days = sum(yearly_days.values(), ZERO)

#     # Create or retrieve the relevant yearly balances.
#     balances = []

#     for leave_year in sorted(yearly_days):
#         balance, _ = get_or_create_leave_balance(  # <-- FIX: Unpack the tuple
#             employee=employee,
#             leave_type=leave_type,
#             leave_year=leave_year,
#             created_by=created_by,
#         )
#         balances.append((balance, yearly_days[leave_year]))

#     # Lock balances in consistent order to prevent concurrent overbooking.
#     locked_balances = {
#         balance.id: balance
#         for balance in EmployeeLeaveBalance.objects.select_for_update()
#         .filter(id__in=[item[0].id for item in balances])
#         .order_by("id")
#     }

#     for original_balance, requested_days in balances:
#         balance = locked_balances[original_balance.id]

#         if balance.available < requested_days:
#             raise ValueError(
#                 f"Insufficient {leave_type.name} balance for "
#                 f"{balance.leave_year}. Available: {balance.available}, "
#                 f"requested: {requested_days}."
#             )

#     application = LeaveApplication.objects.create(
#         organization=organization,
#         employee=employee,
#         leave_type=leave_type,
#         start_date=start_date,
#         end_date=end_date,
#         total_days=total_days,
#         reason=reason.strip(),
#         status="PENDING",
#     )

#     # Reserve pending balance.
#     for original_balance, requested_days in balances:
#         balance = locked_balances[original_balance.id]

#         balance.pending_days += requested_days
#         balance.save(
#             update_fields=[
#                 "pending_days",
#                 "updated_at",
#             ]
#         )

#         create_leave_transaction(
#             balance=balance,
#             transaction_type="PENDING_RESERVE",
#             days=requested_days,
#             created_by=created_by,
#             leave_application=application,
#             remarks="Leave application submitted.",
#         )

#     return application


@transaction.atomic
def create_leave_application(
    employee,
    organization,
    leave_type,
    start_date,
    end_date,
    reason,
    created_by=None,
    on_behalf=False,
):
    if employee.organization_id != organization.id:
        raise ValueError("Employee does not belong to this organization.")

    if leave_type.organization_id != organization.id:
        raise ValueError("Leave type does not belong to this organization.")

    if not employee.is_active or employee.employment_status != "ACTIVE":
        raise ValueError("Only active employees can apply for leave.")

    if not leave_type.is_active:
        raise ValueError("This leave type is inactive.")

    # Batch 46: leave types limited to some employment types.
    if not leave_type_applies(leave_type, employee):
        raise ValueError(f"{leave_type.name} is not available for {employee.get_employment_type_display().lower()} "
                         f"employees.")

    if end_date < start_date:
        raise ValueError("End date cannot be before start date.")

    # Cross-year applications are not allowed.
    if start_date.year != end_date.year:
        raise ValueError(
            "Leave applications cannot span multiple calendar years. "
            "Please submit separate applications for each year."
        )

    # Past-date validation and payroll finalisation check.
    today = timezone.localdate()

    if start_date < today and not on_behalf:
        if not leave_type.backdate_days:
            raise ValueError("Leave cannot be applied for past dates.")

        earliest = earliest_start_date(leave_type, today)

        if start_date < earliest:
            raise ValueError(
                f"{leave_type.name} can be applied at most "
                f"{leave_type.backdate_days} day(s) back "
                f"(from {earliest:%d %b %Y}). Ask HR for older dates."
            )

    if start_date < today:
        closed = payroll_closed_period(
            employee,
            start_date,
            min(end_date, today),
        )

        if closed:
            raise ValueError(
                f"Payroll for {closed.period_start:%d %b} - "
                f"{closed.period_end:%d %b %Y} is already finalised; "
                "leave cannot be applied for those dates. Ask HR / payroll."
            )

    if not reason or not reason.strip():
        raise ValueError("Leave reason is required.")

    # Prevent overlapping pending or approved applications.
    overlapping = LeaveApplication.objects.filter(
        organization=organization,
        employee=employee,
        status__in=["PENDING", "APPROVED"],
        start_date__lte=end_date,
        end_date__gte=start_date,
    ).exists()

    if overlapping:
        raise ValueError(
            "You already have a pending or approved leave application "
            "for some dates in this range."
        )

    # Prevent leave application for dates with existing attendance.
    from app.attendance.models import AttendanceRecord

    existing_attendance = AttendanceRecord.objects.filter(
        organization=organization,
        employee=employee,
        work_date__range=(start_date, end_date),
        check_in__isnull=False,
    ).exists()

    if existing_attendance:
        raise ValueError(
            "Attendance already exists for one or more dates in this range."
        )

    # Calculate working days.
    yearly_days = calculate_leave_days(
        employee=employee,
        organization=organization,
        start_date=start_date,
        end_date=end_date,
    )

    total_days = sum(yearly_days.values(), ZERO)

    # Create or retrieve relevant yearly balances.
    balances = []

    for leave_year in sorted(yearly_days):
        balance, _ = get_or_create_leave_balance(
            employee=employee,
            leave_type=leave_type,
            leave_year=leave_year,
            created_by=created_by,
        )

        balances.append((balance, yearly_days[leave_year]))

    # Lock balances in consistent order to prevent concurrent overbooking.
    locked_balances = {
        balance.id: balance
        for balance in (
            EmployeeLeaveBalance.objects
            .select_for_update()
            .filter(id__in=[item[0].id for item in balances])
            .order_by("id")
        )
    }

    # Recheck overlapping applications after acquiring locks.
    # This prevents concurrent requests from creating overlapping leaves.
    overlapping = LeaveApplication.objects.filter(
        organization=organization,
        employee=employee,
        status__in=["PENDING", "APPROVED"],
        start_date__lte=end_date,
        end_date__gte=start_date,
    ).exists()

    if overlapping:
        raise ValueError(
            "You already have a pending or approved leave application "
            "for some dates in this range."
        )

    # Validate available balance.
    for original_balance, requested_days in balances:
        balance = locked_balances[original_balance.id]

        if balance.available < requested_days:
            raise ValueError(
                f"Insufficient {leave_type.name} balance for "
                f"{balance.leave_year}. Available: {balance.available}, "
                f"requested: {requested_days}."
            )

    # Create leave application.
    application = LeaveApplication.objects.create(
        organization=organization,
        employee=employee,
        leave_type=leave_type,
        start_date=start_date,
        end_date=end_date,
        total_days=total_days,
        reason=reason.strip(),
        status="PENDING",
    )

    # Reserve pending balance.
    for original_balance, requested_days in balances:
        balance = locked_balances[original_balance.id]

        balance.pending_days += requested_days

        balance.save(
            update_fields=[
                "pending_days",
                "updated_at",
            ]
        )

        create_leave_transaction(
            balance=balance,
            transaction_type="PENDING_RESERVE",
            days=requested_days,
            created_by=created_by,
            leave_application=application,
            remarks="Leave application submitted.",
        )

    return application


# =========================================================
# APPLY APPROVED LEAVE TO ATTENDANCE
# =========================================================

@transaction.atomic
def apply_leave_to_attendance(application):
    """
    Mark approved leave as ON_LEAVE on working days only.
    Employee employment_status is never modified.
    """

    from app.attendance.models import AttendanceRecord
    from app.attendance.services import (
        get_employee_shift,
        get_or_create_attendance,
    )

    from app.calendar_app.models import CalendarHoliday
    from app.calendar_app.services import get_calendar_day

    current_date = application.start_date

    while current_date <= application.end_date:

        shift = get_employee_shift(
            employee=application.employee,
            organization=application.organization,
            work_date=current_date,
        )

        # Match calculate_leave_days: no shift + not holiday = working day.
        if shift is None:
            from app.calendar_app.services import find_holiday
            is_holiday = find_holiday(application.organization, current_date, application.employee) is not None
            is_working = not is_holiday
        else:
            calendar_day = get_calendar_day(
                organization=application.organization,
                target_date=current_date,
                shift=shift,
                employee=application.employee,
            )
            is_working = bool(calendar_day.get("is_working_day"))

        if not is_working:
            current_date += timedelta(days=1)
            continue

        attendance = get_or_create_attendance(
            employee=application.employee,
            organization=application.organization,
            work_date=current_date,
        )

        if attendance.check_in:
            raise ValueError(
                f"Employee already checked in on {current_date}. "
                "Approved leave cannot overwrite attendance."
            )

        attendance.status = "ON_LEAVE"
        attendance.save(
            update_fields=[
                "status",
                "updated_at",
            ]
        )

        current_date += timedelta(days=1)


# =========================================================
# REVIEW LEAVE APPLICATION
# =========================================================

@transaction.atomic
def review_leave_application(
    application_id,
    organization,
    reviewed_by,
    approve,
    review_remarks="",
):
    application = LeaveApplication.objects.select_for_update().filter(
        id=application_id,
        organization=organization,
    ).first()

    if not application:
        raise ValueError("Leave application not found.")

    if application.status != "PENDING":
        raise ValueError(
            f"Application has already been {application.status.lower()}."
        )

    if approve:
        # Batch 42: a backdated leave cannot be approved once that payroll is finalised.
        closed = payroll_closed_period(application.employee, application.start_date, application.end_date)
        if closed:
            raise ValueError(
                f"Payroll for {closed.period_start:%d %b} - {closed.period_end:%d %b %Y} is already finalised; "
                "reject this leave or reopen that payroll first."
            )

    reserve_transactions = list(
        LeaveBalanceTransaction.objects.filter(
            leave_application=application,
            transaction_type="PENDING_RESERVE",
        ).select_related("leave_balance")
    )

    if not reserve_transactions:
        raise ValueError("Leave balance reservation was not found.")

    balance_ids = [
        item.leave_balance_id
        for item in reserve_transactions
    ]

    locked_balances = {
        balance.id: balance
        for balance in EmployeeLeaveBalance.objects.select_for_update()
        .filter(id__in=balance_ids)
        .order_by("id")
    }

    for reserve in reserve_transactions:
        balance = locked_balances[reserve.leave_balance_id]
        days = reserve.days

        if balance.pending_days < days:
            raise ValueError("Invalid pending leave balance.")

        balance.pending_days -= days

        if approve:
            balance.used_days += days

        balance.save(
            update_fields=[
                "pending_days",
                "used_days",
                "updated_at",
            ]
        )

        create_leave_transaction(
            balance=balance,
            transaction_type="APPROVAL" if approve else "REJECTION",
            days=days if approve else -days,
            created_by=reviewed_by,
            leave_application=application,
            remarks=(
                "Leave application approved."
                if approve
                else "Leave application rejected."
            ),
        )

    application.status = "APPROVED" if approve else "REJECTED"
    application.reviewed_by = reviewed_by
    application.reviewed_at = timezone.now()
    application.review_remarks = review_remarks or ""

    application.save(
        update_fields=[
            "status",
            "reviewed_by",
            "reviewed_at",
            "review_remarks",
            "updated_at",
        ]
    )

    if approve:
        apply_leave_to_attendance(application)

    return application


# =========================================================
# CHECK APPROVED LEAVE
# =========================================================

def has_approved_leave(employee, work_date):
    return LeaveApplication.objects.filter(
        employee=employee,
        status="APPROVED",
        start_date__lte=work_date,
        end_date__gte=work_date,
    ).exists()


# =========================================================
# CANCEL LEAVE APPLICATION
# =========================================================

@transaction.atomic
def cancel_leave_application(
    application_id,
    organization,
    cancelled_by,
    employee=None,
):
    application = LeaveApplication.objects.select_for_update().filter(
        id=application_id,
        organization=organization,
    ).first()

    if not application:
        raise ValueError("Leave application not found.")

    if employee and application.employee_id != employee.id:
        raise ValueError("You cannot cancel another employee's application.")

    if application.status not in ["PENDING", "APPROVED"]:
        raise ValueError(
            "Only pending or approved applications can be cancelled."
        )

    reserve_transactions = list(
        LeaveBalanceTransaction.objects.filter(
            leave_application=application,
            transaction_type="PENDING_RESERVE",
        ).select_related("leave_balance")
    )

    if not reserve_transactions:
        raise ValueError("Leave balance reservation was not found.")

    balance_ids = [
        item.leave_balance_id
        for item in reserve_transactions
    ]

    locked_balances = {
        balance.id: balance
        for balance in EmployeeLeaveBalance.objects.select_for_update()
        .filter(id__in=balance_ids)
        .order_by("id")
    }

    was_approved = application.status == "APPROVED"

    for reserve in reserve_transactions:
        balance = locked_balances[reserve.leave_balance_id]
        days = reserve.days

        if was_approved:
            if balance.used_days < days:
                raise ValueError("Invalid used leave balance.")

            balance.used_days -= days
        else:
            if balance.pending_days < days:
                raise ValueError("Invalid pending leave balance.")

            balance.pending_days -= days

        balance.save(
            update_fields=[
                "pending_days",
                "used_days",
                "updated_at",
            ]
        )

        create_leave_transaction(
            balance=balance,
            transaction_type="CANCELLATION",
            days=-days,
            created_by=cancelled_by,
            leave_application=application,
            remarks=(
                "Approved leave cancelled."
                if was_approved
                else "Pending leave application cancelled."
            ),
        )

    if was_approved:
        from app.attendance.models import AttendanceRecord

        attendance_records = AttendanceRecord.objects.filter(
            organization=organization,
            employee=application.employee,
            work_date__range=(
                application.start_date,
                application.end_date,
            ),
            status="ON_LEAVE",
        )

        if attendance_records.filter(check_in__isnull=False).exists():
            raise ValueError(
                "Cannot cancel approved leave because attendance "
                "has already been recorded for one or more leave dates."
            )

        # Reset to INCOMPLETE. The absence scheduler can subsequently
        # evaluate these dates under the normal attendance rules.
        attendance_records.update(status="INCOMPLETE")

    application.status = "CANCELLED"

    application.save(
        update_fields=[
            "status",
            "updated_at",
        ]
    )

    return application


# =========================================================
# MANUAL BALANCE ADJUSTMENT
# =========================================================

@transaction.atomic
def adjust_leave_balance(
    balance_id,
    organization,
    days,
    created_by,
    remarks="",
):
    days = Decimal(str(days))

    if days == ZERO:
        raise ValueError("Adjustment days cannot be zero.")

    balance = EmployeeLeaveBalance.objects.select_for_update().filter(
        id=balance_id,
        organization=organization,
    ).first()

    if not balance:
        raise ValueError("Leave balance not found.")

    new_allocation = balance.allocated_days + days

    if new_allocation < ZERO:
        raise ValueError("Allocated balance cannot become negative.")

    if (
        balance.opening_balance
        + new_allocation
        - balance.used_days
        - balance.pending_days
    ) < ZERO:
        raise ValueError(
            "Adjustment would make available leave balance negative."
        )

    balance.allocated_days = new_allocation

    balance.save(
        update_fields=[
            "allocated_days",
            "updated_at",
        ]
    )

    create_leave_transaction(
        balance=balance,
        transaction_type="ADJUSTMENT",
        days=days,
        created_by=created_by,
        remarks=remarks or "Manual leave balance adjustment.",
    )

    return balance


# =========================================================
# YEAR-END CARRY FORWARD (batch 15)
# =========================================================

def carry_forward_amount(balance, leave_type):
    """Unused days of a year that may move to the next year."""
    available = (
        balance.opening_balance + balance.allocated_days - balance.used_days - balance.pending_days
    )
    if available <= ZERO:
        return ZERO, max(available, ZERO)
    carry = available
    if leave_type.max_carry_forward_days is not None:
        carry = min(carry, leave_type.max_carry_forward_days)
    return carry, available


def carry_forward_leave_balances(
    organization,
    from_year,
    leave_type_ids=None,
    dry_run=False,
    recalculate=False,
    created_by=None,
):
    """
    Move unused days of `from_year` into the `from_year + 1` opening_balance
    for leave types with carry_forward_enabled.

    - The new year's balance is created when missing (with its normal annual
      allocation), so this can run before or after balances/initialize.
    - Already carried (a CARRY_FORWARD transaction exists on the new
      balance): skipped, unless recalculate=True (opening_balance is set to
      the new amount; the difference is logged as CARRY_FORWARD).
    - The old year's balance is never changed (lapsed days are reported).
    - dry_run=True computes everything and saves nothing.
    """
    to_year = from_year + 1
    types = LeaveType.objects.filter(organization=organization, is_active=True, carry_forward_enabled=True)
    if leave_type_ids:
        types = types.filter(id__in=leave_type_ids)
    types = list(types.order_by("name"))

    rows = []
    summary = {"carried": 0, "updated": 0, "skipped_already_done": 0, "nothing_to_carry": 0,
               "errors": 0, "total_days_carried": ZERO, "total_days_lapsed": ZERO}

    old_balances = (
        EmployeeLeaveBalance.objects.filter(
            organization=organization, leave_year=from_year, leave_type__in=types,
            employee__is_active=True, employee__employment_status="ACTIVE",
        )
        .select_related("employee", "leave_type")
        .order_by("employee__employee_code", "leave_type__name")
    )

    for old in old_balances:
        lt = old.leave_type
        carry, available = carry_forward_amount(old, lt)
        lapsed = max(available - carry, ZERO)
        row = {
            "employee_id": old.employee_id,
            "employee_code": old.employee.employee_code,
            "leave_type_id": lt.id,
            "leave_type": lt.name,
            "unused_days": str(available),
            "carry_forward_days": str(carry),
            "lapsed_days": str(lapsed),
            "result": None,
        }

        new = EmployeeLeaveBalance.objects.filter(
            employee=old.employee, leave_type=lt, leave_year=to_year,
        ).first()
        already = bool(new) and new.transactions.filter(transaction_type="CARRY_FORWARD").exists()

        if already and not recalculate:
            row["result"] = "ALREADY_DONE"
            row["current_opening_balance"] = str(new.opening_balance)
            summary["skipped_already_done"] += 1
            rows.append(row)
            continue

        if already:
            delta = carry - new.opening_balance
            if delta == ZERO:
                row["result"] = "ALREADY_DONE"
                summary["skipped_already_done"] += 1
                rows.append(row)
                continue
            if new.opening_balance + delta + new.allocated_days - new.used_days - new.pending_days < ZERO:
                row["result"] = "ERROR"
                row["error"] = "Lowering the carried days would make the new year's balance negative."
                summary["errors"] += 1
                rows.append(row)
                continue
            row["result"] = "UPDATED"
            row["change_days"] = str(delta)
            summary["updated"] += 1
            if not dry_run:
                with transaction.atomic():
                    locked = EmployeeLeaveBalance.objects.select_for_update().get(pk=new.pk)
                    locked.opening_balance = locked.opening_balance + delta
                    locked.save(update_fields=["opening_balance", "updated_at"])
                    create_leave_transaction(
                        balance=locked, transaction_type="CARRY_FORWARD", days=delta, created_by=created_by,
                        remarks=f"Carry forward from {from_year} recalculated ({available} unused).",
                    )
            summary["total_days_carried"] += delta
            rows.append(row)
            continue

        if carry <= ZERO:
            row["result"] = "NOTHING_TO_CARRY"
            summary["nothing_to_carry"] += 1
            summary["total_days_lapsed"] += lapsed
            rows.append(row)
            continue

        row["result"] = "CARRIED"
        summary["carried"] += 1
        summary["total_days_carried"] += carry
        summary["total_days_lapsed"] += lapsed
        if not dry_run:
            with transaction.atomic():
                balance, _ = get_or_create_leave_balance(
                    employee=old.employee, leave_type=lt, leave_year=to_year, created_by=created_by,
                )
                balance = EmployeeLeaveBalance.objects.select_for_update().get(pk=balance.pk)
                balance.opening_balance = balance.opening_balance + carry
                balance.save(update_fields=["opening_balance", "updated_at"])
                create_leave_transaction(
                    balance=balance, transaction_type="CARRY_FORWARD", days=carry, created_by=created_by,
                    remarks=(f"Carried forward from {from_year}: {available} unused"
                             + (f", {lapsed} lapsed (max {lt.max_carry_forward_days})." if lapsed > ZERO else ".")),
                )
        rows.append(row)

    summary["total_days_carried"] = str(summary["total_days_carried"])
    summary["total_days_lapsed"] = str(summary["total_days_lapsed"])
    return {
        "from_year": from_year,
        "to_year": to_year,
        "dry_run": bool(dry_run),
        "leave_types": [{"id": t.id, "name": t.name, "max_carry_forward_days":
                         None if t.max_carry_forward_days is None else str(t.max_carry_forward_days)} for t in types],
        "summary": summary,
        "rows": rows,
    }

