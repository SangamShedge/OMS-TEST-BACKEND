"""
Exits and full & final settlement (batch 31). All POST, envelope {status, message, data, errors?}.

  #E  my/resign/  my/status/  my/withdraw/  my/settlement/ (PDF)
  #A  list/  detail/  initiate/  review/ (engine EXIT)  update/  withdraw/  complete/  settings/
      checklist/update/  checklist/add/
      fnf/detail/  fnf/calculate/  fnf/line/add/  fnf/line/remove/  fnf/approve/  fnf/reopen/
      fnf/mark-paid/  fnf/statement/ (PDF)
"""
from datetime import date

from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone

from rest_framework import status

from app.audit.services import log_activity
from app.communications.notification_service import notify
from common.pagination import PaginationError, paginate
from common.permissions import (
    OrgAPIView, RequiredPermsMixin, get_approver_users, get_user_employee, has_any_perm, resolve_scope,
)
from common.services import get_user_organization

from . import fnf as fnf_svc
from . import services as svc
from .models import ExitChecklistItem, ExitRequest, ExitSettings, FnFSettlement

ADMIN_CODES = ("exit.approve", "exit.approve_final", "exit.manage", "fnf.manage", "fnf.approve")
ALL_CODES = ("exit.manage", "fnf.manage", "fnf.approve")
SETTINGS_FIELDS = ("allow_employee_resignation", "default_notice_days", "probation_notice_days",
                   "recover_notice_shortfall", "pay_notice_in_lieu", "gratuity_enabled", "gratuity_min_years",
                   "gratuity_min_years_fixed_term", "gratuity_cap", "leave_encashment_enabled",
                   "encashable_leave_type_ids", "encashment_basis", "encashment_divisor", "fnf_due_working_days",
                   "checklist_template")


def _name(u):
    return (u.get_full_name() or u.username) if u else None


def checklist_row(i):
    return {"id": i.id, "title": i.title, "owner": i.owner, "status": i.status, "note": i.note,
            "asset_assignment_id": i.asset_assignment_id, "done_by_name": _name(i.done_by), "done_at": i.done_at}


def line_row(l):
    return {"id": l.id, "code": l.code, "name": l.name, "line_type": l.line_type, "amount": str(l.amount),
            "is_manual": l.is_manual, "details": l.details}


def settlement_row(s, lines=True):
    if s is None:
        return None
    row = {"id": s.id, "exit_id": s.exit_id, "status": s.status, "total_earnings": str(s.total_earnings),
           "total_deductions": str(s.total_deductions), "net_payable": str(s.net_payable),
           "due_date": s.due_date, "overdue": bool(s.due_date and s.status != "PAID" and s.due_date < timezone.localdate()),
           "warnings": s.warnings or [], "calculated_at": s.calculated_at, "calculated_by_name": _name(s.calculated_by),
           "approved_at": s.approved_at, "approved_by_name": _name(s.approved_by), "paid_on": s.paid_on,
           "payment_mode": s.payment_mode, "payment_reference": s.payment_reference, "notes": s.notes}
    if lines:
        row["lines"] = [line_row(l) for l in s.lines.all()]
    # Batch 33: the Direct pay button may show (manual mark-paid is always available when APPROVED).
    try:
        from app.disbursements.services import active_configuration, attempts_for, direct_pay_flags, OPEN
        row["can_direct_pay"] = bool(
            s.status == "APPROVED" and s.net_payable > 0 and direct_pay_flags(s.organization).get("SETTLEMENT")
            and active_configuration(s.organization) is not None
            and not attempts_for(s.organization_id, "SETTLEMENT", s.id).filter(status__in=OPEN).exists())
    except Exception:
        row["can_direct_pay"] = False
    return row


