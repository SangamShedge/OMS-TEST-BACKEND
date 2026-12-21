"""
My Work Diary API (batch 26). All POST, envelope {status, message, data, errors?}.

  #E  categories/options/  my/projects/  my/create/  my/update/  my/submit/
      my/submit-day/  my/withdraw/  my/delete/  my/list/  my/detail/
  #A  settings/  categories/list|create|update|deactivate/   perm worklog.manage
      list/ (format xlsx)  summary/ (format xlsx)  detail/      scope worklog.view_team|view_all (+ project head)
      review/                                                  worklog.approve (scope) or project head
"""
import json

from django.db import transaction
from django.db.models import Count, Q, Sum

from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser

from app.audit.services import log_activity
from app.communications.notification_service import notify
from common.permissions import OrgAPIView, RequiredPermsMixin, get_user_employee
from common.services import get_user_organization

from . import services as svc
from .models import WorkCategory, WorkEntry
from .serializers import (
    WorkCategorySerializer, WorkEntryHistorySerializer, WorkEntrySerializer, WorkLogSettingsSerializer,
)

ENTRY_RELATED = ("employee", "employee__department_ref", "employee__user", "category", "project", "task",
                 "reviewed_by")


def plain(data):
    """request.data (dict or QueryDict) as a plain dict of single values."""
    return data.dict() if hasattr(data, "dict") else dict(data)


