"""
Batch 68: offline punches from a kiosk (kiosk/sync/). Up to 50 per call; each gets a final result and the kiosk
removes it from its queue: APPLIED / DUPLICATE / REVIEW / REJECTED (kept on the server) or INVALID (unreadable,
not kept). Sending the same client_id again returns the first result (never marks twice).

Item: client_id, device_time, anchor_server_time + elapsed_ms (time since that server contact, from the phone's
monotonic clock), employee_id (from the roster) or employee_code (typed), identified_by FACE | CODE, score,
liveness_passed, latitude / longitude (kept only), group_client_id + group_mode + face_index + box (group capture).
Files: selfie_<client_id> (face photo / crop), group_<group_client_id> (group photo, once).

Clock: with an anchor the time is anchor + elapsed (a changed phone clock does not matter; flagged CLOCK_CHANGED
when it differed by more than 5 minutes). Without one (the phone restarted while offline) the punch goes to review.
Then: late sync / outside the offline limit / face check again on the server / liveness -> review; else merge.
"""
import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import merge

logger = logging.getLogger(__name__)
MAX_ITEMS = 50
CLOCK_TOLERANCE = timedelta(minutes=5)
FUTURE_TOLERANCE = timedelta(minutes=2)


def _dt(v):
    if not v:
        return None
    d = parse_datetime(str(v))
    if d is not None and timezone.is_naive(d):
        d = timezone.make_aware(d, timezone.get_current_timezone())
    return d


def _bool(v):
    return v is True or str(v).strip().lower() in ("true", "1", "yes")


def _float(v):
    try:
        return round(float(v), 4)
    except (TypeError, ValueError):
        return None


def result_of(row, repeat=False):
    return {"client_id": row.client_id, "status": row.status, "reason": row.reason or None,
            "message": row.message or merge.LABELS.get(row.reason, ""), "offline_punch_id": row.id,
            "employee_id": row.employee_id, "work_date": row.work_date,
            "punch_type": (row.details or {}).get("changes", {}).get("punch_type"),
            "taken_at": row.taken_at, "repeat": repeat}


def _prepare(device, item, st, now):
    """-> (prepared dict, None) or (None, invalid message)."""
    cid = str(item.get("client_id") or "").strip()
    if not cid or len(cid) > 64:
        return None, "client_id is required (at most 64 characters)."
    dev_time = _dt(item.get("device_time"))
    if dev_time is None:
        return None, "device_time is missing or not a date-time."
    anchor = _dt(item.get("anchor_server_time"))
    try:
        elapsed = int(item.get("elapsed_ms")) if item.get("elapsed_ms") not in (None, "") else None
    except (TypeError, ValueError):
        elapsed = None
    flags, review = [], None
    if anchor is not None and elapsed is not None and elapsed >= 0 and anchor <= now + FUTURE_TOLERANCE:
        taken = anchor + timedelta(milliseconds=elapsed)
        if abs(dev_time - taken) > CLOCK_TOLERANCE:
            flags.append("CLOCK_CHANGED")
        from .config import effective
        hours = effective(device, st)["offline_hours"] or int(getattr(st, "kiosk_offline_max_hours", 24) or 24)
        if taken > anchor + timedelta(hours=hours, minutes=10):
            review = "OUTSIDE_OFFLINE_WINDOW"
    else:
        taken = dev_time
        flags.append("NO_CLOCK_ANCHOR")
        review = "CLOCK_UNVERIFIED"
    if taken > now + FUTURE_TOLERANCE:
        review = "CLOCK_SUSPECT"
    elif now - taken > timedelta(days=int(getattr(st, "kiosk_sync_deadline_days", 7) or 7)):
        review = review or "LATE_SYNC"
    return {"cid": cid, "taken": taken, "dev_time": dev_time, "anchor": anchor, "elapsed": elapsed,
            "flags": flags, "review": review, "item": item}, None


def _employee(org, item, st):
    from app.employees.models import Employee
    by = str(item.get("identified_by") or ("CODE" if item.get("employee_code") and not item.get("employee_id")
                                           else "FACE")).upper()
    by = by if by in ("FACE", "CODE") else "FACE"
    emp = None
    if item.get("employee_id"):
        emp = Employee.objects.filter(organization=org, pk=item.get("employee_id")).first()
    elif item.get("employee_code"):
        emp = Employee.objects.filter(organization=org, employee_code__iexact=str(item["employee_code"]).strip()).first()
    return emp, by


