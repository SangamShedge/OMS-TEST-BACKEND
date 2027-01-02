"""
Batch 63: face-only kiosk — find WHO is in front of the kiosk from the face alone (1:N).
The normal punch (1:1, the employee code picks the person) is unchanged and stays in face/service.py.

  build(employee)        face signature from the employee's profile photo -> FaceEmbedding (status OK / NO_FACE /
                         MANY_FACES / ERROR). Run when the photo changes (signal) and by build_index().
  build_index(org)       every active employee with a photo; returns counts.
  identify(org, selfie, branch_id)
                         compares the selfie with the company's (or branch's) signatures:
                         best match must reach the threshold AND beat the second best by the margin, else
                         NoMatch (the kiosk falls back to the employee code when allowed).
OpenCV YuNet (detector) + SFace (recogniser), model files in app/attendance/models/. Signatures are unit-length
float32 vectors, so cosine similarity = dot product. Kept in process memory per company, refreshed when changed.
"""
import logging
import threading

import numpy as np

logger = logging.getLogger(__name__)
_CACHE = {}
_LOCK = threading.Lock()
ACTIVE_STATUSES = ("ACTIVE", "ON_LEAVE")


class NoMatch(Exception):
    def __init__(self, message, reason="NO_MATCH", data=None):
        super().__init__(message)
        self.message, self.reason, self.data = message, reason, data or {}


def _cv():
    from . import engine as fr
    return fr


def _unit(vec):
    v = np.asarray(vec, dtype=np.float32).reshape(-1)
    n = float(np.linalg.norm(v))
    return v / n if n > 0 else v


def _photo_image(employee):
    import cv2
    fr = _cv()
    with employee.profile_photo.open("rb") as f:
        data = f.read(fr.MAX_IMAGE_BYTES + 1)
    if not data or len(data) > fr.MAX_IMAGE_BYTES:
        raise fr.FaceVerificationError("The photo is empty or larger than 8 MB.")
    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise fr.FaceVerificationError("The photo is not a readable image.")
    h, w = image.shape[:2]
    if max(h, w) > fr.MAX_IMAGE_DIMENSION:
        scale = fr.MAX_IMAGE_DIMENSION / max(h, w)
        image = cv2.resize(image, (max(1, int(w * scale)), max(1, int(h * scale))), interpolation=cv2.INTER_AREA)
    return image


def build(employee):
    """(Re)build one employee's signature. Removes it when there is no photo or the person left."""
    from ..models import FaceEmbedding
    if not employee.profile_photo or not employee.is_active or employee.employment_status not in ACTIVE_STATUSES:
        FaceEmbedding.objects.filter(employee=employee).delete()
        clear(employee.organization_id)
        return None
    fr = _cv()
    row, _c = FaceEmbedding.objects.get_or_create(employee=employee, defaults={"organization_id": employee.organization_id})
    row.organization_id, row.photo_name = employee.organization_id, employee.profile_photo.name[:500]
    try:
        vec = _unit(fr._detect_single_face(_photo_image(employee)))
        row.vector, row.status, row.message = vec.astype(np.float32).tobytes(), "OK", ""
    except fr.FaceVerificationError as exc:
        text = str(exc)
        row.vector = None
        row.status = "NO_FACE" if "No face" in text else "MANY_FACES" if "exactly one" in text else "ERROR"
        row.message = text[:255]
    except Exception as exc:                                   # noqa: BLE001
        logger.exception("Face signature failed for employee %s", employee.pk)
        row.vector, row.status, row.message = None, "ERROR", str(exc)[:255]
    row.save()
    clear(employee.organization_id)
    return row


def build_index(organization, only_missing=False):
    from app.employees.models import Employee
    from ..models import FaceEmbedding
    emps = Employee.objects.filter(organization=organization)
    have = {e: p for e, p in FaceEmbedding.objects.filter(organization=organization).values_list("employee_id",
                                                                                                 "photo_name")}
    out = {"built": 0, "removed": 0, "ok": 0, "problems": 0}
    for e in emps.iterator():
        current = e.profile_photo.name if e.profile_photo else ""
        if only_missing and e.id in have and have[e.id] == current:
            continue
        row = build(e)
        if row is None:
            out["removed"] += 1 if e.id in have else 0
            continue
        out["built"] += 1
        out["ok" if row.status == "OK" else "problems"] += 1
    return out


