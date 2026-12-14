"""
Approval engine (batch 28). Modules call it from their existing review
endpoints; it decides whether this decision finishes the record or only a
stage. Requests and responses of the modules stay the same; responses only
gain an "approval" block.

    result = review_gate(request, org, "LEAVE", app.id, employee=app.employee,
                         approve=True, note="ok")
    if not result.final:      # stage 1 of 2 recorded, record stays pending
        return ...            # tell the caller it waits for the final approver
    ... existing approve / reject code ...
    result.close()            # after the module saved its decision (same transaction)
"""
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from .models import ApprovalAction, ApprovalRequest, ApprovalWorkflow

# module: label, stage-1 codes (any), final code, scope codes (team, all) or None
MODULES = {
    "LEAVE": {"label": "Leave", "stage1": ("leave.approve",), "final": "leave.approve_final",
              "scope": ("leave.view_team", "leave.view_all"), "final_label": "HR"},
    "REIMBURSEMENT": {"label": "Reimbursement", "stage1": ("reimbursement.review",),
                      "final": "reimbursement.approve_final", "scope": None, "final_label": "Finance"},
    "ATTENDANCE_REQUEST": {"label": "Attendance request", "stage1": ("attendance.approve_correction",),
                           "final": "attendance.approve_final",
                           "scope": ("attendance.view_team", "attendance.view_all"), "final_label": "HR"},
    "SHIFT_SWAP": {"label": "Shift swap", "stage1": ("attendance.approve_correction",),
                   "final": "attendance.approve_final",
                   "scope": ("attendance.view_team", "attendance.view_all"), "final_label": "HR"},
    "WORKLOG": {"label": "Work entry", "stage1": ("worklog.approve",), "final": "worklog.approve_final",
                "scope": ("worklog.view_team", "worklog.view_all"), "final_label": "HR"},
    "PAYROLL_FINALIZE": {"label": "Payroll finalisation", "stage1": ("payroll.finalize",),
                         "final": "payroll.finalize", "scope": None, "maker_checker": True,
                         "final_label": "Checker"},
    "PAYOUT": {"label": "Payout", "stage1": ("disbursement.initiate",), "final": "disbursement.approve",
               "scope": None, "maker_checker": True, "final_label": "Checker"},
    # Batch 29
    "GATEPASS": {"label": "Gate pass", "stage1": ("gatepass.approve",), "final": "gatepass.approve_final",
                 "scope": ("gatepass.view_team", "gatepass.view_all"), "final_label": "HR", "allow_zero": True},
    "COMP_OFF": {"label": "Comp-off / off-day extra pay", "stage1": ("leave.approve",), "final": "leave.approve_final",
                 "scope": ("leave.view_team", "leave.view_all"), "final_label": "HR"},
    "OPTIONAL_HOLIDAY": {"label": "Optional holiday", "stage1": ("leave.approve",), "final": "leave.approve_final",
                         "scope": ("leave.view_team", "leave.view_all"), "final_label": "HR"},
    # Batch 31
    "EXIT": {"label": "Resignation / exit", "stage1": ("exit.approve",), "final": "exit.approve_final",
             "scope": ("employee.view_team", "employee.view_all"), "final_label": "HR"},
    # Batch 39 (money: no reporting-manager rights)
    "LOAN": {"label": "Loan / salary advance", "stage1": ("loan.approve",), "final": "loan.approve_final",
             "scope": None, "final_label": "Finance"},
    # Batch 40
    "BONUS": {"label": "Bonus payout", "stage1": ("bonus.approve",), "final": "bonus.approve_final",
              "scope": None, "final_label": "Finance"},
    # Batch 45
    "PROFILE_CHANGE": {"label": "Profile correction", "stage1": ("employee.approve_change",),
                       "final": "employee.approve_change_final",
                       "scope": ("employee.view_team", "employee.view_all"), "final_label": "HR"},
}
REVIEW_MODULES = ("LEAVE", "REIMBURSEMENT", "ATTENDANCE_REQUEST", "SHIFT_SWAP", "WORKLOG", "COMP_OFF",
                  "OPTIONAL_HOLIDAY", "EXIT", "LOAN", "BONUS", "PROFILE_CHANGE")
