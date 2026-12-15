"""
Work diary rules and state changes (batch 26). Views stay thin; every rule
lives here so the employee and admin APIs and the reports agree.
"""
import os
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import WorkCategory, WorkEntry, WorkEntryAttachment, WorkEntryHistory, WorkLogSettings

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".pdf", ".doc", ".docx", ".xls", ".xlsx",
                      ".ppt", ".pptx", ".txt", ".csv"}
ENTRY_FIELDS = ("work_date", "category_id", "title", "description", "start_time", "end_time", "project_id",
                "task_id", "latitude", "longitude", "location_address")


class WorkLogError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def get_settings(organization):
    obj, _ = WorkLogSettings.objects.get_or_create(organization=organization)
    return obj


# =========================================================
# PARSING
# =========================================================

def _date(value, field):
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise WorkLogError("Validation failed.", {field: ["Use YYYY-MM-DD."]})


def _time(value, field):
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(str(value).strip(), fmt).time()
        except (TypeError, ValueError):
            continue
    raise WorkLogError("Validation failed.", {field: ["Use HH:MM (24 hour)."]})


def _decimal(value, field, low, high):
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise WorkLogError("Validation failed.", {field: ["Must be a number."]})
    if not (Decimal(low) <= d <= Decimal(high)):
        raise WorkLogError("Validation failed.", {field: [f"Must be between {low} and {high}."]})
    return d.quantize(Decimal("0.000001"))


def _id(value, field):
    if value in (None, "", "null"):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise WorkLogError("Validation failed.", {field: ["Must be an id."]})


def parse_entry_input(data, partial=False):
    """Clean the writable fields present in `data` (QueryDict or dict)."""
    out, errors = {}, {}
    present = [f for f in ENTRY_FIELDS if f in data]
    if not partial:
        for f in ("work_date", "title", "start_time", "end_time"):
            if data.get(f) in (None, ""):
                errors[f] = ["This field is required."]
    if errors:
        raise WorkLogError("Validation failed.", errors)
    for f in present:
        v = data.get(f)
        try:
            if f == "work_date":
                out[f] = _date(v, f)
            elif f in ("start_time", "end_time"):
                out[f] = _time(v, f)
            elif f in ("category_id", "project_id", "task_id"):
                out[f] = _id(v, f)
            elif f == "latitude":
                out[f] = None if v in (None, "") else _decimal(v, f, -90, 90)
            elif f == "longitude":
                out[f] = None if v in (None, "") else _decimal(v, f, -180, 180)
            elif f == "title":
                v = (v or "").strip()
                if not v:
                    raise WorkLogError("Validation failed.", {f: ["This field is required."]})
                if len(v) > 200:
                    raise WorkLogError("Validation failed.", {f: ["At most 200 characters."]})
                out[f] = v
            elif f == "description":
                v = (v or "").strip()
                if len(v) > 5000:
                    raise WorkLogError("Validation failed.", {f: ["At most 5000 characters."]})
                out[f] = v
            elif f == "location_address":
                out[f] = (v or "").strip()[:255]
        except WorkLogError as exc:
            errors.update(exc.errors or {})
    if errors:
        raise WorkLogError("Validation failed.", errors)
    return out


def duration_minutes(start, end):
    s = start.hour * 60 + start.minute
    e = end.hour * 60 + end.minute
    if e <= s:
        e += 24 * 60          # ran past midnight
    return e - s


def _interval(work_date, start, end):
    begin = datetime.combine(work_date, start)
    return begin, begin + timedelta(minutes=duration_minutes(start, end))


# =========================================================
# VALIDATION
# =========================================================

def _day_snapshot(organization, employee, work_date):
    from app.attendance.models import AttendanceRecord
    from app.attendance.services import get_employee_shift
    from app.calendar_app.services import get_calendar_day
    from app.leave.models import LeaveApplication

    shift = get_employee_shift(employee, organization, work_date)
    day_type = get_calendar_day(organization=organization, target_date=work_date, shift=shift,
                                employee=employee)["day_type"]
    rec = AttendanceRecord.objects.filter(organization=organization, employee=employee,
                                          work_date=work_date).values_list("status", flat=True).first()
    on_leave = LeaveApplication.objects.filter(
        organization=organization, employee=employee, status="APPROVED",
        start_date__lte=work_date, end_date__gte=work_date,
    ).exists()
    return {"day_type": day_type, "attendance_status": rec or "", "on_leave": on_leave}


