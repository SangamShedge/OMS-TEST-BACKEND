"""
Platform support (batch 34). All POST, envelope {status, message, data, errors?}.
  #A   options/  tickets/create/  tickets/list/  tickets/detail/  tickets/reply/  tickets/close/  tickets/rate/
       (owner always; support.raise = own tickets; support.view_all = all of the organization's)
  #SU  su/tickets/list/  su/tickets/detail/  su/tickets/reply/  su/tickets/assign/  su/tickets/update/
       su/summary/  su/settings/
Create / reply accept multipart: "attachments" (up to 5 files) or "attachment".
"""
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db.models import Avg, Count, F, Q
from django.utils import timezone
from rest_framework import status

from app.audit.services import log_activity
from common.pagination import PaginationError, paginate
from common.permissions import OrgAPIView, has_perm, is_org_owner
from common.services import get_user_organization

from . import services as svc
from .models import PlatformTicket

User = get_user_model()


def _name(u):
    return (u.get_full_name() or u.username) if u else None


def _url(key):
    try:
        from common.s3_utils import get_s3_file_url
        return get_s3_file_url(key)
    except Exception:
        return None


def _att(a):
    return {"id": a.id, "file_name": a.file_name, "file_size": a.file_size, "content_type": a.content_type,
            "url": _url(a.file_key), "created_at": a.created_at}


def ticket_row(t, support=False):
    overdue, kind = svc.overdue_info(t)
    row = {
        "id": t.id, "number": t.number, "subject": t.subject, "category": t.category,
        "category_label": t.get_category_display(), "priority": t.priority, "status": t.status,
        "status_label": t.get_status_display(), "module": t.module, "source": t.source,
        "raised_by": {"id": t.raised_by_id, "name": _name(t.raised_by)} if t.raised_by_id else None,
        "assigned_to_name": _name(t.assigned_to), "first_response_due": t.first_response_due,
        "resolution_due": t.resolution_due, "first_responded_at": t.first_responded_at,
        "resolved_at": t.resolved_at, "closed_at": t.closed_at, "closed_reason": t.closed_reason,
        "is_overdue": overdue, "overdue_type": kind, "rating": t.rating, "created_at": t.created_at,
        "last_activity_at": t.last_activity_at,
    }
    if support:
        row["organization"] = {"id": t.organization_id, "name": t.organization.organization_name}
        row["assigned_to"] = t.assigned_to_id
    row["request_details"] = t.request_details or None          # batch 59
    return row


def _cleanup_preview(t):
    """Batch 59: storage clean-up request -> what a clean-up of that company would delete, per type."""
    d = t.request_details or {}
    if t.category != "STORAGE" or not d.get("types"):
        return None
    from app.storage_manager import services as storage
    out = []
    for cat in d.get("types") or []:
        try:
            p = storage.preview(cat, d.get("older_than_days"), t.organization_id)
            out.append({"category": cat, "label": storage.label_for(cat), "files": p.get("files"),
                        "estimated_bytes": p.get("estimated_bytes"),
                        "run_with": {"category": cat, "older_than_days": d.get("older_than_days"),
                                     "organization_id": t.organization_id, "confirm": True}})
        except Exception as exc:                                   # noqa: BLE001
            out.append({"category": cat, "error": str(exc)[:200]})
    return out


def ticket_detail(t, support=False):
    st = svc.get_settings()
    row = ticket_row(t, support)
    msgs = t.messages.select_related("author").prefetch_related("attachments")
    if not support:
        msgs = msgs.filter(is_internal=False)
    now = timezone.now()
    row.update({
        "description": t.description, "page_url": t.page_url, "app_version": t.app_version,
        "rating_feedback": t.rating_feedback,
        "attachments": [_att(a) for a in t.attachments.filter(message__isnull=True)],
        "messages": [{"id": m.id, "author_name": _name(m.author), "from_support": m.from_support,
                      **({"is_internal": m.is_internal} if support else {}), "body": m.body,
                      "created_at": m.created_at, "attachments": [_att(a) for a in m.attachments.all()]}
                     for m in msgs],
        "can_reply": t.status != "CLOSED",
        "can_reopen": t.status == "RESOLVED" or (t.status == "CLOSED" and t.closed_at is not None
                                                  and now - t.closed_at <= timedelta(days=st.auto_close_days)),
        "can_rate": t.status in ("RESOLVED", "CLOSED"),
    })
    if support:
        o = t.organization
        row["organization"].update({"owner_name": _name(o.owner), "owner_email": o.owner.email if o.owner_id else None,
                                    "owner_mobile": getattr(o.owner, "mobile", None) if o.owner_id else None})
    return row


