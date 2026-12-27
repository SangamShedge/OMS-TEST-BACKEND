"""
Storage management (batch 48) — rules. Views and tasks stay thin.

Every company shares one S3 bucket. Files are grouped by folder (key prefix) into categories.
  Deletable  (policy on/off + days, auto daily, or "clean now"):
    ATTENDANCE_SELFIES        punch selfies, older than N days, only when that day is not inside a payroll run
                              that is still DRAFT / GENERATED and has no pending attendance correction
    CHAT_FILES                project chat attachments (the message stays)
    VISITOR_PHOTOS            visitor photos
    HELPDESK_FILES            helpdesk ticket + comment attachments, N days after the ticket was closed
    SUPPORT_FILES             platform-support attachments, N days after the ticket was closed
    DB_BACKUPS                database backups: keep the last N (row + file deleted)
    REJECTED_APPLICANT_FILES  documents of REJECTED applicants (off by default)
    WORKLOG_FILES             worklog attachments (off by default)
    SOCIAL_MEDIA_FILES        media of PUBLISHED social posts (off by default)
  Never deleted (shown in usage only): employee files, expenses, payments, clients, tax proofs, project
    documents, announcements, profile photos / logos, anything else.

Deleting a file: the S3 object is removed and the record's file field is emptied (url becomes null; the
record itself stays). Database backups: the backup row goes too.
Orphan files: objects no record points to (replaced photos, files of deleted records). Found by the usage
scan; deleted only on request, only inside known folders, only when older than ORPHAN_MIN_AGE_DAYS.
"""
import logging
from datetime import timedelta

from django.apps import apps
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone

from .models import StorageCleanupLog, StoragePolicy, StorageUsageSnapshot

logger = logging.getLogger(__name__)

ORPHAN_MIN_AGE_DAYS = 7          # an unreferenced file must be this old before it can be deleted
ORPHAN_SCAN_MIN_AGE_HOURS = 24   # newer unreferenced files are not even counted (upload in progress)
CHUNK = 500
MIN_DAYS = 7


class StorageError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


# key, label, prefixes, deletable, default on, default days, rule shown to the super admin
CATEGORIES = [
    ("ATTENDANCE_SELFIES", "Punch selfies", ("attendance/selfies/",), True, True, 60,
     "Older than N days (by work date). Kept while that month's payroll is not finalised or a correction "
     "is pending."),
    ("CHAT_FILES", "Project chat attachments", ("projects/chat/attachments/",), True, True, 180,
     "Older than N days. The message text stays."),
    ("VISITOR_PHOTOS", "Visitor photos", ("visitors/photos/",), True, True, 90,
     "Visits older than N days."),
    ("HELPDESK_FILES", "Helpdesk attachments", ("helpdesk/attachments/",), True, True, 180,
     "N days after the ticket was closed."),
    ("SUPPORT_FILES", "Platform support attachments", ("platform_support/",), True, True, 180,
     "N days after the ticket was closed."),
    ("DB_BACKUPS", "Database backups", ("database_backups/",), True, True, None,
     "Keep the last N automatic backups; manual backups are kept for the days set in backup settings (30)."),
    ("REJECTED_APPLICANT_FILES", "Rejected applicants' documents", ("recruitment/documents/",), True, False, 180,
     "Applicants rejected more than N days ago (last update)."),
    ("WORKLOG_FILES", "Worklog attachments", ("worklog/",), True, False, 365,
     "Older than N days."),
    ("SOCIAL_MEDIA_FILES", "Social media files", ("social_media/",), True, False, 90,
     "Published posts, N days after the last update."),
    ("DATA_EXPORTS", "Company data exports", ("exports/",), True, False, 7,
     "Exports finished more than N days ago (they also expire on their own)."),         # batch 59
    # never deleted
    ("EMPLOYEE_FILES", "Employee documents, photos, letters", ("employees/",), False, False, None, ""),
    ("EXPENSE_FILES", "Expense and reimbursement bills", ("expenses/",), False, False, None, ""),
    ("PAYMENT_FILES", "Payment documents", ("projects/payments/",), False, False, None, ""),
    ("PROJECT_DOCUMENTS", "Project documents", ("projects/documents/",), False, False, None, ""),
    ("CLIENT_FILES", "Client documents", ("clients/",), False, False, None, ""),
    ("TAX_PROOFS", "Tax proofs", ("tax/",), False, False, None, ""),
    ("ANNOUNCEMENT_FILES", "Announcement attachments", ("announcements/",), False, False, None, ""),
    ("PROFILE_AND_LOGOS", "User photos and company logos", ("users/", "organizations/"), False, False, None, ""),
]
DB_BACKUP_DEFAULT_KEEP = 7
LARGEST_PER_COMPANY = 20          # batch 54: largest files kept per company in a scan
OTHER = ("OTHER", "Other files")