def exit_row(ex, detail=False):
    from app.approvals.engine import describe_for
    e = ex.employee
    row = {
        "id": ex.id, "employee": {"id": e.id, "employee_code": e.employee_code,
                                  "name": f"{e.first_name} {e.last_name or ''}".strip(),
                                  "joining_date": e.joining_date},
        "exit_type": ex.exit_type, "initiated_by": ex.initiated_by, "reason_category": ex.reason_category,
        "reason": ex.reason, "submitted_on": ex.submitted_on, "notice_days": ex.notice_days,
        "requested_last_day": ex.requested_last_day, "last_working_day": ex.last_working_day,
        "notice_shortfall_days": svc.shortfall_days(ex), "notice_recovery_waived": ex.notice_recovery_waived,
        "is_fixed_term": ex.is_fixed_term, "status": ex.status, "reviewed_by_name": _name(ex.reviewed_by),
        "reviewed_at": ex.reviewed_at, "review_note": ex.review_note, "completed_on": ex.completed_on,
        "approval": describe_for(ex.organization, "EXIT", ex.id, pending=ex.status == "PENDING"),
        "created_at": ex.created_at,
    }
    s = FnFSettlement.objects.filter(exit=ex).first()
    row["settlement_status"] = s.status if s else None
    if detail:
        items = list(ex.checklist.select_related("done_by").all())
        row.update({"is_rehire_eligible": ex.is_rehire_eligible, "exit_interview_notes": ex.exit_interview_notes,
                    "checklist": [checklist_row(i) for i in items],
                    "checklist_pending": sum(1 for i in items if i.status == "PENDING"),
                    "settlement": settlement_row(s)})
        # Batch 53: people who report to the leaver (move them before the last day: employees/manager-handover/)
        from app.employees.services import direct_reports_info
        row["direct_reports"] = direct_reports_info(e)
    return row


class ExitBase(RequiredPermsMixin, OrgAPIView):

    def org(self, request):
        return get_user_organization(request)

    def me(self, request, organization):
        from app.attendance.services import get_employee_for_user
        employee = get_employee_for_user(request.user, organization)
        if not employee:
            return None, self.fail("No active employee profile is linked to this user.",
                                   http_status=status.HTTP_404_NOT_FOUND)
        return employee, None

    def error(self, exc):
        return self.fail(str(exc), exc.errors, http_status=exc.http_status)

    def scope(self, request, organization):
        if has_any_perm(request, organization, ALL_CODES):
            from common.permissions import ScopeResult
            return ScopeResult("all", None, get_user_employee(request.user, organization)), None
        return resolve_scope(request, organization, request.data.get("scope"), team_code="employee.view_team",
                             all_code="employee.view_all")

    def get_exit(self, request, organization, key="exit_id"):
        ex = (ExitRequest.objects.filter(id=request.data.get(key) or 0, organization=organization)
              .select_related("employee", "reviewed_by", "organization").first())
        if ex is None:
            return None, self.fail("Exit not found.", http_status=status.HTTP_404_NOT_FOUND)
        scope, err = self.scope(request, organization)
        if err:
            return None, err
        if not scope.allows(ex.employee_id):
            return None, self.fail("This employee is outside your scope.", http_status=status.HTTP_403_FORBIDDEN)
        return ex, None

    def not_own(self, request, organization, ex):
        me = get_user_employee(request.user, organization)
        if me is not None and me.id == ex.employee_id:
            return self.fail("You cannot act on your own exit here.", http_status=status.HTTP_403_FORBIDDEN)
        return None

    def audit(self, request, action, ex, description):
        try:
            log_activity(request=request, action=action, module="EXITS", object_type="ExitRequest",
                         object_id=ex.id if ex else None, description=description)
        except Exception:
            pass

    @staticmethod
    def tell(user, event, title, body, ex):
        if user:
            transaction.on_commit(lambda: notify(users=[user], event_code=event, title=title, body=body,
                                                 reference_type="exit", reference_id=ex.id))

    @staticmethod
    def pdf(content, name):
        resp = HttpResponse(content, content_type="application/pdf")
        resp["Content-Disposition"] = f'attachment; filename="{name}"'
        resp["Content-Length"] = len(content)
        return resp

    def notify_withdrawn(self, organization, ex, note=""):
        """Batch 42: the people who were asked to approve hear that the employee withdrew it."""
        users = get_approver_users(organization, ex.employee, "exit.approve", team_code="employee.view_team",
                                   all_code="employee.view_all")
        try:
            from app.approvals.engine import _users_with_code
            from app.approvals.models import ApprovalWorkflow
            wf = ApprovalWorkflow.objects.filter(organization=organization, module="EXIT").first()
            if wf and wf.levels == 2:
                have = {u.id for u in users}
                users += [u for u in get_approver_users(organization, ex.employee, "exit.approve_final",
                                                        team_code="employee.view_team", all_code="employee.view_all")
                          if u.id not in have]
        except Exception:
            pass
        users = [u for u in users if u.id != ex.employee.user_id]
        if users:
            e = ex.employee
            transaction.on_commit(lambda: notify(
                users=users, event_code="EXIT_WITHDRAWN_BY_EMPLOYEE", title="Resignation withdrawn",
                body=f"{e.first_name} {e.last_name or ''} ({e.employee_code}) withdrew their resignation."
                     + (f" Note: {note}" if note else ""), reference_type="exit", reference_id=ex.id))

    def notify_approvers(self, organization, ex):
        users = get_approver_users(organization, ex.employee, "exit.approve", team_code="employee.view_team",
                                   all_code="employee.view_all")
        if users:
            e = ex.employee
            transaction.on_commit(lambda: notify(
                users=users, event_code="EXIT_SUBMITTED", title="Resignation submitted",
                body=f"{e.first_name} {e.last_name or ''} ({e.employee_code}) resigned; last day asked "
                     f"{ex.requested_last_day or ex.last_working_day}.", reference_type="exit", reference_id=ex.id))


