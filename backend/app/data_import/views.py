"""
Data import (batch 51). All POST, envelope {status, message, data, errors?}. Admin website (#A).

  templates/   {kind}                                     -> Excel template (Data, Help, Lists sheets)
  preview/     multipart {kind, file, create_logins?}     -> checked rows, nothing saved (job PREVIEW)
  confirm/     {job_id}                                   -> runs in the background (job QUEUED -> DONE)
  cancel/      {job_id}                                   -> drop a preview
  list/        {kind?, status?, page?, page_size?}        -> history
  detail/      {job_id}                                   -> job + errors + sample + results
  result-file/ {job_id}                                   -> Excel of every row's result
kind: EMPLOYEES (perm employee.update; logins also need employee.create_user), LEAVE_BALANCES (settings.manage),
      EXPENSES (expense.manage, batch 66: max 1000 rows, undo/),
SALARY (salary.assign).
"""
import logging

from django.db import transaction
from django.http import HttpResponse
from rest_framework import status

from common.pagination import PaginationError, paginate
from common.permissions import OrgAPIView, has_perm
from common.services import get_user_organization

from . import services as svc
from .models import ImportJob
from common.links import public_base, public_url  # batch 64

logger = logging.getLogger(__name__)
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _start(job_id):
    from .tasks import run_import_task

    def go():
        try:
            run_import_task.delay(job_id)
        except Exception:
            logger.warning("Celery not reachable; running import %s inline", job_id)
            run_import_task(job_id)
    transaction.on_commit(go)


class ImportBase(OrgAPIView):
    def org(self, request):
        return get_user_organization(request)

    def allowed(self, request, organization, kind):
        codes = svc.PERMS.get(kind)
        if not codes:
            return self.fail("Validation failed.", {"kind": [" | ".join(svc.COLUMNS)]})
        if not any(has_perm(request, organization, c) for c in codes):
            return self.fail("You do not have permission for this import.", http_status=status.HTTP_403_FORBIDDEN)
        return None

    def job(self, request, organization):
        j = ImportJob.objects.select_related("created_by").filter(
            id=request.data.get("job_id") or 0, organization=organization).first()
        if j is None:
            return None, self.fail("Import not found.", http_status=status.HTTP_404_NOT_FOUND)
        return j, self.allowed(request, organization, j.kind)


class TemplateAPIView(ImportBase):
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        kind = str(request.data.get("kind") or "").upper()
        if (err := self.allowed(request, organization, kind)):
            return err
        resp = HttpResponse(svc.template_workbook(organization, kind), content_type=XLSX)
        resp["Content-Disposition"] = f'attachment; filename="import_{kind.lower()}_template.xlsx"'
        return resp


class PreviewAPIView(ImportBase):
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        kind = str(request.data.get("kind") or "").upper()
        if (err := self.allowed(request, organization, kind)):
            return err
        upload = request.FILES.get("file")
        if upload is None:
            return self.fail("Validation failed.", {"file": ["Upload the filled template."]})
        logins = kind == "EMPLOYEES" and bool(self.parse_bool(request.data.get("create_logins")))
        if logins and not has_perm(request, organization, "employee.create_user"):
            return self.fail("You do not have permission to create logins.", http_status=status.HTTP_403_FORBIDDEN)
        try:
            job = svc.preview(organization, kind, upload, request.user, {"create_logins": logins})
        except svc.ImportError_ as exc:
            return self.fail(str(exc), exc.errors, http_status=exc.http_status)
        msg = (f"{job.valid_rows} of {job.total_rows} rows are ready." +
               (f" {job.error_rows} have errors and will be skipped unless you fix and upload again."
                if job.error_rows else "") + " Nothing is saved until you confirm.")
        return self.ok(msg, svc.job_row(job, full=True), http_status=201)


class ConfirmAPIView(ImportBase):
    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        job, err = self.job(request, organization)
        if err:
            return err
        if job.status != "PREVIEW":
            return self.fail("This import was already confirmed or cancelled.")
        if job.valid_rows == 0:
            return self.fail("No row is ready to import. Fix the file and upload it again.")
        job.status, job.confirmed_by = "QUEUED", request.user
        job.options = {**(job.options or {}), "base_url": public_base(request)}
        job.save(update_fields=["status", "confirmed_by", "options"])
        _start(job.id)
        try:
            from app.audit.services import log_activity
            log_activity(request=request, action="CREATE", module="IMPORT", object_type="ImportJob", object_id=job.id,
                         description=f"{job.get_kind_display()} import confirmed ({job.valid_rows} rows).")
        except Exception:
            pass
        return self.ok("Import started. You will get a notification when it finishes.", svc.job_row(job))


class CancelAPIView(ImportBase):
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        job, err = self.job(request, organization)
        if err:
            return err
        if job.status != "PREVIEW":
            return self.fail("Only a preview can be cancelled.")
        job.status = "CANCELLED"
        job.save(update_fields=["status"])
        return self.ok("Cancelled.", svc.job_row(job))


class ListAPIView(ImportBase):
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        kinds = [k for k in svc.COLUMNS if any(has_perm(request, organization, c) for c in svc.PERMS[k])]
        if not kinds:
            return self.fail("You do not have permission for imports.", http_status=status.HTTP_403_FORBIDDEN)
        qs = ImportJob.objects.filter(organization=organization, kind__in=kinds).select_related("created_by") \
            .defer("rows", "results")
        for k in ("kind", "status"):
            if request.data.get(k):
                qs = qs.filter(**{k: str(request.data.get(k)).upper()})
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        if pagination is None:
            rows = rows[:100]
        body = self.ok("Imports fetched successfully.", [svc.job_row(j) for j in rows])
        if pagination:
            body.data["pagination"] = pagination
        return body


class DetailAPIView(ImportBase):
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        job, err = self.job(request, organization)
        if err:
            return err
        return self.ok("Import fetched successfully.", svc.job_row(job, full=True))


class ResultFileAPIView(ImportBase):
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        job, err = self.job(request, organization)
        if err:
            return err
        from common.exports import xlsx_response
        return xlsx_response(svc.result_report(job), organization)



class UndoAPIView(ImportBase):
    """Batch 66: {job_id} undo a finished company expense import (expenses nobody changed afterwards).
    Attendance imports have their own attendance/import/undo/."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        job, err = self.job(request, organization)
        if err:
            return err
        if job.kind != "EXPENSES":
            return self.fail("Undo here is for expense imports (attendance: attendance/import/undo/).")
        from app.expenses import importer
        try:
            out = importer.undo(job, request.user)
        except svc.ImportError_ as exc:
            return self.fail(str(exc))
        try:
            from app.audit.services import log_activity
            log_activity(request=request, action="DELETE", module="IMPORT", object_type="ImportJob", object_id=job.id,
                         description=f"Expense import #{job.id} undone: {out['undone']} removed, "
                                     f"{len(out['skipped'])} kept.")
        except Exception:
            pass
        return self.ok(f"{out['undone']} expense(s) removed, {len(out['skipped'])} kept (changed or with documents).",
                       {**svc.job_row(job), "undo": out})
