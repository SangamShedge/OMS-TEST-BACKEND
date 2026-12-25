"""Batch 54: what a company may use (entitlement), plan changes, overrides, limits."""
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone

from .models import (PlatformSubscriptionSettings, Plan, Subscription, SubscriptionEvent,
                     SubscriptionOverride)
from .modules import DEFAULT_PLANS, DEFAULT_TRIAL_PLAN, LABELS, MODULE_CODES

UNLIMITED = "UNLIMITED"


class SubscriptionError(Exception):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.message, self.errors, self.http_status = message, errors or {}, http_status


def today():
    return timezone.localdate()


# ---------------------------------------------------------------- rows
def disabled_modules():
    """Batch 58b: module codes switched off for the whole platform (super admin settings)."""
    try:
        return [c for c in (PlatformSubscriptionSettings.get().disabled_modules or []) if c in LABELS]
    except Exception:                                          # noqa: BLE001 - before the migration
        return []


def available_modules():
    off = set(disabled_modules())
    return [c for c in MODULE_CODES if c not in off]


def plan_row(p, full=True):
    avail = set(available_modules())
    row = {"id": p.id, "code": p.code, "name": p.name, "description": p.description,
           "modules": [{"code": c, "label": LABELS.get(c, c)} for c in p.modules if c in LABELS and c in avail],
           "employee_limit": p.employee_limit, "storage_quota_mb": p.storage_quota_mb,
           "base_price": str(p.base_price), "price_per_employee": str(p.price_per_employee),
           "billing_cycle": p.billing_cycle, "is_public": p.is_public, "is_active": p.is_active,
           "sort_order": p.sort_order}
    if full:
        row.update({"companies": p.subscriptions.count(), "updated_at": p.updated_at})
    return row


def override_row(o):
    return {"id": o.id, "kind": o.kind, "kind_label": o.get_kind_display(), "module": o.module or None,
            "module_label": LABELS.get(o.module) if o.module else None, "value": o.value or None,
            "ends_on": o.ends_on, "reason": o.reason, "is_active": o.is_active, "in_force": _in_force(o),
            "created_by": _name(o.created_by), "created_at": o.created_at,
            "removed_by": _name(o.removed_by), "removed_at": o.removed_at, "removed_reason": o.removed_reason or None}


def event_row(e, su=False):
    row = {"id": e.id, "event_type": e.event_type, "event_label": e.get_event_type_display(),
           "message": e.message, "created_at": e.created_at}
    if su:
        row.update({"details": e.details, "visible_to_company": e.visible_to_company, "by": _name(e.created_by)})
    return row


def _name(u):
    if u is None:
        return None
    return (u.get_full_name() or u.username).strip()


def _in_force(o, on=None):
    return o.is_active and (o.ends_on is None or o.ends_on >= (on or today()))


def event(org, event_type, message, user=None, details=None, visible=True):
    return SubscriptionEvent.objects.create(organization=org, event_type=event_type, message=message[:300],
                                            details=details or {}, visible_to_company=visible, created_by=user)


# ---------------------------------------------------------------- entitlement
def _int_or_unlimited(value):
    if value in (None, "") or str(value).upper() == UNLIMITED:
        return None
    return int(value)