def _face_check(device, st, emp, by, selfie, item):
    """-> (review reason or None, server score)."""
    from ..face import identify as fi
    from ..face.service import FaceVerificationError, verify_employee_face
    if by == "FACE":
        if not selfie:
            return "NO_PHOTO", None
        if getattr(st, "kiosk_liveness_required", True) and not _bool(item.get("liveness_passed")):
            return "NO_LIVENESS", None
        from .config import roster_scope
        try:
            emp_id, score, _second = fi.identify(device.organization, selfie, branch_id=roster_scope(device, st),
                                                 threshold=float(st.kiosk_identify_threshold) / 100.0,
                                                 margin=float(st.kiosk_identify_margin) / 100.0)
        except fi.NoMatch as exc:
            return ("FACE_SERVICE_DOWN" if exc.reason == "SERVICE_DOWN" else "FACE_NOT_CONFIRMED"), \
                (exc.data or {}).get("score")
        return (None if emp_id == emp.id else "FACE_MISMATCH"), round(score, 4)
    if st.photo_required:                                      # typed code: 1:1 check like the online kiosk
        if not selfie:
            return "NO_PHOTO", None
        try:
            res = verify_employee_face(employee=emp, selfie_file=selfie)
        except FaceVerificationError:
            return "FACE_NOT_CONFIRMED", None
        finally:
            try:
                selfie.seek(0)
            except Exception:                                  # noqa: BLE001
                pass
        return (None if res.get("verified") else "FACE_MISMATCH"), _float(res.get("similarity"))
    return None, None


def _group(device, item, files, taken):
    from ..models import KioskGroupCapture
    gid = str(item.get("group_client_id") or "").strip()[:64]
    if not gid:
        return None
    grp = KioskGroupCapture.objects.filter(device=device, client_id=gid).first()
    if grp is None:
        mode = str(item.get("group_mode") or "GROUP_PHOTO").upper()
        grp = KioskGroupCapture(organization=device.organization, device=device, client_id=gid, offline=True,
                                mode=mode if mode in ("GROUP_PHOTO", "GROUP_SESSION") else "GROUP_PHOTO",
                                captured_at=taken)
        photo = files.get(f"group_{gid}")
        if photo:
            from common.s3_utils import upload_to_s3
            grp.photo.name = upload_to_s3(file=photo, folder="attendance/kiosk/groups")
        grp.save()
    return grp


def _one(device, st, p, files, now):
    from common.s3_utils import upload_to_s3
    from ..models import KioskOfflinePunch
    item, org = p["item"], device.organization
    emp, by = _employee(org, item, st)
    selfie = files.get(f"selfie_{p['cid']}")
    row = KioskOfflinePunch(organization=org, device=device, client_id=p["cid"], employee=emp,
                            employee_code=(emp.employee_code if emp else str(item.get("employee_code") or ""))[:50],
                            identified_by=by, taken_at=p["taken"], device_time=p["dev_time"],
                            device_score=_float(item.get("score")), liveness_passed=_bool(item.get("liveness_passed")),
                            flags=p["flags"],
                            details={"anchor_server_time": p["anchor"].isoformat() if p["anchor"] else None,
                                     "elapsed_ms": p["elapsed"], "face_index": item.get("face_index"),
                                     "box": item.get("box"), "latitude": item.get("latitude"),
                                     "longitude": item.get("longitude")})
    grp = _group(device, item, files, p["taken"])
    row.group = grp
    status_, reason = None, p["review"]
    if emp is None:
        status_, reason = "REJECTED", "UNKNOWN_EMPLOYEE"
    elif by == "CODE" and not getattr(st, "kiosk_code_fallback", True) and getattr(st, "kiosk_face_identify", False):
        status_, reason = "REJECTED", "CODE_NOT_ALLOWED"
    else:
        face_reason, row.server_score = _face_check(device, st, emp, by, selfie, item)
        reason = reason or face_reason
    if selfie:
        try:
            selfie.seek(0)
        except Exception:                                      # noqa: BLE001
            pass
        row.selfie.name = upload_to_s3(file=selfie, folder="attendance/kiosk/offline")
    if status_ is None and emp is not None:
        row.work_date = merge.work_date_for(emp, org, p["taken"], st)
        stop = merge.guard(emp, org, row.work_date, None, st) if reason else None
        if stop and stop[0] == "REJECTED":
            status_, reason = stop
        elif reason:
            status_ = "REVIEW"
    if status_ is None:
        res = merge.apply(emp, org, p["taken"], st=st, punch_fields=punch_fields(row), details=punch_details(device, row))
        status_, reason, row.work_date = res["status"], res["reason"], res["work_date"]
        row.attendance, row.punch = res["attendance"] if res["status"] == "APPLIED" else None, res["punch"]
        if res["status"] == "APPLIED":
            row.details["changes"] = res["changes"]
        elif res["attendance"] is not None and res["attendance"].pk:
            row.attendance = res["attendance"]
    row.status, row.reason = status_, reason or ""
    row.message = merge.LABELS.get(reason, "")[:255]
    if reason == "CODE_NOT_ALLOWED":
        row.message = "Typing the employee code is switched off."
    row.save()
    if row.punch_id:
        d = dict(row.punch.verification_details or {})
        d["offline_punch_id"] = row.id
        row.punch.verification_details = d
        row.punch.save(update_fields=["verification_details"])
    if grp is not None:
        faces = [f for f in (grp.faces or []) if f.get("client_id") != row.client_id]
        faces.append({"client_id": row.client_id, "index": item.get("face_index"), "box": item.get("box"),
                      "employee_id": row.employee_id, "score": row.server_score or row.device_score,
                      "status": row.status, "reason": row.reason or None})
        grp.faces = faces
        grp.save(update_fields=["faces"])
    return row