def _check_date(st, work_date, *, today=None):
    today = today or timezone.localdate()
    if work_date > today:
        raise WorkLogError("Validation failed.", {"work_date": ["Work cannot be logged for a future date."]})
    if work_date < today - timedelta(days=st.backdate_days):
        raise WorkLogError("Validation failed.", {
            "work_date": [f"Work can be logged for the last {st.backdate_days} day(s) only."]})


def _resolve_links(organization, employee, values):
    """category / project / task objects, checked against the employee."""
    from app.projects.models import Project, ProjectTeamAllocation, Task

    category = project = task = None
    errors = {}
    if values.get("category_id"):
        category = WorkCategory.objects.filter(id=values["category_id"], organization=organization,
                                               is_active=True).first()
        if category is None:
            errors["category_id"] = ["Active category not found."]
    if values.get("task_id"):
        task = Task.objects.filter(id=values["task_id"], organization=organization, is_active=True) \
            .select_related("project").first()
        if task is None:
            errors["task_id"] = ["Active task not found."]
        elif task.assigned_to_id != employee.id and not ProjectTeamAllocation.objects.filter(
                project_id=task.project_id, employee=employee, is_active=True, is_project_head=True).exists():
            errors["task_id"] = ["This task is not assigned to you."]
        elif values.get("project_id") and values["project_id"] != task.project_id:
            errors["task_id"] = ["The task belongs to another project."]
        else:
            values["project_id"] = task.project_id
    if values.get("project_id") and "project_id" not in errors:
        project = Project.objects.filter(id=values["project_id"], organization=organization, is_active=True).first()
        if project is None:
            errors["project_id"] = ["Active project not found."]
        elif not ProjectTeamAllocation.objects.filter(project=project, employee=employee, is_active=True).exists():
            errors["project_id"] = ["You are not allocated to this project."]
    if errors:
        raise WorkLogError("Validation failed.", errors)
    return category, project, task


def _check_overlap(entry):
    begin, end = _interval(entry.work_date, entry.start_time, entry.end_time)
    others = WorkEntry.objects.filter(
        organization_id=entry.organization_id, employee_id=entry.employee_id,
        work_date__range=(entry.work_date - timedelta(days=1), entry.work_date + timedelta(days=1)),
    ).exclude(pk=entry.pk)
    for o in others:
        ob, oe = _interval(o.work_date, o.start_time, o.end_time)
        if begin < oe and ob < end:
            raise WorkLogError("Validation failed.", {"start_time": [
                f"Overlaps another entry on {o.work_date} ({o.start_time:%H:%M}-{o.end_time:%H:%M}: {o.title})."]})


def _check_files(st, entry, new_files, remove_ids=()):
    keep = entry.attachments.exclude(id__in=remove_ids).count() if entry.pk else 0
    if keep + len(new_files) > st.max_attachments:
        raise WorkLogError("Validation failed.", {"attachments": [
            f"At most {st.max_attachments} file(s) per entry."]})
    for f in new_files:
        ext = os.path.splitext(f.name or "")[1].lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise WorkLogError("Validation failed.", {"attachments": [
                f"{f.name}: file type not allowed (images, PDF, Office, txt, csv)."]})
        if f.size > st.max_file_mb * 1024 * 1024:
            raise WorkLogError("Validation failed.", {"attachments": [
                f"{f.name}: larger than {st.max_file_mb} MB."]})


def _check_submit_ready(entry):
    """Rules that must hold to submit (drafts may be incomplete)."""
    errors = {}
    if entry.on_leave:
        errors["work_date"] = ["You are on approved leave this day."]
    cat = entry.category
    if cat is not None:
        if cat.requires_attachment and not entry.attachments.exists():
            errors["attachments"] = [f"'{cat.name}' needs at least one file."]
        if cat.requires_location and (entry.latitude is None or entry.longitude is None):
            errors["latitude"] = [f"'{cat.name}' needs the location."]
        if cat.requires_project and not entry.project_id:
            errors["project_id"] = [f"'{cat.name}' needs a project."]
    if errors:
        raise WorkLogError("This entry cannot be submitted yet.", errors)