MAKER_CHECKER_MODULES = ("PAYROLL_FINALIZE", "PAYOUT")


class ApprovalError(Exception):
    def __init__(self, message, http_status=403):
        super().__init__(message)
        self.http_status = http_status


def levels_for(organization, module):
    wf = ApprovalWorkflow.objects.filter(organization=organization, module=module).only("levels").first()
    return wf.levels if wf else 1


def owner_override(organization, module):
    wf = ApprovalWorkflow.objects.filter(organization=organization, module=module).only("owner_override").first()
    return wf.owner_override if wf else True


def open_request(organization, module, key, lock=False):
    qs = ApprovalRequest.objects.filter(organization=organization, module=module, object_key=str(key),
                                        status="PENDING")
    if lock:
        qs = qs.select_for_update()
    return qs.order_by("-id").first()


def _is_owner(request, organization):
    return organization.owner_id == request.user.id


def _has_any(request, organization, codes):
    from common.permissions import has_any_perm
    return has_any_perm(request, organization, codes)


def _in_final_scope(request, organization, module, employee):
    cfg = MODULES[module]
    if cfg["scope"] is None or employee is None or _is_owner(request, organization):
        return True
    from common.permissions import resolve_scope
    team, all_code = cfg["scope"]
    scope, err = resolve_scope(request, organization, None, self_code=None, team_code=team, all_code=all_code)
    return err is None and scope.scope != "self" and scope.allows(employee.id)


def mirror_stage(organization, module, key, *, employee, levels, stage, user, approve, note="", summary=""):
    """
    For modules that keep their own stage fields (GATEPASS): record the
    decision in an ApprovalRequest so the inbox and history are the same as
    everywhere else. Returns the request (or None for 0 / 1 level passes).
    """
    if levels < 2:
        return None
    req = open_request(organization, module, key, lock=True)
    if req is None:
        req = ApprovalRequest.objects.create(organization=organization, module=module, object_key=str(key),
                                             employee=employee, summary=(summary or "")[:255], levels=levels,
                                             current_stage=stage)
    ApprovalAction.objects.create(request=req, stage=stage, action="APPROVED" if approve else "REJECTED",
                                  note=(note or "").strip(), by=user)
    if approve and stage < levels:
        req.current_stage = stage + 1
        req.save(update_fields=["current_stage", "updated_at"])
    else:
        req.status, req.closed_at = ("APPROVED" if approve else "REJECTED"), timezone.now()
        req.save(update_fields=["status", "closed_at", "updated_at"])
    return req


def _stage1_by(req):
    act = req.actions.filter(stage=1, action__in=("APPROVED", "REQUESTED")).order_by("-id").first()
    return act.by_id if act else None


@dataclass
class GateResult:
    final: bool
    request: object = None
    stage: int = 1
    message: str = ""

    def close(self):
        """Mark the open request approved / rejected once the module saved its decision."""
        if self.request is not None and self.request.status == "PENDING" and self.final:
            self.request.status = self.request._closing_status
            self.request.closed_at = timezone.now()
            self.request.save(update_fields=["status", "closed_at", "updated_at"])