SPEC = {c[0]: {"category": c[0], "label": c[1], "prefixes": c[2], "deletable": c[3], "default_enabled": c[4],
               "default_days": c[5], "rule": c[6]} for c in CATEGORIES}
DELETABLE = [c[0] for c in CATEGORIES if c[3]]
_PREFIXES = sorted(((p, c[0]) for c in CATEGORIES for p in c[2]), key=lambda x: -len(x[0]))


def category_for_key(key):
    for prefix, cat in _PREFIXES:
        if key.startswith(prefix):
            return cat
    return OTHER[0]


def label_for(cat):
    return SPEC[cat]["label"] if cat in SPEC else OTHER[1]


# ---------------------------------------------------------------- storage access (mocked in tests)
def _storage():
    from django.core.files.storage import default_storage
    return default_storage


def list_objects(prefix=""):
    """Yield (key, size, last_modified aware) for every object under prefix."""
    st = _storage()
    bucket = getattr(st, "bucket", None)
    if bucket is not None:
        for o in bucket.objects.filter(Prefix=prefix):
            yield o.key, int(o.size or 0), o.last_modified
        return
    import os
    from datetime import datetime, timezone as dt_tz
    root = getattr(st, "location", None)
    if not root or not os.path.isdir(root):
        return
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            full = os.path.join(dirpath, f)
            key = os.path.relpath(full, root).replace("\\", "/")
            if key.startswith(prefix):
                stat = os.stat(full)
                yield key, stat.st_size, datetime.fromtimestamp(stat.st_mtime, tz=dt_tz.utc)


def delete_keys(keys):
    """Delete objects. Returns (deleted keys set, failed count)."""
    keys = [k for k in keys if k]
    if not keys:
        return set(), 0
    st = _storage()
    bucket = getattr(st, "bucket", None)
    deleted, failed = set(), 0
    if bucket is not None:
        for i in range(0, len(keys), 1000):
            part = keys[i:i + 1000]
            try:
                res = bucket.delete_objects(Delete={"Objects": [{"Key": k} for k in part], "Quiet": False})
                deleted.update(d["Key"] for d in res.get("Deleted", []))
                failed += len(res.get("Errors", []))
            except Exception:
                logger.exception("S3 batch delete failed")
                failed += len(part)
        return deleted, failed
    for k in keys:
        try:
            st.delete(k)
            deleted.add(k)
        except Exception:
            failed += 1
    return deleted, failed


def _key(value):
    from common.s3_utils import normalize_s3_path
    try:
        return normalize_s3_path(value)
    except ValueError:
        return None


# ---------------------------------------------------------------- policies
CATEGORY_MODULE = {"SOCIAL_MEDIA_FILES": "social_media"}     # batch 65: hidden while the module is off


def hidden_categories():
    try:
        from app.subscriptions.services import disabled_modules
        off = set(disabled_modules())
    except Exception:
        return set()
    return {c for c, m in CATEGORY_MODULE.items() if m in off}


def get_policies():
    have = {p.category: p for p in StoragePolicy.objects.all()}
    out = []
    hide = hidden_categories()
    for cat in DELETABLE:
        if cat in hide:
            continue
        p = have.get(cat)
        if p is None:
            s = SPEC[cat]
            p = StoragePolicy.objects.create(
                category=cat, enabled=s["default_enabled"], retention_days=s["default_days"] or 0,
                keep_last=DB_BACKUP_DEFAULT_KEEP if cat == "DB_BACKUPS" else None)
        out.append(p)
    return out