def _apply_snapshot(st, entry, organization, employee):
    snap = _day_snapshot(organization, employee, entry.work_date)
    if snap["on_leave"]:
        raise WorkLogError("Validation failed.", {"work_date": ["You are on approved leave this day."]})
    off = snap["day_type"] in ("WEEKLY_OFF", "HOLIDAY") or snap["attendance_status"] == "ABSENT"
    if off and not st.allow_off_day_entries:
        raise WorkLogError("Validation failed.", {"work_date": [
            "Your organization does not allow work entries on weekly offs, holidays or absent days."]})
    entry.day_type, entry.attendance_status, entry.on_leave = snap["day_type"], snap["attendance_status"], False


def _history(entry, action, from_status, to_status, user, comment=""):
    WorkEntryHistory.objects.create(entry=entry, action=action, from_status=from_status or "",
                                    to_status=to_status or "", comment=comment or "", by=user)


def _store_files(entry, files, user):
    from common.s3_utils import upload_to_s3
    for f in files:
        key = upload_to_s3(file=f, folder=f"worklog/{entry.organization_id}/attachments")
        att = WorkEntryAttachment(entry=entry, original_name=(f.name or "file")[:255], size_bytes=f.size or 0,
                                  content_type=(getattr(f, "content_type", "") or "")[:100], uploaded_by=user)
        att.file.name = key
        att.save()


def _delete_files(attachments):
    from common.s3_utils import delete_from_s3
    for a in attachments:
        try:
            delete_from_s3(a.file.name)
        except Exception:
            pass
        a.delete()


# =========================================================
# EMPLOYEE ACTIONS
# =========================================================

@transaction.atomic
def create_entry(organization, employee, data, files, user, submit=False):
    st = get_settings(organization)
    values = parse_entry_input(data)
    _check_date(st, values["work_date"])
    category, project, task = _resolve_links(organization, employee, values)
    entry = WorkEntry(
        organization=organization, employee=employee, work_date=values["work_date"], category=category,
        title=values["title"], description=values.get("description", ""), start_time=values["start_time"],
        end_time=values["end_time"], project=project, task=task, latitude=values.get("latitude"),
        longitude=values.get("longitude"), location_address=values.get("location_address", ""),
        created_by=user,
    )
    entry.duration_minutes = duration_minutes(entry.start_time, entry.end_time)
    _check_files(st, entry, files)
    _check_overlap(entry)
    _apply_snapshot(st, entry, organization, employee)
    entry.save()
    _store_files(entry, files, user)
    _history(entry, "CREATED", "", "DRAFT", user)
    if submit:
        _submit(entry, user)
    return entry


def _lock_own(organization, employee, entry_id):
    entry = WorkEntry.objects.select_for_update().filter(
        id=_id(entry_id, "entry_id") or 0, organization=organization, employee=employee).first()
    if entry is None:
        raise WorkLogError("Work entry not found.", http_status=404)
    return entry


@transaction.atomic
def update_entry(organization, employee, entry_id, data, files, remove_ids, user, submit=False):
    st = get_settings(organization)
    entry = _lock_own(organization, employee, entry_id)
    if entry.status not in WorkEntry.EDITABLE_STATUSES:
        raise WorkLogError(f"A {entry.get_status_display().lower()} entry cannot be edited."
                           + (" Withdraw it first." if entry.status == "SUBMITTED" else ""))
    values = parse_entry_input(data, partial=True)
    if "work_date" in values and values["work_date"] != entry.work_date:
        _check_date(st, values["work_date"])
    merged = {
        "category_id": values.get("category_id", entry.category_id) if "category_id" in values else entry.category_id,
        "project_id": values["project_id"] if "project_id" in values else entry.project_id,
        "task_id": values["task_id"] if "task_id" in values else entry.task_id,
    }
    if "task_id" in values and values["task_id"] is None and "project_id" not in values:
        merged["project_id"] = entry.project_id
    category, project, task = _resolve_links(organization, employee, merged)
    for f in ("work_date", "title", "description", "start_time", "end_time", "latitude", "longitude",
              "location_address"):
        if f in values:
            setattr(entry, f, values[f])
    entry.category, entry.project, entry.task = category, project, task
    entry.duration_minutes = duration_minutes(entry.start_time, entry.end_time)
    valid_remove = list(entry.attachments.filter(id__in=remove_ids).values_list("id", flat=True))
    if len(valid_remove) != len(set(remove_ids)):
        raise WorkLogError("Validation failed.", {"remove_attachment_ids": ["Unknown attachment id."]})
    _check_files(st, entry, files, valid_remove)
    _check_overlap(entry)
    _apply_snapshot(st, entry, organization, employee)
    entry.save()
    _delete_files(list(entry.attachments.filter(id__in=valid_remove)))
    _store_files(entry, files, user)
    _history(entry, "UPDATED", entry.status, entry.status, user)
    if submit:
        _submit(entry, user)
    return entry


