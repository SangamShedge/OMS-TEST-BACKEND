"""
Audit log (batch 41). All POST, envelope {status, message, data, errors?} (export returns a CSV file).

  #A  list/  detail/  record-history/  summary/  logins/     perm: audit.view
      export/                                                perm: audit.export
  #E  my/activity/                                           my own sign-ins
  #SU su/list/                                               every company (filter organization_id / "none")

Entries are read-only. Values such as bank account, PAN, Aadhaar and UPI are masked when read.
"""
import csv
from datetime import date, datetime, time, timedelta

from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status

from common.pagination import PaginationError, paginate
from common.permissions import OrgAPIView, RequiredPermsMixin
from common.services import get_user_organization

from .models import ActivityLog

LOGIN_ACTIONS = ("LOGIN", "LOGIN_FAILED", "LOGOUT", "PASSWORD_CHANGE")
MASK_KEYS = {"bank_account_number", "account_number", "aadhaar", "aadhaar_number", "pan", "pan_number", "upi_id",
             "uan_number", "esic_number", "esi_number", "ifsc_account", "card_number", "cvv"}
MAX_EXPORT_ROWS = 50000
MAX_EXPORT_DAYS = 93


# ---------------- helpers

def mask(value):
    s = str(value or "")
    return s if not s or s == "********" else ("*" * max(len(s) - 4, 4)) + s[-4:]


def masked(data):
    if isinstance(data, dict):
        return {k: (mask(v) if str(k).lower() in MASK_KEYS and isinstance(v, (str, int)) else masked(v))
                for k, v in data.items()}
    if isinstance(data, list):
        return [masked(x) for x in data]
    return data


def changes(old, new):
    """[{field, old, new}] for fields that differ (top level)."""
    if not isinstance(old, dict) and not isinstance(new, dict):
        return []
    old, new = old if isinstance(old, dict) else {}, new if isinstance(new, dict) else {}
    out = []
    for k in sorted(set(old) | set(new)):
        if old.get(k) != new.get(k):
            out.append({"field": k, "old": old.get(k), "new": new.get(k)})
    return out


def device(ua):
    ua = ua or ""
    low = ua.lower()
    if "dart" in low or "okhttp" in low or "cfnetwork" in low:
        app = "Mobile app"
    elif "postman" in low:
        app = "Postman"
    elif "edg/" in low:
        app = "Edge"
    elif "chrome/" in low:
        app = "Chrome"
    elif "firefox/" in low:
        app = "Firefox"
    elif "safari/" in low:
        app = "Safari"
    else:
        app = "Other" if ua else ""
    osname = ("Android" if "android" in low else "iOS" if ("iphone" in low or "ipad" in low or "ios" in low)
              else "Windows" if "windows" in low else "macOS" if "mac os" in low else "Linux" if "linux" in low else "")
    return " on ".join(x for x in (app, osname) if x) or None


def _people(organization, user_ids):
    from app.employees.models import Employee
    qs = Employee.objects.filter(user_id__in=[u for u in user_ids if u])
    if organization is not None:
        qs = qs.filter(organization=organization)
    return {e.user_id: e for e in qs}


def row(e, people):
    u = e.user
    emp = people.get(e.user_id)
    return {"id": e.id, "created_at": e.created_at, "action": e.action, "action_label": e.get_action_display(),
            "module": e.module, "object_type": e.object_type, "object_id": e.object_id, "description": e.description,
            "user": ({"id": u.id, "username": u.username, "name": (u.get_full_name() or u.username),
                      "employee_id": emp.id if emp else None, "employee_code": emp.employee_code if emp else None}
                     if u else None),
            "ip_address": e.ip_address, "device": device(e.user_agent),
            "has_changes": bool(e.old_data or e.new_data)}


def detail_row(e, people):
    r = row(e, people)
    old, new = masked(e.old_data), masked(e.new_data)
    r.update({"old_data": old, "new_data": new, "changes": changes(old, new), "user_agent": e.user_agent,
              "request_method": e.request_method, "request_path": e.request_path,
              "organization_id": e.organization_id})
    return r


def _day(value, field, end=False):
    try:
        d = date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise ValueError(f"{field}: use YYYY-MM-DD.")
    return timezone.make_aware(datetime.combine(d, time.max if end else time.min))