# =========================================================
# EMPLOYEE
# =========================================================

class MyResignAPIView(ExitBase):
    """#E Submit my resignation."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            ex = svc.create_exit(organization, employee, request.data, request.user)
        except svc.ExitError as exc:
            return self.error(exc)
        self.audit(request, "CREATE", ex, "resignation submitted")
        self.notify_approvers(organization, ex)
        return self.ok("Resignation submitted.", exit_row(ex, True), status.HTTP_201_CREATED)


class MyStatusAPIView(ExitBase):
    """#E My latest exit (with checklist and settlement), plus the notice rules."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        st = svc.get_settings(organization)
        ex = ExitRequest.objects.filter(employee=employee).select_related("employee", "organization").first()
        body = self.ok("Exit status fetched successfully.")
        body.data["data"] = exit_row(ex, True) if ex else None
        body.data["rules"] = {"allow_resignation": st.allow_employee_resignation,
                              "notice_days": svc.notice_days_for(employee, st),
                              "reasons": [{"code": k, "label": v} for k, v in ExitRequest.REASON_CHOICES]}
        return body


class MyWithdrawAPIView(ExitBase):
    """#E Withdraw my resignation while it is pending."""

    def post(self, request):
        from app.approvals.engine import cancel_open
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        ex = ExitRequest.objects.filter(id=request.data.get("exit_id") or 0, employee=employee).first()
        if ex is None:
            return self.fail("Exit not found.", http_status=status.HTTP_404_NOT_FOUND)
        if ex.status != "PENDING":
            return self.fail("Only a pending resignation can be withdrawn here; ask HR after approval.")
        with transaction.atomic():
            svc.withdraw_exit(ex, request.user, request.data.get("note"))
            cancel_open(organization, "EXIT", ex.id, request.user, "Withdrawn by the employee.")
            self.notify_withdrawn(organization, ex, (request.data.get("note") or "").strip())   # batch 42
        self.audit(request, "UPDATE", ex, "withdrawn by the employee")
        return self.ok("Resignation withdrawn.", exit_row(ex, True))


