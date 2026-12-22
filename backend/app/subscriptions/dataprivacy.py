"""
Batch 56 (DPDP Act): download all company data, and delete a closed company's data after the retention period.

Export: a ZIP with one JSON file per table (rows of this company), the company's logins (no passwords), a list of
its files (keys), and a README. Secrets (keys, tokens, passwords, encrypted values) are left out. Kept for
export_expiry_days, then the file is removed.

Deletion (super admin, after the retention period of a CLOSED company, typed confirmation):
  deleted: every table row of the company (employees, attendance, payroll, documents ...), its stored files,
           memberships; logins that belong to no other company are anonymised and switched off;
           the company record is anonymised (name "Deleted company <id>", contacts cleared).
  kept (law / accounting): invoices, payments, billing details snapshot inside invoices, subscription history,
           the company status log and the audit log, the deletion record itself.
"""
import io
import json
import logging
import zipfile
from datetime import timedelta

from django.apps import apps
from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, models, transaction
from django.db.models.deletion import ProtectedError, RestrictedError
from django.utils import timezone

from .models import DataExport, OrganizationPurge, PlatformSubscriptionSettings
from .services import SubscriptionError, event

logger = logging.getLogger(__name__)
SECRET_WORDS = ("secret", "password", "token", "api_key", "apikey", "encrypted", "private_key", "otp", "signature")
KEEP_MODELS = {
    "accounts.Organization", "accounts.OrganizationStatusLog", "accounts.OrganizationStatusRequest",
    "audit.ActivityLog", "subscriptions.Invoice", "subscriptions.Payment", "subscriptions.Subscription",
    "subscriptions.SubscriptionEvent", "subscriptions.SubscriptionOverride", "subscriptions.CompanyBillingDetails",
    "subscriptions.OrganizationPurge", "subscriptions.LegalAcceptance", "subscriptions.SignupRequest",
    "subscriptions.DataExport", "accounts.OrganizationMembership",
}


# ---------------------------------------------------------------- storage (mocked in tests)
def save_file(key, data):
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage
    return default_storage.save(key, ContentFile(data))


def open_file(key):
    from django.core.files.storage import default_storage
    return default_storage.open(key, "rb")


def delete_files(keys):
    from app.storage_manager.services import delete_keys
    return delete_keys(list(keys))


# ---------------------------------------------------------------- which tables belong to a company
def company_models():
    """[(model, path to organization id)] for every table that holds company rows."""
    from app.storage_manager.services import _org_path
    out = []
    for m in apps.get_models():
        label = m._meta.label
        if m._meta.proxy or not m._meta.managed:
            continue
        path = _org_path(m)
        if path and path != "pk":
            out.append((m, path))
    return out


def _safe_fields(model):
    return [f.attname for f in model._meta.concrete_fields
            if not any(w in f.name.lower() for w in SECRET_WORDS)]


def company_files(org):
    from app.storage_manager.services import reference_index
    return {k: v for k, v in reference_index(detail=True).items() if v[0] == org.id}


# ---------------------------------------------------------------- export
def request_export(org, user):
    running = DataExport.objects.filter(organization=org, status__in=("QUEUED", "RUNNING")).first()
    if running:
        raise SubscriptionError("An export is already being prepared. You will be told when it is ready.")
    return DataExport.objects.create(organization=org, requested_by=user)


