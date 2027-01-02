"""
Batch 68: maintenance notices (see models.MaintenanceNotice).

check(request, route)      called for every API call (enforce.check_request). In force + this module + this app +
                           this company -> 503 {status: false, message, data: {reason: MODULE_MAINTENANCE, module,
                           until, notice_id}}. Never blocked: super admin, accounts/ (sign-in, profile),
                           subscriptions/ (incl. system-status), support/, health, admin, api docs.
status(app, org)           active and upcoming (banner) notices for one app / company.
App: KIOSK for attendance/kiosk/ routes or an X-App-Platform KIOSK_*; EMPLOYEE for EMPLOYEE_*; else ADMIN
(admin website and admin apps).
Notices are cached for 30 seconds (cleared on every save).
"""
import logging
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone
from rest_framework.exceptions import APIException

logger = logging.getLogger(__name__)
CACHE_KEY = "maintenance-notices:v1"
EXEMPT = ("accounts", "subscriptions", "support", "health", "admin", "api")
APPS = ("EMPLOYEE", "ADMIN", "KIOSK")


class MaintenanceBlocked(APIException):
    status_code = 503
    default_detail = "Under maintenance."
    default_code = "maintenance"

    def __init__(self, message, data):
        super().__init__()
        self.detail = {"status": False, "message": message, "data": data}


def clear():
    cache.delete(CACHE_KEY)


def _rows():
    rows = cache.get(CACHE_KEY)
    if rows is None:
        from .models import MaintenanceNotice
        horizon = timezone.now() - timedelta(minutes=1)
        rows = [notice_row(n) | {"_starts": n.starts_at, "_ends": n.ends_at, "_banner": n.banner_hours_before,
                                  "_orgs": [int(i) for i in (n.organization_ids or []) if str(i).isdigit()]}
                for n in MaintenanceNotice.objects.filter(is_active=True).exclude(ends_at__lt=horizon)]
        cache.set(CACHE_KEY, rows, 30)
    return rows


def module_labels():
    from .modules import LABELS
    return {"ALL": "Whole site", **LABELS}


def notice_row(n, su=False):
    labels = module_labels()
    now = timezone.now()
    state = "ENDED" if not n.is_active or (n.ends_at and n.ends_at <= now) else (
        "ACTIVE" if n.starts_at <= now else "SCHEDULED")
    row = {"id": n.id, "title": n.title, "message": n.message,
           "modules": [{"code": m, "label": labels.get(m, m)} for m in (n.modules or [])],
           "apps": n.apps or [], "starts_at": n.starts_at, "ends_at": n.ends_at, "state": state}
    if su:
        row.update({"organization_ids": n.organization_ids or [], "banner_hours_before": n.banner_hours_before,
                    "is_active": n.is_active, "ended_at": n.ended_at,
                    "created_by": (n.created_by.get_full_name() or n.created_by.username) if n.created_by_id else None,
                    "created_at": n.created_at, "updated_at": n.updated_at})
    return row


def _public(r):
    return {k: v for k, v in r.items() if not k.startswith("_")}


def app_of(request, route):
    raw = getattr(request, "_request", request)
    platform = (raw.META.get("HTTP_X_APP_PLATFORM") or "").strip().upper()
    r = (route or "").strip("/")
    if r.startswith("attendance/kiosk") or platform.startswith("KIOSK"):
        return "KIOSK"
    if platform.startswith("EMPLOYEE"):
        return "EMPLOYEE"
    return "ADMIN"


def _matches(r, app, org_id, now):
    if not (r["_starts"] <= now and (r["_ends"] is None or r["_ends"] > now)):
        return False
    if r["apps"] and app not in r["apps"]:
        return False
    orgs = r.get("_orgs")
    return not orgs or (org_id is not None and org_id in orgs)


def _kiosk_org(request):
    raw = getattr(request, "_request", request)
    scheme, _, token = (raw.META.get("HTTP_AUTHORIZATION") or "").partition(" ")
    if scheme.lower() != "device" or not token.strip():
        return None
    from app.attendance.models import AttendanceDevice
    from app.attendance.views import hash_device_token
    return AttendanceDevice.objects.filter(token_hash=hash_device_token(token.strip())) \
        .values_list("organization_id", flat=True).first()


def check(request, route):
    r = (route or "").strip("/")
    if not r or r.split("/", 1)[0] in EXEMPT:
        return
    try:
        rows = _rows()
    except Exception:                                          # noqa: BLE001 - before the migration / no cache
        return
    if not rows:
        return
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_superuser", False):
        return
    from .modules import module_for_route
    module = module_for_route(r)
    now = timezone.now()
    cands = [x for x in rows if "ALL" in [m["code"] for m in x["modules"]]
             or (module and module in [m["code"] for m in x["modules"]])]
    if not cands:
        return
    app = app_of(request, r)
    org_id = None
    if any(x.get("_orgs") for x in cands):
        if app == "KIOSK":
            org_id = _kiosk_org(request)
        elif user is not None and getattr(user, "is_authenticated", False):
            from .enforce import _organization
            org = _organization(request)
            org_id = org.id if org else None
    for x in cands:
        if _matches(x, app, org_id, now):
            until = x["_ends"]
            what = "This section" if module and "ALL" not in [m["code"] for m in x["modules"]] else "The app"
            msg = x["message"] or (f"{what} is under maintenance" + (
                f" until {timezone.localtime(until):%d %b %H:%M}." if until else "."))
            raise MaintenanceBlocked(msg, {"reason": "MODULE_MAINTENANCE", "module": module or "ALL",
                                           "notice_id": x["id"], "title": x["title"], "until": until})


def status(app=None, org_id=None):
    now = timezone.now()
    active, upcoming = [], []
    for x in _rows():
        if x["apps"] and app and app not in x["apps"]:
            continue
        orgs = x.get("_orgs")
        if orgs and (org_id is None or org_id not in orgs):
            continue
        if x["_ends"] is not None and x["_ends"] <= now:
            continue
        if x["_starts"] <= now:
            active.append(_public(x))
        elif x["_starts"] - timedelta(hours=x["_banner"] or 0) <= now:
            upcoming.append(_public(x))
    return {"active": active, "upcoming": upcoming, "server_time": now}
