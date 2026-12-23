"""
Batch 58: health checks.

ping()      for a load balancer / uptime monitor: database reachable? Nothing else, no data, no login.
details()   for the super admin: database (+ time), pending migrations, Celery workers, cache, file storage
            write test, disk space, email settings, Sentry, encryption keys, debug flag, versions.
Every check is wrapped: a failing check is reported, never raised.
"""
import os
import shutil
import sys
import time

import django
from django.conf import settings
from django.db import connection
from django.utils import timezone

OK, WARN, FAIL = "ok", "warning", "error"


def _timed(fn):
    t = time.monotonic()
    try:
        status, detail, extra = fn()
    except Exception as exc:                                   # noqa: BLE001 - report, never raise
        status, detail, extra = FAIL, f"{type(exc).__name__}: {str(exc)[:200]}", {}
    return {"status": status, "detail": detail, "ms": round((time.monotonic() - t) * 1000), **extra}


def _database():
    with connection.cursor() as cur:
        cur.execute("SELECT 1")
        cur.fetchone()
    return OK, f"{connection.vendor} reachable", {}


def ping():
    db = _timed(globals()["_database"])
    return {"status": "ok" if db["status"] == OK else "error", "database": db["status"],
            "time": timezone.now().isoformat()}


def _migrations():
    from django.db.migrations.executor import MigrationExecutor
    executor = MigrationExecutor(connection)
    plan = executor.migration_plan(executor.loader.graph.leaf_nodes())
    names = [f"{m.app_label}.{m.name}" for m, _ in plan]
    if names:
        return FAIL, f"{len(names)} migration(s) not applied: run python manage.py migrate", {"pending": names[:20]}
    return OK, "All migrations applied", {}


def _celery():
    try:
        from config.celery import app
    except Exception as exc:                                   # noqa: BLE001
        return WARN, f"Celery app not loaded: {exc}", {}
    if getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False):
        return OK, "Tasks run inline (CELERY_TASK_ALWAYS_EAGER)", {"workers": []}
    with app.connection_for_write() as conn:                # fail fast when the broker (Redis) is down
        conn.ensure_connection(max_retries=1, interval_start=0, interval_step=0, timeout=2)
    replies = app.control.ping(timeout=1.0) or []
    workers = [list(r.keys())[0] for r in replies if r]
    if not workers:
        return FAIL, "No Celery worker answered (scheduled jobs, emails in the background will not run)", \
            {"workers": []}
    return OK, f"{len(workers)} worker(s) answered", {"workers": workers}


def _cache():
    from django.core.cache import cache
    key = "health:probe"
    cache.set(key, "1", 10)
    got = cache.get(key)
    cache.delete(key)
    backend = settings.CACHES.get("default", {}).get("BACKEND", "") if hasattr(settings, "CACHES") else ""
    if got != "1":
        return WARN, "Cache did not return the test value", {"backend": backend}
    return OK, "Cache works", {"backend": backend.rsplit(".", 1)[-1]}


def _storage():
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage
    name = default_storage.save(f"health/probe_{int(time.time() * 1000)}.txt", ContentFile(b"ok"))
    try:
        exists = default_storage.exists(name)
    finally:
        default_storage.delete(name)
    backend = type(default_storage).__name__
    if not exists:
        return FAIL, "File storage: test file not found after saving", {"backend": backend}
    return OK, "File storage: write / read / delete work", {"backend": backend}


def _disk():
    path = str(getattr(settings, "MEDIA_ROOT", None) or settings.BASE_DIR)
    if not os.path.exists(path):
        path = str(settings.BASE_DIR)
    usage = shutil.disk_usage(path)
    free_pct = round(usage.free * 100 / usage.total, 1) if usage.total else 0
    extra = {"free_gb": round(usage.free / 1024 ** 3, 2), "total_gb": round(usage.total / 1024 ** 3, 2),
             "free_percent": free_pct}
    if free_pct < 5:
        return FAIL, f"Server disk almost full ({free_pct}% free)", extra
    if free_pct < 15:
        return WARN, f"Server disk getting full ({free_pct}% free)", extra
    return OK, f"{free_pct}% free", extra