def apply_filters(qs, data):
    """Common filters; raises ValueError with a message for bad dates."""
    if data.get("module"):
        qs = qs.filter(module__iexact=str(data["module"]))
    if data.get("action"):
        acts = data["action"] if isinstance(data["action"], list) else [data["action"]]
        qs = qs.filter(action__in=[str(a).upper() for a in acts])
    if data.get("user_id"):
        qs = qs.filter(user_id=data["user_id"])
    if data.get("employee_id"):
        from app.employees.models import Employee
        uid = Employee.objects.filter(id=data["employee_id"]).values_list("user_id", flat=True).first()
        qs = qs.filter(user_id=uid) if uid else qs.none()
    if data.get("object_type"):
        qs = qs.filter(object_type__iexact=str(data["object_type"]))
    if data.get("object_id") not in (None, ""):
        qs = qs.filter(object_id=str(data["object_id"]))
    if data.get("ip_address"):
        qs = qs.filter(ip_address=str(data["ip_address"]))
    if data.get("date_from"):
        qs = qs.filter(created_at__gte=_day(data["date_from"], "date_from"))
    if data.get("date_to"):
        qs = qs.filter(created_at__lte=_day(data["date_to"], "date_to", end=True))
    if data.get("search"):
        t = str(data["search"]).strip()
        qs = qs.filter(Q(description__icontains=t) | Q(request_path__icontains=t) | Q(user__username__icontains=t)
                       | Q(user__first_name__icontains=t) | Q(object_id=t))
    return qs


class AuditBase(RequiredPermsMixin, OrgAPIView):

    def org(self, request):
        return get_user_organization(request)

    def entries(self, organization):
        return ActivityLog.objects.filter(organization=organization).select_related("user")

    def listing(self, request, qs, organization, message):
        try:
            qs = apply_filters(qs, request.data)
            rows, pagination = paginate(request, qs.order_by("-created_at", "-id"))
        except (ValueError, PaginationError) as exc:
            return self.fail(str(exc))
        rows = list(rows)
        people = _people(organization, {e.user_id for e in rows})
        resp = self.ok(message, [row(e, people) for e in rows])
        if pagination:
            resp.data["pagination"] = pagination
        return resp


# ---------------- company admin