def policy_row(p):
    s = SPEC[p.category]
    return {"category": p.category, "label": s["label"], "rule": s["rule"], "enabled": p.enabled,
            "unit": "backups" if p.category == "DB_BACKUPS" else "days",
            "retention_days": None if p.category == "DB_BACKUPS" else p.retention_days,
            "keep_last": p.keep_last if p.category == "DB_BACKUPS" else None,
            "default_enabled": s["default_enabled"],
            "default_value": DB_BACKUP_DEFAULT_KEEP if p.category == "DB_BACKUPS" else s["default_days"],
            "last_run_at": p.last_run_at, "last_run_files": p.last_run_files, "updated_at": p.updated_at}


def save_policies(rows, user):
    if not isinstance(rows, list) or not rows:
        raise StorageError("Validation failed.", {"policies": ['[{"category", "enabled", "retention_days" | '
                                                               '"keep_last"}]']})
    policies = {p.category: p for p in get_policies()}
    errors = {}
    for r in rows:
        cat = (r or {}).get("category") if isinstance(r, dict) else None
        if cat not in policies:
            errors[str(cat)] = ["Unknown or protected category."]
            continue
        p = policies[cat]
        if "enabled" in r:
            p.enabled = str(r["enabled"]).lower() in ("1", "true", "yes")
        try:
            if cat == "DB_BACKUPS" and r.get("keep_last") not in (None, ""):
                n = int(r["keep_last"])
                if not 1 <= n <= 100:
                    raise ValueError
                p.keep_last = n
            elif cat != "DB_BACKUPS" and r.get("retention_days") not in (None, ""):
                n = int(r["retention_days"])
                if not MIN_DAYS <= n <= 3650:
                    raise ValueError
                p.retention_days = n
        except (TypeError, ValueError):
            errors[cat] = ["keep_last 1-100." if cat == "DB_BACKUPS" else f"retention_days {MIN_DAYS}-3650."]
            continue
        p.updated_by = user
    if errors:
        raise StorageError("Validation failed.", errors)
    for p in policies.values():
        p.save()
    return [policy_row(p) for p in get_policies()]


# ---------------------------------------------------------------- which files a cleanup touches
def _model(label):
    try:
        return apps.get_model(label)
    except LookupError:
        return None


def _file_targets(qs, field, org_path, kind="clear"):
    """[(model, pk, field, key, org_id, kind)] — empty / null files left out."""
    qs = qs.exclude(**{f"{field}__isnull": True}).exclude(**{field: ""})
    out = []
    for pk, value, org in qs.values_list("pk", field, org_path if org_path else "pk"):
        k = _key(value)
        if k:
            out.append((qs.model, pk, field, k, org if org_path else None, kind))
    return out


