"""
Storage management (batch 48). Super admin only. All POST, envelope {status, message, data, errors?}.

  #SU  su/usage/            latest scan (totals, per category, per company, orphans) + history
       su/usage/refresh/    start a new scan in the background
       su/policies/         {} = get; {policies: [...]} = save
       su/cleanup/preview/  {category, older_than_days? | keep_last?, organization_id?} -> files, estimated bytes
       su/cleanup/run/      same + confirm: true -> background delete, returns the log row
       su/orphans/          orphan files found by the last scan
       su/orphans/delete/   {confirm: true} -> background delete of orphans older than 7 days
       su/logs/             cleanup history (filters, optional page / page_size)
"""
import logging

from django.db import transaction
from rest_framework import status

from app.audit.services import log_activity
from common.pagination import PaginationError, paginate
from common.permissions import OrgAPIView

from . import services as svc
from .models import StorageCleanupLog, StorageUsageSnapshot

logger = logging.getLogger(__name__)


def human(n):
    if n is None:
        return None
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def _name(u):
    return (u.get_full_name() or u.username) if u else None


def snapshot_row(s, full=True):
    if s is None:
        return None
    row = {"id": s.id, "status": s.status, "total_bytes": s.total_bytes, "total_size": human(s.total_bytes),
           "total_files": s.total_files, "orphan_files": s.orphan_files, "orphan_bytes": s.orphan_bytes,
           "orphan_size": human(s.orphan_bytes), "started_at": s.started_at, "finished_at": s.finished_at,
           "requested_by_name": _name(s.requested_by), "error": s.error or None}
    if full:
        row["by_category"] = [{**c, "size": human(c.get("bytes"))} for c in s.by_category]
        row["by_organization"] = [{**o, "size": human(o.get("bytes"))} for o in s.by_organization]
    return row


def log_row(l):
    return {"id": l.id, "run_type": l.run_type, "run_type_label": l.get_run_type_display(), "category": l.category,
            "category_label": svc.label_for(l.category) if l.category else None,
            "organization": ({"id": l.organization_id, "name": l.organization.organization_name}
                             if l.organization_id else None),
            "older_than_days": l.older_than_days, "keep_last": (l.details or {}).get("keep_last"),
            "status": l.status, "files_deleted": l.files_deleted, "bytes_freed": l.bytes_freed,
            "size_freed": human(l.bytes_freed), "bytes_estimated": bool((l.details or {}).get("bytes_estimated")),
            "files_failed": l.files_failed, "error": l.error or None,
            "started_by_name": _name(l.started_by) or ("System (daily)" if l.run_type == "AUTO" else None),
            "started_at": l.started_at, "finished_at": l.finished_at}


def _start(fn, *args):
    """Queue a background job after commit; run inline when the worker cannot be reached."""
    def go():
        try:
            fn.delay(*args)
        except Exception:
            logger.warning("Celery not reachable; running %s inline", fn.name)
            fn(*args)
    transaction.on_commit(go)


class StorageBase(OrgAPIView):

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self._denied = not (request.user and request.user.is_authenticated and request.user.is_superuser)

    def guard(self):
        if self._denied:
            return self.fail("Only the super admin can manage storage.", http_status=status.HTTP_403_FORBIDDEN)
        return None

    def error(self, exc):
        return self.fail(str(exc), exc.errors, http_status=exc.http_status)

    def audit(self, request, action, description, object_type="Storage", object_id=None):
        try:
            log_activity(request=request, action=action, module="STORAGE", object_type=object_type,
                         object_id=object_id, description=description)
        except Exception:
            pass


class SuUsageAPIView(StorageBase):
    """#SU latest finished scan + a running one + history (last 12 scans)."""

    def post(self, request):
        if (err := self.guard()):
            return err
        latest = StorageUsageSnapshot.objects.filter(status="DONE").select_related("requested_by").first()
        running = svc.running_snapshot()
        history = StorageUsageSnapshot.objects.filter(status="DONE")[:12]
        return self.ok("Storage usage fetched successfully.", {
            "latest": snapshot_row(latest),
            "running": snapshot_row(running, full=False),
            "history": [{"id": s.id, "finished_at": s.finished_at, "total_bytes": s.total_bytes,
                         "total_size": human(s.total_bytes), "total_files": s.total_files} for s in history],
        })


class SuUsageRefreshAPIView(StorageBase):
    """#SU start a scan of the whole bucket (background)."""

    @transaction.atomic
    def post(self, request):
        if (err := self.guard()):
            return err
        running = svc.running_snapshot()
        if running:
            return self.fail(f"A scan is already running (started {running.started_at:%d %b %H:%M}).")
        from .tasks import storage_usage_task
        snap = StorageUsageSnapshot.objects.create(requested_by=request.user)
        _start(storage_usage_task, snap.id)
        self.audit(request, "CREATE", "Storage usage scan started.", "StorageUsageSnapshot", snap.id)
        return self.ok("Scan started. Refresh the usage page in a few minutes.", snapshot_row(snap, full=False))