def _submit(entry, user):
    if entry.status not in WorkEntry.EDITABLE_STATUSES:
        raise WorkLogError(f"A {entry.get_status_display().lower()} entry cannot be submitted.")
    _check_submit_ready(entry)
    before = entry.status
    entry.status, entry.submitted_at = "SUBMITTED", timezone.now()
    entry.save(update_fields=["status", "submitted_at", "updated_at"])
    _history(entry, "SUBMITTED", before, "SUBMITTED", user)


@transaction.atomic
def submit_entry(organization, employee, entry_id, user):
    entry = _lock_own(organization, employee, entry_id)
    st = get_settings(organization)
    _apply_snapshot(st, entry, organization, employee)
    entry.save(update_fields=["day_type", "attendance_status", "on_leave", "updated_at"])
    _submit(entry, user)
    return entry


@transaction.atomic
def submit_day(organization, employee, work_date, user):
    """Submit every DRAFT / RETURNED entry of the day; all or nothing."""
    st = get_settings(organization)
    entries = list(WorkEntry.objects.select_for_update().filter(
        organization=organization, employee=employee, work_date=work_date,
        status__in=WorkEntry.EDITABLE_STATUSES).order_by("start_time", "id"))
    if not entries:
        raise WorkLogError("Nothing to submit for this day.")
    problems = {}
    for e in entries:
        try:
            _apply_snapshot(st, e, organization, employee)
            e.save(update_fields=["day_type", "attendance_status", "on_leave", "updated_at"])
            _check_submit_ready(e)
        except WorkLogError as exc:
            problems[str(e.id)] = exc.errors or [str(exc)]
    if problems:
        raise WorkLogError("Some entries cannot be submitted yet; nothing was submitted.", {"entries": problems})
    for e in entries:
        _submit(e, user)
    return entries


@transaction.atomic
def withdraw_entry(organization, employee, entry_id, user):
    entry = _lock_own(organization, employee, entry_id)
    if entry.status != "SUBMITTED":
        raise WorkLogError("Only submitted entries can be withdrawn.")
    entry.status, entry.submitted_at = "DRAFT", None
    entry.save(update_fields=["status", "submitted_at", "updated_at"])
    _history(entry, "WITHDRAWN", "SUBMITTED", "DRAFT", user)
    from app.approvals import engine as approvals
    approvals.cancel_open(organization, "WORKLOG", entry.id, user, "Withdrawn by the employee.")
    return entry


@transaction.atomic
def delete_entry(organization, employee, entry_id):
    entry = _lock_own(organization, employee, entry_id)
    if entry.status not in WorkEntry.EDITABLE_STATUSES:
        raise WorkLogError(f"A {entry.get_status_display().lower()} entry cannot be deleted.")
    _delete_files(list(entry.attachments.all()))
    entry.delete()


# =========================================================
# VISIBILITY AND REVIEW
# =========================================================

def headed_project_ids(organization, employee):
    from app.projects.models import ProjectTeamAllocation
    if employee is None:
        return []
    return list(ProjectTeamAllocation.objects.filter(
        employee=employee, is_active=True, is_project_head=True, project__organization=organization,
        project__is_active=True,
    ).values_list("project_id", flat=True))


def visible_queryset(request, organization, requested_scope=None):
    """
    Entries the caller may see on the admin side: employees in their
    worklog scope plus (when allowed) entries of projects they head.
    Other people's DRAFTs are never shown. Returns (queryset, scope).
    """
    from common.permissions import resolve_scope

    scope, err = resolve_scope(request, organization, requested_scope, self_code=None,
                               team_code="worklog.view_team", all_code="worklog.view_all")
    if err:
        raise WorkLogError(err.data.get("message", "Not allowed."), http_status=err.status_code)
    me = scope.employee
    base = WorkEntry.objects.filter(organization=organization)
    cond = Q() if scope.employee_ids is None else Q(employee_id__in=scope.employee_ids)
    if get_settings(organization).project_head_can_approve:
        heads = headed_project_ids(organization, me)
        if heads and scope.employee_ids is not None:
            cond |= Q(project_id__in=heads)
    qs = base.filter(cond)
    qs = qs.filter(~Q(status="DRAFT") | Q(employee_id=me.id if me else 0))
    return qs, scope