def _files(request):
    files = list(request.FILES.getlist("attachments")) if hasattr(request, "FILES") else []
    if hasattr(request, "FILES") and request.FILES.get("attachment"):
        files.append(request.FILES.get("attachment"))
    return files


def _parse_day(value, field):
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise svc.SupportError("Validation failed.", {field: ["Use YYYY-MM-DD."]})


# =========================================================
# CUSTOMER SIDE (#A)
# =========================================================

class CustomerBase(OrgAPIView):

    def access(self, request):
        """(organization, can_view_all, error)."""
        organization, err = get_user_organization(request)
        if err:
            return None, False, err
        all_ = is_org_owner(request.user, organization) or has_perm(request, organization, "support.view_all")
        if not (all_ or has_perm(request, organization, "support.raise")):
            return None, False, self.fail("You do not have permission to contact platform support.",
                                          http_status=status.HTTP_403_FORBIDDEN)
        return organization, all_, None

    def visible(self, request, organization, all_):
        qs = PlatformTicket.objects.filter(organization=organization).select_related(
            "raised_by", "assigned_to", "organization", "organization__owner")
        return qs if all_ else qs.filter(raised_by=request.user)

    def get_ticket(self, request, organization, all_):
        t = self.visible(request, organization, all_).filter(id=request.data.get("ticket_id") or 0).first()
        if t is None:
            return None, self.fail("Ticket not found.", http_status=status.HTTP_404_NOT_FOUND)
        return t, None

    def error(self, exc):
        return self.fail(str(exc), exc.errors, http_status=exc.http_status)

    def audit(self, request, t, description):
        try:
            log_activity(request=request, action="UPDATE", module="PLATFORM_SUPPORT", object_type="PlatformTicket",
                         object_id=t.id, description=description)
        except Exception:
            pass


class OptionsAPIView(CustomerBase):
    """#A Form choices, response targets and what I may do."""

    def post(self, request):
        organization, all_, err = self.access(request)
        if err:
            return err
        st = svc.get_settings()
        return self.ok("Support options fetched.", {
            "categories": [{"code": k, "label": v} for k, v in PlatformTicket.CATEGORY_CHOICES],
            "priorities": [{"code": k, "label": v, "first_response_hours": st.first_response_hours.get(k),
                            "resolution_hours": st.resolution_hours.get(k)} for k, v in PlatformTicket.PRIORITY_CHOICES],
            "sources": [{"code": k, "label": v} for k, v in PlatformTicket.SOURCE_CHOICES],
            "can_view_all": all_, "max_files": svc.MAX_FILES, "max_file_mb": svc.MAX_FILE_MB,
            "allowed_extensions": sorted(svc.ALLOWED_EXT), "auto_close_days": st.auto_close_days,
        })


class TicketCreateAPIView(CustomerBase):
    """#A Raise a ticket to platform support (JSON or multipart)."""

    def post(self, request):
        organization, all_, err = self.access(request)
        if err:
            return err
        try:
            t = svc.create_ticket(organization, request.user, request.data, _files(request))
        except svc.SupportError as exc:
            return self.error(exc)
        self.audit(request, t, f"platform ticket {t.number} raised")
        t = PlatformTicket.objects.select_related("raised_by", "assigned_to", "organization",
                                                  "organization__owner").get(pk=t.pk)
        return self.ok(f"Ticket {t.number} raised; our team will respond soon.", ticket_detail(t),
                       status.HTTP_201_CREATED)


