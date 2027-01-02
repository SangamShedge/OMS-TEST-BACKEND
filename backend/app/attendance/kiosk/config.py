"""
Batch 68: what a kiosk does = company settings (caps) + device settings + what the phone can handle.

Three layers:
  company   AttendanceSettings.kiosk_*           admin website only
  device    AttendanceDevice kiosk_mode, ...      admin website (device/settings/) and the kiosk admin screen
                                                  (kiosk/settings/ with the device PIN) — same fields, same checks
  phone     camera, brightness, sound, ...        kept on the phone only; the config sends suggested defaults
"""
import hashlib
from datetime import timedelta
from functools import lru_cache

from django.contrib.auth.hashers import check_password, make_password
from django.db.models import Count, Max
from django.utils import timezone

HEARTBEAT_SECONDS = 300
SYNC_BATCH = 50
MAX_QUEUE = 2000
PIN_MAX_TRIES = 5
PIN_LOCK_MINUTES = 15
GROUP_MODES = ("GROUP_PHOTO", "GROUP_SESSION")
DEVICE_FIELDS = ("kiosk_mode", "max_faces", "session_seconds", "session_max_faces", "offline_enabled",
                 "offline_hours")
# Phone-only settings: the server never stores them; these are the suggested starting values.
APP_DEFAULTS = {
    "sync_retry_seconds": [30, 60, 120, 300], "delete_photos_after_sync": True, "max_queue": MAX_QUEUE,
    "sync_batch_size": SYNC_BATCH, "group_photo_max_dimension": 1920, "min_face_px": 80,
    "crop_margin": 0.4, "crop_min_px": 160, "duplicate_seconds": 120, "camera": "FRONT", "sound": True,
    "screen_timeout_seconds": 0,
}


class SettingsError(Exception):
    def __init__(self, errors, message="Validation failed.", http_status=400):
        super().__init__(message)
        self.errors, self.message, self.http_status = errors, message, http_status


# ---------------------------------------------------------------- face model (kiosk must use the same files)
@lru_cache(maxsize=1)
def face_model():
    from ..face import engine
    out = {"engine": "opencv-sface", "detector": engine.DETECTOR_MODEL.name, "recognizer": engine.RECOGNIZER_MODEL.name}
    h = hashlib.md5()
    for p in (engine.DETECTOR_MODEL, engine.RECOGNIZER_MODEL):
        try:
            h.update(hashlib.md5(p.read_bytes()).hexdigest().encode())
        except OSError:
            h.update(p.name.encode())
    out["version"] = h.hexdigest()[:12]
    return out