def reviewer_role(request, organization, entry, scope=None, heads=None):
    """
    'APPROVER' / 'PROJECT_HEAD' when the caller may verify `entry` as the usual
    approver, 'FINAL' when the entry waits for the final approver (batch 28,
    2 levels) and the caller is one, else None.
    """
    from common.permissions import get_user_employee, has_perm, resolve_scope
    from app.approvals import engine as approvals

    me = get_user_employee(request.user, organization)
    if me is not None and me.id == entry.employee_id:
        return None
    if entry.status == "SUBMITTED":
        req = approvals.open_request(organization, "WORKLOG", entry.id)
        if req is not None and req.current_stage == 2:
            try:
                if has_perm(request, organization, "worklog.approve_final") and \
                        approvals._in_final_scope(request, organization, "WORKLOG", entry.employee) and \
                        (approvals._stage1_by(req) != request.user.id or organization.owner_id == request.user.id):
                    return "FINAL"
            except Exception:
                return None
            return None
    if has_perm(request, organization, "worklog.approve"):
        if scope is None:
            scope, _err = resolve_scope(request, organization, None, self_code=None,
                                        team_code="worklog.view_team", all_code="worklog.view_all")
        if scope is not None and scope.scope != "self" and scope.allows(entry.employee_id):
            return "APPROVER"
    if entry.project_id and get_settings(organization).project_head_can_approve:
        heads = heads if heads is not None else headed_project_ids(organization, me)
        if entry.project_id in heads:
            return "PROJECT_HEAD"
    return None


@transaction.atomic
def review_entries(request, organization, entry_ids, action, comment, user):
    """
    APPROVE / RETURN several entries. Each is checked on its own; returns
    {"done": [entries], "skipped": [{"entry_id", "reason"}]}.
    """
    from common.permissions import get_user_employee, resolve_scope

    if action not in ("APPROVE", "RETURN"):
        raise WorkLogError("Validation failed.", {"action": ["Use APPROVE or RETURN."]})
    if action == "RETURN" and not (comment or "").strip():
        raise WorkLogError("Validation failed.", {"comment": ["Say what to fix when returning an entry."]})
    if not isinstance(entry_ids, list) or not entry_ids or len(entry_ids) > 200:
        raise WorkLogError("Validation failed.", {"entry_ids": ["Send a list of 1 to 200 entry ids."]})

    scope, _err = resolve_scope(request, organization, None, self_code=None,
                                team_code="worklog.view_team", all_code="worklog.view_all")
    heads = headed_project_ids(organization, get_user_employee(request.user, organization))
    entries = {e.id: e for e in WorkEntry.objects.select_for_update().filter(
        organization=organization, id__in=[i for i in entry_ids if isinstance(i, int)])
        .select_related("employee", "employee__user")}
    from app.approvals import engine as approvals
    done, skipped, advanced = [], [], []
    now = timezone.now()
    for raw in entry_ids:
        e = entries.get(raw) if isinstance(raw, int) else None
        if e is None:
            skipped.append({"entry_id": raw, "reason": "Not found."})
            continue
        role = reviewer_role(request, organization, e, scope, heads)
        if role is None:
            skipped.append({"entry_id": e.id, "reason": "You cannot verify this entry (own entry or outside your team / projects)."})
            continue
        if e.status != "SUBMITTED":
            skipped.append({"entry_id": e.id, "reason": f"Entry is {e.get_status_display().lower()}, not submitted."})
            continue
        # Batch 28: approval engine (1 or 2 levels).
        try:
            gate = approvals.review_gate(
                request, organization, "WORKLOG", e.id, employee=e.employee, approve=(action == "APPROVE"),
                note=comment, summary=f"{e.employee.employee_code}: {e.title} ({e.work_date})",
                stage1_ok=role in ("APPROVER", "PROJECT_HEAD"),
            )
        except approvals.ApprovalError as exc:
            skipped.append({"entry_id": e.id, "reason": str(exc)})
            continue
        if not gate.final:
            approvals.notify_final_approvers(organization, gate.request, e.employee)
            _history(e, "STAGE1_APPROVED", "SUBMITTED", "SUBMITTED", user, comment)
            advanced.append(e)
            continue
        if role == "FINAL":
            role = "APPROVER"
        to = "APPROVED" if action == "APPROVE" else "RETURNED"
        e.status, e.reviewed_by, e.reviewed_at = to, user, now
        e.review_comment, e.reviewer_role = (comment or "").strip(), role
        e.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_comment", "reviewer_role", "updated_at"])
        _history(e, to, "SUBMITTED", to, user, comment)
        gate.close()
        done.append(e)
    return {"done": done, "skipped": skipped, "advanced": advanced}