def targets(category, older_than_days=None, organization_id=None, keep_last=None, now=None):
    """Files a cleanup of this category would delete, with the same safety rules as the auto run."""
    if category not in DELETABLE:
        raise StorageError("This category is protected and is never deleted.", {"category": [category]})
    now = now or timezone.now()
    today = timezone.localdate(now)
    days = older_than_days
    cutoff = now - timedelta(days=days or 0)
    cutoff_date = today - timedelta(days=days or 0)
    org = organization_id

    def by_org(qs, path):
        return qs.filter(**{path: org}) if org else qs

    if category == "ATTENDANCE_SELFIES":
        Punch = _model("attendance.AttendancePunch")
        qs = by_org(Punch.objects.filter(attendance__work_date__lt=cutoff_date), "attendance__organization_id")
        qs = qs.exclude(attendance__corrections__status="PENDING")
        Run = _model("payroll.PayrollRun")
        if Run is not None:
            hold = Q()
            open_runs = Run.objects.exclude(status="FINALIZED").filter(period_start__lt=cutoff_date)
            if org:
                open_runs = open_runs.filter(organization_id=org)
            for o, s, e in open_runs.values_list("organization_id", "period_start", "period_end"):
                hold |= Q(attendance__organization_id=o, attendance__work_date__gte=s, attendance__work_date__lte=e)
            if hold:
                qs = qs.exclude(hold)
        return _file_targets(qs.distinct(), "selfie", "attendance__organization_id")
    if category == "CHAT_FILES":
        M = _model("communications.ProjectMessageAttachment")
        return _file_targets(by_org(M.objects.filter(created_at__lt=cutoff), "message__organization_id"), "file",
                             "message__organization_id")
    if category == "VISITOR_PHOTOS":
        M = _model("visitors.Visit")
        return _file_targets(by_org(M.objects.filter(created_at__lt=cutoff), "organization_id"), "photo",
                             "organization_id")
    if category == "HELPDESK_FILES":
        T, C = _model("helpdesk.Ticket"), _model("helpdesk.TicketComment")
        a = _file_targets(by_org(T.objects.filter(status="CLOSED", closed_at__lt=cutoff), "organization_id"),
                          "attachment", "organization_id")
        b = _file_targets(by_org(C.objects.filter(ticket__status="CLOSED", ticket__closed_at__lt=cutoff),
                                 "ticket__organization_id"), "attachment", "ticket__organization_id")
        return a + b
    if category == "SUPPORT_FILES":
        M = _model("platform_support.PlatformTicketAttachment")
        if M is None:
            return []
        return _file_targets(by_org(M.objects.filter(ticket__status="CLOSED", ticket__closed_at__lt=cutoff),
                                    "ticket__organization_id"), "file_key", "ticket__organization_id")
    if category == "DB_BACKUPS":
        if org:
            return []
        M = _model("accounts.DatabaseBackup")
        keep = keep_last if keep_last is not None else DB_BACKUP_DEFAULT_KEEP
        # Batch 60: keep the last N AUTOMATIC backups; manual ones are kept BackupSettings.keep_manual_days days
        # (so manual backups never push out the daily ones).
        old_ids = list(M.objects.filter(kind="AUTO").order_by("-created_at", "-id").values_list("id", flat=True)[keep:])
        try:
            from app.accounts.models import BackupSettings
            manual_days = BackupSettings.get().keep_manual_days or 30
        except Exception:                                      # noqa: BLE001 - before the migration
            manual_days = 30
        old_ids += list(M.objects.filter(kind="MANUAL", created_at__lt=now - timedelta(days=manual_days))
                        .values_list("id", flat=True))
        return _file_targets(M.objects.filter(id__in=old_ids), "file", None, kind="delete_row")
    if category == "REJECTED_APPLICANT_FILES":
        M = _model("recruitment.ApplicantDocument")
        return _file_targets(by_org(M.objects.filter(applicant__status="REJECTED", applicant__updated_at__lt=cutoff),
                                    "applicant__organization_id"), "file", "applicant__organization_id")
    if category == "WORKLOG_FILES":
        M = _model("worklog.WorkEntryAttachment")
        if M is None:
            return []
        return _file_targets(by_org(M.objects.filter(created_at__lt=cutoff), "entry__organization_id"), "file",
                             "entry__organization_id")
    if category == "DATA_EXPORTS":                       # batch 59
        M = _model("subscriptions.DataExport")
        if M is None:
            return []
        return _file_targets(by_org(M.objects.filter(status__in=("DONE", "EXPIRED"), finished_at__lt=cutoff),
                                    "organization_id"), "file_key", "organization_id")
    if category == "SOCIAL_MEDIA_FILES":
        if org:
            return []
        M = _model("social_media.SocialPostMedia")
        return _file_targets(M.objects.filter(post__status="PUBLISHED", post__updated_at__lt=cutoff), "file", None)
    return []


def _avg_size(category):
    snap = StorageUsageSnapshot.objects.filter(status="DONE").first()
    for c in (snap.by_category if snap else []):
        if c.get("category") == category and c.get("files"):
            return int(c["bytes"] / c["files"])
    return None


