"""
Team approvals (batch 32): everything waiting for the caller's FIRST-step decision
across the 9 team flows (batch 45: + profile corrections), for reporting managers (no role needed) and role holders.
Second-step / checker items stay in approvals/inbox/.
Each row tells the app which existing review endpoint to call and with which keys.
"""
from django.db.models import Q

from common.permissions import has_perm, resolve_scope

FLOWS = [
    # module, label, stage-1 code, team code, all code, review endpoint, id key, approve body, reject body
    ("LEAVE", "Leave", "leave.approve", "leave.view_team", "leave.view_all", "leave/applications/review/",
     "application_id", {"decision": "APPROVED"}, {"decision": "REJECTED", "review_remarks": ""}),
    ("ATTENDANCE_REQUEST", "Attendance correction", "attendance.approve_correction", "attendance.view_team",
     "attendance.view_all", "attendance/corrections/review/", "correction_id", {"approve": True},
     {"approve": False, "review_note": ""}),
    ("SHIFT_SWAP", "Shift swap", "attendance.approve_correction", "attendance.view_team", "attendance.view_all",
     "attendance/shift-swaps/review/", "swap_id", {"approve": True}, {"approve": False, "review_note": ""}),
    ("COMP_OFF", "Comp-off", "leave.approve", "leave.view_team", "leave.view_all", "leave/comp-off/review/",
     "request_id", {"approve": True}, {"approve": False, "review_note": ""}),
    ("OPTIONAL_HOLIDAY", "Optional holiday", "leave.approve", "leave.view_team", "leave.view_all",
     "calendar/optional-holidays/review/", "request_id", {"approve": True}, {"approve": False, "review_note": ""}),
    ("GATEPASS", "Gate pass", "gatepass.approve", "gatepass.view_team", "gatepass.view_all", "gatepass/review/",
     "gate_pass_id", {"approve": True}, {"approve": False, "note": ""}),
    ("WORKLOG", "Work diary", "worklog.approve", "worklog.view_team", "worklog.view_all", "worklog/review/",
     "entry_id", {"action": "APPROVE"}, {"action": "RETURN", "comment": ""}),
    ("EXIT", "Resignation", "exit.approve", "employee.view_team", "employee.view_all", "exits/review/",
     "exit_id", {"approve": True}, {"approve": False, "review_note": ""}),
    # Batch 45
    ("PROFILE_CHANGE", "Profile correction", "employee.approve_change", "employee.view_team", "employee.view_all",
     "employees/change-requests/review/", "request_id", {"approve": True}, {"approve": False, "review_note": ""}),
]
LIMIT = 200


def _emp(e):
    return {"id": e.id, "employee_code": e.employee_code, "name": f"{e.first_name} {e.last_name or ''}".strip()}


def _stage2_keys(organization, module):
    from .models import ApprovalRequest
    return set(ApprovalRequest.objects.filter(organization=organization, module=module, status="PENDING",
                                              current_stage=2).values_list("object_key", flat=True))