def status(organization, branch_id=None):
    """Index state for the admin screen / kiosk config."""
    from app.employees.models import Employee
    from ..models import FaceEmbedding
    emps = Employee.objects.filter(organization=organization, is_active=True, employment_status__in=ACTIVE_STATUSES)
    if branch_id:
        emps = emps.filter(branch_id=branch_id)
    ids = {e.id: e for e in emps.only("id", "employee_code", "first_name", "last_name", "profile_photo")}
    rows = {r.employee_id: r for r in FaceEmbedding.objects.filter(employee_id__in=list(ids))}
    ready, stale, problems, no_photo = 0, 0, [], 0
    for eid, e in ids.items():
        r = rows.get(eid)
        if not e.profile_photo:
            no_photo += 1
            continue
        if r is None or r.photo_name != e.profile_photo.name:
            stale += 1
            problems.append({"employee_id": eid, "employee_code": e.employee_code,
                             "name": f"{e.first_name} {e.last_name or ''}".strip(), "status": "NOT_BUILT",
                             "message": "Signature not made yet (build the index)."})
        elif r.status == "OK":
            ready += 1
        else:
            problems.append({"employee_id": eid, "employee_code": e.employee_code,
                             "name": f"{e.first_name} {e.last_name or ''}".strip(), "status": r.status,
                             "message": r.message or r.get_status_display()})
    return {"employees": len(ids), "ready": ready, "no_photo": no_photo, "not_built": stale,
            "problems": problems[:500], "index_ready": ready > 0 and stale == 0}


def clear(organization_id):
    with _LOCK:
        for k in [k for k in _CACHE if k[0] == organization_id]:
            _CACHE.pop(k, None)


def _matrix(organization, branch_id):
    from django.db.models import Max
    from ..models import FaceEmbedding
    qs = FaceEmbedding.objects.filter(organization=organization, status="OK", vector__isnull=False,
                                      employee__is_active=True, employee__employment_status__in=ACTIVE_STATUSES)
    if branch_id:
        qs = qs.filter(employee__branch_id=branch_id)
    sig = qs.aggregate(m=Max("updated_at"))["m"]
    n = qs.count()
    key = (organization.id, branch_id or 0)
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] == (sig, n):
            return hit[1], hit[2]
    rows = list(qs.values_list("employee_id", "vector", "photo_name", "employee__profile_photo"))
    rows = [r for r in rows if r[2] == (r[3] or "")]          # photo changed since: wait for the rebuild
    ids = [r[0] for r in rows]
    mat = np.vstack([np.frombuffer(bytes(r[1]), dtype=np.float32) for r in rows]) if rows else np.zeros((0, 128),
                                                                                                         np.float32)
    with _LOCK:
        _CACHE[key] = ((sig, n), ids, mat)
    return ids, mat


def identify(organization, selfie_file, branch_id=None, threshold=0.45, margin=0.06):
    """-> (employee_id, score, second_score). Raises NoMatch."""
    fr = _cv()
    ids, mat = _matrix(organization, branch_id)
    if not ids:
        raise NoMatch("Face identification is not ready: no face signatures yet.", "INDEX_EMPTY")
    try:
        probe = _unit(fr._detect_single_face(fr._read_uploaded_image(selfie_file)))
    except fr.FaceVerificationError as exc:
        if isinstance(exc, fr.ModelsMissing):                     # batch 68: service down, not the photo
            raise NoMatch("Face check is not available right now.", "SERVICE_DOWN")
        raise NoMatch(str(exc), "NO_FACE")
    finally:
        try:
            selfie_file.seek(0)
        except Exception:                                      # noqa: BLE001
            pass
    scores = mat @ probe
    order = np.argsort(-scores)
    best = float(scores[order[0]])
    second = float(scores[order[1]]) if len(order) > 1 else -1.0
    data = {"score": round(best, 4), "second_score": round(second, 4), "threshold": threshold, "margin": margin}
    if best < threshold:
        raise NoMatch("Face not recognised. Try again or type your employee code.", "NO_MATCH", data)
    if best - second < margin:
        raise NoMatch("Face is too close to more than one person. Type your employee code.", "AMBIGUOUS", data)
    return ids[int(order[0])], best, second
