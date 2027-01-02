"""
Batch 68: several people in one capture (kiosk/punch-group/, online).

The phone finds and matches the faces (same models and limits as the server) and sends one request:
  mode GROUP_PHOTO (one photo) | GROUP_SESSION (the kiosk scans for session_seconds; each person once)
  photo            the group photo / best frame, kept once (admins see it with boxes; employees never do)
  faces            JSON [{index, employee_id?, score?, box: [x, y, w, h], liveness_passed}]
  face_<index>     each person's face crop (about 40 % margin around the face, at least 160 px)
The server checks every crop again (1:N, like the face-only kiosk) and punches each matched person separately
(their own check-in / check-out, the crop as their punch photo). More faces than the device's limit: the extra
ones get GROUP_LIMIT. The same person twice: DUPLICATE.
"""
import json
import logging

from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)


class GroupError(Exception):
    def __init__(self, message, errors=None, http_status=400, data=None):
        super().__init__(message)
        self.message, self.errors, self.http_status, self.data = message, errors or {}, http_status, data


def _faces(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            raise GroupError("Validation failed.", {"faces": ["Must be a JSON list."]})
    if not isinstance(raw, list) or not raw:
        raise GroupError("Validation failed.", {"faces": ["Send at least one face."]})
    out = []
    for i, f in enumerate(raw):
        if not isinstance(f, dict):
            raise GroupError("Validation failed.", {"faces": [f"Item {i} must be an object."]})
        f = dict(f)
        f["index"] = int(f.get("index", i)) if str(f.get("index", i)).lstrip("-").isdigit() else i
        out.append(f)
    return out


def punch_group(device, data, files, undo_token_fn=None):
    from app.employees.models import Employee
    from common.s3_utils import upload_to_s3
    from ..kiosk.config import effective, roster_scope
    from ..models import KioskGroupCapture
    from ..services import get_attendance_settings, process_attendance_punch
    from . import identify as fi
    org = device.organization
    st = get_attendance_settings(org)
    eff = effective(device, st)
    mode = str(data.get("mode") or eff["kiosk_mode"]).upper()
    if mode not in ("GROUP_PHOTO", "GROUP_SESSION"):
        raise GroupError("Validation failed.", {"mode": ["GROUP_PHOTO or GROUP_SESSION."]})
    if eff["kiosk_mode"] != mode:
        raise GroupError("This kiosk is not set to this group mode.", {"reason": ["MODE_NOT_ALLOWED"]}, 403)
    limit = eff["max_faces"] if mode == "GROUP_PHOTO" else eff["session_max_faces"]
    faces = _faces(data.get("faces"))
    photo = files.get("photo")
    if mode == "GROUP_PHOTO" and not photo:
        raise GroupError("Validation failed.", {"photo": ["The group photo is required."]})
    grp = KioskGroupCapture(organization=org, device=device, mode=mode, captured_at=timezone.now())
    if photo:
        grp.photo.name = upload_to_s3(file=photo, folder="attendance/kiosk/groups")
    grp.save()
    branch_id = roster_scope(device, st)
    live_needed = bool(getattr(st, "kiosk_liveness_required", True))
    results, done = [], set()
    for n, f in enumerate(faces):
        r = {"index": f["index"], "box": f.get("box"), "status": "FAILED", "reason": None, "message": "",
             "employee": None, "punch_type": None}
        crop = files.get(f"face_{f['index']}")
        try:
            if n >= limit:
                r.update(reason="GROUP_LIMIT", message=f"This kiosk takes at most {limit} people at a time.")
                continue
            if crop is None:
                r.update(reason="NO_PHOTO", message="Face crop missing.")
                continue
            if live_needed and not (f.get("liveness_passed") is True
                                    or str(f.get("liveness_passed")).lower() in ("true", "1")):
                r.update(reason="LIVENESS_REQUIRED", message="Liveness check did not pass.")
                continue
            try:
                emp_id, score, _second = fi.identify(org, crop, branch_id=branch_id,
                                                     threshold=float(st.kiosk_identify_threshold) / 100.0,
                                                     margin=float(st.kiosk_identify_margin) / 100.0)
            except fi.NoMatch as exc:
                if exc.reason == "SERVICE_DOWN":
                    raise GroupError("Face check is not available right now.", {"reason": ["SERVICE_DOWN"]}, 503,
                                     data={"reason": "SERVICE_DOWN", "service": "face"})
                r.update(reason=exc.reason, message=exc.message, score=(exc.data or {}).get("score"))
                continue
            r["score"] = round(score, 4)
            if f.get("employee_id") and str(f.get("employee_id")) != str(emp_id):
                r.update(reason="MISMATCH", message="The server matched this face to someone else.")
                continue
            emp = Employee.objects.filter(organization=org, pk=emp_id, is_active=True).first()
            if emp is None:
                r.update(reason="NOT_FOUND", message="Employee not found.")
                continue
            r["employee"] = {"id": emp.id, "employee_code": emp.employee_code,
                             "name": f"{emp.first_name} {emp.last_name or ''}".strip()}
            if emp.id in done:
                r.update(status="DUPLICATE", reason="DUPLICATE", message="Already in this capture.")
                continue
            done.add(emp.id)
            try:
                crop.seek(0)
            except Exception:                                  # noqa: BLE001
                pass
            try:
                with transaction.atomic():
                    att, punch = process_attendance_punch(
                        employee=emp, organization=org, latitude=data.get("latitude"),
                        longitude=data.get("longitude"), gps_accuracy_meters=data.get("gps_accuracy_meters"),
                        selfie_file=crop, recorded_by=None, expected_punch_type=None,
                        extra_details={"source": "KIOSK", "device_id": device.id, "device_name": device.name,
                                       "device_code": device.device_code, "identified_by": "FACE",
                                       "identify_score": r["score"], "group_id": grp.id, "group_mode": mode,
                                       "face_index": f["index"]})
            except ValueError as exc:
                r.update(reason="PUNCH_REFUSED", message=str(exc))
                continue
            r.update(status="OK", reason=None, punch_type=punch.punch_type, punch_id=punch.id,
                     attendance_id=att.id,
                     message="Check-in recorded." if punch.punch_type == "CHECK_IN" else "Check-out recorded.")
            if undo_token_fn:
                r["undo_token"] = undo_token_fn(punch, att)
        finally:
            results.append(r)
    grp.faces = [{k: v for k, v in r.items() if k not in ("undo_token",)} for r in results]
    for g in grp.faces:
        if g.get("employee"):
            g["employee_id"] = g["employee"]["id"]
    grp.save(update_fields=["faces"])
    ok = sum(1 for r in results if r["status"] == "OK")
    return grp, results, ok
