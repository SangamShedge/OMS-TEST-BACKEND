"""
Gate Pass API (batch 27). All POST, envelope {status, message, data, errors?}.

  #E     create/  my/list/  cancel/  my/mark-out/  my/mark-in/      (exit_tracking SELF)
  #E #A  detail/                                                   own | scope | desk
  #A     list/ (format xlsx)  review/  issue/  revoke/  settings/
  #A     desk/list/  desk/mark-out/  desk/mark-in/                 perm gatepass.desk (exit_tracking DESK)
Nothing here touches attendance or payroll.
"""
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from rest_framework import status

from app.audit.services import log_activity
from app.communications.notification_service import notify
from common.permissions import (
    OrgAPIView, RequiredPermsMixin, get_user_employee, has_any_perm, has_perm, resolve_scope,
)
from common.services import get_user_organization

from . import services as svc
from .models import GatePass
from .serializers import GatePassHistorySerializer, GatePassSerializer, GatePassSettingsSerializer

RELATED = ("employee", "employee__department_ref", "employee__user", "stage1_by", "stage2_by", "issued_by",
           "out_marked_by", "in_marked_by")
VIEW_CODES = dict(team_code="gatepass.view_team", all_code="gatepass.view_all")


def plain(data):
    return data.dict() if hasattr(data, "dict") else dict(data)