def build_export(export):
    """Background: build the ZIP. Never raises (status FAILED with the error instead)."""
    export.status = "RUNNING"
    export.save(update_fields=["status"])
    org = export.organization
    try:
        buf = io.BytesIO()
        tables = {}
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for model, path in company_models():
                label = model._meta.label
                fields = _safe_fields(model)
                rows = list(model.objects.filter(**{path: org.id}).values(*fields))
                if not rows:
                    continue
                tables[label] = len(rows)
                z.writestr(f"data/{label}.json", json.dumps(rows, cls=DjangoJSONEncoder, indent=1, ensure_ascii=False))
            from app.accounts.models import OrganizationMembership
            logins = [{"id": m.user.id, "username": m.user.username, "email": m.user.email, "mobile": m.user.mobile,
                       "first_name": m.user.first_name, "last_name": m.user.last_name,
                       "is_active": m.user.is_active, "membership_active": m.is_active,
                       "last_login": m.user.last_login, "date_joined": m.user.date_joined}
                      for m in OrganizationMembership.objects.filter(organization=org).select_related("user")]
            z.writestr("data/logins.json", json.dumps(logins, cls=DjangoJSONEncoder, indent=1, ensure_ascii=False))
            tables["logins"] = len(logins)
            org_row = {f.attname: (str(getattr(org, f.attname) or "") if isinstance(f, models.FileField)
                                   else getattr(org, f.attname))
                       for f in org._meta.concrete_fields if not any(w in f.name.lower() for w in SECRET_WORDS)}
            z.writestr("data/company.json", json.dumps(org_row, cls=DjangoJSONEncoder, indent=1, ensure_ascii=False))
            files = company_files(org)
            lines = ["key,record_type,record_id"] + [f"{k},{v[1]},{v[2]}" for k, v in sorted(files.items())]
            z.writestr("files.csv", "\n".join(lines))
            z.writestr("README.txt", (
                f"Data export of {org.organization_name} ({org.organization_code}) made {timezone.now():%d %b %Y %H:%M}.\n"
                "data/*.json: one file per table (rows of this company). Secrets (keys, tokens, passwords) are "
                "left out.\nfiles.csv: every stored file of the company (documents, photos, bills ...). Files "
                "themselves are not inside this ZIP; open them in the app or ask the platform team for a copy.\n"))
        data = buf.getvalue()
        key = save_file(f"exports/org_{org.id}/export_{export.id}_{timezone.now():%Y%m%d%H%M%S}.zip", data)
        days = PlatformSubscriptionSettings.get().export_expiry_days
        export.status, export.file_key, export.size_bytes = "DONE", key, len(data)
        export.summary = {"tables": tables, "files": len(files)}
        export.finished_at, export.expires_at = timezone.now(), timezone.now() + timedelta(days=days)
        export.save()
        event(org, "DATA_EXPORTED", f"Company data export ready ({round(len(data) / 1048576, 1)} MB).",
              export.requested_by, {"export_id": export.id})
        from .billing import _tell_company
        _tell_company(org, "DATA_EXPORT_READY", "Your data export is ready",
                      f"Download it from Plan & billing → Data within {days} days.")
    except Exception as exc:
        logger.exception("Data export %s failed", export.id)
        export.status, export.error, export.finished_at = "FAILED", str(exc)[:1000], timezone.now()
        export.save(update_fields=["status", "error", "finished_at"])
    return export


def export_row(e):
    return {"id": e.id, "status": e.status, "status_label": e.get_status_display(), "size_bytes": e.size_bytes,
            "mb": round(e.size_bytes / 1048576, 2), "summary": e.summary, "error": e.error or None,
            "downloads": e.downloads, "requested_by": (e.requested_by.get_full_name() or e.requested_by.username)
            if e.requested_by_id else None, "created_at": e.created_at, "finished_at": e.finished_at,
            "expires_at": e.expires_at}


def expire_exports(now=None):
    now = now or timezone.now()
    n = 0
    for e in DataExport.objects.filter(status="DONE", expires_at__lt=now):
        if e.file_key:
            delete_files([e.file_key])
        e.status = "EXPIRED"
        e.save(update_fields=["status"])
        n += 1
    return n


# ---------------------------------------------------------------- deletion
def closed_since(org):
    from app.accounts.org_status import effective_status
    if effective_status(org) != "CLOSED":
        return None
    when = org.status_changed_at or org.updated_at
    return timezone.localdate(when) if when else None


def deletion_state(org, on=None):
    on = on or timezone.localdate()
    cfg = PlatformSubscriptionSettings.get()
    since = closed_since(org)
    done = OrganizationPurge.objects.filter(organization=org, status="DONE").first()
    if done:
        return {"state": "DELETED", "deleted_at": done.finished_at}
    if since is None:
        return {"state": "NOT_CLOSED"}
    due = since + timedelta(days=cfg.data_retention_days)
    return {"state": "DUE" if on >= due else "WAITING", "closed_on": since, "delete_from": due,
            "days_left": max((due - on).days, 0)}