def entitlement(org, on=None):
    """Everything about what this company may use. No subscription row = no limits."""
    on = on or today()
    sub = Subscription.objects.select_related("plan").filter(organization=org).first()
    off = set(disabled_modules())
    if sub is None:
        return {"has_subscription": False, "plan": None, "status": None, "effective_status": "UNLIMITED",
                "read_only": False, "modules": [c for c in MODULE_CODES if c not in off],
                "module_sources": {c: ("NOT_AVAILABLE" if c in off else "NO_PLAN") for c in MODULE_CODES},
                "employee_limit": None, "storage_quota_mb": None, "trial_ends_on": None, "trial_days_left": None,
                "current_period_end": None, "grace_ends_on": None, "overrides": [], "price": None}
    cfg = PlatformSubscriptionSettings.get()
    plan = sub.plan
    status = sub.status
    eff, grace_end = status, None
    if status == "TRIAL" and sub.trial_ends_on and sub.trial_ends_on < on:
        eff = "EXPIRED"
    elif status in ("ACTIVE", "PAST_DUE") and sub.current_period_end and sub.current_period_end < on:
        grace_end = sub.current_period_end + timedelta(days=cfg.grace_days)
        eff = "PAST_DUE" if on <= grace_end else "EXPIRED"
    elif status == "PAST_DUE" and sub.current_period_end:
        grace_end = sub.current_period_end + timedelta(days=cfg.grace_days)
    overrides = [o for o in SubscriptionOverride.objects.filter(organization=org, is_active=True)
                 .select_related("created_by") if _in_force(o, on)]
    sources = {c: "PLAN" for c in plan.modules if c in LABELS}
    for o in overrides:
        if o.kind == "MODULE_GRANT" and o.module in LABELS and o.module not in sources:
            sources[o.module] = "ADDED"
    for o in overrides:
        if o.kind == "MODULE_REMOVE" and o.module in sources:
            sources[o.module] = "REMOVED"
    for c in off:
        sources[c] = "NOT_AVAILABLE"
    modules = [c for c in MODULE_CODES if sources.get(c) in ("PLAN", "ADDED")]
    emp_limit, quota, price = plan.employee_limit, plan.storage_quota_mb, None
    for o in sorted(overrides, key=lambda x: x.created_at):
        try:
            if o.kind == "EMPLOYEE_LIMIT":
                emp_limit = _int_or_unlimited(o.value)
            elif o.kind == "STORAGE_QUOTA":
                quota = _int_or_unlimited(o.value)
            elif o.kind == "PRICE":
                price = str(Decimal(o.value))
        except (ValueError, InvalidOperation):
            continue
    days_left = (sub.trial_ends_on - on).days if status == "TRIAL" and sub.trial_ends_on else None
    return {
        "has_subscription": True,
        "plan": {"id": plan.id, "code": plan.code, "name": plan.name, "is_active": plan.is_active},
        "status": status, "effective_status": eff, "read_only": eff in ("EXPIRED", "CANCELLED", "UNPAID"),
        "modules": modules, "module_sources": sources,
        "employee_limit": emp_limit, "plan_employee_limit": plan.employee_limit,
        "storage_quota_mb": quota, "plan_storage_quota_mb": plan.storage_quota_mb,
        "trial_ends_on": sub.trial_ends_on, "trial_days_left": max(days_left, 0) if days_left is not None else None,
        "current_period_end": sub.current_period_end, "grace_ends_on": grace_end,
        "overrides": overrides, "price": price,
        "plan_price": {"base_price": str(plan.base_price), "price_per_employee": str(plan.price_per_employee),
                       "billing_cycle": plan.billing_cycle},
    }


def active_employees(org):
    from app.employees.models import Employee
    return Employee.objects.filter(organization=org, is_active=True).count()


def employee_room(org):
    """(limit or None, active, room or None)."""
    ent = entitlement(org)
    limit = ent["employee_limit"]
    active = active_employees(org)
    return limit, active, (None if limit is None else max(limit - active, 0))


def capacity_error(org, adding=1):
    """Message when adding `adding` active employees would pass the plan limit, else None."""
    limit, active, room = employee_room(org)
    if limit is None or adding <= room:
        return None
    return (f"Employee limit reached: your plan allows {limit} active employees and you have {active}. "
            f"Ask the owner to upgrade the plan or deactivate someone first.")


def public_access(org):
    """Short block for apps (my-access / my-profile)."""
    ent = entitlement(org)
    return {"has_plan": ent["has_subscription"], "plan": ent["plan"]["name"] if ent["plan"] else None,
            "status": ent["effective_status"], "read_only": ent["read_only"], "modules": ent["modules"],
            "trial_days_left": ent["trial_days_left"], "trial_ends_on": ent["trial_ends_on"],
            "grace_ends_on": ent["grace_ends_on"], **billing_flags(org)}


def legal_flags(user, org):
    """Batch 56 / 62: kinds of legal documents this user still has to accept (owner documents for the owner,
    Privacy / User terms for every login)."""
    from .signup import pending_for
    if user is None or org is None:
        return []
    return pending_for(user, org)