class TicketListAPIView(CustomerBase):
    """#A My tickets (or all of the organization's with support.view_all). Filters status, category, search."""

    def post(self, request):
        organization, all_, err = self.access(request)
        if err:
            return err
        qs = self.visible(request, organization, all_)
        st = request.data.get("status")
        if st == "OPEN_ANY":
            qs = qs.filter(status__in=svc.OPEN_STATUSES)
        elif st:
            qs = qs.filter(status=str(st).upper())
        if request.data.get("category"):
            qs = qs.filter(category=str(request.data.get("category")).upper())
        if request.data.get("search"):
            s = str(request.data.get("search")).strip()
            qs = qs.filter(Q(subject__icontains=s) | Q(number__codecontains=s))
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        body = self.ok("Tickets fetched successfully.", [ticket_row(t) for t in rows])
        body.data["can_view_all"] = all_
        if pagination:
            body.data["pagination"] = pagination
        return body


class TicketDetailAPIView(CustomerBase):
    """#A Ticket with the conversation (internal notes hidden)."""

    def post(self, request):
        organization, all_, err = self.access(request)
        if err:
            return err
        t, err = self.get_ticket(request, organization, all_)
        if err:
            return err
        return self.ok("Ticket fetched successfully.", ticket_detail(t))


class TicketReplyAPIView(CustomerBase):
    """#A Reply (JSON or multipart). Replying to waiting / resolved puts it back with support."""

    def post(self, request):
        organization, all_, err = self.access(request)
        if err:
            return err
        t, err = self.get_ticket(request, organization, all_)
        if err:
            return err
        try:
            svc.customer_reply(t, request.user, request.data.get("body"), _files(request))
        except svc.SupportError as exc:
            return self.error(exc)
        t.refresh_from_db()
        return self.ok("Reply sent.", ticket_detail(t))


class TicketCloseAPIView(CustomerBase):
    """#A action "close" (any open ticket) or "reopen" (resolved, or closed within the auto-close days)."""

    def post(self, request):
        organization, all_, err = self.access(request)
        if err:
            return err
        t, err = self.get_ticket(request, organization, all_)
        if err:
            return err
        action = str(request.data.get("action") or "close").lower()
        if action == "close":
            if t.status == "CLOSED":
                return self.fail("The ticket is already closed.")
            svc.change_status(t, request.user, "CLOSED", by_support=False, reason="CUSTOMER")
        elif action == "reopen":
            if not ticket_detail(t)["can_reopen"]:
                return self.fail("This ticket can no longer be reopened; raise a new one.")
            svc.change_status(t, request.user, "IN_PROGRESS" if t.assigned_to_id else "OPEN", by_support=False)
        else:
            return self.fail("Validation failed.", {"action": ["Use close or reopen."]})
        self.audit(request, t, f"{t.number} {action} by customer")
        t.refresh_from_db()
        return self.ok("Ticket closed." if action == "close" else "Ticket reopened.", ticket_detail(t))


class TicketRateAPIView(CustomerBase):
    """#A Rate a resolved / closed ticket (1-5) with optional feedback."""

    def post(self, request):
        organization, all_, err = self.access(request)
        if err:
            return err
        t, err = self.get_ticket(request, organization, all_)
        if err:
            return err
        if t.status not in ("RESOLVED", "CLOSED"):
            return self.fail("You can rate a ticket once it is resolved.")
        try:
            rating = int(request.data.get("rating"))
            if not 1 <= rating <= 5:
                raise ValueError
        except (TypeError, ValueError):
            return self.fail("Validation failed.", {"rating": ["1 to 5."]})
        t.rating, t.rating_feedback = rating, str(request.data.get("feedback") or "")[:4000]
        t.save(update_fields=["rating", "rating_feedback", "updated_at"])
        return self.ok("Thanks for your feedback.", ticket_detail(t))


# =========================================================
# SUPER ADMIN SIDE (#SU)
# =========================================================