def review_gate(request, organization, module, key, *, employee=None, approve=True, note="", summary="",
                stage1_ok=None):
    """
    Decide what this approve / reject means for a REVIEW module.
    stage1_ok: optional bool, True when the module already decided the caller
    may act as the usual approver (e.g. project head in the work diary).
    Raises ApprovalError (403) when the caller may not act at the record's stage.
    """
    cfg = MODULES[module]
    owner = _is_owner(request, organization)
    usual = stage1_ok if stage1_ok is not None else _has_any(request, organization, cfg["stage1"])
    req = open_request(organization, module, key, lock=True)

    if req is None:
        if levels_for(organization, module) < 2:
            if not (usual or owner):
                raise ApprovalError("You cannot approve this request.")
            return GateResult(final=True, stage=1)
        req = ApprovalRequest.objects.create(
            organization=organization, module=module, object_key=str(key), employee=employee,
            summary=(summary or "")[:255], levels=2, current_stage=1, requested_by=None,
        )

    stage = req.current_stage
    now_note = (note or "").strip()
    if stage == 1:
        if not (usual or owner):
            raise ApprovalError("This request is waiting for the first approver; you can approve only at the final stage.")
        ApprovalAction.objects.create(request=req, stage=1, action="APPROVED" if approve else "REJECTED",
                                      note=now_note, by=request.user)
        if approve and req.levels > 1:
            req.current_stage = 2
            req.save(update_fields=["current_stage", "updated_at"])
            return GateResult(final=False, request=req, stage=1,
                              message=f"Approved at stage 1; waiting for final approval ({cfg['final_label']}).")
        req._closing_status = "APPROVED" if approve else "REJECTED"
        return GateResult(final=True, request=req, stage=1)

    # stage 2
    if not (owner or _has_any(request, organization, (cfg["final"],))):
        raise ApprovalError(f"This request is waiting for the final approver ({cfg['final_label']}).")
    if _stage1_by(req) == request.user.id and not (owner and owner_override(organization, module)):
        raise ApprovalError("You approved stage 1; the final approval must be done by someone else.")
    if not _in_final_scope(request, organization, module, employee):
        raise ApprovalError("This employee is outside your scope.")
    ApprovalAction.objects.create(request=req, stage=2, action="APPROVED" if approve else "REJECTED",
                                  note=now_note, by=request.user)
    req._closing_status = "APPROVED" if approve else "REJECTED"
    return GateResult(final=True, request=req, stage=2)


def cancel_open(organization, module, key, user=None, note=""):
    """The record left the pending state another way (cancelled, withdrawn ...)."""
    req = open_request(organization, module, key, lock=True)
    if req is not None:
        ApprovalAction.objects.create(request=req, stage=req.current_stage, action="CANCELLED", note=note, by=user)
        req.status, req.closed_at = "CANCELLED", timezone.now()
        req.save(update_fields=["status", "closed_at", "updated_at"])


# =========================================================
# MAKER-CHECKER
# =========================================================

def maker_request(request, organization, module, key, *, summary="", payload=None):
    """Open (or return) the maker's request. Caller checked the maker permission."""
    req = open_request(organization, module, key, lock=True)
    if req is not None:
        return req, False
    req = ApprovalRequest.objects.create(
        organization=organization, module=module, object_key=str(key), summary=(summary or "")[:255],
        levels=2, current_stage=2, payload=payload or {}, requested_by=request.user,
    )
    ApprovalAction.objects.create(request=req, stage=1, action="REQUESTED", by=request.user)
    return req, True


def checker_allowed(request, organization, req):
    cfg = MODULES[req.module]
    owner = _is_owner(request, organization)
    if not (owner or _has_any(request, organization, (cfg["final"],))):
        raise ApprovalError(f"You need the {cfg['final']} permission to confirm this.")
    if req.requested_by_id == request.user.id and not (owner and owner_override(organization, req.module)):
        raise ApprovalError("You asked for this; another person must confirm it.")


def checker_decide(request, req, approve, note=""):
    ApprovalAction.objects.create(request=req, stage=2, action="APPROVED" if approve else "REJECTED",
                                  note=(note or "").strip(), by=request.user)
    req.status, req.closed_at = ("APPROVED" if approve else "REJECTED"), timezone.now()
    req.save(update_fields=["status", "closed_at", "updated_at"])


# =========================================================
# APPROVAL BLOCK FOR RESPONSES
# =========================================================

def _name(u):
    return (u.get_full_name() or u.username) if u else None


