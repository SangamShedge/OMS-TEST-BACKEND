"""Work diary report (batch 26): entries or per-employee summary; drafts are never included."""
from .common import ReportError, employee_scope, parse_period


def worklog_report(request, organization, data, features):
    from app.worklog.models import WorkEntry
    from app.worklog.services import WorkLogError, apply_filters, build_worklog_report

    from_date, to_date = parse_period(data)
    ids, _scope = employee_scope(request, organization, "worklog.view_all", "worklog.view_team")
    qs = WorkEntry.objects.filter(organization=organization).exclude(status="DRAFT")
    if ids is not None:
        qs = qs.filter(employee_id__in=ids)
    if data.get("department_id") and features["has_departments"]:
        qs = qs.filter(employee__department_ref_id=data.get("department_id"))
    if data.get("branch_id") and features["has_branches"]:
        qs = qs.filter(employee__branch_id=data.get("branch_id"))
    try:
        qs = apply_filters(qs, data)
    except WorkLogError as exc:
        raise ReportError(str(exc))
    return build_worklog_report(organization, qs, data, from_date, to_date, features)
