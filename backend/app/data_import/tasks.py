from celery import shared_task


@shared_task(name="app.data_import.tasks.run_import_task")
def run_import_task(job_id):
    from .models import ImportJob
    from .services import run
    job = ImportJob.objects.select_related("organization", "created_by", "confirmed_by").filter(id=job_id).first()
    if job is None:
        return None
    job = run(job)
    return {"job_id": job.id, "status": job.status, "done": job.done_rows, "failed": job.failed_rows}