def approvers_for(organization, entry):
    """Users to notify about a submitted entry (approvers of the employee + project head)."""
    from common.permissions import get_approver_users
    from app.projects.models import ProjectTeamAllocation

    users = {u.id: u for u in get_approver_users(organization, entry.employee, "worklog.approve",
                                                 team_code="worklog.view_team", all_code="worklog.view_all")}
    if entry.project_id and get_settings(organization).project_head_can_approve:
        for a in ProjectTeamAllocation.objects.filter(project_id=entry.project_id, is_active=True,
                                                      is_project_head=True).select_related("employee__user"):
            u = a.employee.user
            if u and u.is_active and a.employee_id != entry.employee_id:
                users[u.id] = u
    users.pop(entry.employee.user_id, None)
    return list(users.values())


# =========================================================
# REPORT (shared by worklog/list xlsx, worklog/summary and reports/worklog)
# =========================================================

def _hours(minutes):
    return round((minutes or 0) / 60, 2)


def build_worklog_report(organization, queryset, data, from_date, to_date, features=None):
    """
    view "entries" (one row per entry) or "summary" (one row per employee,
    with attended hours from attendance for comparison).
    """
    from app.reports.services.common import ReportError, build_report, col, dept_name, emp_name

    view = str(data.get("view") or "entries").lower()
    if view not in ("entries", "summary"):
        raise ReportError("view must be entries or summary.")
    has_departments = features["has_departments"] if features else True
    entries = list(queryset.filter(work_date__range=(from_date, to_date)).select_related(
        "employee", "employee__department_ref", "category", "project", "task", "reviewed_by")
        .prefetch_related("attachments").order_by("work_date", "employee__first_name", "start_time", "id"))
    filters = {"from_date": str(from_date), "to_date": str(to_date), "view": view}
    for k in ("status", "employee_id", "category_id", "project_id", "scope"):
        if data.get(k) not in (None, ""):
            filters[k] = data.get(k)
    labels = dict(WorkEntry.STATUS_CHOICES)

    if view == "summary":
        from django.db.models import Sum
        from app.attendance.models import AttendanceRecord

        groups = {}
        for e in entries:
            g = groups.setdefault(e.employee_id, {
                "employee_code": e.employee.employee_code, "employee": emp_name(e.employee),
                "department": dept_name(e.employee), "entries": 0, "logged": 0, "approved": 0,
                "pending": 0, "returned": 0, "off_day_entries": 0})
            g["entries"] += 1
            g["logged"] += e.duration_minutes
            if e.status == "APPROVED":
                g["approved"] += e.duration_minutes
            elif e.status == "SUBMITTED":
                g["pending"] += e.duration_minutes
            elif e.status == "RETURNED":
                g["returned"] += 1
            if e.off_day:
                g["off_day_entries"] += 1
        attended = dict(
            AttendanceRecord.objects.filter(organization=organization, employee_id__in=list(groups),
                                            work_date__range=(from_date, to_date))
            .values("employee_id").annotate(m=Sum("net_work_minutes")).values_list("employee_id", "m"))
        rows = []
        for emp_id, g in sorted(groups.items(), key=lambda kv: kv[1]["employee"]):
            att = attended.get(emp_id) or 0
            rows.append({
                "employee_code": g["employee_code"], "employee": g["employee"], "department": g["department"],
                "entries": g["entries"], "logged_hours": _hours(g["logged"]), "approved_hours": _hours(g["approved"]),
                "pending_hours": _hours(g["pending"]), "returned_entries": g["returned"],
                "attended_hours": _hours(att), "difference_hours": _hours(g["logged"] - att),
                "off_day_entries": g["off_day_entries"],
            })
        columns = [col("employee_code", "Code"), col("employee", "Employee"),
                   col("department", "Department", optional=has_departments),
                   col("entries", "Entries", "number"), col("logged_hours", "Logged h", "number"),
                   col("approved_hours", "Verified h", "number"), col("pending_hours", "Pending h", "number"),
                   col("returned_entries", "Returned", "number"), col("attended_hours", "Attended h", "number"),
                   col("difference_hours", "Logged - attended h", "number"),
                   col("off_day_entries", "Off-day entries", "number")]
        totals = {k: round(sum(r[k] for r in rows), 2) for k in
                  ("entries", "logged_hours", "approved_hours", "pending_hours", "returned_entries",
                   "attended_hours", "off_day_entries")}
        return build_report(key="worklog", title=f"Work diary summary {from_date:%d %b %Y} - {to_date:%d %b %Y}",
                            filters=filters, columns=columns, rows=rows, totals=totals)

    rows = []
    for e in entries:
        loc = f"{e.latitude}, {e.longitude}" if e.latitude is not None and e.longitude is not None else None
        rows.append({
            "id": e.id, "work_date": str(e.work_date), "employee_code": e.employee.employee_code,
            "employee": emp_name(e.employee), "department": dept_name(e.employee),
            "category": e.category.name if e.category_id else None,
            "project": e.project.project_name if e.project_id else None,
            "task": e.task.title if e.task_id else None,
            "title": e.title, "description": e.description,
            "start_time": e.start_time.strftime("%H:%M"), "end_time": e.end_time.strftime("%H:%M"),
            "hours": _hours(e.duration_minutes), "location": e.location_address or loc,
            "attachments": len(e.attachments.all()), "status": labels.get(e.status, e.status),
            "off_day": e.off_day,
            "reviewed_by": (e.reviewed_by.get_full_name() or e.reviewed_by.username) if e.reviewed_by_id else None,
            "review_comment": e.review_comment or None,
        })
    columns = [col("work_date", "Date", "date"), col("employee_code", "Code"), col("employee", "Employee"),
               col("department", "Department", optional=has_departments),
               col("category", "Category", optional="data"), col("project", "Project", optional="data"),
               col("task", "Task", optional="data"), col("title", "Work"),
               col("description", "Description", optional="data"),
               col("start_time", "From", "time"), col("end_time", "To", "time"), col("hours", "Hours", "number"),
               col("location", "Location", optional="data"), col("attachments", "Files", "number"),
               col("status", "Status"), col("off_day", "Off day", "bool", optional="data"),
               col("reviewed_by", "Verified by", optional="data"),
               col("review_comment", "Comment", optional="data")]
    return build_report(key="worklog", title=f"Work diary {from_date:%d %b %Y} - {to_date:%d %b %Y}",
                        filters=filters, columns=columns, rows=rows,
                        totals={"hours": round(sum(r["hours"] for r in rows), 2)})


