"""
Approval workflows API (batch 28). All POST.

  #A workflows/   perm settings.manage           get (empty body) / set {"module", "levels"}
  #A inbox/       any approver                   requests waiting for MY final / checker decision
  #A detail/      approver or requester           {"request_id"} -> request + actions
  #A review/      maker-checker modules only      {"request_id", "approve", "note"}
  #A cancel/      the maker (or owner)            {"request_id", "note"}
Stage 1 of leave / reimbursement / attendance / shift swap / work diary still
goes through each module's own review endpoint; stage 2 can too.
"""
from django.db import transaction
from rest_framework import status

from app.audit.services import log_activity
from common.permissions import OrgAPIView, RequiredPermsMixin, get_user_employee, has_perm
from common.services import get_user_organization

from . import engine
from .models import ApprovalRequest, ApprovalWorkflow


def _request_row(req, can_act=None):
    emp = req.employee
    cfg = engine.MODULES[req.module]
    return {
        "request_id": req.id, "module": req.module, "module_label": cfg["label"], "object_key": req.object_key,
        "summary": req.summary,
        "employee": {"id": emp.id, "employee_code": emp.employee_code,
                     "name": f"{emp.first_name} {emp.last_name or ''}".strip()} if emp else None,
        "requested_by_name": engine._name(req.requested_by), "maker_checker": bool(cfg.get("maker_checker")),
        "review_endpoint": "approvals/review/" if cfg.get("maker_checker") else _module_endpoint(req.module),
        "approval": engine.describe(req), "can_act": can_act, "created_at": req.created_at,
    }


def _module_endpoint(module):
    return {"LEAVE": "leave/applications/review/", "REIMBURSEMENT": "expenses/reimbursements/review/",
            "ATTENDANCE_REQUEST": "attendance/corrections/review/", "SHIFT_SWAP": "attendance/shift-swaps/review/",
            "WORKLOG": "worklog/review/", "GATEPASS": "gatepass/review/",
            "COMP_OFF": "leave/comp-off/review/", "OPTIONAL_HOLIDAY": "calendar/optional-holidays/review/",
            "EXIT": "exits/review/", "LOAN": "loans/review/",
            "BONUS": "bonus/payouts/review/",
            "PROFILE_CHANGE": "employees/change-requests/review/"}.get(module)


def _still_pending(req):
    """Drop requests whose record is no longer waiting (cancelled, expired ...)."""
    key = req.object_key
    try:
        if req.module == "LEAVE":
            from app.leave.models import LeaveApplication
            return LeaveApplication.objects.filter(id=int(key), status="PENDING").exists()
        if req.module == "REIMBURSEMENT":
            from app.expenses.models import EmployeeReimbursement
            return EmployeeReimbursement.objects.filter(id=int(key), status="PENDING", is_active=True).exists()
        if req.module == "ATTENDANCE_REQUEST":
            from app.attendance.models import AttendanceCorrection
            if key.startswith("A"):
                return AttendanceCorrection.objects.filter(attendance_id=int(key[1:]), status="PENDING").exists()
            return AttendanceCorrection.objects.filter(id=int(key), status="PENDING").exists()
        if req.module == "SHIFT_SWAP":
            from app.attendance.models import ShiftSwapRequest
            return ShiftSwapRequest.objects.filter(id=int(key), status="PENDING_APPROVAL").exists()
        if req.module == "WORKLOG":
            from app.worklog.models import WorkEntry
            return WorkEntry.objects.filter(id=int(key), status="SUBMITTED").exists()
        if req.module == "PAYROLL_FINALIZE":
            from app.payroll.models import PayrollRun
            return PayrollRun.objects.filter(id=int(key), status="GENERATED").exists()
        if req.module == "PAYOUT":
            from app.disbursements.models import DisbursementAttempt
            return DisbursementAttempt.objects.filter(pk=key, status="AWAITING_APPROVAL").exists()
        if req.module == "GATEPASS":
            from app.gatepass.models import GatePass
            return GatePass.objects.filter(id=int(key), status="PENDING").exists()
        if req.module == "COMP_OFF":
            from app.leave.models import CompOffRequest
            return CompOffRequest.objects.filter(id=int(key), status="PENDING").exists()
        if req.module == "EXIT":
            from app.exits.models import ExitRequest
            return ExitRequest.objects.filter(id=int(key), status="PENDING").exists()
        if req.module == "LOAN":
            from app.loans.models import EmployeeLoan
            return EmployeeLoan.objects.filter(id=int(key), status="PENDING").exists()
        if req.module == "BONUS":
            from app.bonus.models import BonusPayout
            return BonusPayout.objects.filter(id=int(key), status="PENDING").exists()
        if req.module == "PROFILE_CHANGE":
            from app.employees.models import ProfileChangeRequest
            return ProfileChangeRequest.objects.filter(id=int(key), status="PENDING").exists()
        if req.module == "OPTIONAL_HOLIDAY":
            from app.calendar_app.models import OptionalHolidaySelection
            return OptionalHolidaySelection.objects.filter(id=int(key), status="PENDING").exists()
    except (TypeError, ValueError):
        return False
    return True


