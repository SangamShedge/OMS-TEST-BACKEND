from datetime import timedelta

from django.db.models import Q

from .models import WeeklyOffRule, CalendarHoliday
from app.attendance.models import EmployeeShiftAssignment


# =========================================================
# GET CALENDAR DAY
# =========================================================

def holiday_applies(holiday, employee, approved_optional=None):
    """
    Batch 29: a holiday applies to an employee when it covers their branch
    (no branches = all) and, if optional, their request for it was approved.
    Without an employee only holidays for every branch that are not optional apply.
    """
    branch_ids = [b.id for b in holiday.branches.all()]
    if branch_ids and (employee is None or employee.branch_id not in branch_ids):
        return False
    if holiday.is_optional:
        if employee is None:
            return False
        if approved_optional is None:
            from .models import OptionalHolidaySelection
            return OptionalHolidaySelection.objects.filter(employee=employee, holiday=holiday,
                                                           status="APPROVED").exists()
        return holiday.id in approved_optional
    return True


def find_holiday(organization, target_date, employee=None):
    for h in CalendarHoliday.objects.filter(organization=organization, date=target_date,
                                            is_active=True).prefetch_related("branches").order_by("id"):
        if holiday_applies(h, employee):
            return h
    return None


def holiday_lookup(organization, from_date, to_date, employees):
    """Bulk version for loops: returns fn(employee, date) -> holiday or None."""
    from .models import OptionalHolidaySelection
    by_date = {}
    for h in CalendarHoliday.objects.filter(organization=organization, is_active=True,
                                            date__range=(from_date, to_date)).prefetch_related("branches"):
        by_date.setdefault(h.date, []).append(h)
    approved = {}
    if any(h.is_optional for hs in by_date.values() for h in hs):
        for emp_id, hid in OptionalHolidaySelection.objects.filter(
                organization=organization, status="APPROVED", employee_id__in=[e.id for e in employees],
                holiday__date__range=(from_date, to_date)).values_list("employee_id", "holiday_id"):
            approved.setdefault(emp_id, set()).add(hid)

    def lookup(employee, day):
        for h in by_date.get(day, ()):
            if holiday_applies(h, employee, approved.get(employee.id, set())):
                return h
        return None
    lookup.holidays = sorted((h for hs in by_date.values() for h in hs), key=lambda h: (h.date, h.id))
    return lookup


def get_calendar_day(organization, target_date, shift=None, employee=None):
    """
    Resolve a date for an organization and optional shift.

    Precedence:
    1. Active organization holiday
    2. Applicable shift weekly off
    3. Working day, if a shift is assigned
    4. No shift assigned
    """

    holiday = find_holiday(organization, target_date, employee)

    shift_data = {
        "shift_id": shift.id if shift else None,
        "shift_name": shift.name if shift else None,
        "shift_start_time": shift.start_time if shift else None,
        "shift_end_time": shift.end_time if shift else None,
    }

    if holiday:
        return {
            "date": target_date,
            "day_type": "HOLIDAY",
            "is_working_day": False,
            **shift_data,
            "holiday_name": holiday.name,
            "holiday_type": holiday.holiday_type,
            "pay_type": holiday.pay_type,
            "is_optional": holiday.is_optional,
            "weekly_off_rule_id": None,
            "week_of_month": None,
        }

    if shift is None:
        return {
            "date": target_date,
            "day_type": "NO_SHIFT_ASSIGNED",
            "is_working_day": False,
            **shift_data,
            "holiday_name": None,
            "holiday_type": None,
            "pay_type": None,
            "is_optional": False,
            "weekly_off_rule_id": None,
            "week_of_month": None,
        }

    if shift.organization_id != organization.id:
        raise ValueError(
            "The selected shift does not belong to this organization."
        )

    day_of_week = target_date.weekday()
    occurrence = ((target_date.day - 1) // 7) + 1

    rules = WeeklyOffRule.objects.filter(
        shift=shift,
        day_of_week=day_of_week,
        is_active=True,
        effective_from__lte=target_date,
    ).filter(
        Q(effective_to__isnull=True)
        | Q(effective_to__gte=target_date)
    ).filter(
        Q(week_of_month__isnull=True)
        | Q(week_of_month=occurrence)
    )

    # Prefer a specific weekday occurrence over an every-week rule.
    rule = rules.order_by(
        "-week_of_month",
        "-effective_from",
    ).first()

    if rule:
        return {
            "date": target_date,
            "day_type": "WEEKLY_OFF",
            "is_working_day": False,
            **shift_data,
            "holiday_name": None,
            "holiday_type": None,
            "pay_type": None,
            "is_optional": False,
            "weekly_off_rule_id": rule.id,
            "week_of_month": rule.week_of_month,
        }

    return {
        "date": target_date,
        "day_type": "WORKING_DAY",
        "is_working_day": True,
        **shift_data,
        "holiday_name": None,
        "holiday_type": None,
        "pay_type": None,
        "is_optional": False,
        "weekly_off_rule_id": None,
        "week_of_month": None,
    }


# =========================================================
# GET EMPLOYEE CALENDAR
# =========================================================

def get_employee_calendar(organization, employee, date_from, date_to):
    assignments = EmployeeShiftAssignment.objects.filter(
        organization=organization,
        employee=employee,
        effective_from__lte=date_to,
    ).filter(
        Q(effective_to__isnull=True) |
        Q(effective_to__gte=date_from)
    ).select_related("shift").order_by("-effective_from")

    assignments = list(assignments)
    calendar = []

    # Batch 25: an approved shift swap replaces the shift for its date.
    from app.attendance.shift_swaps import swapped_shift_map
    swaps = swapped_shift_map(organization, [employee.id], date_from, date_to)
    break_cache = {}

    current_date = date_from

    while current_date <= date_to:
        applicable_assignment = next(
            (
                assignment
                for assignment in assignments
                if assignment.effective_from <= current_date
                and (
                    assignment.effective_to is None
                    or assignment.effective_to >= current_date
                )
            ),
            None,
        )

        shift = (
            applicable_assignment.shift
            if applicable_assignment
            else None
        )
        swapped = swaps.get((employee.id, current_date))
        if swapped is not None:
            shift = swapped

        day_data = get_calendar_day(
            organization=organization,
            employee=employee,
            target_date=current_date,
            shift=shift,
        )

        day_data["shift_swapped"] = swapped is not None
        # Batch 29: the day's shift breaks.
        if shift is not None:
            if shift.id not in break_cache:
                break_cache[shift.id] = [
                    {"name": b.name, "break_type": b.break_type, "start_time": b.start_time.strftime("%H:%M"),
                     "end_time": b.end_time.strftime("%H:%M"), "is_paid": b.is_paid}
                    for b in shift.breaks.all()
                ]
            day_data["breaks"] = break_cache[shift.id]
        else:
            day_data["breaks"] = []
        calendar.append(day_data)
        current_date += timedelta(days=1)

    return calendar