class SupportBase(OrgAPIView):

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self._denied = not (request.user and request.user.is_authenticated and request.user.is_superuser)

    def guard(self):
        if self._denied:
            return self.fail("Only the platform team can use this.", http_status=status.HTTP_403_FORBIDDEN)
        return None

    def get_ticket(self, request):
        t = (PlatformTicket.objects.select_related("raised_by", "assigned_to", "organization", "organization__owner")
             .filter(id=request.data.get("ticket_id") or 0).first())
        if t is None:
            return None, self.fail("Ticket not found.", http_status=status.HTTP_404_NOT_FOUND)
        return t, None

    def error(self, exc):
        return self.fail(str(exc), exc.errors, http_status=exc.http_status)

    def audit(self, request, t, description):
        try:
            log_activity(request=request, action="UPDATE", module="PLATFORM_SUPPORT", object_type="PlatformTicket",
                         object_id=t.id, description=description)
        except Exception:
            pass


class SuTicketListAPIView(SupportBase):
    """#SU Queue across organizations. Filters: organization_id, status (or OPEN_ANY), priority, category,
    assigned_to (id | "me" | "none"), overdue, search; order "activity" (default) | "due" | "priority"."""

    def post(self, request):
        if (err := self.guard()):
            return err
        d = request.data
        qs = PlatformTicket.objects.select_related("raised_by", "assigned_to", "organization")
        if d.get("organization_id"):
            qs = qs.filter(organization_id=d.get("organization_id"))
        if d.get("status") == "OPEN_ANY":
            qs = qs.filter(status__in=svc.OPEN_STATUSES)
        elif d.get("status"):
            qs = qs.filter(status=str(d.get("status")).upper())
        for key in ("priority", "category"):
            if d.get(key):
                qs = qs.filter(**{key: str(d.get(key)).upper()})
        a = d.get("assigned_to")
        if a == "me":
            qs = qs.filter(assigned_to=request.user)
        elif a == "none":
            qs = qs.filter(assigned_to__isnull=True)
        elif a:
            qs = qs.filter(assigned_to_id=a)
        if self.parse_bool(d.get("overdue")):
            qs = qs.filter(svc.overdue_q())
        if d.get("search"):
            s = str(d.get("search")).strip()
            qs = qs.filter(Q(subject__icontains=s) | Q(number__codecontains=s)
                           | Q(organization__organization_name__icontains=s))
        order = str(d.get("order") or "activity")
        if order == "due":
            qs = qs.order_by(F("resolution_due").asc(nulls_last=True), "id")
        elif order == "priority":
            from django.db.models import Case, IntegerField, Value, When
            qs = qs.annotate(_p=Case(When(priority="URGENT", then=Value(0)), When(priority="HIGH", then=Value(1)),
                                     When(priority="NORMAL", then=Value(2)), default=Value(3),
                                     output_field=IntegerField())).order_by("_p", "created_at")
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        body = self.ok("Support queue fetched successfully.", [ticket_row(t, True) for t in rows])
        if pagination:
            body.data["pagination"] = pagination
        return body


class SuTicketDetailAPIView(SupportBase):
    """#SU Everything, including internal notes and organization contact."""

    def post(self, request):
        if (err := self.guard()):
            return err
        t, err = self.get_ticket(request)
        if err:
            return err
        data = ticket_detail(t, True)
        data["cleanup_preview"] = _cleanup_preview(t)              # batch 59: storage clean-up requests
        return self.ok("Ticket fetched successfully.", data)


class SuTicketReplyAPIView(SupportBase):
    """#SU Public reply (default) or internal note (internal=true); optional status after it."""

    def post(self, request):
        if (err := self.guard()):
            return err
        t, err = self.get_ticket(request)
        if err:
            return err
        internal = bool(self.parse_bool(request.data.get("internal")))
        new = request.data.get("status")
        try:
            svc.support_reply(t, request.user, request.data.get("body"), internal, _files(request),
                              str(new).upper() if new else None)
        except svc.SupportError as exc:
            return self.error(exc)
        t.refresh_from_db()
        return self.ok("Note added." if internal else "Reply sent.", ticket_detail(t, True))