def preview(org):
    counts = {}
    for model, path in company_models():
        if model._meta.label in KEEP_MODELS:
            continue
        n = model.objects.filter(**{path: org.id}).count()
        if n:
            counts[model._meta.label] = n
    files = company_files(org)
    from app.accounts.models import OrganizationMembership
    users = _users_to_anonymise(org)
    return {"rows": counts, "total_rows": sum(counts.values()), "files": len(files),
            "logins_to_anonymise": len(users),
            "memberships": OrganizationMembership.objects.filter(organization=org).count(),
            "kept": sorted(KEEP_MODELS - {"accounts.OrganizationMembership"}), **deletion_state(org)}


def _users_to_anonymise(org):
    from app.accounts.models import OrganizationMembership
    ids = set(OrganizationMembership.objects.filter(organization=org).values_list("user_id", flat=True))
    others = set(OrganizationMembership.objects.filter(user_id__in=ids).exclude(organization=org)
                 .values_list("user_id", flat=True))
    from app.accounts.models import User
    return list(User.objects.filter(id__in=ids - others, is_superuser=False))


def start_purge(org, user, confirm_name, reason, force=False):
    st = deletion_state(org)
    if st["state"] == "DELETED":
        raise SubscriptionError("This company's data is already deleted.")
    if st["state"] == "NOT_CLOSED":
        raise SubscriptionError("Only a closed company's data can be deleted. Close the company first.")
    if st["state"] == "WAITING" and not force:
        raise SubscriptionError(f"The retention period runs until {st['delete_from']:%d %b %Y} "
                                f"({st['days_left']} days left).")
    if (confirm_name or "").strip() != org.organization_name:
        raise SubscriptionError("Validation failed.", {"confirm_name": ["Type the company name exactly."]})
    if not (reason or "").strip():
        raise SubscriptionError("Validation failed.", {"reason": ["Say why (kept in the record)."]})
    if OrganizationPurge.objects.filter(organization=org, status__in=("QUEUED", "RUNNING")).exists():
        raise SubscriptionError("A deletion is already running for this company.")
    return OrganizationPurge.objects.create(organization=org, organization_name=org.organization_name,
                                            reason=reason.strip() + (" [before the retention period]" if force else ""),
                                            run_by=user)


def run_purge(purge):
    """Background. Deletes in passes so foreign keys between company tables resolve themselves."""
    from app.accounts.models import OrganizationMembership
    org = purge.organization
    purge.status = "RUNNING"
    purge.save(update_fields=["status"])
    try:
        keys = set(company_files(org).keys())
        if org.logo:
            keys.add(str(org.logo))
        deleted, models_left = {}, [(m, p) for m, p in company_models() if m._meta.label not in KEEP_MODELS]
        for _pass in range(8):
            progress, still = False, []
            for model, path in models_left:
                qs = model.objects.filter(**{path: org.id})
                if not qs.exists():
                    continue
                try:
                    with transaction.atomic():
                        n, per = qs.delete()
                    for k, v in per.items():
                        deleted[k] = deleted.get(k, 0) + v
                    progress = True
                except (ProtectedError, RestrictedError, IntegrityError):
                    still.append((model, path))
            models_left = still
            if not still or not progress:
                break
        left = {m._meta.label: m.objects.filter(**{p: org.id}).count() for m, p in models_left}
        left = {k: v for k, v in left.items() if v}
        with transaction.atomic():
            users = _users_to_anonymise(org)
            for u in users:
                u.is_active = False
                u.username = f"deleted_{u.id}"
                u.email = f"deleted_{u.id}@deleted.invalid"
                u.mobile = f"del{u.id}"[:15]
                u.first_name, u.last_name = "Deleted", "user"
                u.set_unusable_password()
                if getattr(u, "profile_photo", None):
                    keys.add(str(u.profile_photo))
                    u.profile_photo = None
                u.save()
            OrganizationMembership.objects.filter(organization=org).delete()
            name = f"Deleted company {org.id}"
            for f in org._meta.concrete_fields:
                if f.name in ("organization_name",):
                    continue
                if f.name in ("address_line_1", "address_line_2", "city", "district", "state", "pincode", "email",
                              "phone", "mobile", "website", "legal_name", "logo", "registration_number", "cin_number"):
                    setattr(org, f.attname, None if f.null else "")
            org.organization_name = name
            org.is_active = False
            org.save()
        ok_deleted, failed = delete_files(sorted(k for k in keys if k))
        purge.summary = {"deleted": deleted, "not_deleted": left, "logins_anonymised": len(users),
                         "kept": sorted(KEEP_MODELS - {"accounts.OrganizationMembership"})}
        purge.files_deleted, purge.files_failed = len(ok_deleted), failed
        purge.status = "DONE" if not left else "FAILED"
        if left:
            purge.error = "Some rows could not be deleted: " + ", ".join(f"{k} ({v})" for k, v in left.items())
    except Exception as exc:
        logger.exception("Purge %s failed", purge.id)
        purge.status, purge.error = "FAILED", str(exc)[:1000]
    purge.finished_at = timezone.now()
    purge.save()
    return purge