def punch_fields(row):
    d = row.details or {}
    out = {"face_similarity": row.server_score, "face_verified": bool(row.server_score is not None),
           "selfie_name": row.selfie.name if row.selfie else None}
    for k in ("latitude", "longitude"):
        try:
            out[k] = round(float(d.get(k)), 7) if d.get(k) not in (None, "") else None
        except (TypeError, ValueError):
            out[k] = None
    return out


def punch_details(device, row):
    return {"source": "KIOSK_OFFLINE", "device_id": device.id if device else None,
            "device_name": device.name if device else None, "device_code": device.device_code if device else None,
            "identified_by": row.identified_by, "identify_score": row.server_score or row.device_score,
            "device_time": row.device_time.isoformat() if row.device_time else None,
            "synced_at": timezone.now().isoformat(), "clock_flags": row.flags or [],
            "group_id": row.group_id, "photo_provided": bool(row.selfie)}


def intake(device, items, files):
    from ..models import KioskOfflinePunch
    from ..services import get_attendance_settings
    if not isinstance(items, list) or not items:
        raise ValueError("items must be a non-empty list.")
    if len(items) > MAX_ITEMS:
        raise ValueError(f"At most {MAX_ITEMS} punches per call.")
    st = get_attendance_settings(device.organization)
    now = timezone.now()
    results, todo = [], []
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            results.append({"client_id": None, "status": "INVALID", "message": "Each item must be an object."})
            continue
        cid = str(item.get("client_id") or "").strip()
        old = KioskOfflinePunch.objects.filter(device=device, client_id=cid).first() if cid else None
        if old is not None:
            results.append(result_of(old, repeat=True))
            continue
        if cid in seen:
            results.append({"client_id": cid, "status": "INVALID", "message": "client_id sent twice in this call."})
            continue
        seen.add(cid)
        p, bad = _prepare(device, item, st, now)
        if bad:
            results.append({"client_id": cid or None, "status": "INVALID", "message": bad})
            continue
        todo.append(p)
    for p in sorted(todo, key=lambda x: x["taken"]):
        try:
            with transaction.atomic():
                row = _one(device, st, p, files, now)
            results.append(result_of(row))
        except Exception:                                      # noqa: BLE001 - one bad punch never stops the rest
            logger.exception("Kiosk offline punch failed (device %s, %s)", device.id, p["cid"])
            results.append({"client_id": p["cid"], "status": "ERROR",
                            "message": "Could not be saved now; send it again later."})
    device.last_sync_at = device.last_seen_at = timezone.now()
    device.save(update_fields=["last_sync_at", "last_seen_at"])
    counts = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    return {"results": results, "counts": counts}


# ---------------------------------------------------------------- HR review
def decide(row, approve, user, note=""):
    """Approve (apply anyway, except hard reasons) or reject one REVIEW punch. -> (ok, message)."""
    if row.status != "REVIEW":
        return False, "Only punches waiting for review can be decided."
    now = timezone.now()
    if not approve:
        row.status, row.reviewed_by, row.reviewed_at, row.review_note = "REJECTED", user, now, (note or "")[:255]
        row.save(update_fields=["status", "reviewed_by", "reviewed_at", "review_note"])
        return True, "Rejected."
    if row.employee is None:
        return False, "Employee not found."
    with transaction.atomic():
        res = merge.apply(row.employee, row.organization, row.taken_at, force=True,
                          punch_fields=punch_fields(row), details={**punch_details(row.device, row),
                                                                  "approved_by": user.id if user else None})
        if res["status"] == "REVIEW" or res["status"] == "REJECTED":
            return False, merge.LABELS.get(res["reason"], "Cannot be applied.")
        row.status, row.work_date = res["status"], res["work_date"]
        row.reviewed_by, row.reviewed_at, row.review_note = user, now, (note or "")[:255]
        if res["status"] == "APPLIED":
            row.attendance, row.punch = res["attendance"], res["punch"]
            row.details = {**(row.details or {}), "changes": res["changes"], "review_reason": row.reason}
            d = dict(res["punch"].verification_details or {})
            d["offline_punch_id"] = row.id
            res["punch"].verification_details = d
            res["punch"].save(update_fields=["verification_details"])
        row.reason = res["reason"] if res["status"] == "DUPLICATE" else row.reason
        row.save()
    return True, "Applied." if res["status"] == "APPLIED" else merge.LABELS.get(res["reason"], "Not needed.")
