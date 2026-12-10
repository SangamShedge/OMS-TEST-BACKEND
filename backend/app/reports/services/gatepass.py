"""Gate pass report (batch 27)."""
from .common import ReportError, employee_scope, parse_period


def gatepass_report(request, organization, data, features):
    from app.gatepass.models import GatePass
    from app.gatepass.services import GatePassError, apply_filters, build_gatepass_report, expire_stale

    from_date, to_date = parse_period(data)
    ids, _scope = employee_scope(request, organization, "gatepass.view_all", "gatepass.view_team")
    expire_stale(organization)
    qs = GatePass.objects.filter(organization=organization)
    if ids is not None:
        qs = qs.filter(employee_id__in=ids)
    if data.get("department_id") and features["has_departments"]:
        qs = qs.filter(employee__department_ref_id=data.get("department_id"))
    if data.get("branch_id") and features["has_branches"]:
        qs = qs.filter(employee__branch_id=data.get("branch_id"))
    try:
        qs = apply_filters(qs, {k: v for k, v in data.items() if k not in ("from_date", "to_date")})
    except GatePassError as exc:
        raise ReportError(str(exc))
    return build_gatepass_report(organization, qs, data, from_date, to_date, features)