def billing_flags(org):
    """Batch 55: unpaid invoice + scheduled changes, for banners."""
    from .billing import due_summary
    sub = Subscription.objects.select_related("scheduled_plan").filter(organization=org).first()
    return {"payment_due": due_summary(org),
            "cancel_at_period_end": bool(sub and sub.cancel_at_period_end),
            "scheduled_plan": sub.scheduled_plan.name if sub and sub.scheduled_plan_id else None}


# ---------------------------------------------------------------- setup / changes
def seed_default_plans(apply=True):
    """Create the default plans that do not exist yet; set the default trial plan. Returns [(text, added)]."""
    out = []
    for spec in DEFAULT_PLANS:
        exists = Plan.objects.filter(code=spec["code"]).exists()
        if not exists and apply:
            Plan.objects.create(**spec)
        out.append((f"Plan {spec['name']}", not exists))
    cfg = PlatformSubscriptionSettings.objects.order_by("id").first()
    if cfg is None or cfg.default_plan_id is None:
        if apply:
            cfg = cfg or PlatformSubscriptionSettings.objects.create()
            cfg.default_plan = Plan.objects.filter(code=DEFAULT_TRIAL_PLAN).first()
            cfg.save(update_fields=["default_plan", "updated_at"])
        out.append(("Default plan for new companies (trial)", True))
    else:
        out.append(("Default plan for new companies (trial)", False))
    return out


def start_trial_for_new_company(org, user=None):
    """Called when a company is created: a trial of the default plan (if set up and switched on)."""
    cfg = PlatformSubscriptionSettings.objects.order_by("id").first()
    if cfg is None or not cfg.new_company_trial or cfg.default_plan_id is None:
        return None
    if Subscription.objects.filter(organization=org).exists():
        return None
    ends = today() + timedelta(days=cfg.trial_days)
    sub = Subscription.objects.create(organization=org, plan=cfg.default_plan, status="TRIAL", trial_ends_on=ends,
                                      started_on=today(), updated_by=user)
    event(org, "TRIAL_STARTED", f"Trial of {cfg.default_plan.name} started; it ends on {ends:%d %b %Y}.", user,
          {"plan_id": cfg.default_plan_id, "trial_ends_on": str(ends)})
    return sub


def _parse_date(value, field):
    from datetime import date
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise SubscriptionError("Validation failed.", {field: ["Use YYYY-MM-DD."]})


@transaction.atomic
def assign_plan(org, plan, user, status="ACTIVE", trial_days=None, period_end=None, reason=""):
    if not plan.is_active:
        raise SubscriptionError("Validation failed.", {"plan_id": ["This plan is switched off."]})
    if status not in ("TRIAL", "ACTIVE"):
        raise SubscriptionError("Validation failed.", {"status": ["Use TRIAL or ACTIVE."]})
    sub = Subscription.objects.select_for_update().filter(organization=org).first()
    old = (sub.plan.name, sub.status) if sub else (None, None)
    if sub is None:
        sub = Subscription(organization=org, started_on=today())
    sub.plan, sub.status, sub.updated_by = plan, status, user
    if status == "TRIAL":
        days = int(trial_days or PlatformSubscriptionSettings.get().trial_days)
        sub.trial_ends_on, sub.current_period_end = today() + timedelta(days=days), None
    else:
        sub.trial_ends_on = None
        sub.current_period_end = period_end
    sub.save()
    event(org, "PLAN_ASSIGNED", f"Plan set to {plan.name} ({sub.get_status_display()})"
          + (f" until {sub.trial_ends_on:%d %b %Y}" if status == "TRIAL" else
             (f", renews {period_end:%d %b %Y}" if period_end else "")) + ".",
          user, {"from_plan": old[0], "from_status": old[1], "plan_id": plan.id, "status": status,
                 "reason": reason})
    return sub