def check_args(category, older_than_days, keep_last, organization_id, policy=None):
    """Validated (days, keep_last, organization_id)."""
    errors = {}
    if category not in SPEC:
        raise StorageError("Validation failed.", {"category": ["Unknown category."]})
    if category not in DELETABLE:
        raise StorageError("This category is protected and is never deleted.", {"category": [category]})
    if policy is None and category in hidden_categories():                     # batch 65
        raise StorageError("This category's module is switched off for the platform.", {"category": [category]})
    policy = policy or next(p for p in get_policies() if p.category == category)
    days = keep = None
    try:
        if category == "DB_BACKUPS":
            keep = int(keep_last) if keep_last not in (None, "") else (policy.keep_last or DB_BACKUP_DEFAULT_KEEP)
            if not 1 <= keep <= 100:
                raise ValueError
        else:
            days = int(older_than_days) if older_than_days not in (None, "") else policy.retention_days
            if not MIN_DAYS <= days <= 3650:
                raise ValueError
    except (TypeError, ValueError):
        errors["keep_last" if category == "DB_BACKUPS" else "older_than_days"] = [
            "1-100." if category == "DB_BACKUPS" else f"{MIN_DAYS}-3650."]
    org = None
    if organization_id not in (None, ""):
        from app.accounts.models import Organization
        org = Organization.objects.filter(id=organization_id).values_list("id", flat=True).first()
        if org is None:
            errors["organization_id"] = ["Company not found."]
    if errors:
        raise StorageError("Validation failed.", errors)
    return days, keep, org


def preview(category, older_than_days=None, organization_id=None, keep_last=None):
    days, keep, org = check_args(category, older_than_days, keep_last, organization_id)
    t = targets(category, days, org, keep)
    avg = _avg_size(category)
    by_org = {}
    for _m, _pk, _f, _k, o, _kind in t:
        by_org[o] = by_org.get(o, 0) + 1
    return {"category": category, "label": SPEC[category]["label"], "rule": SPEC[category]["rule"],
            "older_than_days": days, "keep_last": keep, "organization_id": org, "files": len(t),
            "estimated_bytes": (avg * len(t)) if avg is not None else None,
            "by_organization": _org_names([{"organization_id": o, "files": n} for o, n in by_org.items()]),
            "sample": [k for *_x, k, _o, _kind in t[:10]]}


def _org_names(rows):
    from app.accounts.models import Organization
    ids = [r["organization_id"] for r in rows if r.get("organization_id")]
    names = dict(Organization.objects.filter(id__in=ids).values_list("id", "organization_name"))
    for r in rows:
        r["name"] = names.get(r.get("organization_id")) or ("Platform / no company" if not r.get("organization_id")
                                                            else "(deleted company)")
    return sorted(rows, key=lambda r: -(r.get("bytes") or r.get("files") or 0))


# ---------------------------------------------------------------- deleting
def _sizes(category):
    sizes = {}
    try:
        for prefix in SPEC[category]["prefixes"]:
            for k, size, _lm in list_objects(prefix):
                sizes[k] = size
        return sizes, True
    except Exception:
        logger.exception("Listing %s failed", category)
        return {}, False


def _apply(targets_list, sizes):
    """Delete objects, then empty the fields / delete the rows. Returns (files, bytes, failed)."""
    files = size = failed = 0
    for i in range(0, len(targets_list), CHUNK):
        part = targets_list[i:i + CHUNK]
        deleted, bad = delete_keys(list({t[3] for t in part}))
        failed += bad
        clear, drop = {}, {}
        for model, pk, field, key, _org, kind in part:
            if key not in deleted:
                continue
            files += 1
            size += sizes.get(key, 0)
            if kind == "delete_row":
                drop.setdefault(model, []).append(pk)
            else:
                clear.setdefault((model, field), []).append(pk)
        with transaction.atomic():
            for (model, field), pks in clear.items():
                model.objects.filter(pk__in=pks).update(**{field: ""})
            for model, pks in drop.items():
                model.objects.filter(pk__in=pks).delete()
    return files, size, failed


def start_log(run_type, user=None, category="", organization_id=None, days=None, details=None):
    return StorageCleanupLog.objects.create(run_type=run_type, category=category, organization_id=organization_id,
                                            older_than_days=days, started_by=user, details=details or {})


def run_cleanup(log, keep_last=None):
    """Run a category cleanup for an existing RUNNING log (auto or manual)."""
    try:
        t = targets(log.category, log.older_than_days, log.organization_id, keep_last)
        sizes, listed = _sizes(log.category) if t else ({}, True)
        files, size, failed = _apply(t, sizes)
        if not listed and files:
            avg = _avg_size(log.category)
            size = (avg or 0) * files
            log.details = {**log.details, "bytes_estimated": True}
        log.files_deleted, log.bytes_freed, log.files_failed, log.status = files, size, failed, "DONE"
    except Exception as exc:
        logger.exception("Storage cleanup %s failed", log.id)
        log.status, log.error = "FAILED", str(exc)[:1000]
    log.finished_at = timezone.now()
    log.save()
    return log


