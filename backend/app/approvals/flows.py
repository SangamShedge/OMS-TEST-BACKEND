"""
Batch 62: approval-flow viewer (read only).

flows(org)            every module: levels, steps, which access roles act at each step, reporting managers
preview(org, emp, m)  the actual people who would act on that employee's request in module m
Nothing here changes how approvals work; it only explains the current set-up.
"""
from app.accounts.models import AccessRole
from common.permissions import RM_ELIGIBLE_CODES, get_approver_users, reporting_manager_settings

from .engine import MAKER_CHECKER_MODULES, MODULES, levels_for, owner_override
from .models import ApprovalWorkflow


def _roles_with(org, codes):
    return list(AccessRole.objects.filter(organization=org, is_active=True, permissions__code__in=list(codes))
                .distinct().order_by("name").values("id", "name"))


def _who(u, org):
    from app.employees.models import Employee
    e = Employee.objects.filter(organization=org, user=u, is_active=True).only(
        "id", "employee_code", "first_name", "last_name").first()
    name = (f"{e.first_name} {e.last_name or ''}".strip() if e else
            (u.get_full_name() if hasattr(u, "get_full_name") else "") or u.email)
    return {"user_id": u.id, "employee_id": e.id if e else None, "employee_code": e.employee_code if e else None,
            "name": name, "is_owner": org.owner_id == u.id}


def flows(org):
    st = reporting_manager_settings(org)
    out = []
    for key, cfg in MODULES.items():
        levels = levels_for(org, key)
        mc = key in MAKER_CHECKER_MODULES
        rm = st.enabled and any(c in RM_ELIGIBLE_CODES for c in cfg["stage1"]) and not mc
        steps = []
        if levels == 0:
            steps.append({"step": 0, "title": "Approved when raised", "roles": [], "reporting_manager": False})
        else:
            steps.append({"step": 1, "title": "Maker" if mc else "First approval",
                          "codes": list(cfg["stage1"]), "roles": _roles_with(org, cfg["stage1"]),
                          "reporting_manager": rm,
                          "reporting_manager_reach": st.reach if rm else None})
            if levels >= 2 or mc:
                steps.append({"step": 2, "title": "Checker" if mc else f"Final approval ({cfg['final_label']})",
                              "codes": [cfg["final"]], "roles": _roles_with(org, [cfg["final"]]),
                              "reporting_manager": False,
                              "different_person": True})
        wf = ApprovalWorkflow.objects.filter(organization=org, module=key).only("updated_at").first()
        out.append({
            "module": key, "label": cfg["label"], "levels": levels, "maker_checker": mc,
            "owner_override": owner_override(org, key), "allow_zero": bool(cfg.get("allow_zero")),
            "scope_codes": list(cfg["scope"]) if cfg["scope"] else None,
            "steps": steps, "owner_can_always_act": True,
            "no_role_warning": levels > 0 and not any(s["roles"] or s.get("reporting_manager") for s in steps
                                                      if s["step"] == 1),
            "updated_at": wf.updated_at if wf else None,
        })
    return {"reporting_managers": {"enabled": st.enabled, "reach": st.reach}, "flows": out}


def preview(org, employee, module):
    cfg = MODULES[module]
    levels = levels_for(org, module)
    team, all_code = cfg["scope"] if cfg["scope"] else (None, None)
    steps = []
    if levels == 0:
        return {"module": module, "label": cfg["label"], "levels": 0, "steps": [],
                "message": "Approved as soon as it is raised."}
    first = []
    for code in cfg["stage1"]:
        for u in get_approver_users(org, employee, code, team_code=team, all_code=all_code):
            if u.id not in {x["user_id"] for x in first}:
                first.append(_who(u, org))
    steps.append({"step": 1, "title": "Maker" if module in MAKER_CHECKER_MODULES else "First approval",
                  "people": first})
    if levels >= 2 or module in MAKER_CHECKER_MODULES:
        final = [_who(u, org) for u in get_approver_users(org, employee, cfg["final"], team_code=team,
                                                          all_code=all_code)]
        steps.append({"step": 2, "title": f"Final approval ({cfg['final_label']})", "people": final,
                      "note": "Must be a different person from step 1."})
    reports_to = employee.reports_to if employee.reports_to_id and employee.reports_to.is_active else None
    return {"module": module, "label": cfg["label"], "levels": levels, "steps": steps,
            "employee": {"id": employee.id, "employee_code": employee.employee_code,
                         "name": f"{employee.first_name} {employee.last_name or ''}".strip(),
                         "reports_to": ({"id": reports_to.id, "name": f"{reports_to.first_name} "
                                         f"{reports_to.last_name or ''}".strip()} if reports_to else None)},
            "message": None if all(s["people"] for s in steps) else
            "Nobody can act at one step; the company owner will be asked."}