class SuTicketAssignAPIView(SupportBase):
    """#SU assigned_to = a super admin's user id, or null to unassign."""

    def post(self, request):
        if (err := self.guard()):
            return err
        t, err = self.get_ticket(request)
        if err:
            return err
        uid = request.data.get("assigned_to")
        agent = None
        if uid not in (None, ""):
            agent = User.objects.filter(id=uid, is_superuser=True, is_active=True).first()
            if agent is None:
                return self.fail("Validation failed.", {"assigned_to": ["Must be an active super admin."]})
        t.assigned_to = agent
        if agent and t.status == "OPEN":
            t.status = "IN_PROGRESS"
        t.save(update_fields=["assigned_to", "status", "updated_at"])
        if agent and agent.id != request.user.id:
            svc._notify([agent], "PLATFORM_TICKET_ASSIGNED", f"{t.number} assigned to you", t.subject[:140], t)
        self.audit(request, t, f"{t.number} assigned to {_name(agent) or 'nobody'}")
        return self.ok("Ticket assigned." if agent else "Ticket unassigned.", ticket_detail(t, True))


class SuTicketUpdateAPIView(SupportBase):
    """#SU status / priority / category. A new priority recalculates the targets."""

    def post(self, request):
        if (err := self.guard()):
            return err
        t, err = self.get_ticket(request)
        if err:
            return err
        d, errors, changed = request.data, {}, []
        if "priority" in d:
            p = str(d.get("priority") or "").upper()
            if p not in dict(PlatformTicket.PRIORITY_CHOICES):
                errors["priority"] = ["Use LOW, NORMAL, HIGH or URGENT."]
            elif p != t.priority:
                t.priority = p
                svc.set_due_dates(t)
                changed.append(f"priority {p}")
        if "category" in d:
            c = str(d.get("category") or "").upper()
            if c not in dict(PlatformTicket.CATEGORY_CHOICES):
                errors["category"] = [f"Use one of {', '.join(dict(PlatformTicket.CATEGORY_CHOICES))}."]
            elif c != t.category:
                t.category = c
                changed.append(f"category {c}")
        if errors:
            return self.fail("Validation failed.", errors)
        t.save()
        if d.get("status"):
            try:
                svc.change_status(t, request.user, str(d.get("status")).upper(), by_support=True)
            except svc.SupportError as exc:
                return self.error(exc)
            changed.append(f"status {t.status}")
        if changed:
            self.audit(request, t, f"{t.number}: " + ", ".join(changed))
        t.refresh_from_db()
        return self.ok("Ticket updated.", ticket_detail(t, True))


class SuSummaryAPIView(SupportBase):
    """#SU Counts and response times. Optional from_date / to_date (created)."""

    def post(self, request):
        if (err := self.guard()):
            return err
        qs = PlatformTicket.objects.all()
        try:
            f, t_ = _parse_day(request.data.get("from_date"), "from_date"), _parse_day(request.data.get("to_date"), "to_date")
        except svc.SupportError as exc:
            return self.error(exc)
        tz = timezone.get_current_timezone()
        if f:
            qs = qs.filter(created_at__gte=timezone.make_aware(datetime.combine(f, time.min), tz))
        if t_:
            qs = qs.filter(created_at__lt=timezone.make_aware(datetime.combine(t_ + timedelta(days=1), time.min), tz))

        def hours(pairs):
            vals = [(b - a).total_seconds() / 3600 for a, b in pairs if a and b]
            return round(sum(vals) / len(vals), 1) if vals else None
        rows = list(qs.values_list("created_at", "first_responded_at", "resolved_at"))
        rating = qs.filter(rating__isnull=False).aggregate(avg=Avg("rating"), n=Count("id"))
        return self.ok("Support summary fetched.", {
            "by_status": {k: qs.filter(status=k).count() for k, _ in PlatformTicket.STATUS_CHOICES},
            "open": qs.filter(status__in=svc.OPEN_STATUSES).count(),
            "overdue": qs.filter(svc.overdue_q()).count(),
            "unassigned_open": qs.filter(status__in=svc.OPEN_STATUSES, assigned_to__isnull=True).count(),
            "by_priority": {k: qs.filter(priority=k, status__in=svc.OPEN_STATUSES).count()
                            for k, _ in PlatformTicket.PRIORITY_CHOICES},
            "by_category": {k: qs.filter(category=k).count() for k, _ in PlatformTicket.CATEGORY_CHOICES},
            "avg_first_response_hours": hours((c, r) for c, r, _x in rows),
            "avg_resolution_hours": hours((c, rs) for c, _r, rs in rows),
            "rating": {"average": round(float(rating["avg"]), 2) if rating["avg"] else None, "count": rating["n"]},
        })


