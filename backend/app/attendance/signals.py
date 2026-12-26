"""Batch 63: keep face signatures (face-only kiosk) in step with the employee's photo and status."""
import logging

from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

logger = logging.getLogger(__name__)


@receiver(post_save, sender="employees.Employee", dispatch_uid="attendance_face_signature_sync")
def employee_saved(sender, instance, **kwargs):
    from .models import AttendanceSettings, FaceEmbedding
    try:
        row = FaceEmbedding.objects.filter(employee_id=instance.pk).only("photo_name").first()
        photo = instance.profile_photo.name if instance.profile_photo else ""
        gone = not photo or not instance.is_active or instance.employment_status not in ("ACTIVE", "ON_LEAVE")
        if gone:
            if row is not None:
                FaceEmbedding.objects.filter(employee_id=instance.pk).delete()
                from .face_identify import clear
                clear(instance.organization_id)
            return
        if row is not None and row.photo_name == photo:
            return
        # Only companies using the face-only kiosk build signatures automatically.
        if not AttendanceSettings.objects.filter(organization_id=instance.organization_id,
                                                 kiosk_face_identify=True).exists():
            return
        eid = instance.pk

        def go():
            from .tasks import face_signature_task
            try:
                face_signature_task.delay(eid)
            except Exception:                                  # noqa: BLE001 - no broker: do it now
                face_signature_task(eid)
        transaction.on_commit(go)
    except Exception:                                          # noqa: BLE001
        logger.exception("Face signature sync failed for employee %s", instance.pk)