# ---------------------------------------------------------------- effective settings
def suggestion_from_speed(face_ms):
    """Faces the phone can check in about half a second (1-25), None when unknown."""
    try:
        ms = float(face_ms)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    return max(1, min(25, int(500 // ms)))


def company_caps(st):
    face_on = bool(getattr(st, "kiosk_face_identify", False))
    return {
        "face_identify": face_on,
        "offline_allowed": face_on and bool(getattr(st, "kiosk_offline_enabled", False)),
        "offline_max_hours": int(getattr(st, "kiosk_offline_max_hours", 24) or 24),
        "sync_deadline_days": int(getattr(st, "kiosk_sync_deadline_days", 7) or 7),
        "group_allowed": face_on and bool(getattr(st, "kiosk_group_enabled", False)),
        "group_max_faces": int(getattr(st, "kiosk_group_max_faces", 5) or 5),
        "session_max_faces": int(getattr(st, "kiosk_session_max_faces", 15) or 15),
    }


def effective(device, st=None):
    """What this device really does now (device values limited by the company caps and the phone)."""
    from ..services import get_attendance_settings
    st = st or get_attendance_settings(device.organization)
    caps = company_caps(st)
    mode = device.kiosk_mode or "SINGLE"
    notes = []
    if mode in GROUP_MODES and not caps["group_allowed"]:
        mode = "SINGLE"
        notes.append("Group capture is off for the company: single mode used.")
    if mode == "WALK_PAST" and not caps["face_identify"]:
        mode = "SINGLE"
        notes.append("Face identification is off for the company: single mode used.")
    phone = device.suggested_faces
    faces = min(device.max_faces or 1, caps["group_max_faces"])
    session_faces = min(device.session_max_faces or 1, caps["session_max_faces"])
    if phone:
        faces, session_faces = min(faces, phone), min(session_faces, phone)
    offline = caps["offline_allowed"] and bool(device.offline_enabled)
    hours = min(device.offline_hours or 1, caps["offline_max_hours"])
    return {"kiosk_mode": mode, "max_faces": faces if mode == "GROUP_PHOTO" else 1,
            "session_seconds": int(device.session_seconds or 12),
            "session_max_faces": session_faces if mode == "GROUP_SESSION" else 1,
            "offline_enabled": offline, "offline_hours": hours if offline else 0, "notes": notes}


def offline_valid_until(device, st=None, now=None):
    eff = effective(device, st)
    if not eff["offline_enabled"]:
        return None
    return (now or timezone.now()) + timedelta(hours=eff["offline_hours"])


def device_settings(device, st=None):
    """Same answer for device/settings/ (#A) and kiosk/settings/ (#KIOSK)."""
    from ..services import get_attendance_settings
    st = st or get_attendance_settings(device.organization)
    return {
        "device": {"id": device.id, "name": device.name, "device_code": device.device_code,
                   "branch": {"id": device.branch_id, "name": device.branch.name} if device.branch_id else None},
        "settings": {f: getattr(device, f) for f in DEVICE_FIELDS},
        "effective": effective(device, st),
        "company": company_caps(st),
        "suggested_faces": device.suggested_faces,
        "pin_set": bool(device.admin_pin_hash),
        "mode_choices": [{"value": v, "label": lbl} for v, lbl in device.KIOSK_MODE_CHOICES],
        "settings_changed_at": device.settings_changed_at,
    }


def _as_bool(v):
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    raise ValueError


def update_device_settings(device, data, st=None, allow_pin=False):
    """Validate and save the device fields present in data. Returns {field: [old, new]} (empty = nothing changed).
    allow_pin: admin website only ("admin_pin": "1234" to set, "" to remove)."""
    from ..services import get_attendance_settings
    st = st or get_attendance_settings(device.organization)
    caps = company_caps(st)
    errors, new = {}, {}
    ranges = {"max_faces": (1, caps["group_max_faces"]), "session_seconds": (5, 30),
              "session_max_faces": (1, caps["session_max_faces"]), "offline_hours": (1, caps["offline_max_hours"])}
    for f in DEVICE_FIELDS:
        if f not in data:
            continue
        v = data.get(f)
        if f == "kiosk_mode":
            v = str(v or "").upper()
            if v not in dict(device.KIOSK_MODE_CHOICES):
                errors[f] = ["Choose SINGLE, WALK_PAST, GROUP_PHOTO or GROUP_SESSION."]
            elif v in GROUP_MODES and not caps["group_allowed"]:
                errors[f] = ["Group capture is off for the company (attendance settings)."]
            elif v == "WALK_PAST" and not caps["face_identify"]:
                errors[f] = ["Walk-past needs face identification on (attendance settings)."]
        elif f == "offline_enabled":
            try:
                v = _as_bool(v)
            except ValueError:
                errors[f] = ["true or false."]
        else:
            lo, hi = ranges[f]
            try:
                v = int(v)
            except (TypeError, ValueError):
                errors[f] = ["Must be a number."]
                continue
            if not lo <= v <= hi:
                errors[f] = [f"Between {lo} and {hi}" + (" (company limit)." if f != "session_seconds" else ".")]
        if f not in errors:
            new[f] = v
    pin = None
    if allow_pin and "admin_pin" in data:
        pin = str(data.get("admin_pin") or "").strip()
        if pin and not (pin.isdigit() and 4 <= len(pin) <= 8):
            errors["admin_pin"] = ["4 to 8 digits, or empty to remove."]
    if errors:
        raise SettingsError(errors)
    changes = {f: [getattr(device, f), v] for f, v in new.items() if getattr(device, f) != v}
    for f, (_old, v) in changes.items():
        setattr(device, f, v)
    if pin is not None:
        device.admin_pin_hash = make_password(pin) if pin else ""
        device.pin_failed, device.pin_locked_until = 0, None
        changes["admin_pin"] = ["***", "set" if pin else "removed"]
    if changes:
        device.settings_changed_at = timezone.now()
        device.save()
    return changes


def check_pin(device, pin):
    """None when the PIN is right; else SettingsError (403 no PIN / 423 locked / 403 wrong)."""
    now = timezone.now()
    if not device.admin_pin_hash:
        raise SettingsError({"reason": ["NO_PIN"]}, "No PIN set for this kiosk. Set it on the admin website.", 403)
    if device.pin_locked_until and device.pin_locked_until > now:
        mins = max(int((device.pin_locked_until - now).total_seconds() // 60) + 1, 1)
        raise SettingsError({"reason": ["PIN_LOCKED"]}, f"Too many wrong PINs. Try again in {mins} minutes.", 423)
    if not check_password(str(pin or ""), device.admin_pin_hash):
        device.pin_failed += 1
        if device.pin_failed >= PIN_MAX_TRIES:
            device.pin_failed, device.pin_locked_until = 0, now + timedelta(minutes=PIN_LOCK_MINUTES)
        device.save(update_fields=["pin_failed", "pin_locked_until"])
        raise SettingsError({"reason": ["WRONG_PIN"]}, "Wrong PIN.", 403)
    if device.pin_failed:
        device.pin_failed = 0
        device.save(update_fields=["pin_failed"])


# ---------------------------------------------------------------- versions
def config_version(st, device=None):
    keys = ("attendance_mode", "photo_required", "location_required", "kiosk_face_identify", "kiosk_match_scope",
            "kiosk_liveness_required", "kiosk_code_fallback", "kiosk_identify_threshold", "kiosk_identify_margin",
            "kiosk_undo_seconds", "kiosk_offline_enabled", "kiosk_offline_max_hours", "kiosk_sync_deadline_days",
            "kiosk_group_enabled", "kiosk_group_max_faces", "kiosk_session_max_faces")
    raw = "|".join(str(getattr(st, k, "")) for k in keys)
    if device is not None:
        raw += "|" + "|".join(str(getattr(device, f, "")) for f in DEVICE_FIELDS) + f"|{device.suggested_faces}"
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


def roster_scope(device, st):
    return device.branch_id if getattr(st, "kiosk_match_scope", "BRANCH") == "BRANCH" else None


def roster_version(device, st=None):
    """Changes when anyone in the kiosk's staff list changes (joins, leaves, photo / signature, name)."""
    from app.employees.models import Employee
    from ..face.identify import ACTIVE_STATUSES
    from ..models import FaceEmbedding
    from ..services import get_attendance_settings
    st = st or get_attendance_settings(device.organization)
    if not getattr(st, "kiosk_face_identify", False):
        return None
    branch_id = roster_scope(device, st)
    emps = Employee.objects.filter(organization=device.organization)
    sigs = FaceEmbedding.objects.filter(organization=device.organization)
    if branch_id:
        emps, sigs = emps.filter(branch_id=branch_id), sigs.filter(employee__branch_id=branch_id)
    a = emps.aggregate(m=Max("updated_at"), n=Count("id"))
    active = emps.filter(is_active=True, employment_status__in=ACTIVE_STATUSES).count()
    b = sigs.aggregate(m=Max("updated_at"), n=Count("id"))
    raw = f"{a['m']}|{a['n']}|{active}|{b['m']}|{b['n']}|{face_model()['version']}"
    return hashlib.sha1(raw.encode()).hexdigest()[:12]


# ---------------------------------------------------------------- full config
def kiosk_config(device, request=None):
    from ..face import identify as _fi
    from ..services import get_attendance_settings
    org = device.organization
    st = get_attendance_settings(org)
    face_on = bool(getattr(st, "kiosk_face_identify", False))
    branch_id = roster_scope(device, st)
    idx = _fi.status(org, branch_id) if face_on else None
    eff = effective(device, st)
    caps = company_caps(st)
    out = {
        "punch_allowed": getattr(st, "attendance_mode", "PUNCH") != "MANUAL",
        "photo_required": bool(st.photo_required), "location_required": bool(st.location_required),
        "face_identify": {
            "enabled": face_on, "employee_code_fallback": bool(getattr(st, "kiosk_code_fallback", True)),
            "match_scope": "BRANCH" if branch_id else "COMPANY",
            "liveness_required": bool(getattr(st, "kiosk_liveness_required", True)),
            "undo_seconds": int(getattr(st, "kiosk_undo_seconds", 30) or 0),
            "index_ready": bool(idx and idx["index_ready"]), "ready": idx["ready"] if idx else 0,
            "missing": (idx["not_built"] + len([p for p in idx["problems"] if p["status"] != "NOT_BUILT"])) if idx else 0,
            # batch 68: the same limits the server uses, for matching on the phone
            "threshold": float(st.kiosk_identify_threshold) / 100.0, "margin": float(st.kiosk_identify_margin) / 100.0,
            "model": face_model() if face_on else None,
        },
        "punch_types": ["AUTO", "CHECK_IN", "CHECK_OUT"] if face_on else ["CHECK_IN", "CHECK_OUT"],
        "selfie": {"max_bytes": 8 * 1024 * 1024, "max_dimension": 1280, "one_face": True},
        # batch 68
        "device": {"settings": {f: getattr(device, f) for f in DEVICE_FIELDS}, "effective": eff,
                   "suggested_faces": device.suggested_faces, "pin_set": bool(device.admin_pin_hash)},
        "offline": {"enabled": eff["offline_enabled"], "hours": eff["offline_hours"],
                    "valid_until": offline_valid_until(device, st),
                    "sync_deadline_days": caps["sync_deadline_days"], "batch_size": SYNC_BATCH,
                    "max_queue": MAX_QUEUE},
        "group": {"allowed": caps["group_allowed"], "mode": eff["kiosk_mode"], "max_faces": eff["max_faces"],
                  "session_seconds": eff["session_seconds"], "session_max_faces": eff["session_max_faces"]},
        "heartbeat_seconds": HEARTBEAT_SECONDS,
        "app_defaults": APP_DEFAULTS,
        "roster_version": roster_version(device, st),
        "server_time": timezone.now(),
        "config_version": config_version(st, device),
    }
    if request is not None:
        try:
            from app.accounts.app_versions import check
            raw = getattr(request, "_request", request)
            out["app_update"] = check(raw.META.get("HTTP_X_APP_PLATFORM"), raw.META.get("HTTP_X_APP_VERSION"))
        except Exception:                                      # noqa: BLE001
            out["app_update"] = None
    return out


# ---------------------------------------------------------------- heartbeat
HEALTH_KEYS = ("app_version", "pending_count", "oldest_pending_at", "storage_free_mb", "phone_model", "face_ms",
               "camera_mp", "offline_since", "os_version", "battery")


def heartbeat(device, data, ip=None):
    now = timezone.now()
    health = {k: data.get(k) for k in HEALTH_KEYS if data.get(k) not in (None, "")}
    for k in ("pending_count", "storage_free_mb", "camera_mp", "battery"):
        if k in health:
            try:
                health[k] = int(float(health[k]))
            except (TypeError, ValueError):
                health.pop(k)
    if "face_ms" in health:
        try:
            health["face_ms"] = round(float(health["face_ms"]), 1)
        except (TypeError, ValueError):
            health.pop("face_ms")
    for k in list(health):
        if isinstance(health[k], str):
            health[k] = health[k][:80]
    device.health = health
    device.last_heartbeat_at = device.last_seen_at = now
    if ip:
        device.last_ip = ip
    fields = ["health", "last_heartbeat_at", "last_seen_at", "last_ip"]
    if "face_ms" in health:
        device.suggested_faces = suggestion_from_speed(health["face_ms"])
        fields.append("suggested_faces")
    device.save(update_fields=fields)
    from ..services import get_attendance_settings
    st = get_attendance_settings(device.organization)
    return {"config_version": config_version(st, device), "roster_version": roster_version(device, st),
            "server_time": now, "heartbeat_seconds": HEARTBEAT_SECONDS,
            "offline_valid_until": offline_valid_until(device, st, now), "wipe": False}