def _email():
    backend = getattr(settings, "EMAIL_BACKEND", "")
    host = getattr(settings, "EMAIL_HOST", "")
    sender = getattr(settings, "DEFAULT_FROM_EMAIL", "")
    extra = {"backend": backend.rsplit(".", 1)[-1], "host": host, "from": sender}
    if "smtp" in backend and not (host and getattr(settings, "EMAIL_HOST_USER", "")):
        return FAIL, "SMTP email is not configured (EMAIL_HOST / EMAIL_HOST_USER)", extra
    if "console" in backend or "locmem" in backend or "dummy" in backend:
        return WARN, "Emails are not really sent (test email backend)", extra
    return OK, "Email settings present (send a test email to be sure; see docs/email_dns_setup.txt)", extra


def _sentry():
    from common.sentry import sentry_status
    on, detail = sentry_status()
    return (OK if on else WARN), detail, {"enabled": on}


def _keys():
    missing = [k for k in ("FIELD_ENCRYPTION_KEY", "DISBURSEMENTS_ENCRYPTION_KEY")
               if not (getattr(settings, k, None) or os.environ.get(k))]
    if missing:
        return WARN, "Not set: " + ", ".join(missing), {"missing": missing}
    return OK, "Encryption keys set", {"missing": []}


def _backups():
    """Batch 60: automatic backups on and the last one less than 26 hours old."""
    from datetime import timedelta
    from .models import BackupSettings, DatabaseBackup
    st = BackupSettings.get()
    last = DatabaseBackup.objects.filter(kind="AUTO").order_by("-created_at").first()
    extra = {"auto_backup_enabled": st.auto_backup_enabled, "last_status": st.last_status or None,
             "last_auto_backup_at": last.created_at.isoformat() if last else None}
    if not st.auto_backup_enabled:
        return WARN, "Automatic daily backups are off (accounts/database/backup/settings/)", extra
    if st.last_status == "FAILED":
        return WARN, f"Last automatic backup failed: {st.last_error[:150]}", extra
    if last is None or timezone.now() - last.created_at > timedelta(hours=26):
        return WARN, "No automatic backup in the last 26 hours", extra
    return OK, f"Last automatic backup {timezone.localtime(last.created_at):%d %b %H:%M}", extra


def _debug():
    if settings.DEBUG:
        return WARN, "DEBUG is on: switch it off on the live server", {"debug": True}
    return OK, "DEBUG is off", {"debug": False}


CHECKS = [("database", "Database", "_database"), ("migrations", "Migrations", "_migrations"),
          ("celery", "Background workers (Celery)", "_celery"), ("cache", "Cache", "_cache"),
          ("storage", "File storage", "_storage"), ("disk", "Server disk", "_disk"), ("email", "Email", "_email"),
          ("sentry", "Error tracking (Sentry)", "_sentry"), ("encryption_keys", "Encryption keys", "_keys"),
          ("backups", "Database backups", "_backups"), ("debug", "Debug mode", "_debug")]


def details(skip=()):
    checks = []
    for key, label, fn in CHECKS:
        if key in skip:
            continue
        checks.append({"key": key, "label": label, **_timed(globals()[fn])})
    worst = FAIL if any(c["status"] == FAIL for c in checks) else WARN if any(
        c["status"] == WARN for c in checks) else OK
    return {"status": worst, "checked_at": timezone.now().isoformat(), "checks": checks,
            "versions": {"python": sys.version.split()[0], "django": django.get_version(),
                         "app_version": os.environ.get("APP_VERSION", "") or None},
            "counts": {s: sum(1 for c in checks if c["status"] == s) for s in (OK, WARN, FAIL)}}