def _rows(module, organization, scope, me_id):
    """(employee, record id, summary, submitted_at, extra) for PENDING first-step records in scope."""
    ids = scope.employee_ids
    out = []
    if module == "LEAVE":
        from app.leave.models import LeaveApplication
        qs = LeaveApplication.objects.filter(organization=organization, status="PENDING").select_related(
            "employee", "leave_type")
        qs = qs.filter(employee_id__in=ids) if ids is not None else qs
        for x in qs.exclude(employee_id=me_id).order_by("created_at")[:LIMIT]:
            out.append((x.employee, x.id, f"{x.leave_type.name}: {x.start_date} to {x.end_date} ({x.total_days} day(s))",
                        x.created_at, {"start_date": x.start_date, "end_date": x.end_date}))
    elif module == "ATTENDANCE_REQUEST":
        from app.attendance.models import AttendanceCorrection
        qs = AttendanceCorrection.objects.filter(attendance__organization=organization, status="PENDING") \
            .select_related("attendance", "attendance__employee")
        qs = qs.filter(attendance__employee_id__in=ids) if ids is not None else qs
        for x in qs.exclude(attendance__employee_id=me_id).order_by("created_at")[:LIMIT]:
            out.append((x.attendance.employee, x.id, f"{x.get_field_name_display()} on {x.attendance.work_date}",
                        getattr(x, "created_at", None), {"work_date": x.attendance.work_date}))
    elif module == "SHIFT_SWAP":
        from app.attendance.models import ShiftSwapRequest
        qs = ShiftSwapRequest.objects.filter(organization=organization, status="PENDING_APPROVAL") \
            .select_related("requester", "peer")
        if ids is not None:
            qs = qs.filter(requester_id__in=ids, peer_id__in=ids)
        for x in qs.exclude(requester_id=me_id).exclude(peer_id=me_id).order_by("created_at")[:LIMIT]:
            out.append((x.requester, x.id, f"Swap with {x.peer.first_name} on {x.swap_date}",
                        getattr(x, "created_at", None), {"swap_date": x.swap_date, "peer": _emp(x.peer)}))
    elif module == "COMP_OFF":
        from app.leave.models import CompOffRequest
        qs = CompOffRequest.objects.filter(organization=organization, status="PENDING").select_related("employee")
        qs = qs.filter(employee_id__in=ids) if ids is not None else qs
        for x in qs.exclude(employee_id=me_id).order_by("created_at")[:LIMIT]:
            what = "extra pay" if getattr(x, "credit_type", "LEAVE") == "PAY" else "comp-off"
            out.append((x.employee, x.id, f"{what}: {x.days} day(s) for work on {x.work_date}", x.created_at,
                        {"work_date": x.work_date, "credit_type": getattr(x, "credit_type", "LEAVE")}))
    elif module == "OPTIONAL_HOLIDAY":
        from app.calendar_app.models import OptionalHolidaySelection
        qs = OptionalHolidaySelection.objects.filter(organization=organization, status="PENDING") \
            .select_related("employee", "holiday")
        qs = qs.filter(employee_id__in=ids) if ids is not None else qs
        for x in qs.exclude(employee_id=me_id).order_by("created_at")[:LIMIT]:
            out.append((x.employee, x.id, f"{x.holiday.name} on {x.holiday.date}", x.created_at,
                        {"date": x.holiday.date}))
    elif module == "GATEPASS":
        from app.gatepass.models import GatePass
        qs = GatePass.objects.filter(organization=organization, status="PENDING", current_stage=1) \
            .select_related("employee")
        qs = qs.filter(employee_id__in=ids) if ids is not None else qs
        for x in qs.exclude(employee_id=me_id).order_by("created_at")[:LIMIT]:
            out.append((x.employee, x.id, f"{x.pass_number}: {x.pass_date} out {x.out_time:%H:%M}", x.created_at,
                        {"pass_date": x.pass_date}))
    elif module == "WORKLOG":
        from app.worklog.models import WorkEntry
        qs = WorkEntry.objects.filter(organization=organization, status="SUBMITTED").select_related("employee")
        qs = qs.filter(employee_id__in=ids) if ids is not None else qs
        for x in qs.exclude(employee_id=me_id).order_by("submitted_at")[:LIMIT]:
            out.append((x.employee, x.id, f"{x.work_date}: {x.title} ({x.duration_minutes} min)", x.submitted_at,
                        {"work_date": x.work_date}))
    elif module == "PROFILE_CHANGE":
        from app.employees.models import ProfileChangeRequest
        qs = ProfileChangeRequest.objects.filter(organization=organization, status="PENDING").select_related("employee")
        qs = qs.filter(employee_id__in=ids) if ids is not None else qs
        for x in qs.exclude(employee_id=me_id).order_by("created_at")[:LIMIT]:
            fields = ", ".join(sorted((x.changes or {}).keys()))
            out.append((x.employee, x.id, f"Correct: {fields}"[:200], x.created_at, {"fields": list(x.changes or {})}))
    elif module == "EXIT":
        from app.exits.models import ExitRequest
        qs = ExitRequest.objects.filter(organization=organization, status="PENDING").select_related("employee")
        qs = qs.filter(employee_id__in=ids) if ids is not None else qs
        for x in qs.exclude(employee_id=me_id).order_by("created_at")[:LIMIT]:
            out.append((x.employee, x.id, f"{x.get_exit_type_display()}, last day {x.last_working_day}",
                        x.created_at, {"last_working_day": x.last_working_day}))
    return out


def team_pending(request, organization, modules=None):
    """{"total", "counts": {module: n}, "items": [...]} for the caller (stage 1 only)."""
    from common.permissions import get_user_employee
    me = get_user_employee(request.user, organization)
    me_id = me.id if me else 0
    counts, items = {}, []
    for module, label, code, team_code, all_code, endpoint, key, approve_body, reject_body in FLOWS:
        if modules and module not in modules:
            continue
        if not has_perm(request, organization, code):
            continue
        scope, err = resolve_scope(request, organization, None, self_code=None, team_code=team_code,
                                   all_code=all_code)
        if err is not None or scope.scope == "self":
            continue
        skip = _stage2_keys(organization, module)
        rows = [r for r in _rows(module, organization, scope, me_id) if str(r[1]) not in skip]
        counts[module] = len(rows)
        for emp, rid, summary, at, extra in rows:
            items.append({"module": module, "label": label, "id": rid, "employee": _emp(emp), "summary": summary,
                          "submitted_at": at, "details": extra, "review_endpoint": endpoint,
                          "approve_request": {key: rid, **approve_body},
                          "reject_request": {key: rid, **reject_body}})
    items.sort(key=lambda r: (str(r["submitted_at"] or "")))
    return {"total": sum(counts.values()), "counts": counts, "items": items}