def describe(req, module=None, pending=None, organization=None):
    """
    The "approval" block. req None: no decision yet; levels from the current
    workflow and stage 1 when the record is pending.
    """
    module = module or (req.module if req else None)
    cfg = MODULES.get(module, {})
    if req is None:
        lv = levels_for(organization, module) if organization is not None else 1
        return {"levels": lv, "current_stage": 1 if pending else None, "status": None,
                "final_approver": cfg.get("final_label") if lv > 1 else None, "stages": []}
    acts = list(req.actions.all())
    stages = []
    for n in range(1, req.levels + 1):
        a = next((x for x in reversed(acts) if x.stage == n and x.action != "CANCELLED"), None)
        stages.append({"stage": n, "label": ("Usual approver" if n == 1 else cfg.get("final_label")),
                       "action": a.action if a else ("PENDING" if req.status == "PENDING" and req.current_stage == n
                                                     else None),
                       "by_name": _name(a.by) if a else None, "at": a.at if a else None,
                       "note": (a.note or None) if a else None})
    return {"levels": req.levels, "current_stage": req.current_stage if req.status == "PENDING" else None,
            "status": req.status, "final_approver": cfg.get("final_label"), "request_id": req.id,
            "stages": stages}


def describe_for(organization, module, key, pending=None):
    req = (ApprovalRequest.objects.filter(organization=organization, module=module, object_key=str(key))
           .prefetch_related("actions__by").order_by("-id").first())
    if req is not None and req.status != "PENDING" and pending:
        req = None          # an older cycle (e.g. returned and resubmitted)
    return describe(req, module, pending, organization)


class ApprovalBlockMixin:
    """
    For serializers: get_approval(obj) with one query per module per
    serialization (cached in the serializer context).
    approval_module / approval_key(obj) / approval_pending(obj) / approval_org(obj).
    """
    approval_module = None

    def approval_key(self, obj):
        return obj.pk

    def approval_pending(self, obj):
        return getattr(obj, "status", None) in ("PENDING", "SUBMITTED", "PENDING_APPROVAL")

    def approval_org(self, obj):
        return getattr(obj, "organization", None)

    def get_approval(self, obj):
        org = self.approval_org(obj)
        if org is None:
            return None
        cache = self.context.setdefault("_approval_cache", {}) if isinstance(self.context, dict) else {}
        ck = (org.id, self.approval_module)
        if ck not in cache:
            reqs = {}
            for r in (ApprovalRequest.objects.filter(organization=org, module=self.approval_module)
                      .prefetch_related("actions__by").order_by("id")):
                reqs[r.object_key] = r          # newest wins
            cache[ck] = (reqs, levels_for(org, self.approval_module))
        reqs, lv = cache[ck]
        pending = self.approval_pending(obj)
        req = reqs.get(str(self.approval_key(obj)))
        if req is not None and req.status != "PENDING" and pending:
            req = None
        if req is None:
            return {"levels": lv, "current_stage": 1 if pending else None, "status": None,
                    "final_approver": MODULES[self.approval_module]["final_label"] if lv > 1 else None,
                    "stages": []}
        return describe(req)


def notify_final_approvers(organization, req, employee=None, title=None, body=None):
    from common.permissions import get_approver_users
    from app.communications.notification_service import notify
    cfg = MODULES[req.module]
    if employee is not None and cfg["scope"]:
        users = get_approver_users(organization, employee, cfg["final"], team_code=cfg["scope"][0],
                                   all_code=cfg["scope"][1])
    elif employee is not None:
        users = get_approver_users(organization, employee, cfg["final"])
    else:
        users = _users_with_code(organization, cfg["final"])
    skip = {_stage1_by(req), req.requested_by_id}
    users = [u for u in users if u.id not in skip]
    if users:
        transaction.on_commit(lambda: notify(
            users=users, event_code="APPROVAL_FINAL_PENDING",
            title=title or f"{cfg['label']} waiting for final approval",
            body=body or req.summary or cfg["label"], reference_type="approval_request",
            reference_id=req.id, priority="HIGH"))


def _users_with_code(organization, code):
    from app.employees.models import Employee
    users = {}
    for e in (Employee.objects.filter(organization=organization, is_active=True, user__isnull=False,
                                      user__is_active=True, access_role__is_active=True,
                                      access_role__permissions__code=code).select_related("user").distinct()):
        users[e.user.id] = e.user
    if organization.owner_id and organization.owner_id not in users:
        users[organization.owner_id] = organization.owner
    return list(users.values())