class MySettlementAPIView(ExitBase):
    """#E My full & final settlement statement (PDF), once approved."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        s = FnFSettlement.objects.filter(employee=employee, status__in=("APPROVED", "PAID")).order_by("-id").first()
        if s is None:
            return self.fail("Your settlement is not approved yet.", http_status=status.HTTP_404_NOT_FOUND)
        return self.pdf(statement_pdf(s), f"settlement_{employee.employee_code}.pdf")


# =========================================================
# ADMIN — EXITS
# =========================================================

class ExitListAPIView(ExitBase):
    """#A Exits in my scope. Filters: status, exit_type, employee_id, from_date / to_date (last day)."""
    required_perms = ADMIN_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        scope, err = self.scope(request, organization)
        if err:
            return err
        qs = scope.filter(ExitRequest.objects.filter(organization=organization)).select_related(
            "employee", "reviewed_by", "organization")
        for key in ("status", "exit_type"):
            if request.data.get(key):
                val = str(request.data.get(key)).upper()
                if key == "exit_type" and val in ("DEATH", "DECEASED"):      # batch 62: old rows may say DEATH
                    qs = qs.filter(exit_type__in=("DEATH", "DECEASED"))
                    continue
                qs = qs.filter(**{key: val})
        if request.data.get("employee_id"):
            qs = qs.filter(employee_id=request.data.get("employee_id"))
        for key, lookup in (("from_date", "last_working_day__gte"), ("to_date", "last_working_day__lte")):
            if request.data.get(key):
                try:
                    qs = qs.filter(**{lookup: date.fromisoformat(str(request.data.get(key)))})
                except ValueError:
                    return self.fail("Validation failed.", {key: ["Use YYYY-MM-DD."]})
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        body = self.ok("Exits fetched successfully.", [exit_row(x) for x in rows])
        body.data["scope_applied"] = scope.scope
        if pagination:
            body.data["pagination"] = pagination
        return body


class ExitDetailAPIView(ExitBase):
    """#A One exit with checklist and settlement."""
    required_perms = ADMIN_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ex, err = self.get_exit(request, organization)
        if err:
            return err
        return self.ok("Exit fetched successfully.", exit_row(ex, True))


class ExitInitiateAPIView(ExitBase):
    """#A Start an exit for an employee (resignation received offline, termination, retirement ...)."""
    required_perms = ("exit.manage",)

    def post(self, request):
        from app.employees.models import Employee
        organization, err = self.org(request)
        if err:
            return err
        employee = Employee.objects.filter(id=request.data.get("employee_id") or 0, organization=organization).first()
        if employee is None:
            return self.fail("Employee not found.", http_status=status.HTTP_404_NOT_FOUND)
        me = get_user_employee(request.user, organization)
        if me is not None and me.id == employee.id:
            return self.fail("Use my/resign for your own resignation.", http_status=status.HTTP_403_FORBIDDEN)
        try:
            ex = svc.create_exit(organization, employee, request.data, request.user, by_admin=True)
            if self.parse_bool(request.data.get("approve_now")):
                svc.approve_exit(ex, request.user, "Started and approved by HR.")
        except svc.ExitError as exc:
            return self.error(exc)
        self.audit(request, "CREATE", ex, f"exit started ({ex.exit_type})")
        if ex.status == "PENDING":
            self.notify_approvers(organization, ex)
        return self.ok("Exit started." if ex.status == "PENDING" else "Exit started and approved.",
                       exit_row(ex, True), status.HTTP_201_CREATED)