def auto_cleanup(now=None):
    """Daily: every policy that is on. One log per category."""
    out = []
    for p in get_policies():
        if not p.enabled:
            continue
        log = start_log("AUTO", category=p.category,
                        days=None if p.category == "DB_BACKUPS" else p.retention_days,
                        details={"keep_last": p.keep_last} if p.category == "DB_BACKUPS" else {})
        run_cleanup(log, keep_last=p.keep_last if p.category == "DB_BACKUPS" else None)
        p.last_run_at, p.last_run_files = timezone.now(), log.files_deleted
        p.save(update_fields=["last_run_at", "last_run_files"])
        out.append(log)
    return out


# ---------------------------------------------------------------- usage + orphans
def _org_path(model):
    from app.accounts.models import Organization
    if model is Organization:
        return "pk"
    fields = {f.name: f for f in model._meta.concrete_fields}
    f = fields.get("organization")
    if f is not None and f.is_relation and f.related_model is Organization:
        return "organization_id"
    for f in model._meta.concrete_fields:
        if f.is_relation and f.many_to_one and f.related_model is not None:
            rel = {x.name: x for x in f.related_model._meta.concrete_fields}.get("organization")
            if rel is not None and rel.is_relation and rel.related_model is Organization:
                return f"{f.name}__organization_id"
    return None


EXTRA_KEY_FIELDS = [("platform_support.PlatformTicketAttachment", "file_key"),
                    ("subscriptions.DataExport", "file_key")]                  # batch 59


def reference_index(detail=False):
    """{object key: organization_id or None} for every file a record points to.
    detail=True (batch 54): {key: (organization_id or None, "app.Model", pk)}."""
    refs = {}
    sources = []
    for model in apps.get_models():
        for f in model._meta.concrete_fields:
            if isinstance(f, models.FileField):
                sources.append((model, f.name))
    for label, field in EXTRA_KEY_FIELDS:
        m = _model(label)
        if m is not None:
            sources.append((m, field))
    for model, field in sources:
        path = _org_path(model)
        qs = model.objects.exclude(**{f"{field}__isnull": True}).exclude(**{field: ""})
        try:
            if detail:
                label = model._meta.label
                for value, org, pk in qs.values_list(field, path or "pk", "pk").iterator(chunk_size=2000):
                    k = _key(value)
                    if k:
                        refs[k] = (org if path else None, label, pk)
                continue
            for value, org in qs.values_list(field, path or "pk").iterator(chunk_size=2000):
                k = _key(value)
                if k:
                    refs[k] = org if path else None
        except Exception:
            logger.exception("Reference scan failed for %s.%s", model.__name__, field)
    return refs


def _folder(key):
    parts = key.split("/")
    return "/".join(parts[:2]) + "/" if len(parts) > 2 else (parts[0] + "/" if len(parts) > 1 else "(root)")


def _orphan_ok(key, last_modified, now, min_age):
    if last_modified is None or now - last_modified < min_age:
        return False
    cat = category_for_key(key)
    return cat not in (OTHER[0], "DB_BACKUPS")