class AuditListAPIView(AuditBase):
    """#A {module, action (one or a list), user_id, employee_id, object_type, object_id, ip_address,
    date_from, date_to, search, page, page_size}"""
    required_perms = ("audit.view",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        return self.listing(request, self.entries(organization), organization, "Audit log fetched successfully.")


class AuditDetailAPIView(AuditBase):
    """#A {log_id} -> entry with before / after (masked) and the changed fields."""
    required_perms = ("audit.view",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        e = self.entries(organization).filter(id=request.data.get("log_id") or 0).first()
        if e is None:
            return self.fail("Audit entry not found.", http_status=status.HTTP_404_NOT_FOUND)
        return self.ok("Audit entry fetched successfully.", detail_row(e, _people(organization, [e.user_id])))


class RecordHistoryAPIView(AuditBase):
    """#A {object_type, object_id} -> every entry for one record, oldest first, with changes (History tab)."""
    required_perms = ("audit.view",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ot, oid = request.data.get("object_type"), request.data.get("object_id")
        if not ot or oid in (None, ""):
            return self.fail("Validation failed.", {"object_type": ["Required."], "object_id": ["Required."]})
        qs = self.entries(organization).filter(object_type__iexact=str(ot), object_id=str(oid)).order_by("created_at", "id")[:500]
        rows = list(qs)
        people = _people(organization, {e.user_id for e in rows})
        out = []
        for e in rows:
            r = row(e, people)
            r["changes"] = changes(masked(e.old_data), masked(e.new_data))
            out.append(r)
        return self.ok("Record history fetched successfully.", {"object_type": ot, "object_id": str(oid), "entries": out})


class AuditSummaryAPIView(AuditBase):
    """#A {date_from, date_to} (default: last 7 days) -> totals by action / module / user / day, sign-ins,
    failed sign-ins with the busiest IP addresses."""
    required_perms = ("audit.view",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        today = timezone.localdate()
        data = dict(request.data)
        data.setdefault("date_from", str(today - timedelta(days=6)))
        data.setdefault("date_to", str(today))
        try:
            qs = apply_filters(self.entries(organization), {"date_from": data["date_from"], "date_to": data["date_to"]})
        except ValueError as exc:
            return self.fail(str(exc))
        by_user = list(qs.exclude(user=None).values("user_id", "user__username", "user__first_name", "user__last_name")
                       .annotate(n=Count("id")).order_by("-n")[:10])
        failed = qs.filter(action="LOGIN_FAILED")
        return self.ok("Audit summary.", {
            "date_from": data["date_from"], "date_to": data["date_to"], "total": qs.count(),
            "by_action": {r["action"]: r["n"] for r in qs.values("action").annotate(n=Count("id"))},
            "by_module": [{"module": r["module"], "count": r["n"]}
                          for r in qs.values("module").annotate(n=Count("id")).order_by("-n")[:15]],
            "top_users": [{"user_id": r["user_id"], "username": r["user__username"],
                           "name": f"{r['user__first_name'] or ''} {r['user__last_name'] or ''}".strip() or r["user__username"],
                           "count": r["n"]} for r in by_user],
            "by_day": [{"date": r["d"], "count": r["n"]}
                       for r in qs.annotate(d=TruncDate("created_at")).values("d").annotate(n=Count("id")).order_by("d")],
            "sign_ins": qs.filter(action="LOGIN").count(),
            "failed_sign_ins": failed.count(),
            "failed_by_ip": [{"ip_address": r["ip_address"], "count": r["n"]}
                             for r in failed.exclude(ip_address=None).values("ip_address").annotate(n=Count("id")).order_by("-n")[:5]],
        })


class LoginHistoryAPIView(AuditBase):
    """#A {user_id | employee_id, failed_only, date_from, date_to, page} sign-in, failed sign-in, sign-out,
    password change."""
    required_perms = ("audit.view",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        qs = self.entries(organization).filter(action__in=LOGIN_ACTIONS)
        if request.data.get("failed_only") is True:
            qs = qs.filter(action="LOGIN_FAILED")
        return self.listing(request, qs, organization, "Sign-in history fetched successfully.")


class AuditExportAPIView(AuditBase):
    """#A CSV of the log for a date range (at most 93 days, 50,000 rows), same filters as list/."""
    required_perms = ("audit.export",)

    def post(self, request):
        from app.audit.services import log_activity
        organization, err = self.org(request)
        if err:
            return err
        d = request.data
        if not d.get("date_from") or not d.get("date_to"):
            return self.fail("Validation failed.", {"date_from": ["Required."], "date_to": ["Required."]})
        try:
            start, end = date.fromisoformat(str(d["date_from"])), date.fromisoformat(str(d["date_to"]))
        except ValueError:
            return self.fail("Validation failed.", {"date_from": ["Use YYYY-MM-DD."]})
        if end < start or (end - start).days > MAX_EXPORT_DAYS:
            return self.fail(f"Choose a range of at most {MAX_EXPORT_DAYS} days.")
        try:
            qs = apply_filters(self.entries(organization), d).order_by("created_at", "id")
        except ValueError as exc:
            return self.fail(str(exc))
        total = qs.count()
        if total > MAX_EXPORT_ROWS:
            return self.fail(f"{total} entries match; narrow the filters (at most {MAX_EXPORT_ROWS}).")
        rows = list(qs)
        people = _people(organization, {e.user_id for e in rows})
        resp = HttpResponse(content_type="text/csv; charset=utf-8")
        resp["Content-Disposition"] = f'attachment; filename="audit_{start}_{end}.csv"'
        resp.write("﻿")
        w = csv.writer(resp)
        w.writerow(["Time", "User", "Employee code", "Action", "Module", "Record type", "Record id", "Description",
                    "Changed fields", "IP address", "Device"])
        for e in rows:
            emp = people.get(e.user_id)
            ch = changes(masked(e.old_data), masked(e.new_data))
            w.writerow([timezone.localtime(e.created_at).strftime("%Y-%m-%d %H:%M:%S"),
                        (e.user.get_full_name() or e.user.username) if e.user else "",
                        emp.employee_code if emp else "", e.action, e.module or "", e.object_type or "",
                        e.object_id or "", e.description or "", ", ".join(c["field"] for c in ch),
                        e.ip_address or "", device(e.user_agent) or ""])
        log_activity(request=request, action="DOWNLOAD", module="AUDIT", object_type="ActivityLog",
                     description=f"Audit export {start} to {end} ({total} rows)", organization=organization)
        return resp


# ---------------- employee

class MyActivityAPIView(OrgAPIView):
    """#E My last 30 sign-ins / sign-outs / failed sign-ins / password changes ("Was this you?")."""

    def post(self, request):
        qs = (ActivityLog.objects.filter(user=request.user, action__in=LOGIN_ACTIONS)
              .order_by("-created_at", "-id")[:30])
        return self.ok("Your recent activity.", [
            {"id": e.id, "created_at": e.created_at, "action": e.action, "action_label": e.get_action_display(),
             "ip_address": e.ip_address, "device": device(e.user_agent)} for e in qs])


# ---------------- super admin

class SuAuditListAPIView(AuditBase):
    """#SU Every company: same filters as list/ plus organization_id (an id, or "none" for platform-level entries)."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not (request.user and request.user.is_authenticated and request.user.is_superuser):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("Super admin only.")

    def post(self, request):
        qs = ActivityLog.objects.select_related("user", "organization")
        oid = request.data.get("organization_id")
        if oid == "none":
            qs = qs.filter(organization__isnull=True)
        elif oid:
            qs = qs.filter(organization_id=oid)
        try:
            qs = apply_filters(qs, request.data)
            rows, pagination = paginate(request, qs.order_by("-created_at", "-id"))
        except (ValueError, PaginationError) as exc:
            return self.fail(str(exc))
        rows = list(rows)
        people = _people(None, {e.user_id for e in rows})
        out = []
        for e in rows:
            r = row(e, people)
            r["organization"] = {"id": e.organization_id, "name": e.organization.organization_name} if e.organization_id else None
            out.append(r)
        resp = self.ok("Audit log fetched successfully.", out)
        if pagination:
            resp.data["pagination"] = pagination
        return resp