class ApprovalBaseAPIView(RequiredPermsMixin, OrgAPIView):
    def org(self, request):
        return get_user_organization(request)


class WorkflowAPIView(ApprovalBaseAPIView):
    """#A Get every module's levels (empty body) or set one: {"module": "LEAVE", "levels": 2}."""
    required_perms = ("settings.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        module = request.data.get("module")
        if module is not None:
            if module not in engine.MODULES:
                return self.fail("Validation failed.", {"module": [f"Use one of {', '.join(engine.MODULES)}."]})
            cfg = engine.MODULES[module]
            wf, _ = ApprovalWorkflow.objects.get_or_create(organization=organization, module=module)
            if module == "GATEPASS" and wf.pk and "levels" not in request.data:
                from app.gatepass.services import approval_levels
                wf.levels = approval_levels(organization)
            old = wf.levels
            if "levels" in request.data:
                try:
                    levels = int(request.data.get("levels"))
                except (TypeError, ValueError):
                    levels = None
                allowed = (0, 1, 2) if cfg.get("allow_zero") else (1, 2)
                if levels not in allowed:
                    return self.fail("Validation failed.", {"levels": [f"Use {' or '.join(map(str, allowed))}."]})
                wf.levels = levels
            if "owner_override" in request.data:
                val = request.data.get("owner_override")
                if not isinstance(val, bool):
                    return self.fail("Validation failed.", {"owner_override": ["Send true or false."]})
                wf.owner_override = val
            wf.updated_by = request.user
            wf.save()
            if module == "GATEPASS":
                from app.gatepass.models import GatePassSettings
                GatePassSettings.objects.filter(organization=organization).update(approval_levels=wf.levels)
            levels = wf.levels
            try:
                log_activity(request=request, action="UPDATE", module="APPROVALS", object_type="ApprovalWorkflow",
                             object_id=wf.id, description=f"{module} approval levels {old} -> {levels}.",
                             old_data={"levels": old}, new_data={"levels": levels})
            except Exception:
                pass
        current = {w.module: w for w in ApprovalWorkflow.objects.filter(organization=organization)}
        rows = []
        for key, cfg in engine.MODULES.items():
            w = current.get(key)
            if key == "GATEPASS":
                from app.gatepass.services import approval_levels
                lv = approval_levels(organization)
            else:
                lv = w.levels if w else 1
            rows.append({
                "module": key, "label": dict(ApprovalWorkflow.MODULE_CHOICES)[key],
                "levels": lv, "allowed_levels": [0, 1, 2] if cfg.get("allow_zero") else [1, 2],
                "owner_override": w.owner_override if w else True,
                "maker_checker": bool(cfg.get("maker_checker")),
                "stage1_permission": list(cfg["stage1"]), "final_permission": cfg["final"],
                "final_approver": cfg["final_label"],
                "updated_at": w.updated_at if w else None,
            })
        msg = "Approval workflow updated. Requests already in progress keep their levels." if module \
            else "Approval workflows fetched successfully."
        return self.ok(msg, rows)


class InboxAPIView(ApprovalBaseAPIView):
    """#A Requests waiting for MY decision at the final / checker stage."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        module = request.data.get("module")
        qs = ApprovalRequest.objects.filter(organization=organization, status="PENDING", current_stage=2) \
            .select_related("employee", "requested_by").prefetch_related("actions__by").order_by("created_at")
        if module:
            qs = qs.filter(module=module)
        mine = []
        owner = organization.owner_id == request.user.id
        me = get_user_employee(request.user, organization)
        for req in qs[:500]:
            if not _still_pending(req):
                engine.cancel_open(organization, req.module, req.object_key, None, "Record no longer pending.")
                continue
            cfg = engine.MODULES[req.module]
            if not (owner or has_perm(request, organization, cfg["final"])):
                continue
            if (req.requested_by_id == request.user.id or engine._stage1_by(req) == request.user.id) and \
                    not (owner and engine.owner_override(organization, req.module)):
                continue
            if me is not None and req.employee_id == me.id:
                continue
            if not engine._in_final_scope(request, organization, req.module, req.employee):
                continue
            mine.append(_request_row(req, True))
        return self.ok("Approvals waiting for you fetched successfully.", mine)


class DetailAPIView(ApprovalBaseAPIView):
    """#A One request with every action (the maker, an approver, or a final approver)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        req = ApprovalRequest.objects.filter(id=request.data.get("request_id") or 0, organization=organization) \
            .select_related("employee", "requested_by").first()
        if req is None:
            return self.fail("Approval request not found.", http_status=status.HTTP_404_NOT_FOUND)
        cfg = engine.MODULES[req.module]
        allowed = organization.owner_id == request.user.id or req.requested_by_id == request.user.id or \
            has_perm(request, organization, cfg["final"]) or any(has_perm(request, organization, c) for c in cfg["stage1"])
        if not allowed:
            return self.fail("Approval request not found.", http_status=status.HTTP_404_NOT_FOUND)
        row = _request_row(req)
        row["actions"] = [{"stage": a.stage, "action": a.action, "note": a.note, "by_name": engine._name(a.by),
                           "at": a.at} for a in req.actions.select_related("by")]
        row["payload"] = req.payload
        return self.ok("Approval request fetched successfully.", row)


class ReviewAPIView(ApprovalBaseAPIView):
    """#A Checker decision for maker-checker modules (payroll finalisation, payouts)."""

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        approve = request.data.get("approve")
        if not isinstance(approve, bool):
            return self.fail("Validation failed.", {"approve": ["Send true or false."]})
        req = ApprovalRequest.objects.select_for_update().filter(
            id=request.data.get("request_id") or 0, organization=organization).first()
        if req is None:
            return self.fail("Approval request not found.", http_status=status.HTTP_404_NOT_FOUND)
        if req.module not in engine.MAKER_CHECKER_MODULES:
            return self.fail(f"Review this in {_module_endpoint(req.module)}.")
        if req.status != "PENDING":
            return self.fail(f"This request is already {req.status.lower()}.")
        note = (request.data.get("note") or "").strip()
        if not approve and not note:
            return self.fail("Validation failed.", {"note": ["Give a reason for rejecting."]})
        try:
            engine.checker_allowed(request, organization, req)
        except engine.ApprovalError as exc:
            return self.fail(str(exc), http_status=exc.http_status)

        sid = transaction.savepoint()
        try:
            if req.module == "PAYROLL_FINALIZE":
                from app.payroll.models import PayrollRun
                from app.payroll.serializers import PayrollRunSerializer
                from app.payroll.views import confirm_payroll_finalize, notify_payroll_finalized
                run = PayrollRun.objects.get(id=int(req.object_key), organization=organization)
                if approve:
                    run = confirm_payroll_finalize(request, organization, run, req)
                    notify_payroll_finalized(run)
                    data, msg = PayrollRunSerializer(run).data, "Payroll finalized."
                else:
                    engine.checker_decide(request, req, False, note)
                    data, msg = PayrollRunSerializer(run).data, "Finalisation request rejected."
            else:
                from app.disbursements.services import release_held
                from app.disbursements.views import serialize_attempt
                attempt = release_held(request, organization, req.object_key, approve)
                engine.checker_decide(request, req, approve, note)
                attempt.refresh_from_db()
                data = serialize_attempt(attempt)
                msg = "Payout approved and sent for processing." if approve else "Payout rejected; amount released."
        except engine.ApprovalError as exc:
            transaction.savepoint_rollback(sid)
            return self.fail(str(exc), http_status=exc.http_status)
        except ValueError as exc:
            if "changed after finalisation" in str(exc):
                transaction.savepoint_commit(sid)
            else:
                transaction.savepoint_rollback(sid)
            return self.fail(str(exc))
        except Exception as exc:     # DRF validation / permission errors from the payout service
            transaction.savepoint_rollback(sid)
            detail = getattr(exc, "detail", None)
            return self.fail(str(detail) if detail else "Unable to complete the approval.",
                             http_status=getattr(exc, "status_code", 400))
        self._notify_maker(req, approve, note)
        return self.ok(msg, data)

    @staticmethod
    def _notify_maker(req, approve, note):
        if not req.requested_by_id:
            return
        from app.communications.notification_service import notify
        cfg = engine.MODULES[req.module]
        body = f"{req.summary}: {'approved' if approve else 'rejected'}." + (f" {note}" if note else "")
        transaction.on_commit(lambda: notify(users=[req.requested_by], event_code="APPROVAL_DECIDED",
                                             title=f"{cfg['label']} {'approved' if approve else 'rejected'}",
                                             body=body, reference_type="approval_request", reference_id=req.id))


class CancelAPIView(ApprovalBaseAPIView):
    """#A The maker withdraws a maker-checker request (payout amount is released)."""

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        req = ApprovalRequest.objects.select_for_update().filter(
            id=request.data.get("request_id") or 0, organization=organization).first()
        if req is None:
            return self.fail("Approval request not found.", http_status=status.HTTP_404_NOT_FOUND)
        if req.module not in engine.MAKER_CHECKER_MODULES:
            return self.fail("Only payroll finalisation and payout requests can be withdrawn here.")
        if req.status != "PENDING":
            return self.fail(f"This request is already {req.status.lower()}.")
        if req.requested_by_id != request.user.id and organization.owner_id != request.user.id:
            return self.fail("Only the person who asked can withdraw this request.", http_status=403)
        if req.module == "PAYOUT":
            from app.disbursements.models import DisbursementAttempt
            DisbursementAttempt.objects.filter(pk=req.object_key, organization=organization,
                                               status="AWAITING_APPROVAL").update(status="CANCELLED")
        engine.cancel_open(organization, req.module, req.object_key, request.user,
                           (request.data.get("note") or "").strip() or "Withdrawn by the requester.")
        req.refresh_from_db()
        return self.ok("Request withdrawn.", _request_row(req))


# =========================================================
# TEAM APPROVALS AND REPORTING-MANAGER SETTINGS (batch 32)
#   #RM #A team/pending/   first-step items waiting for me across the 8 team flows
#   #RM #A team/summary/   counts only (home badge)
#   #A     manager-settings/  perm settings.manage
# =========================================================
from common.permissions import RM_ELIGIBLE_CODES  # noqa: E402


class TeamPendingAPIView(OrgAPIView):
    """#RM #A First-step approvals waiting for me (reporting manager or role). Optional "modules": [...]."""
    rm_codes = tuple(sorted(RM_ELIGIBLE_CODES))

    def post(self, request):
        from .team import FLOWS, team_pending
        organization, err = get_user_organization(request)
        if err:
            return err
        modules = request.data.get("modules") or None
        if modules is not None:
            valid = {f[0] for f in FLOWS}
            if not isinstance(modules, list) or not set(modules) <= valid:
                return self.fail("Validation failed.", {"modules": [f"List of {', '.join(sorted(valid))}."]})
        data = team_pending(request, organization, modules)
        body = self.ok("Team approvals fetched successfully.", data["items"])
        body.data["total"], body.data["counts"] = data["total"], data["counts"]
        return body


class TeamSummaryAPIView(OrgAPIView):
    """#RM #A Counts of first-step approvals waiting for me, per flow."""
    rm_codes = tuple(sorted(RM_ELIGIBLE_CODES))

    def post(self, request):
        from .team import FLOWS, team_pending
        organization, err = get_user_organization(request)
        if err:
            return err
        data = team_pending(request, organization)
        labels = {f[0]: f[1] for f in FLOWS}
        return self.ok("Team approval counts fetched successfully.", {
            "total": data["total"],
            "counts": [{"module": m, "label": labels[m], "pending": n} for m, n in data["counts"].items()],
        })


class ManagerSettingsAPIView(ApprovalBaseAPIView):
    """#A Reporting managers approve their team without a role: enabled, reach DIRECT | ALL_LEVELS."""
    required_perms = ("settings.manage",)

    def post(self, request):
        from common.permissions import reporting_manager_settings
        organization, err = get_user_organization(request)
        if err:
            return err
        st = reporting_manager_settings(organization)
        changed = []
        if "enabled" in request.data:
            v = self.parse_bool(request.data.get("enabled"))
            if v is None:
                return self.fail("Validation failed.", {"enabled": ["true or false."]})
            st.enabled = v
            changed.append("enabled")
        if "reach" in request.data:
            reach = str(request.data.get("reach") or "").upper()
            if reach not in ("DIRECT", "ALL_LEVELS"):
                return self.fail("Validation failed.", {"reach": ["Use DIRECT or ALL_LEVELS."]})
            st.reach = reach
            changed.append("reach")
        if "org_chart_employee_view" in request.data:                     # batch 63d
            view = str(request.data.get("org_chart_employee_view") or "").upper()
            allowed = [c for c, _l in st.ORG_CHART_VIEW_CHOICES]
            if view not in allowed:
                return self.fail("Validation failed.", {"org_chart_employee_view": [" | ".join(allowed)]})
            st.org_chart_employee_view = view
            changed.append("org_chart_employee_view")
        if changed:
            st.updated_by = request.user
            st.save()
            try:
                log_activity(request=request, action="UPDATE", module="APPROVALS", object_type="ReportingManagerSettings",
                             object_id=st.id, description=f"Reporting manager settings: {', '.join(changed)}")
            except Exception:
                pass
        return self.ok("Reporting manager settings saved." if changed else "Reporting manager settings fetched.",
                       {"enabled": st.enabled, "reach": st.reach,
                        "org_chart_employee_view": st.org_chart_employee_view,                 # batch 63d
                        "org_chart_employee_view_choices": [{"value": c, "label": l}
                                                            for c, l in st.ORG_CHART_VIEW_CHOICES],
                        "updated_at": st.updated_at,
                        "codes": sorted(RM_ELIGIBLE_CODES)})


# =========================================================
# Batch 62: approval-flow viewer (read only)
# =========================================================
_FLOW_VIEW_CODES = ("settings.manage", "access.manage", "employee.view_all")


class FlowsAPIView(ApprovalBaseAPIView):
    """#A {} -> every module: levels, steps, roles per step, reporting managers.
    perm: settings.manage | access.manage | employee.view_all."""

    def post(self, request):
        from common.permissions import has_any_perm
        from .flows import flows
        organization, err = self.org(request)
        if err:
            return err
        if not has_any_perm(request, organization, _FLOW_VIEW_CODES):
            return self.fail("You do not have permission to perform this action.", http_status=403)
        return self.ok("Approval flows fetched.", flows(organization))


class FlowPreviewAPIView(ApprovalBaseAPIView):
    """#A #E {module, employee_id?} -> the people who would act on that employee's request.
    Without employee_id: my own request (any employee). With it: settings.manage | access.manage |
    employee.view_all."""

    def post(self, request):
        from app.employees.models import Employee
        from common.permissions import get_user_employee, has_any_perm
        from .engine import MODULES
        from .flows import preview
        organization, err = self.org(request)
        if err:
            return err
        module = str(request.data.get("module") or "").upper()
        if module not in MODULES:
            return self.fail("Validation failed.", {"module": [" | ".join(MODULES)]})
        if request.data.get("employee_id") not in (None, ""):
            if not has_any_perm(request, organization, _FLOW_VIEW_CODES):
                return self.fail("You do not have permission to perform this action.", http_status=403)
            emp = Employee.objects.select_related("reports_to").filter(
                id=request.data.get("employee_id") if str(request.data.get("employee_id")).isdigit() else 0,
                organization=organization, is_active=True).first()
            if emp is None:
                return self.fail("Employee not found.", http_status=404)
        else:
            emp = get_user_employee(request.user, organization)
            if emp is None:
                return self.fail("No active employee profile is linked to this user.", http_status=404)
        return self.ok("Approval flow preview.", preview(organization, emp, module))