@transaction.atomic
def extend_trial(org, user, days=None, until=None, reason=""):
    sub = Subscription.objects.select_for_update().filter(organization=org).first()
    if sub is None:
        raise SubscriptionError("This company has no plan yet. Assign one first.")
    base = max(sub.trial_ends_on or today(), today())
    if until:
        new_end = until
    else:
        try:
            n = int(days)
            if not 1 <= n <= 365:
                raise ValueError
        except (TypeError, ValueError):
            raise SubscriptionError("Validation failed.", {"days": ["1 to 365."]})
        new_end = base + timedelta(days=n)
    if new_end < today():
        raise SubscriptionError("Validation failed.", {"until": ["Cannot be in the past."]})
    old_end = sub.trial_ends_on
    sub.status, sub.trial_ends_on, sub.updated_by = "TRIAL", new_end, user
    sub.save(update_fields=["status", "trial_ends_on", "updated_by", "updated_at"])
    event(org, "TRIAL_EXTENDED", f"Trial extended to {new_end:%d %b %Y}.", user,
          {"from": str(old_end) if old_end else None, "to": str(new_end), "reason": reason})
    return sub


@transaction.atomic
def set_status(org, status, user, period_end=None, reason=""):
    if status not in ("ACTIVE", "PAST_DUE", "EXPIRED", "CANCELLED", "UNPAID"):
        raise SubscriptionError("Validation failed.", {"status": ["Use ACTIVE, PAST_DUE, EXPIRED, CANCELLED or "
                                                                  "UNPAID."]})
    sub = Subscription.objects.select_for_update().filter(organization=org).first()
    if sub is None:
        raise SubscriptionError("This company has no plan yet. Assign one first.")
    old = sub.status
    sub.status, sub.updated_by = status, user
    fields = ["status", "updated_by", "updated_at"]
    if period_end is not None:
        sub.current_period_end = period_end
        fields.append("current_period_end")
    if status == "ACTIVE":
        sub.trial_ends_on = None
        fields.append("trial_ends_on")
    sub.save(update_fields=fields)
    event(org, "STATUS_CHANGED", f"Status changed from {old} to {status}"
          + (f", renews {sub.current_period_end:%d %b %Y}" if status == "ACTIVE" and sub.current_period_end else "")
          + ".", user, {"from": old, "to": status, "reason": reason})
    return sub


def add_override(org, user, kind, reason, module="", value="", ends_on=None):
    errors = {}
    kinds = dict(SubscriptionOverride.KIND_CHOICES)
    if kind not in kinds:
        errors["kind"] = [" | ".join(kinds)]
    if not (reason or "").strip():
        errors["reason"] = ["Say why (kept in the history)."]
    if kind in ("MODULE_GRANT", "MODULE_REMOVE"):
        if module not in LABELS:
            errors["module"] = [" | ".join(MODULE_CODES)]
        elif kind == "MODULE_GRANT" and module in disabled_modules():
            errors["module"] = [f"{LABELS[module]} is switched off for the platform (super admin settings)."]
        value = ""
    elif kind in ("EMPLOYEE_LIMIT", "STORAGE_QUOTA"):
        module = ""
        v = str(value or "").strip().upper()
        if v != UNLIMITED and not (v.isdigit() and int(v) > 0):
            errors["value"] = ["A whole number above 0, or UNLIMITED."]
        value = v
    elif kind == "PRICE":
        module = ""
        try:
            if Decimal(str(value)) < 0:
                raise InvalidOperation
            value = str(Decimal(str(value)).quantize(Decimal("0.01")))
        except (InvalidOperation, ValueError):
            errors["value"] = ["An amount, 0 or more."]
    if ends_on is not None and ends_on < today():
        errors["ends_on"] = ["Cannot be in the past."]
    if errors:
        raise SubscriptionError("Validation failed.", errors)
    if kind in ("MODULE_GRANT", "MODULE_REMOVE"):
        # one in-force module override per module: the new one replaces the old
        for old in SubscriptionOverride.objects.filter(organization=org, module=module, is_active=True,
                                                       kind__in=("MODULE_GRANT", "MODULE_REMOVE")):
            _remove(old, user, "Replaced by a newer override.")
    elif kind in ("EMPLOYEE_LIMIT", "STORAGE_QUOTA", "PRICE"):
        for old in SubscriptionOverride.objects.filter(organization=org, kind=kind, is_active=True):
            _remove(old, user, "Replaced by a newer override.")
    o = SubscriptionOverride.objects.create(organization=org, kind=kind, module=module, value=value,
                                            ends_on=ends_on, reason=reason.strip(), created_by=user)
    what = (f"{kinds[kind]}: {LABELS[module]}" if module else f"{kinds[kind]}: {value}")
    event(org, "OVERRIDE_ADDED", what + (f" (until {ends_on:%d %b %Y})" if ends_on else "") + ".", user,
          {"override_id": o.id, "reason": reason.strip()},
          visible=kind != "PRICE")
    return o