class GatePassBaseAPIView(RequiredPermsMixin, OrgAPIView):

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

    def context(self, request, organization, **extra):
        me = get_user_employee(request.user, organization)
        ctx = {"settings": svc.get_settings(organization), "viewer_employee_id": me.id if me else None,
               "desk": has_perm(request, organization, "gatepass.desk")}
        ctx.update(extra)
        return ctx

    def one(self, gp, ctx):
        gp = GatePass.objects.select_related(*RELATED).get(pk=gp.pk)
        return GatePassSerializer(gp, context=ctx).data

    def paged(self, request, qs, ctx):
        try:
            page = max(int(request.data.get("page") or 1), 1)
            size = min(max(int(request.data.get("page_size") or 20), 1), 100)
        except (TypeError, ValueError):
            raise svc.GatePassError("page and page_size must be numbers.")
        total = qs.count()
        rows = qs.select_related(*RELATED)[(page - 1) * size: page * size]
        return (GatePassSerializer(rows, many=True, context=ctx).data,
                {"page": page, "page_size": size, "total": total,
                 "total_pages": (total + size - 1) // size if total else 0})

    def audit(self, request, action, gp, description):
        try:
            log_activity(request=request, action=action, module="GATEPASS", object_type="GatePass",
                         object_id=gp.id if gp else None, description=description)
        except Exception:
            pass

    @staticmethod
    def send(users, event, title, body, gp, priority="NORMAL"):
        users = [u for u in users if u]
        if users:
            transaction.on_commit(lambda: notify(users=users, event_code=event, title=title, body=body,
                                                 reference_type="gate_pass", reference_id=gp.id, priority=priority))

    @staticmethod
    def label(gp):
        back = f"-{gp.expected_return_time:%H:%M}" if gp.returning and gp.expected_return_time else " (not returning)"
        return f"{gp.pass_number}, {gp.pass_date} {gp.out_time:%H:%M}{back}"

    def scope_for(self, request, organization, requested=None):
        scope, err = resolve_scope(request, organization, requested, self_code=None, **VIEW_CODES)
        return scope, err

    def in_scope_not_own(self, request, organization, employee_id):
        scope, err = self.scope_for(request, organization)
        if err or scope.scope == "self" or not scope.allows(employee_id):
            return False
        return not (scope.employee and scope.employee.id == employee_id)


# =========================================================
# EMPLOYEE
# =========================================================

class GatePassCreateAPIView(GatePassBaseAPIView):
    """#E Request a gate pass."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            gp = svc.request_pass(organization, employee, request.data, request.user)
        except svc.GatePassError as exc:
            return self.error(exc)
        self.audit(request, "CREATE", gp, f"Gate pass {gp.pass_number} requested.")
        if gp.status == "PENDING":
            self.send(svc.approvers_for(organization, gp, 1), "GATEPASS_REQUESTED", "Gate pass to approve",
                      f"{employee.employee_code} {employee.first_name}: {self.label(gp)}. {gp.reason}", gp, "HIGH")
            msg = "Gate pass requested."
        else:
            msg = "Gate pass approved."
        return self.ok(msg, self.one(gp, self.context(request, organization)), status.HTTP_201_CREATED)


class MyGatePassListAPIView(GatePassBaseAPIView):
    """#E My gate passes (newest first)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        svc.expire_stale(organization)
        try:
            qs = svc.apply_filters(GatePass.objects.filter(organization=organization, employee=employee),
                                   {k: v for k, v in plain(request.data).items() if k != "employee_id"})
            rows, pagination = self.paged(request, qs.order_by("-pass_date", "-out_time", "-id"),
                                          self.context(request, organization))
        except svc.GatePassError as exc:
            return self.error(exc)
        st = svc.get_settings(organization)
        today = timezone.localdate()
        used = GatePass.objects.filter(organization=organization, employee=employee, pass_type="PERSONAL",
                                       pass_date__year=today.year, pass_date__month=today.month) \
            .exclude(status__in=("REJECTED", "CANCELLED")).count()
        body = self.ok("Your gate passes fetched successfully.", rows)
        body.data["pagination"] = pagination
        body.data["rules"] = {
            "approval_levels": svc.approval_levels(organization, st), "exit_tracking": st.exit_tracking,
            "same_day_only": st.same_day_only, "max_minutes_per_pass": st.max_minutes_per_pass,
            "max_passes_per_month": st.max_passes_per_month, "personal_passes_this_month": used,
            "require_location_on_self_mark": st.require_location_on_self_mark,
        }
        return body


class GatePassCancelAPIView(GatePassBaseAPIView):
    """#E Cancel my PENDING / APPROVED (not used) gate pass."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            before = GatePass.objects.filter(id=request.data.get("gate_pass_id") or 0,
                                             organization=organization).values_list("status", "current_stage").first()
            gp = svc.cancel_pass(organization, employee, request.data.get("gate_pass_id"),
                                 request.data.get("reason"), request.user)
        except svc.GatePassError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", gp, f"Gate pass {gp.pass_number} cancelled.")
        if before and before[0] == "PENDING":
            self.send(svc.approvers_for(organization, gp, before[1] or 1), "GATEPASS_CANCELLED",
                      "Gate pass cancelled", f"{employee.employee_code} cancelled {self.label(gp)}.", gp)
        return self.ok("Gate pass cancelled.", self.one(gp, self.context(request, organization)))


class _MarkBase(GatePassBaseAPIView):
    direction = "out"
    method = "SELF"

    def act(self, request, organization, employee=None):
        fn = svc.mark_out if self.direction == "out" else svc.mark_in
        try:
            gp = fn(organization, request.data.get("gate_pass_id"), request.user, self.method, employee=employee,
                    lat=request.data.get("latitude"), lng=request.data.get("longitude"))
        except svc.GatePassError as exc:
            return self.error(exc)
        what = "exit" if self.direction == "out" else "return"
        self.audit(request, "UPDATE", gp, f"Gate pass {gp.pass_number}: {what} marked ({self.method}).")
        if self.method == "DESK" and gp.employee.user_id:
            self.send([gp.employee.user], f"GATEPASS_{self.direction.upper()}", f"Gate pass {what} recorded",
                      f"Your {what} on {gp.pass_number} was recorded at "
                      f"{timezone.localtime(gp.actual_out_at if self.direction == 'out' else gp.actual_in_at):%H:%M}.", gp)
        msg = "Exit recorded." if self.direction == "out" else (
            f"Return recorded ({gp.late_return_minutes} min late)." if gp.late_return_minutes else "Return recorded.")
        return self.ok(msg, self.one(gp, self.context(request, organization)))


class MyMarkOutAPIView(_MarkBase):
    """#E exit_tracking SELF: I'm leaving now."""
    direction, method = "out", "SELF"

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        return self.act(request, organization, employee)


class MyMarkInAPIView(MyMarkOutAPIView):
    """#E exit_tracking SELF: I'm back."""
    direction, method = "in", "SELF"


class GatePassDetailAPIView(GatePassBaseAPIView):
    """#E #A Own pass, a pass in my scope, or (desk) any pass of the organization."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        gp = GatePass.objects.filter(id=request.data.get("gate_pass_id") or 0, organization=organization).first()
        if gp is None:
            return self.fail("Gate pass not found.", http_status=status.HTTP_404_NOT_FOUND)
        me = get_user_employee(request.user, organization)
        allowed = (me is not None and me.id == gp.employee_id) or has_perm(request, organization, "gatepass.desk")
        if not allowed:
            scope, err = self.scope_for(request, organization)
            allowed = err is None and scope.scope != "self" and scope.allows(gp.employee_id)
        if not allowed:
            return self.fail("Gate pass not found.", http_status=status.HTTP_404_NOT_FOUND)
        ctx = self.context(request, organization,
                           stage_for=lambda g: svc.stage_role(request, organization, g),
                           can_revoke=lambda g: _can_revoke(self, request, organization, g))
        data = self.one(gp, ctx)
        data["history"] = GatePassHistorySerializer(gp.history.select_related("by"), many=True).data
        return self.ok("Gate pass fetched successfully.", data)


# =========================================================
# ADMIN
# =========================================================

def _can_revoke(view, request, organization, gp):
    return has_any_perm(request, organization, ("gatepass.issue", "gatepass.approve", "gatepass.approve_final")) \
        and view.in_scope_not_own(request, organization, gp.employee_id)


class GatePassListAPIView(GatePassBaseAPIView):
    """#A Passes of employees in my scope. awaiting_me / overdue_only filters; format xlsx."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        scope, err = self.scope_for(request, organization, request.data.get("scope"))
        if err:
            return err
        svc.expire_stale(organization)
        fmt = str(request.data.get("format") or "json").lower()
        if fmt not in ("json", "xlsx"):
            return self.fail("format must be json or xlsx.")
        qs = GatePass.objects.filter(organization=organization)
        if scope.employee_ids is not None:
            qs = qs.filter(employee_id__in=scope.employee_ids)
        try:
            qs = svc.apply_filters(qs, request.data)
            st = svc.get_settings(organization)
            if self.parse_bool(request.data.get("overdue_only")):
                qs = qs.filter(svc.overdue_q(st))
            if fmt == "xlsx" and getattr(request, "_scope_via_rm", False):
                return self.fail("Excel export needs an access role; reporting managers can view the list only.",
                                 http_status=403)
            if fmt == "xlsx":
                from app.reports.services.common import org_features
                from common.exports import xlsx_response
                from_date, to_date = svc.period(request.data)
                report = svc.build_gatepass_report(organization, qs, plain(request.data), from_date, to_date,
                                                   org_features(organization))
                return xlsx_response(report, organization)
            stage_for = lambda g: svc.stage_role(request, organization, g, scope)   # noqa: E731
            if self.parse_bool(request.data.get("awaiting_me")):
                ids = [g.id for g in qs.filter(status="PENDING").select_related("employee") if stage_for(g)]
                qs = qs.filter(id__in=ids)
            ctx = self.context(request, organization, stage_for=stage_for,
                               can_revoke=lambda g: _can_revoke(self, request, organization, g))
            rows, pagination = self.paged(request, qs.order_by("-pass_date", "-out_time", "-id"), ctx)
        except svc.GatePassError as exc:
            return self.error(exc)
        body = self.ok("Gate passes fetched successfully.", rows)
        body.data.update({"scope_applied": scope.scope, "pagination": pagination})
        return body


class GatePassReviewAPIView(GatePassBaseAPIView):
    """#A Approve / reject at the pass's current stage (1 manager, 2 HR)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        approve = request.data.get("approve")
        if not isinstance(approve, bool):
            approve = self.parse_bool(approve) if approve not in (None, "") else None
        if approve is None:
            return self.fail("Validation failed.", {"approve": ["Send true or false."]})
        try:
            gp, stage = svc.review_pass(request, organization, request.data.get("gate_pass_id"), approve,
                                        request.data.get("note"), request.user)
        except svc.GatePassError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", gp, f"Gate pass {gp.pass_number} stage {stage} "
                                          f"{'approved' if approve else 'rejected'}.")
        emp_user = [gp.employee.user] if gp.employee.user_id else []
        if gp.status == "REJECTED":
            self.send(emp_user, "GATEPASS_REJECTED", "Gate pass rejected",
                      f"{self.label(gp)} was rejected. {getattr(gp, f'stage{stage}_note')}", gp, "HIGH")
        elif gp.status == "PENDING":
            self.send(svc.approvers_for(organization, gp, gp.current_stage), "GATEPASS_REQUESTED",
                      "Gate pass to approve (final)",
                      f"{gp.employee.employee_code} {gp.employee.first_name}: {self.label(gp)}. {gp.reason}", gp, "HIGH")
        else:
            self.send(emp_user, "GATEPASS_APPROVED", "Gate pass approved", f"{self.label(gp)} is approved.", gp, "HIGH")
        msg = {"REJECTED": "Gate pass rejected.", "PENDING": "Approved; waiting for final approval.",
               "APPROVED": "Gate pass approved."}[gp.status]
        ctx = self.context(request, organization, stage_for=lambda g: svc.stage_role(request, organization, g))
        return self.ok(msg, self.one(gp, ctx))


class GatePassIssueAPIView(GatePassBaseAPIView):
    """#A Give a gate pass directly to an employee (already approved)."""
    required_perms = ("gatepass.issue",)

    def post(self, request):
        from app.employees.models import Employee
        organization, err = self.org(request)
        if err:
            return err
        employee = Employee.objects.filter(id=request.data.get("employee_id") or 0, organization=organization).first()
        if employee is None:
            return self.fail("Employee not found.", http_status=status.HTTP_404_NOT_FOUND)
        if not self.in_scope_not_own(request, organization, employee.id):
            return self.fail("You can issue gate passes only to employees in your team / scope, not to yourself.",
                             http_status=status.HTTP_403_FORBIDDEN)
        try:
            gp = svc.issue_pass(organization, employee, request.data, request.user)
        except svc.GatePassError as exc:
            return self.error(exc)
        self.audit(request, "CREATE", gp, f"Gate pass {gp.pass_number} issued to {employee.employee_code}.")
        if employee.user_id:
            self.send([employee.user], "GATEPASS_ISSUED", "Gate pass issued",
                      f"A gate pass was issued to you: {self.label(gp)}. {gp.reason}", gp, "HIGH")
        return self.ok("Gate pass issued.", self.one(gp, self.context(request, organization)), status.HTTP_201_CREATED)


class GatePassRevokeAPIView(GatePassBaseAPIView):
    """#A Cancel an APPROVED pass that has not been used yet."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        gp = GatePass.objects.filter(id=request.data.get("gate_pass_id") or 0, organization=organization).first()
        if gp is None:
            return self.fail("Gate pass not found.", http_status=status.HTTP_404_NOT_FOUND)
        if not _can_revoke(self, request, organization, gp):
            return self.fail("You do not have permission to revoke this gate pass.",
                             http_status=status.HTTP_403_FORBIDDEN)
        try:
            gp = svc.revoke_pass(organization, gp.id, request.data.get("reason"), request.user)
        except svc.GatePassError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", gp, f"Gate pass {gp.pass_number} revoked.")
        if gp.employee.user_id:
            self.send([gp.employee.user], "GATEPASS_REVOKED", "Gate pass cancelled",
                      f"{self.label(gp)} was cancelled. Reason: {gp.cancel_reason}", gp, "HIGH")
        return self.ok("Gate pass revoked.", self.one(gp, self.context(request, organization)))


class GatePassSettingsAPIView(GatePassBaseAPIView):
    """#A Empty body = get; any key = update."""
    required_perms = ("gatepass.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        st = svc.get_settings(organization)
        keys = set(GatePassSettingsSerializer.Meta.fields) - {"updated_at"}
        if not any(k in request.data for k in keys):
            data = GatePassSettingsSerializer(st).data
            data["approval_levels"] = svc.approval_levels(organization, st)   # batch 29: from the approval engine
            return self.ok("Gate pass settings fetched successfully.", data)
        s = GatePassSettingsSerializer(st, data=request.data, partial=True)
        if not s.is_valid():
            return self.fail("Validation failed.", s.errors)
        s.save(updated_by=request.user)
        if "approval_levels" in request.data:
            svc.set_approval_levels(organization, s.instance.approval_levels, request.user)
        st.refresh_from_db()
        s = GatePassSettingsSerializer(st)
        try:
            log_activity(request=request, action="UPDATE", module="GATEPASS", object_type="GatePassSettings",
                         object_id=st.id, description="Gate pass settings updated.", new_data=s.data)
        except Exception:
            pass
        return self.ok("Gate pass settings updated. Requests already made keep their approval levels.", s.data)


# =========================================================
# DESK (security / reception)
# =========================================================

class DeskListAPIView(GatePassBaseAPIView):
    """#A Today's gate: expected to leave, out now (overdue first), back today."""
    required_perms = ("gatepass.desk",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        svc.expire_stale(organization)
        st = svc.get_settings(organization)
        today = timezone.localdate()
        section = str(request.data.get("section") or "ALL").upper()
        sections = {"EXPECTED": Q(status="APPROVED"), "OUT": Q(status="OUT"),
                    "RETURNED": Q(status="CLOSED", actual_out_at__isnull=False)}
        if section != "ALL" and section not in sections:
            return self.fail("section must be ALL, EXPECTED, OUT or RETURNED.")
        base = GatePass.objects.filter(organization=organization, pass_date=today)
        counts = {k.lower(): base.filter(q).count() for k, q in sections.items()}
        counts["overdue"] = base.filter(svc.overdue_q(st)).count()
        qs = base.filter(sections[section]) if section != "ALL" else base.filter(
            sections["EXPECTED"] | sections["OUT"] | sections["RETURNED"])
        try:
            qs = svc.apply_filters(qs, {"search": request.data.get("search")})
            rows, pagination = self.paged(request, qs.order_by("status", "expected_return_time", "out_time", "id"),
                                          self.context(request, organization))
        except svc.GatePassError as exc:
            return self.error(exc)
        body = self.ok("Today's gate passes fetched successfully.", rows)
        body.data.update({"date": today, "exit_tracking": st.exit_tracking, "counts": counts,
                          "pagination": pagination})
        return body


class DeskMarkOutAPIView(_MarkBase):
    """#A exit_tracking DESK: security records the exit."""
    required_perms = ("gatepass.desk",)
    direction, method = "out", "DESK"

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        return self.act(request, organization)


class DeskMarkInAPIView(DeskMarkOutAPIView):
    """#A exit_tracking DESK: security records the return."""
    direction, method = "in", "DESK"


# =========================================================
# Batch 32: reporting-manager rights (#RM). A reporting manager without a role
# has these codes on these endpoints only, for their own team (common.permissions).
# =========================================================
GatePassListAPIView.rm_codes = ('gatepass.view_team', 'gatepass.approve')   # batch 53: can_review / awaiting_me
GatePassDetailAPIView.rm_codes = ('gatepass.view_team', 'gatepass.approve')  # batch 53
GatePassReviewAPIView.rm_codes = ('gatepass.view_team', 'gatepass.approve')
