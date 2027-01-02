"""
Batch 68: staff list for matching on the kiosk phone (needed for offline and walk-past / group).

roster(device, since, model_version)
  full list on first call, when `since` is older than 30 days or the phone's face model differs; otherwise only
  people changed since `since` (name, branch, photo / signature, joined / left). "ids" is always the full list of
  who belongs on this kiosk: the phone removes anyone not in it.
Signatures: 128 float32, unit length, base64 (about 0.7 KB each). Only people with a ready signature are listed.
"""
import base64
from datetime import timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime

FULL_AFTER_DAYS = 30


class RosterError(Exception):
    def __init__(self, message, reason, http_status=400):
        super().__init__(message)
        self.message, self.reason, self.http_status = message, reason, http_status


def _since(value):
    if not value:
        return None
    dt = parse_datetime(str(value))
    if dt is None:
        return None
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _today_status(org, ids):
    from ..models import AttendanceRecord
    today = timezone.localdate()
    out = {}
    for r in AttendanceRecord.objects.filter(organization=org, employee_id__in=ids,
                                             work_date__range=(today - timedelta(days=1), today)) \
            .order_by("work_date").values("employee_id", "work_date", "check_in", "check_out", "status"):
        out[r["employee_id"]] = {"work_date": r["work_date"], "check_in": r["check_in"],
                                 "check_out": r["check_out"], "status": r["status"]}
    return out


def roster(device, since=None, model_version=None):
    from app.employees.models import Employee
    from ..face.identify import ACTIVE_STATUSES
    from ..models import FaceEmbedding
    from ..services import get_attendance_settings
    from .config import face_model, roster_scope, roster_version
    st = get_attendance_settings(device.organization)
    if not getattr(st, "kiosk_face_identify", False):
        raise RosterError("Face identification is off for this company.", "FACE_IDENTIFY_OFF", 403)
    org, now = device.organization, timezone.now()
    model = face_model()
    since_dt = _since(since)
    full = (since_dt is None or since_dt < now - timedelta(days=FULL_AFTER_DAYS)
            or (model_version and model_version != model["version"]))
    branch_id = roster_scope(device, st)
    sigs = FaceEmbedding.objects.filter(organization=org, status="OK", vector__isnull=False,
                                        employee__is_active=True, employee__employment_status__in=ACTIVE_STATUSES)
    if branch_id:
        sigs = sigs.filter(employee__branch_id=branch_id)
    rows = list(sigs.values_list("employee_id", "photo_name", "updated_at", "employee__profile_photo",
                                 "employee__updated_at"))
    rows = [r for r in rows if r[1] == (r[3] or "")]          # photo changed since: wait for the new signature
    ids = [r[0] for r in rows]
    changed = ids if full else [r[0] for r in rows if r[2] > since_dt or (r[4] and r[4] > since_dt)]
    people = []
    if changed:
        vec = dict(FaceEmbedding.objects.filter(employee_id__in=changed).values_list("employee_id", "vector"))
        emps = {e.id: e for e in Employee.objects.filter(id__in=changed).only(
            "id", "employee_code", "first_name", "last_name", "branch_id", "profile_photo")}
        today = _today_status(org, changed)
        for eid in changed:
            e = emps.get(eid)
            if e is None or not vec.get(eid):
                continue
            people.append({"id": e.id, "employee_code": e.employee_code,
                           "name": f"{e.first_name} {e.last_name or ''}".strip(), "branch_id": e.branch_id,
                           "signature": base64.b64encode(bytes(vec[eid])).decode(),
                           "photo_version": (e.profile_photo.name or "")[-40:] if e.profile_photo else "",
                           "today": today.get(eid)})
    return {"full": bool(full), "cursor": now, "roster_version": roster_version(device, st), "model": model,
            "threshold": float(st.kiosk_identify_threshold) / 100.0,
            "margin": float(st.kiosk_identify_margin) / 100.0,
            "ids": ids, "employees": people, "count": len(ids)}