class SuSettingsAPIView(SupportBase):
    """#SU {} = get. first_response_hours / resolution_hours {"URGENT": 2, ...}, auto_close_days."""

    def post(self, request):
        if (err := self.guard()):
            return err
        st = svc.get_settings()
        errors, changed = {}, False
        for key in ("first_response_hours", "resolution_hours"):
            if key in request.data:
                v = request.data.get(key)
                ok = isinstance(v, dict) and set(v) <= set(dict(PlatformTicket.PRIORITY_CHOICES))
                try:
                    ok = ok and all(Decimal(str(x)) > 0 for x in v.values())
                except Exception:
                    ok = False
                if not ok:
                    errors[key] = ['{"URGENT": 2, "HIGH": 8, "NORMAL": 24, "LOW": 48} (hours above 0).']
                else:
                    setattr(st, key, {**getattr(st, key), **{k: float(x) for k, x in v.items()}})
                    changed = True
        if "auto_close_days" in request.data:
            try:
                n = int(request.data.get("auto_close_days"))
                if not 1 <= n <= 90:
                    raise ValueError
                st.auto_close_days, changed = n, True
            except (TypeError, ValueError):
                errors["auto_close_days"] = ["1 to 90."]
        # Batch 59: platform alerts
        if "alert_emails" in request.data:
            from django.core.validators import validate_email
            from django.core.exceptions import ValidationError as _VE
            from common.services import data_list
            emails = [str(e).strip() for e in data_list(request.data, "alert_emails") if str(e).strip()]
            bad = []
            for e in emails:
                try:
                    validate_email(e)
                except _VE:
                    bad.append(e)
            if bad or len(emails) > 10:
                errors["alert_emails"] = [f"Invalid: {', '.join(bad)}" if bad else "Up to 10 addresses."]
            else:
                st.alert_emails, changed = list(dict.fromkeys(emails)), True
        if "alert_email_events" in request.data:
            from common.services import data_list
            from .alerts import EVENTS
            ev = [str(e).strip().upper() for e in data_list(request.data, "alert_email_events") if str(e).strip()]
            bad = [e for e in ev if e not in EVENTS]
            if bad:
                errors["alert_email_events"] = [f"Unknown: {', '.join(bad)}"]
            else:
                st.alert_email_events, changed = [e for e in EVENTS if e in ev], True
        if "daily_digest" in request.data:
            v = request.data.get("daily_digest")
            st.daily_digest = v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes")
            changed = True
        if errors:
            return self.fail("Validation failed.", errors)
        if changed:
            st.updated_by = request.user
            st.save()
        from .alerts import EVENTS
        return self.ok("Support settings saved." if changed else "Support settings fetched.", {
            "first_response_hours": st.first_response_hours, "resolution_hours": st.resolution_hours,
            "auto_close_days": st.auto_close_days, "updated_at": st.updated_at,
            "alert_emails": st.alert_emails or [], "alert_email_events": st.alert_email_events or [],
            "daily_digest": st.daily_digest,
            "alert_events": [{"code": k, "label": v, "email": k in (st.alert_email_events or [])}
                             for k, v in EVENTS.items()],
            "agents": [{"id": u.id, "name": _name(u)} for u in svc.super_admins()],
        })