def _remove(o, user, reason):
    o.is_active, o.removed_by, o.removed_at, o.removed_reason = False, user, timezone.now(), reason
    o.save(update_fields=["is_active", "removed_by", "removed_at", "removed_reason"])


def remove_override(o, user, reason):
    if not o.is_active:
        raise SubscriptionError("This override is already removed.")
    if not (reason or "").strip():
        raise SubscriptionError("Validation failed.", {"reason": ["Say why (kept in the history)."]})
    _remove(o, user, reason.strip())
    what = f"{o.get_kind_display()}" + (f": {LABELS.get(o.module, o.module)}" if o.module else f": {o.value}")
    event(o.organization, "OVERRIDE_REMOVED", f"Removed — {what}.", user,
          {"override_id": o.id, "reason": reason.strip()}, visible=o.kind != "PRICE")
    return o


# ---------------------------------------------------------------- storage (latest scan)
def latest_scan():
    from app.storage_manager.models import StorageUsageSnapshot
    return StorageUsageSnapshot.objects.filter(status="DONE").order_by("-finished_at", "-id").first()


def storage_for(org):
    """{scanned_at, bytes, files, quota_mb, used_percent, categories, largest} from the latest scan."""
    ent = entitlement(org)
    snap = latest_scan()
    row = None
    if snap is not None:
        row = next((r for r in snap.by_organization or [] if r.get("organization_id") == org.id), None)
    used = (row or {}).get("bytes", 0)
    quota = ent["storage_quota_mb"]
    return {
        "scanned_at": snap.finished_at if snap else None,
        "bytes": used, "mb": round(used / 1048576, 1), "files": (row or {}).get("files", 0),
        "quota_mb": quota,
        "used_percent": round(used * 100 / (quota * 1048576), 1) if quota else None,
        "level": _level(used, quota),
        "categories": sorted((row or {}).get("categories", []), key=lambda c: -c.get("bytes", 0)),
        "largest": (row or {}).get("largest", []),
    }


def _level(used, quota):
    if not quota:
        return "OK"
    pct = used * 100 / (quota * 1048576)
    return "FULL" if pct >= 100 else ("WARNING" if pct >= 80 else "OK")


def storage_history(org, limit=12):
    from app.storage_manager.models import StorageUsageSnapshot
    out = []
    for s in StorageUsageSnapshot.objects.filter(status="DONE").order_by("-finished_at", "-id")[:60]:
        r = next((x for x in s.by_organization or [] if x.get("organization_id") == org.id), None)
        out.append({"scanned_at": s.finished_at, "bytes": (r or {}).get("bytes", 0),
                    "files": (r or {}).get("files", 0)})
    # one point per month (the latest scan of each month)
    months, seen = [], set()
    for p in out:
        key = p["scanned_at"].strftime("%Y-%m") if p["scanned_at"] else None
        if key and key not in seen:
            seen.add(key)
            months.append({"month": key, **p, "mb": round(p["bytes"] / 1048576, 1)})
    return months[:limit]



def start_unpaid(org, plan=None, user=None, reason=""):
    """Batch 57: no trial -> the company starts on a plan that waits for its first payment (read-only until paid)."""
    if Subscription.objects.filter(organization=org).exists():
        return None
    cfg = PlatformSubscriptionSettings.get()
    plan = plan or cfg.default_plan
    if plan is None:
        return None
    sub = Subscription.objects.create(organization=org, plan=plan, status="UNPAID", started_on=today(),
                                      updated_by=user)
    event(org, "STATUS_CHANGED", f"Plan {plan.name} waits for the first payment (no trial).", user,
          {"to": "UNPAID", "reason": reason})
    return sub
