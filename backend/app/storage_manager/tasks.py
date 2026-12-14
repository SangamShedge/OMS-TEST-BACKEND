from celery import shared_task


@shared_task(name="app.storage_manager.tasks.storage_usage_task")
def storage_usage_task(snapshot_id=None):
    """Nightly (and "Refresh now"): scan the bucket into a usage snapshot."""
    from .models import StorageUsageSnapshot
    from .services import take_snapshot
    snap = StorageUsageSnapshot.objects.filter(id=snapshot_id).first() if snapshot_id else None
    if snap is None:
        snap = StorageUsageSnapshot.objects.create()
    elif snap.status != "RUNNING":
        return {"snapshot_id": snap.id, "status": snap.status}
    snap = take_snapshot(snap)
    return {"snapshot_id": snap.id, "status": snap.status, "total_files": snap.total_files}


@shared_task(name="app.storage_manager.tasks.storage_auto_cleanup_task")
def storage_auto_cleanup_task():
    """Daily: delete files by every policy that is on."""
    from .services import auto_cleanup
    return [{"category": l.category, "files": l.files_deleted, "status": l.status} for l in auto_cleanup()]


@shared_task(name="app.storage_manager.tasks.storage_job_task")
def storage_job_task(log_id, keep_last=None):
    """Background run of "Clean now" / orphan delete (log created by the view)."""
    from .models import StorageCleanupLog
    from .services import delete_orphans, run_cleanup
    log = StorageCleanupLog.objects.filter(id=log_id, status="RUNNING").first()
    if log is None:
        return None
    log = delete_orphans(log) if log.run_type == "ORPHAN" else run_cleanup(log, keep_last=keep_last)
    return {"log_id": log.id, "status": log.status, "files": log.files_deleted}