def purge_row(p):
    return {"id": p.id, "organization_id": p.organization_id, "organization_name": p.organization_name,
            "status": p.status, "reason": p.reason, "summary": p.summary, "files_deleted": p.files_deleted,
            "files_failed": p.files_failed, "error": p.error or None,
            "run_by": (p.run_by.get_full_name() or p.run_by.username) if p.run_by_id else None,
            "started_at": p.started_at, "finished_at": p.finished_at}


def deletion_daily(on=None):
    """Warn owners of closed companies before their data is deleted; tell super admins when it is due."""
    from app.accounts.models import Organization, User
    on = on or timezone.localdate()
    cfg = PlatformSubscriptionSettings.get()
    warn_days = sorted({int(x) for x in (cfg.deletion_warning_days or "").split(",") if x.strip().isdigit()},
                       reverse=True)
    out = {"warnings": 0, "due": 0}
    for org in Organization.objects.filter(status="CLOSED"):
        st = deletion_state(org, on)
        if st["state"] not in ("WAITING", "DUE"):
            continue
        from .models import SubscriptionEvent
        if st["state"] == "WAITING":
            due_days = [d for d in warn_days if st["days_left"] <= d]
            if not due_days:
                continue
            key = f"warn-{st['delete_from']}-{min(due_days)}"
            if SubscriptionEvent.objects.filter(organization=org, event_type="DELETION_WARNING",
                                                details__key=key).exists():
                continue
            out["warnings"] += 1
            event(org, "DELETION_WARNING", f"Company data will be deleted from {st['delete_from']:%d %b %Y}.",
                  details={"key": key})
            if org.owner_id and org.owner.email:
                _email_owner(org, st)
        else:
            key = f"due-{st['delete_from']}"
            if SubscriptionEvent.objects.filter(organization=org, event_type="DELETION_DUE", details__key=key).exists():
                continue
            out["due"] += 1
            event(org, "DELETION_DUE", "Retention period over: data can be deleted by the super admin.",
                  details={"key": key}, visible=False)
            admins = list(User.objects.filter(is_superuser=True, is_active=True))
            if admins:
                from app.communications.notification_service import notify
                try:
                    notify(users=admins, event_code="DATA_DELETION_DUE", title="Company data deletion due",
                           body=f"{org.organization_name}: closed on {st['closed_on']:%d %b %Y}; data can be deleted.",
                           reference_type="organization", reference_id=org.id)
                except Exception:
                    logger.exception("Deletion-due notice failed")
    return out


def _email_owner(org, st):
    """A closed company cannot sign in, so the owner is told by email."""
    try:
        from django.core.mail import send_mail
        from django.conf import settings
        send_mail(f"{org.organization_name}: your data will be deleted on {st['delete_from']:%d %b %Y}",
                  f"Your company account was closed on {st['closed_on']:%d %b %Y}. As our policy says, its data "
                  f"will be deleted from {st['delete_from']:%d %b %Y}. If you need a copy, contact us before then.",
                  settings.DEFAULT_FROM_EMAIL, [org.owner.email], fail_silently=True)
    except Exception:
        logger.exception("Deletion warning email failed for organization %s", org.id)