def take_snapshot(snap):
    """Scan the whole bucket into an existing RUNNING snapshot."""
    now = timezone.now()
    try:
        import heapq
        refs = reference_index(detail=True)
        cats, orgs, folders = {}, {}, {}
        org_cats, org_top = {}, {}      # batch 54: per company by type + largest files
        total_b = total_f = orphan_f = orphan_b = 0
        sample = []
        min_age = timedelta(hours=ORPHAN_SCAN_MIN_AGE_HOURS)
        for key, size, lm in list_objects(""):
            total_b += size
            total_f += 1
            cat = category_for_key(key)
            c = cats.setdefault(cat, [0, 0])
            c[0] += size
            c[1] += 1
            if key in refs:
                org_id, label, pk = refs[key]
                o = orgs.setdefault(org_id, [0, 0])
                o[0] += size
                o[1] += 1
                oc = org_cats.setdefault(org_id, {}).setdefault(cat, [0, 0])
                oc[0] += size
                oc[1] += 1
                top = org_top.setdefault(org_id, [])
                item = (size, key, cat, label, pk, lm.isoformat() if lm else None)
                if len(top) < LARGEST_PER_COMPANY:
                    heapq.heappush(top, item)
                elif size > top[0][0]:
                    heapq.heapreplace(top, item)
            elif _orphan_ok(key, lm, now, min_age):
                orphan_f += 1
                orphan_b += size
                fo = folders.setdefault(_folder(key), [0, 0])
                fo[0] += size
                fo[1] += 1
                if len(sample) < 50:
                    sample.append(key)
            else:
                o = orgs.setdefault("UNLINKED", [0, 0])
                o[0] += size
                o[1] += 1
        order = [c[0] for c in CATEGORIES] + [OTHER[0]]
        snap.by_category = [{"category": c, "label": label_for(c), "deletable": c in DELETABLE,
                             "bytes": cats.get(c, [0, 0])[0], "files": cats.get(c, [0, 0])[1]}
                            for c in order if c in cats or c in SPEC]
        unlinked = orgs.pop("UNLINKED", None)
        rows = _org_names([{"organization_id": o, "bytes": v[0], "files": v[1]} for o, v in orgs.items()])
        for r in rows:
            oid = r.get("organization_id")
            r["categories"] = [{"category": c, "label": label_for(c), "bytes": v[0], "files": v[1]}
                               for c, v in sorted(org_cats.get(oid, {}).items(), key=lambda x: -x[1][0])]
            r["largest"] = [{"key": k, "name": k.rsplit("/", 1)[-1], "bytes": sz, "category": c,
                             "label": label_for(c), "record_type": lab.split(".")[-1], "record_id": pk,
                             "last_modified": when}
                            for sz, k, c, lab, pk, when in sorted(org_top.get(oid, []), reverse=True)]
        if unlinked:
            rows.append({"organization_id": None, "name": "Not linked to a record (new or orphan)",
                         "bytes": unlinked[0], "files": unlinked[1], "unlinked": True})
        snap.by_organization = rows
        snap.total_bytes, snap.total_files = total_b, total_f
        snap.orphan_files, snap.orphan_bytes, snap.orphan_sample = orphan_f, orphan_b, sample
        snap.orphan_by_folder = sorted(({"folder": k, "bytes": v[0], "files": v[1]} for k, v in folders.items()),
                                       key=lambda r: -r["bytes"])[:30]
        snap.status = "DONE"
    except Exception as exc:
        logger.exception("Storage snapshot %s failed", snap.id)
        snap.status, snap.error = "FAILED", str(exc)[:1000]
    snap.finished_at = timezone.now()
    snap.save()
    return snap


def delete_orphans(log):
    """Re-scan and delete unreferenced files in known folders older than ORPHAN_MIN_AGE_DAYS."""
    now = timezone.now()
    try:
        refs = reference_index()
        keys, sizes = [], {}
        min_age = timedelta(days=ORPHAN_MIN_AGE_DAYS)
        for key, size, lm in list_objects(""):
            if key not in refs and _orphan_ok(key, lm, now, min_age):
                keys.append(key)
                sizes[key] = size
        files = size = failed = 0
        for i in range(0, len(keys), 1000):
            deleted, bad = delete_keys(keys[i:i + 1000])
            failed += bad
            files += len(deleted)
            size += sum(sizes.get(k, 0) for k in deleted)
        log.files_deleted, log.bytes_freed, log.files_failed, log.status = files, size, failed, "DONE"
    except Exception as exc:
        logger.exception("Orphan delete %s failed", log.id)
        log.status, log.error = "FAILED", str(exc)[:1000]
    log.finished_at = timezone.now()
    log.save()
    return log


def running_snapshot(within_minutes=60):
    since = timezone.now() - timedelta(minutes=within_minutes)
    return StorageUsageSnapshot.objects.filter(status="RUNNING", started_at__gte=since).first()


def running_job(category=None, run_type=None, within_minutes=120):
    since = timezone.now() - timedelta(minutes=within_minutes)
    qs = StorageCleanupLog.objects.filter(status="RUNNING", started_at__gte=since)
    if category:
        qs = qs.filter(category=category)
    if run_type:
        qs = qs.filter(run_type=run_type)
    return qs.first()