class ExitReviewAPIView(ExitBase):
    """#A Approve / reject (engine EXIT, 1 or 2 levels). last_working_day may be set on approval."""
    required_perms = ("exit.approve", "exit.approve_final")

    @transaction.atomic
    def post(self, request):
        from app.approvals import engine as approvals
        organization, err = self.org(request)
        if err:
            return err
        approve = request.data.get("approve")
        if not isinstance(approve, bool):
            return self.fail("approve must be true or false.")
        ex, err = self.get_exit(request, organization)
        if err:
            return err
        if (err := self.not_own(request, organization, ex)):
            return err
        if ex.status != "PENDING":
            return self.fail(f"This exit is {ex.get_status_display().lower()}.")
        try:
            lwd = svc.parse_date(request.data.get("last_working_day"), "last_working_day")
        except svc.ExitError as exc:
            return self.error(exc)
        if lwd and lwd < ex.submitted_on:
            return self.fail("Validation failed.", {"last_working_day": ["Cannot be before the resignation date."]})
        note = (request.data.get("review_note") or "").strip()
        try:
            gate = approvals.review_gate(request, organization, "EXIT", ex.id, employee=ex.employee,
                                         approve=approve, note=note,
                                         summary=f"{ex.employee.employee_code}: {ex.get_exit_type_display()}")
        except approvals.ApprovalError as exc:
            return self.fail(str(exc), http_status=exc.http_status)
        if lwd:
            ex.last_working_day = lwd
            ex.save(update_fields=["last_working_day", "updated_at"])
        if not gate.final:
            approvals.notify_final_approvers(organization, gate.request, ex.employee)
            return self.ok(gate.message, exit_row(ex, True))
        try:
            if approve:
                svc.approve_exit(ex, request.user, note)
            else:
                ex.status, ex.reviewed_by, ex.reviewed_at, ex.review_note = "REJECTED", request.user, timezone.now(), note
                ex.save()
        except svc.ExitError as exc:
            transaction.set_rollback(True)
            return self.error(exc)
        gate.close()
        self.audit(request, "UPDATE", ex, "approved" if approve else "rejected")
        user = ex.employee.user if ex.employee.user_id else None
        self.tell(user, "EXIT_APPROVED" if approve else "EXIT_REJECTED",
                  "Resignation accepted" if approve else "Resignation not accepted",
                  f"Last working day {ex.last_working_day}." if approve else (note or "Please speak to HR."), ex)
        return self.ok("Exit approved." if approve else "Exit rejected.", exit_row(ex, True))


class ExitUpdateAPIView(ExitBase):
    """#A Change last working day / notice / waiver / fixed-term / rehire / interview notes (not completed)."""
    required_perms = ("exit.manage",)

    @transaction.atomic
    def post(self, request):
        from app.employees.models import Employee
        organization, err = self.org(request)
        if err:
            return err
        ex, err = self.get_exit(request, organization)
        if err:
            return err
        if (err := self.not_own(request, organization, ex)):
            return err
        if ex.status not in ("PENDING", "APPROVED"):
            return self.fail("Only an open exit can be changed.")
        s = FnFSettlement.objects.filter(exit=ex).first()
        if s and s.status != "DRAFT":
            return self.fail("The settlement is approved; reopen it before changing the exit.")
        try:
            if "last_working_day" in request.data:
                lwd = svc.parse_date(request.data.get("last_working_day"), "last_working_day", required=True)
                if lwd < ex.submitted_on:
                    return self.fail("Validation failed.", {"last_working_day": ["Cannot be before the resignation."]})
                ex.last_working_day = lwd
                if ex.status == "APPROVED":
                    Employee.objects.filter(pk=ex.employee_id).update(resignation_date=lwd)
            if "notice_days" in request.data:
                n = int(request.data.get("notice_days"))
                if not 0 <= n <= 365:
                    raise ValueError
                ex.notice_days = n
        except (TypeError, ValueError):
            return self.fail("Validation failed.", {"notice_days": ["Between 0 and 365."]})
        except svc.ExitError as exc:
            return self.error(exc)
        for f in ("notice_recovery_waived", "is_fixed_term"):
            if f in request.data:
                setattr(ex, f, bool(self.parse_bool(request.data.get(f))))
        if "is_rehire_eligible" in request.data:
            v = request.data.get("is_rehire_eligible")
            ex.is_rehire_eligible = None if v is None else bool(self.parse_bool(v))
        if "exit_interview_notes" in request.data:
            ex.exit_interview_notes = str(request.data.get("exit_interview_notes") or "")[:8000]
        ex.save()
        self.audit(request, "UPDATE", ex, "exit details updated")
        return self.ok("Exit updated.", exit_row(ex, True))