class WorkLogBaseAPIView(RequiredPermsMixin, OrgAPIView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]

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

    @staticmethod
    def id_list(value, field):
        if value in (None, ""):
            return []
        if isinstance(value, str):
            try:
                value = json.loads(value) if value.strip().startswith("[") else [v for v in value.split(",") if v.strip()]
            except ValueError:
                raise svc.WorkLogError("Validation failed.", {field: ["Send a list of ids."]})
        if not isinstance(value, list):
            raise svc.WorkLogError("Validation failed.", {field: ["Send a list of ids."]})
        try:
            return [int(v) for v in value]
        except (TypeError, ValueError):
            raise svc.WorkLogError("Validation failed.", {field: ["Send a list of ids."]})

    def entry_data(self, entry, viewer_id=None, can_review=False):
        entry = WorkEntry.objects.select_related(*ENTRY_RELATED).prefetch_related("attachments").get(pk=entry.pk)
        return WorkEntrySerializer(entry, context={"viewer_employee_id": viewer_id, "can_review": can_review}).data

    def paged(self, request, queryset, context):
        try:
            page = max(int(request.data.get("page") or 1), 1)
            size = min(max(int(request.data.get("page_size") or 20), 1), 100)
        except (TypeError, ValueError):
            raise svc.WorkLogError("page and page_size must be numbers.")
        total = queryset.count()
        rows = queryset.select_related(*ENTRY_RELATED).prefetch_related("attachments")[(page - 1) * size: page * size]
        return (WorkEntrySerializer(rows, many=True, context=context).data,
                {"page": page, "page_size": size, "total": total,
                 "total_pages": (total + size - 1) // size if total else 0})

    def audit(self, request, action, entry, description, **extra):
        try:
            log_activity(request=request, action=action, module="WORKLOG", object_type="WorkEntry",
                         object_id=entry.id if entry else None, description=description, **extra)
        except Exception:
            pass

    @staticmethod
    def send(users, event, title, body, ref_id, priority="NORMAL"):
        users = [u for u in users if u]
        if users:
            transaction.on_commit(lambda: notify(users=users, event_code=event, title=title, body=body,
                                                 reference_type="work_entry", reference_id=ref_id,
                                                 priority=priority))

    def notify_submitted(self, organization, entries, employee):
        by_user = {}
        for e in entries:
            for u in svc.approvers_for(organization, e):
                by_user.setdefault(u.id, (u, []))[1].append(e)
        for u, items in by_user.values():
            if len(items) == 1:
                body = f"{employee.employee_code} submitted '{items[0].title}' for {items[0].work_date}."
            else:
                body = f"{employee.employee_code} submitted {len(items)} work entries for verification."
            self.send([u], "WORKLOG_SUBMITTED", "Work entry to verify", body, items[0].id, "HIGH")

    @staticmethod
    def files(request):
        return request.FILES.getlist("attachments") if hasattr(request, "FILES") else []


# =========================================================
# EMPLOYEE (#E)
# =========================================================

class CategoryOptionsAPIView(WorkLogBaseAPIView):
    """#E Active categories for the entry form, plus the organization's limits."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        st = svc.get_settings(organization)
        cats = WorkCategory.objects.filter(organization=organization, is_active=True)
        return self.ok("Work categories fetched successfully.", {
            "categories": WorkCategorySerializer(cats, many=True).data,
            "rules": {"backdate_days": st.backdate_days, "max_attachments": st.max_attachments,
                      "max_file_mb": st.max_file_mb, "allow_off_day_entries": st.allow_off_day_entries,
                      "allowed_extensions": sorted(svc.ALLOWED_EXTENSIONS)},
        })


class MyProjectsAPIView(WorkLogBaseAPIView):
    """#E Projects I am allocated to, with my open tasks, for the entry form."""

    def post(self, request):
        from app.projects.models import ProjectTeamAllocation, Task

        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        allocs = ProjectTeamAllocation.objects.filter(
            employee=employee, is_active=True, project__organization=organization, project__is_active=True,
        ).select_related("project").order_by("project__project_name")
        tasks = {}
        for t in Task.objects.filter(organization=organization, is_active=True, assigned_to=employee) \
                .exclude(status="DONE").order_by("title"):
            tasks.setdefault(t.project_id, []).append({"id": t.id, "title": t.title, "status": t.status})
        data = [{"id": a.project.id, "project_code": a.project.project_code, "project_name": a.project.project_name,
                 "is_project_head": a.is_project_head, "tasks": tasks.get(a.project_id, [])} for a in allocs]
        return self.ok("Your projects fetched successfully.", data)


class MyEntryCreateAPIView(WorkLogBaseAPIView):
    """#E Create an entry (multipart for files: attachments=<file> repeated). submit=true submits it."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        submit = bool(self.parse_bool(request.data.get("submit")))
        try:
            entry = svc.create_entry(organization, employee, request.data, self.files(request), request.user, submit)
        except svc.WorkLogError as exc:
            return self.error(exc)
        self.audit(request, "CREATE", entry, f"Work entry '{entry.title}' for {entry.work_date} ({entry.status}).")
        if entry.status == "SUBMITTED":
            self.notify_submitted(organization, [entry], employee)
        return self.ok("Work entry submitted." if submit else "Work entry saved as draft.",
                       self.entry_data(entry, employee.id), status.HTTP_201_CREATED)


class MyEntryUpdateAPIView(WorkLogBaseAPIView):
    """#E Edit a DRAFT / RETURNED entry; send only changed fields. remove_attachment_ids=[..]."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        submit = bool(self.parse_bool(request.data.get("submit")))
        try:
            remove = self.id_list(request.data.get("remove_attachment_ids"), "remove_attachment_ids")
            entry = svc.update_entry(organization, employee, request.data.get("entry_id"), request.data,
                                     self.files(request), remove, request.user, submit)
        except svc.WorkLogError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", entry, f"Work entry {entry.id} updated ({entry.status}).")
        if entry.status == "SUBMITTED":
            self.notify_submitted(organization, [entry], employee)
        return self.ok("Work entry submitted." if submit else "Work entry updated.", self.entry_data(entry, employee.id))


class MyEntrySubmitAPIView(WorkLogBaseAPIView):
    """#E Submit one entry for verification."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            entry = svc.submit_entry(organization, employee, request.data.get("entry_id"), request.user)
        except svc.WorkLogError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", entry, f"Work entry {entry.id} submitted.")
        self.notify_submitted(organization, [entry], employee)
        return self.ok("Work entry submitted.", self.entry_data(entry, employee.id))


class MyDaySubmitAPIView(WorkLogBaseAPIView):
    """#E Submit every draft / returned entry of one day (all or nothing)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            work_date = svc._date(request.data.get("work_date"), "work_date")
            entries = svc.submit_day(organization, employee, work_date, request.user)
        except svc.WorkLogError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", None, f"{len(entries)} work entries submitted for {work_date}.")
        self.notify_submitted(organization, entries, employee)
        return self.ok(f"{len(entries)} work entr{'y' if len(entries) == 1 else 'ies'} submitted.", {
            "work_date": work_date, "submitted": len(entries),
            "entries": [self.entry_data(e, employee.id) for e in entries],
        })


class MyEntryWithdrawAPIView(WorkLogBaseAPIView):
    """#E Pull a SUBMITTED entry back to DRAFT before it is verified."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            entry = svc.withdraw_entry(organization, employee, request.data.get("entry_id"), request.user)
        except svc.WorkLogError as exc:
            return self.error(exc)
        self.audit(request, "UPDATE", entry, f"Work entry {entry.id} withdrawn.")
        return self.ok("Work entry withdrawn to draft.", self.entry_data(entry, employee.id))


class MyEntryDeleteAPIView(WorkLogBaseAPIView):
    """#E Delete a DRAFT / RETURNED entry (and its files)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        entry_id = request.data.get("entry_id")
        try:
            svc.delete_entry(organization, employee, entry_id)
        except svc.WorkLogError as exc:
            return self.error(exc)
        self.audit(request, "DELETE", None, f"Work entry {entry_id} deleted.")
        return self.ok("Work entry deleted.", {"entry_id": entry_id})


class MyEntryListAPIView(WorkLogBaseAPIView):
    """#E My entries for a period (default last 30 days) + per-day totals."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        try:
            from_date, to_date = svc.period(request.data)
            qs = WorkEntry.objects.filter(organization=organization, employee=employee,
                                          work_date__range=(from_date, to_date))
            qs = svc.apply_filters(qs, {k: v for k, v in request.data.items() if k != "employee_id"})
            days = list(qs.values("work_date").annotate(entries=Count("id"), minutes=Sum("duration_minutes"))
                        .order_by("-work_date"))
            rows, pagination = self.paged(request, qs.order_by("-work_date", "start_time", "id"),
                                          {"viewer_employee_id": employee.id})
        except svc.WorkLogError as exc:
            return self.error(exc)
        body = self.ok("Your work entries fetched successfully.", rows)
        body.data["pagination"] = pagination
        body.data["day_totals"] = [{"work_date": d["work_date"], "entries": d["entries"],
                                    "minutes": d["minutes"] or 0, "hours": round((d["minutes"] or 0) / 60, 2)}
                                   for d in days]
        body.data["period"] = {"from_date": from_date, "to_date": to_date}
        return body


class MyEntryDetailAPIView(WorkLogBaseAPIView):
    """#E One of my entries with its history."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        entry = WorkEntry.objects.filter(id=request.data.get("entry_id") or 0, organization=organization,
                                         employee=employee).first()
        if entry is None:
            return self.fail("Work entry not found.", http_status=status.HTTP_404_NOT_FOUND)
        data = self.entry_data(entry, employee.id)
        data["history"] = WorkEntryHistorySerializer(entry.history.select_related("by"), many=True).data
        return self.ok("Work entry fetched successfully.", data)


# =========================================================
# ADMIN (#A)
# =========================================================

class WorkLogSettingsAPIView(WorkLogBaseAPIView):
    """#A Get (empty body) or update the organization's work diary settings."""
    required_perms = ("worklog.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        st = svc.get_settings(organization)
        keys = set(WorkLogSettingsSerializer.Meta.fields) - {"updated_at"}
        if not any(k in request.data for k in keys):
            return self.ok("Work diary settings fetched successfully.", WorkLogSettingsSerializer(st).data)
        s = WorkLogSettingsSerializer(st, data=request.data, partial=True)
        if not s.is_valid():
            return self.fail("Validation failed.", s.errors)
        s.save(updated_by=request.user)
        self.audit(request, "UPDATE", None, "Work diary settings updated.", new_data=s.data)
        return self.ok("Work diary settings updated.", s.data)


class CategoryListAPIView(WorkLogBaseAPIView):
    required_perms = ("worklog.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        qs = WorkCategory.objects.filter(organization=organization)
        if not self.parse_bool(request.data.get("include_inactive")):
            qs = qs.filter(is_active=True)
        qs = list(qs.annotate(entry_count=Count("entries")))
        data = WorkCategorySerializer(qs, many=True).data
        for row, c in zip(data, qs):
            row["entries"] = c.entry_count
        return self.ok("Work categories fetched successfully.", data)


class CategoryCreateAPIView(WorkLogBaseAPIView):
    required_perms = ("worklog.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        s = WorkCategorySerializer(data=request.data, context={"organization": organization})
        if not s.is_valid():
            return self.fail("Validation failed.", s.errors)
        cat = s.save(organization=organization, created_by=request.user)
        self.audit(request, "CREATE", None, f"Work category '{cat.name}' created.")
        return self.ok("Work category created.", WorkCategorySerializer(cat).data, status.HTTP_201_CREATED)


class CategoryUpdateAPIView(WorkLogBaseAPIView):
    required_perms = ("worklog.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        cat = WorkCategory.objects.filter(id=request.data.get("category_id") or 0, organization=organization).first()
        if cat is None:
            return self.fail("Work category not found.", http_status=status.HTTP_404_NOT_FOUND)
        s = WorkCategorySerializer(cat, data=request.data, partial=True, context={"organization": organization})
        if not s.is_valid():
            return self.fail("Validation failed.", s.errors)
        if "is_active" in request.data:
            cat.is_active = bool(self.parse_bool(request.data.get("is_active")))
        cat = s.save(is_active=cat.is_active)
        self.audit(request, "UPDATE", None, f"Work category '{cat.name}' updated.")
        return self.ok("Work category updated.", WorkCategorySerializer(cat).data)


class CategoryDeactivateAPIView(WorkLogBaseAPIView):
    required_perms = ("worklog.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        cat = WorkCategory.objects.filter(id=request.data.get("category_id") or 0, organization=organization).first()
        if cat is None:
            return self.fail("Work category not found.", http_status=status.HTTP_404_NOT_FOUND)
        cat.is_active = False
        cat.save(update_fields=["is_active", "updated_at"])
        self.audit(request, "UPDATE", None, f"Work category '{cat.name}' deactivated.")
        return self.ok("Work category deactivated. Existing entries keep it.", WorkCategorySerializer(cat).data)


class _AdminListMixin:
    def scoped(self, request, organization):
        qs, scope = svc.visible_queryset(request, organization, request.data.get("scope"))
        return qs, scope


class EntryListAPIView(_AdminListMixin, WorkLogBaseAPIView):
    """#A Entries in scope (team / all, plus projects I head). format=xlsx exports."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        fmt = str(request.data.get("format") or "json").lower()
        if fmt not in ("json", "xlsx"):
            return self.fail("format must be json or xlsx.")
        try:
            qs, scope = self.scoped(request, organization)
            from_date, to_date = svc.period(request.data)
            qs = svc.apply_filters(qs.filter(work_date__range=(from_date, to_date)), request.data)
            if fmt == "xlsx" and getattr(request, "_scope_via_rm", False):
                return self.fail("Excel export needs an access role; reporting managers can view the list only.",
                                 http_status=403)
            if fmt == "xlsx":
                return self.export(request, organization, qs, from_date, to_date, "entries")
            me = get_user_employee(request.user, organization)
            heads = svc.headed_project_ids(organization, me)
            rows, pagination = self.paged(
                request, qs.order_by("-work_date", "employee__first_name", "start_time", "id"),
                {"viewer_employee_id": me.id if me else None,
                 "can_review": lambda e: svc.reviewer_role(request, organization, e, scope, heads) is not None})
        except svc.WorkLogError as exc:
            return self.error(exc)
        body = self.ok("Work entries fetched successfully.", rows)
        body.data.update({"scope_applied": scope.scope, "pagination": pagination,
                          "period": {"from_date": from_date, "to_date": to_date}})
        return body

    def export(self, request, organization, qs, from_date, to_date, view):
        from app.reports.services.common import ReportError, org_features
        from common.exports import xlsx_response
        try:
            report = svc.build_worklog_report(organization, qs, {**plain(request.data), "view": view},
                                              from_date, to_date, org_features(organization))
        except ReportError as exc:
            raise svc.WorkLogError(str(exc))
        return xlsx_response(report, organization)


class EntrySummaryAPIView(EntryListAPIView):
    """#A Per-employee totals (logged / verified / pending / attended). format=xlsx exports."""

    def post(self, request):
        from app.reports.services.common import ReportError, org_features
        organization, err = self.org(request)
        if err:
            return err
        fmt = str(request.data.get("format") or "json").lower()
        if fmt not in ("json", "xlsx"):
            return self.fail("format must be json or xlsx.")
        try:
            qs, scope = self.scoped(request, organization)
            from_date, to_date = svc.period(request.data)
            qs = svc.apply_filters(qs.exclude(status="DRAFT"), request.data)
            if fmt == "xlsx":
                return self.export(request, organization, qs, from_date, to_date, "summary")
            report = svc.build_worklog_report(organization, qs, {**plain(request.data), "view": "summary"},
                                              from_date, to_date,
                                              org_features(organization))
        except (svc.WorkLogError, ReportError) as exc:
            return self.fail(str(exc), getattr(exc, "errors", None))
        report["scope_applied"] = scope.scope
        return self.ok("Work diary summary fetched successfully.", report)


class EntryDetailAPIView(_AdminListMixin, WorkLogBaseAPIView):
    """#A One entry in scope, with history."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        try:
            qs, scope = self.scoped(request, organization)
        except svc.WorkLogError as exc:
            return self.error(exc)
        entry = qs.filter(id=request.data.get("entry_id") or 0).first()
        if entry is None:
            return self.fail("Work entry not found.", http_status=status.HTTP_404_NOT_FOUND)
        me = get_user_employee(request.user, organization)
        role = svc.reviewer_role(request, organization, entry, scope)
        data = self.entry_data(entry, me.id if me else None, role is not None)
        data["history"] = WorkEntryHistorySerializer(entry.history.select_related("by"), many=True).data
        return self.ok("Work entry fetched successfully.", data)


class EntryReviewAPIView(WorkLogBaseAPIView):
    """#A Verify (APPROVE) or RETURN one or more submitted entries."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        try:
            ids = self.id_list(request.data.get("entry_ids") or request.data.get("entry_id") and
                               [request.data.get("entry_id")], "entry_ids")
            action = str(request.data.get("action") or "").upper()
            result = svc.review_entries(request, organization, ids, action,
                                        (request.data.get("comment") or "").strip(), request.user)
        except svc.WorkLogError as exc:
            return self.error(exc)
        done, advanced = result["done"], result.get("advanced", [])
        for e in done:
            self.audit(request, "UPDATE", e, f"Work entry {e.id} {e.get_status_display().lower()}.",
                       new_data={"status": e.status, "comment": e.review_comment})
            if e.employee.user_id:
                if e.status == "APPROVED":
                    title, body = "Work verified", f"'{e.title}' ({e.work_date}) was verified."
                else:
                    title = "Work returned"
                    body = f"'{e.title}' ({e.work_date}) was returned: {e.review_comment}"
                self.send([e.employee.user], f"WORKLOG_{e.status}", title, body, e.id,
                          "NORMAL" if e.status == "APPROVED" else "HIGH")
        if not done and not advanced:
            return self.fail("No entry was updated.", {"skipped": result["skipped"]})
        verb = "verified" if action == "APPROVE" else "returned"
        msg = f"{len(done)} entr{'y' if len(done) == 1 else 'ies'} {verb}."
        if advanced:
            msg += f" {len(advanced)} approved at stage 1, waiting for final approval."
        return self.ok(msg, {
            "updated": [e.id for e in done], "skipped": result["skipped"],
            "stage1_approved": [e.id for e in advanced],
            "entries": [self.entry_data(e) for e in done + advanced],
        })


# =========================================================
# Batch 32: reporting-manager rights (#RM). A reporting manager without a role
# has these codes on these endpoints only, for their own team (common.permissions).
# =========================================================
EntryListAPIView.rm_codes = ('worklog.view_team', 'worklog.approve')     # batch 53: can_review
EntryDetailAPIView.rm_codes = ('worklog.view_team', 'worklog.approve')   # batch 53
EntryReviewAPIView.rm_codes = ('worklog.view_team', 'worklog.approve')
EntrySummaryAPIView.rm_codes = ()     # summary / export stays with roles