class SuPoliciesAPIView(StorageBase):
    """#SU {} = get. {policies: [{category, enabled, retention_days | keep_last}]} = save."""

    def post(self, request):
        if (err := self.guard()):
            return err
        if "policies" in request.data:
            try:
                with transaction.atomic():
                    rows = svc.save_policies(request.data.get("policies"), request.user)
            except svc.StorageError as exc:
                return self.error(exc)
            self.audit(request, "UPDATE", "Storage policies saved.")
            return self.ok("Storage policies saved.", rows)
        return self.ok("Storage policies fetched successfully.", [svc.policy_row(p) for p in svc.get_policies()])


class SuCleanupPreviewAPIView(StorageBase):
    """#SU what "Clean now" would delete. Nothing is deleted."""

    def post(self, request):
        if (err := self.guard()):
            return err
        d = request.data
        try:
            data = svc.preview(d.get("category"), d.get("older_than_days"), d.get("organization_id"),
                               d.get("keep_last"))
        except svc.StorageError as exc:
            return self.error(exc)
        data["estimated_size"] = human(data["estimated_bytes"])
        return self.ok("Preview ready. Nothing was deleted.", data)


class SuCleanupRunAPIView(StorageBase):
    """#SU {category, older_than_days? | keep_last?, organization_id?, confirm: true} -> background delete."""

    @transaction.atomic
    def post(self, request):
        if (err := self.guard()):
            return err
        d = request.data
        if not self.parse_bool(d.get("confirm")):
            return self.fail("Validation failed.", {"confirm": ["Send confirm: true after checking the preview."]})
        try:
            days, keep, org = svc.check_args(d.get("category"), d.get("older_than_days"), d.get("keep_last"),
                                             d.get("organization_id"))
        except svc.StorageError as exc:
            return self.error(exc)
        cat = d.get("category")
        if svc.running_job(category=cat):
            return self.fail("A cleanup of this category is already running.")
        from .tasks import storage_job_task
        log = svc.start_log("MANUAL", request.user, cat, org, days, {"keep_last": keep} if keep else {})
        _start(storage_job_task, log.id, keep)
        self.audit(request, "DELETE", f"Storage clean now: {cat}"
                   + (f", older than {days} days" if days else f", keep last {keep}")
                   + (f", company {org}" if org else ""), "StorageCleanupLog", log.id)
        return self.ok("Cleanup started. Its result appears in the log.", log_row(log))


class SuOrphansAPIView(StorageBase):
    """#SU orphan files found by the last scan."""

    def post(self, request):
        if (err := self.guard()):
            return err
        s = StorageUsageSnapshot.objects.filter(status="DONE").first()
        return self.ok("Orphan files fetched successfully.", {
            "scanned_at": s.finished_at if s else None,
            "files": s.orphan_files if s else 0, "bytes": s.orphan_bytes if s else 0,
            "size": human(s.orphan_bytes if s else 0),
            "by_folder": [{**f, "size": human(f.get("bytes"))} for f in (s.orphan_by_folder if s else [])],
            "sample": s.orphan_sample if s else [],
            "min_age_days": svc.ORPHAN_MIN_AGE_DAYS,
            "note": f"Delete re-checks every file and removes only files no record uses, older than "
                    f"{svc.ORPHAN_MIN_AGE_DAYS} days, inside known folders. Database backups are never touched.",
            "running": log_row(r) if (r := svc.running_job(run_type="ORPHAN")) else None,
        })


class SuOrphansDeleteAPIView(StorageBase):
    """#SU {confirm: true} -> background delete of orphan files."""

    @transaction.atomic
    def post(self, request):
        if (err := self.guard()):
            return err
        if not self.parse_bool(request.data.get("confirm")):
            return self.fail("Validation failed.", {"confirm": ["Send confirm: true after checking the orphan list."]})
        if svc.running_job(run_type="ORPHAN"):
            return self.fail("An orphan cleanup is already running.")
        from .tasks import storage_job_task
        log = svc.start_log("ORPHAN", request.user, details={"min_age_days": svc.ORPHAN_MIN_AGE_DAYS})
        _start(storage_job_task, log.id)
        self.audit(request, "DELETE", "Storage orphan cleanup started.", "StorageCleanupLog", log.id)
        return self.ok("Orphan cleanup started. Its result appears in the log.", log_row(log))


class SuLogsAPIView(StorageBase):
    """#SU {run_type?, category?, status?, organization_id?, page?, page_size?}"""

    def post(self, request):
        if (err := self.guard()):
            return err
        d = request.data
        qs = StorageCleanupLog.objects.select_related("organization", "started_by")
        for key in ("run_type", "category", "status", "organization_id"):
            if d.get(key) not in (None, ""):
                qs = qs.filter(**{key: d.get(key)})
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        if pagination is None:
            rows = rows[:200]
        body = self.ok("Storage cleanup log fetched successfully.", [log_row(l) for l in rows])
        if pagination:
            body.data["pagination"] = pagination
        return body