class ExitWithdrawAPIView(ExitBase):
    """#A Withdraw / cancel an exit (pending, or approved before the last working day)."""
    required_perms = ("exit.manage",)

    def post(self, request):
        from app.approvals.engine import cancel_open
        organization, err = self.org(request)
        if err:
            return err
        ex, err = self.get_exit(request, organization)
        if err:
            return err
        try:
            with transaction.atomic():
                svc.withdraw_exit(ex, request.user, request.data.get("note"))
                cancel_open(organization, "EXIT", ex.id, request.user, "Withdrawn by HR.")
        except svc.ExitError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", ex, "withdrawn by HR")
        self.tell(ex.employee.user if ex.employee.user_id else None, "EXIT_WITHDRAWN", "Exit withdrawn",
                  "Your exit was withdrawn; you continue as an employee.", ex)
        return self.ok("Exit withdrawn.", exit_row(ex, True))


class ExitCompleteAPIView(ExitBase):
    """#A Close the exit: last day passed, checklist done, settlement paid -> employee RESIGNED / TERMINATED."""
    required_perms = ("exit.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ex, err = self.get_exit(request, organization)
        if err:
            return err
        if (err := self.not_own(request, organization, ex)):
            return err
        try:
            svc.complete_exit(ex, request.user)
        except svc.ExitError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", ex, "exit completed")
        return self.ok("Exit completed.", exit_row(ex, True))


class ChecklistUpdateAPIView(ExitBase):
    """#A Mark a checklist item DONE / NOT_APPLICABLE / PENDING (asset items also return the asset)."""
    required_perms = ("exit.manage",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        item = ExitChecklistItem.objects.select_related("exit__employee", "asset_assignment").filter(
            id=request.data.get("item_id") or 0, exit__organization=organization).first()
        if item is None:
            return self.fail("Checklist item not found.", http_status=status.HTTP_404_NOT_FOUND)
        if item.exit.status != "APPROVED":
            return self.fail("The checklist can be changed only while the exit is approved.")
        new = str(request.data.get("status") or "").upper()
        if new not in dict(ExitChecklistItem.STATUS_CHOICES):
            return self.fail("Validation failed.", {"status": ["Use PENDING, DONE or NOT_APPLICABLE."]})
        item.status, item.note = new, str(request.data.get("note") or item.note or "")[:255]
        item.done_by, item.done_at = (request.user, timezone.now()) if new != "PENDING" else (None, None)
        item.save()
        a = item.asset_assignment
        if a is not None and new == "DONE" and a.returned_on is None:
            a.returned_on, a.returned_by = timezone.localdate(), request.user
            a.condition_on_return = (str(request.data.get("condition") or "").upper() or None)
            if a.condition_on_return not in (None, "NEW", "GOOD", "FAIR", "DAMAGED"):
                a.condition_on_return = None
            a.return_note = item.note or "Returned at exit."
            a.save()
        self.audit(request, "UPDATE", item.exit, f"checklist item {item.id} -> {new}")
        return self.ok("Checklist updated.", checklist_row(item))


class ChecklistAddAPIView(ExitBase):
    """#A Add a checklist item to an approved exit."""
    required_perms = ("exit.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ex, err = self.get_exit(request, organization)
        if err:
            return err
        if ex.status != "APPROVED":
            return self.fail("Items can be added only while the exit is approved.")
        title = str(request.data.get("title") or "").strip()
        if not title:
            return self.fail("Validation failed.", {"title": ["Required."]})
        item = ExitChecklistItem.objects.create(exit=ex, title=title[:200], owner=str(request.data.get("owner") or "")[:60],
                                                sort=ex.checklist.count() + 1)
        return self.ok("Checklist item added.", checklist_row(item), status.HTTP_201_CREATED)


class ExitSettingsAPIView(ExitBase):
    """#A Empty body = get; any key = update."""
    required_perms = ("exit.manage",)

    def post(self, request):
        from rest_framework import serializers as s

        class SettingsSerializer(s.ModelSerializer):
            class Meta:
                model = ExitSettings
                fields = list(SETTINGS_FIELDS) + ["updated_at"]
                read_only_fields = ["updated_at"]

            def validate_encashable_leave_type_ids(self, value):
                from app.leave.models import LeaveType
                if not isinstance(value, list) or not all(isinstance(x, int) for x in value):
                    raise s.ValidationError("List of leave type ids.")
                found = set(LeaveType.objects.filter(organization=organization, id__in=value).values_list("id", flat=True))
                if found != set(value):
                    raise s.ValidationError("Unknown leave type id(s).")
                return value

            def validate_checklist_template(self, value):
                if not isinstance(value, list) or not all(isinstance(x, dict) and str(x.get("title") or "").strip()
                                                          for x in value):
                    raise s.ValidationError('List of {"title": ..., "owner": ...}.')
                return value

        organization, err = self.org(request)
        if err:
            return err
        st = svc.get_settings(organization)
        if not any(k in request.data for k in SETTINGS_FIELDS):
            return self.ok("Exit settings fetched successfully.", SettingsSerializer(st).data)
        ser = SettingsSerializer(st, data=request.data, partial=True)
        if not ser.is_valid():
            return self.fail("Validation failed.", ser.errors)
        ser.save(updated_by=request.user)
        return self.ok("Exit settings saved.", ser.data)


# =========================================================
# ADMIN — SETTLEMENT
# =========================================================

def statement_pdf(s):
    from io import BytesIO
    from django.template.loader import render_to_string
    from xhtml2pdf import pisa
    from app.payroll.models import CompanyStatutorySettings
    st = CompanyStatutorySettings.objects.filter(organization=s.organization).first()
    ex = s.exit
    ctx = {"s": s, "ex": ex, "e": s.employee, "org": s.organization,
           "earnings": [l for l in s.lines.all() if l.line_type == "EARNING"],
           "deductions": [l for l in s.lines.all() if l.line_type == "DEDUCTION"],
           "employer": (st.tds_deductor_name if st else None) or s.organization.organization_name,
           "generated": timezone.localtime(), "shortfall": svc.shortfall_days(ex)}
    html = render_to_string("fnf_statement.html", ctx).replace("₹", "Rs. ")
    buf = BytesIO()
    if pisa.CreatePDF(html, dest=buf, encoding="utf-8").err:
        raise svc.ExitError("Could not build the PDF.", http_status=500)
    return buf.getvalue()


class FnFBase(ExitBase):
    def settlement(self, request, organization, create=False):
        ex, err = self.get_exit(request, organization)
        if err:
            return None, None, err
        s = FnFSettlement.objects.filter(exit=ex).prefetch_related("lines").first()
        if s is None and not create:
            return ex, None, self.fail("No settlement yet; calculate it first.", http_status=status.HTTP_404_NOT_FOUND)
        return ex, s, None


class FnFDetailAPIView(FnFBase):
    """#A Settlement with lines."""
    required_perms = ("fnf.manage", "fnf.approve", "exit.manage")

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ex, s, err = self.settlement(request, organization)
        if err:
            return err
        return self.ok("Settlement fetched successfully.", settlement_row(s))


class FnFCalculateAPIView(FnFBase):
    """#A (Re)calculate a draft settlement; manual lines are kept."""
    required_perms = ("fnf.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ex, _s, err = self.settlement(request, organization, create=True)
        if err:
            return err
        if (err := self.not_own(request, organization, ex)):
            return err
        try:
            s = fnf_svc.calculate(ex, request.user)
        except svc.ExitError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", ex, f"settlement calculated: net {s.net_payable}")
        s = FnFSettlement.objects.prefetch_related("lines").get(pk=s.pk)
        return self.ok("Settlement calculated.", settlement_row(s))


class FnFLineAddAPIView(FnFBase):
    """#A Add a manual line (asset recovery, bonus, other) to a draft settlement."""
    required_perms = ("fnf.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ex, s, err = self.settlement(request, organization)
        if err:
            return err
        try:
            s = fnf_svc.add_line(s, request.data, request.user)
        except svc.ExitError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", ex, f"settlement line added: {request.data.get('name')}")
        return self.ok("Line added.", settlement_row(FnFSettlement.objects.prefetch_related("lines").get(pk=s.pk)))


class FnFLineRemoveAPIView(FnFBase):
    """#A Remove a line (calculated lines come back on the next calculate)."""
    required_perms = ("fnf.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ex, s, err = self.settlement(request, organization)
        if err:
            return err
        try:
            s = fnf_svc.remove_line(s, request.data.get("line_id"))
        except svc.ExitError as exc:
            return self.error(exc)
        return self.ok("Line removed.", settlement_row(FnFSettlement.objects.prefetch_related("lines").get(pk=s.pk)))


class FnFApproveAPIView(FnFBase):
    """#A Approve a draft settlement (not by the person who calculated it, unless the owner)."""
    required_perms = ("fnf.approve",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ex, s, err = self.settlement(request, organization)
        if err:
            return err
        if (err := self.not_own(request, organization, ex)):
            return err
        if s.calculated_by_id == request.user.id and organization.owner_id != request.user.id:
            return self.fail("You calculated this settlement; someone else must approve it.",
                             http_status=status.HTTP_403_FORBIDDEN)
        try:
            s = fnf_svc.approve(s, request.user)
        except svc.ExitError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", ex, "settlement approved")
        self.tell(ex.employee.user if ex.employee.user_id else None, "FNF_APPROVED", "Final settlement approved",
                  f"Net {'payable to you' if s.net_payable >= 0 else 'to recover'}: Rs. {abs(s.net_payable)}. "
                  f"Due by {s.due_date}.", ex)
        return self.ok("Settlement approved.", settlement_row(FnFSettlement.objects.prefetch_related("lines").get(pk=s.pk)))


class FnFReopenAPIView(FnFBase):
    """#A Back to draft (approved, not paid)."""
    required_perms = ("fnf.approve",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ex, s, err = self.settlement(request, organization)
        if err:
            return err
        from app.disbursements.services import PayoutConflict, protect_payment
        try:
            protect_payment(organization.id, "SETTLEMENT", s.id)
        except PayoutConflict as exc:
            return self.fail(str(exc.detail), http_status=409)
        try:
            s = fnf_svc.reopen(s, request.user)
        except svc.ExitError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", ex, "settlement reopened")
        return self.ok("Settlement reopened.", settlement_row(FnFSettlement.objects.prefetch_related("lines").get(pk=s.pk)))


class FnFMarkPaidAPIView(FnFBase):
    """#A Record the payment (or recovery). Settles reimbursements, arrears and encashed leave."""
    required_perms = ("fnf.approve",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ex, s, err = self.settlement(request, organization)
        if err:
            return err
        from app.disbursements.services import PayoutConflict, protect_payment
        try:
            protect_payment(organization.id, "SETTLEMENT", s.id)      # batch 33: direct payout open / done
        except PayoutConflict as exc:
            return self.fail(str(exc.detail), http_status=409)
        try:
            paid_on = svc.parse_date(request.data.get("paid_on"), "paid_on")
            s = fnf_svc.mark_paid(s, request.user, paid_on, request.data.get("payment_mode"),
                                  request.data.get("payment_reference"))
        except svc.ExitError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", ex, f"settlement paid on {s.paid_on}")
        self.tell(ex.employee.user if ex.employee.user_id else None, "FNF_PAID", "Final settlement paid",
                  f"Rs. {s.net_payable} on {s.paid_on}. Ref {s.payment_reference or '-'}.", ex)
        return self.ok("Settlement marked paid.", settlement_row(FnFSettlement.objects.prefetch_related("lines").get(pk=s.pk)))


class FnFStatementAPIView(FnFBase):
    """#A Settlement statement PDF (any status)."""
    required_perms = ("fnf.manage", "fnf.approve", "exit.manage")

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ex, s, err = self.settlement(request, organization)
        if err:
            return err
        try:
            content = statement_pdf(s)
        except svc.ExitError as exc:
            return self.error(exc)
        return self.pdf(content, f"settlement_{ex.employee.employee_code}.pdf")


# =========================================================
# Batch 32: reporting-manager rights (#RM). A reporting manager without a role
# has these codes on these endpoints only, for their own team (common.permissions).
# =========================================================
ExitListAPIView.rm_codes = ('employee.view_team', 'exit.approve')
ExitDetailAPIView.rm_codes = ('employee.view_team', 'exit.approve')
ExitReviewAPIView.rm_codes = ('employee.view_team', 'exit.approve')