def apply_filters(queryset, data):
    """Common list filters; raises WorkLogError on bad input."""
    status = data.get("status")
    if status:
        if status not in dict(WorkEntry.STATUS_CHOICES):
            raise WorkLogError("Validation failed.", {"status": ["Use DRAFT, SUBMITTED, APPROVED or RETURNED."]})
        queryset = queryset.filter(status=status)
    for f in ("employee_id", "category_id", "project_id", "task_id"):
        if data.get(f) not in (None, ""):
            queryset = queryset.filter(**{f: _id(data.get(f), f)})
    if str(data.get("off_day_only") or "").lower() in ("true", "1"):
        queryset = queryset.filter(Q(day_type__in=("WEEKLY_OFF", "HOLIDAY")) | Q(attendance_status="ABSENT"))
    search = (data.get("search") or "").strip()
    if search:
        queryset = queryset.filter(Q(title__icontains=search) | Q(description__icontains=search)
                                   | Q(employee__first_name__icontains=search)
                                   | Q(employee__employee_code__codecontains=search))
    return queryset


def period(data, default_days=30):
    today = timezone.localdate()
    to_date = _date(data["to_date"], "to_date") if data.get("to_date") else today
    from_date = _date(data["from_date"], "from_date") if data.get("from_date") else to_date - timedelta(days=default_days - 1)
    if from_date > to_date:
        raise WorkLogError("Validation failed.", {"from_date": ["from_date is after to_date."]})
    if (to_date - from_date).days > 366:
        raise WorkLogError("Validation failed.", {"to_date": ["At most 366 days at a time."]})
    return from_date, to_date
