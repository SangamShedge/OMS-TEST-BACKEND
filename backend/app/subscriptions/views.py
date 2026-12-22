"""
Batch 54: plans and subscriptions.
  #SU  su/...       plans, platform defaults, companies, plan / trial / status, overrides, storage, dashboard
  #A   my-plan/ plans/compare/ history/ request-change/ storage/...   (perm settings.manage; owner always)
  #E   my-access/   (any signed-in employee / admin: modules on + read-only flag for the apps)
"""
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Count, Q
from rest_framework import status

from app.accounts.models import Organization, User
from app.accounts.services import is_super_admin
from app.audit.services import log_activity
from common.permissions import OrgAPIView, has_perm
from common.services import get_user_organization

from . import services as svc
from .models import PlatformSubscriptionSettings, Plan, Subscription, SubscriptionEvent, SubscriptionOverride
from .modules import CORE_AREAS, LABELS, MODULE_CODES, MODULES

ADMIN_PERM = "settings.manage"


def _audit(request, action, obj_type, obj_id, text, org=None, new=None):
    log_activity(request=request, action=action, module="SUBSCRIPTION", object_type=obj_type, object_id=obj_id,
                 description=text, new_data=new or {}, organization=org)


class _Base(OrgAPIView):
    def date(self, request, key):
        return svc._parse_date(request.data.get(key), key)

    def err(self, exc):
        return self.fail(exc.message, exc.errors, http_status=exc.http_status)


class _SuBase(_Base):
    def guard(self, request):
        if not is_super_admin(request.user):
            return self.fail("Only the platform super admin can do this.", http_status=status.HTTP_403_FORBIDDEN)
        return None

    def company(self, request):
        org = Organization.objects.filter(id=request.data.get("organization_id") or 0).first()
        if org is None:
            return None, self.fail("Company not found.", http_status=status.HTTP_404_NOT_FOUND)
        return org, None


class _AdminBase(_Base):
    def org_admin(self, request):
        org, err = get_user_organization(request)
        if err:
            return None, err
        if not has_perm(request, org, ADMIN_PERM):
            return None, self.fail("You do not have permission to see the plan.",
                                   http_status=status.HTTP_403_FORBIDDEN)
        return org, None


def _ent_row(org, ent=None, su=False):
    ent = ent or svc.entitlement(org)
    limit, active, room = ent["employee_limit"], svc.active_employees(org), None
    if limit is not None:
        room = max(limit - active, 0)
    row = {
        "has_plan": ent["has_subscription"],
        "plan": ent["plan"], "status": ent["status"], "effective_status": ent["effective_status"],
        "read_only": ent["read_only"],
        "trial_ends_on": ent["trial_ends_on"], "trial_days_left": ent["trial_days_left"],
        "current_period_end": ent["current_period_end"], "grace_ends_on": ent["grace_ends_on"],
        "core": CORE_AREAS,
        "modules": [{"code": c, "label": LABELS[c], "source": ent["module_sources"].get(c, "NOT_IN_PLAN"),
                     "enabled": c in ent["modules"]} for c in MODULE_CODES],
        "employees": {"active": active, "limit": limit, "plan_limit": ent.get("plan_employee_limit"),
                      "room": room, "level": _lvl(active, limit)},
        "storage_quota_mb": ent["storage_quota_mb"], "plan_storage_quota_mb": ent.get("plan_storage_quota_mb"),
        "price": ent.get("plan_price"),
    }
    visible = [o for o in ent["overrides"] if su or o.kind != "PRICE"]
    row["overrides"] = [svc.override_row(o) for o in visible]
    if su:
        row["custom_price"] = ent["price"]
    return row


def _lvl(used, limit):
    if not limit:
        return "OK"
    return "FULL" if used >= limit else ("WARNING" if used >= limit * 0.8 else "OK")


# =========================================================
# SUPER ADMIN
# =========================================================
class SuModulesAPIView(_SuBase):
    """#SU module catalogue."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        return self.ok("Modules fetched.", {"core": CORE_AREAS, "modules": [
            {"code": c, "label": label, "url_prefixes": prefixes} for c, label, prefixes in MODULES]})


class SuPlanListAPIView(_SuBase):
    """#SU {include_inactive? (true)} all plans."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        qs = Plan.objects.all()
        if self.parse_bool(request.data.get("include_inactive")) is False:
            qs = qs.filter(is_active=True)
        return self.ok("Plans fetched.", [svc.plan_row(p) for p in qs])


class SuPlanSaveAPIView(_SuBase):
    """#SU create (no plan_id) or update {plan_id?, code, name, description?, modules [codes], employee_limit?
    (null = unlimited), storage_quota_mb?, base_price?, price_per_employee?, billing_cycle?, is_public?,
    sort_order?}. Changes apply to every company on the plan (overrides stay)."""

    @transaction.atomic
    def post(self, request):
        if (e := self.guard(request)):
            return e
        d = request.data
        plan = None
        if d.get("plan_id"):
            plan = Plan.objects.select_for_update().filter(id=d.get("plan_id")).first()
            if plan is None:
                return self.fail("Plan not found.", http_status=status.HTTP_404_NOT_FOUND)
        errors = {}
        code = str(d.get("code") if "code" in d else (plan.code if plan else "")).strip().upper()
        name = str(d.get("name") if "name" in d else (plan.name if plan else "")).strip()
        if not code or len(code) > 30 or not code.replace("_", "").isalnum():
            errors["code"] = ["Letters, digits and _ only, up to 30."]
        elif Plan.objects.filter(code=code).exclude(id=plan.id if plan else None).exists():
            errors["code"] = ["Another plan has this code."]
        if not name or len(name) > 60:
            errors["name"] = ["Required, up to 60 letters."]
        modules = plan.modules if plan else []
        if "modules" in d:
            modules = d.get("modules")
            if isinstance(modules, str):
                modules = [m.strip() for m in modules.split(",") if m.strip()]
            bad = [m for m in (modules or []) if m not in LABELS]
            if not isinstance(modules, list) or bad:
                errors["modules"] = ["Unknown: " + ", ".join(map(str, bad))] if bad else ["A list of codes."]
        nums = {}
        for key in ("employee_limit", "storage_quota_mb"):
            if key in d:
                v = d.get(key)
                if v in (None, "", "UNLIMITED", "unlimited"):
                    nums[key] = None
                elif str(v).isdigit() and int(v) > 0:
                    nums[key] = int(v)
                else:
                    errors[key] = ["A whole number above 0, or empty for unlimited."]
        money = {}
        for key in ("base_price", "price_per_employee"):
            if key in d:
                try:
                    money[key] = Decimal(str(d.get(key) or 0)).quantize(Decimal("0.01"))
                    if money[key] < 0:
                        raise InvalidOperation
                except (InvalidOperation, ValueError):
                    errors[key] = ["An amount, 0 or more."]
        cycle = d.get("billing_cycle")
        if cycle is not None and cycle not in ("MONTHLY", "YEARLY"):
            errors["billing_cycle"] = ["MONTHLY or YEARLY."]
        if errors:
            return self.fail("Validation failed.", errors)
        created = plan is None
        plan = plan or Plan()
        plan.code, plan.name, plan.modules = code, name, [m for m in MODULE_CODES if m in modules]
        if "description" in d:
            plan.description = str(d.get("description") or "")
        for k, v in {**nums, **money}.items():
            setattr(plan, k, v)
        if cycle:
            plan.billing_cycle = cycle
        if "is_public" in d:
            plan.is_public = bool(self.parse_bool(d.get("is_public")))
        if "sort_order" in d and str(d.get("sort_order")).isdigit():
            plan.sort_order = int(d.get("sort_order"))
        plan.updated_by = request.user
        plan.save()
        _audit(request, "CREATE" if created else "UPDATE", "Plan", plan.id,
               f"Plan {plan.name} {'created' if created else 'updated'}.", new=svc.plan_row(plan, full=False))
        return self.ok("Plan saved.", svc.plan_row(plan), http_status=status.HTTP_201_CREATED if created else 200)


class SuPlanSetActiveAPIView(_SuBase):
    """#SU {plan_id, is_active}. A switched-off plan cannot be given to more companies; companies already on it
    keep it until changed."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        plan = Plan.objects.filter(id=request.data.get("plan_id") or 0).first()
        if plan is None:
            return self.fail("Plan not found.", http_status=status.HTTP_404_NOT_FOUND)
        active = self.parse_bool(request.data.get("is_active"))
        if active is None:
            return self.fail("Validation failed.", {"is_active": ["true or false."]})
        cfg = PlatformSubscriptionSettings.get()
        if not active and cfg.default_plan_id == plan.id:
            return self.fail("This is the default plan for new companies. Pick another default first.")
        plan.is_active, plan.updated_by = active, request.user
        plan.save(update_fields=["is_active", "updated_by", "updated_at"])
        _audit(request, "UPDATE", "Plan", plan.id, f"Plan {plan.name} switched {'on' if active else 'off'}.")
        return self.ok("Plan updated.", svc.plan_row(plan))


class SuSettingsAPIView(_SuBase):
    """#SU get (empty body) or save {default_plan_id?, new_company_trial?, trial_days?, grace_days?,
    trial_reminder_days?}."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        cfg = PlatformSubscriptionSettings.get()
        d, errors, changed = request.data, {}, False
        if "default_plan_id" in d:
            p = Plan.objects.filter(id=d.get("default_plan_id") or 0, is_active=True).first() \
                if d.get("default_plan_id") else None
            if d.get("default_plan_id") and p is None:
                errors["default_plan_id"] = ["Active plan not found."]
            else:
                cfg.default_plan, changed = p, True
        if "new_company_trial" in d:
            cfg.new_company_trial, changed = bool(self.parse_bool(d.get("new_company_trial"))), True
        for key, lo, hi in (("trial_days", 1, 365), ("grace_days", 0, 90), ("trial_reminder_days", 0, 30)):
            if key in d:
                v = str(d.get(key))
                if not v.isdigit() or not lo <= int(v) <= hi:
                    errors[key] = [f"{lo} to {hi}."]
                else:
                    setattr(cfg, key, int(v))
                    changed = True
        if errors:
            return self.fail("Validation failed.", errors)
        if changed:
            cfg.updated_by = request.user
            cfg.save()
            _audit(request, "UPDATE", "PlatformSubscriptionSettings", cfg.id, "Plan defaults updated.")
        return self.ok("Saved." if changed else "Settings fetched.", {
            "default_plan": svc.plan_row(cfg.default_plan, full=False) if cfg.default_plan else None,
            "new_company_trial": cfg.new_company_trial, "trial_days": cfg.trial_days, "grace_days": cfg.grace_days,
            "trial_reminder_days": cfg.trial_reminder_days, "updated_at": cfg.updated_at})


class SuCompanyListAPIView(_SuBase):
    """#SU {status? TRIAL|ACTIVE|PAST_DUE|EXPIRED|CANCELLED|NO_PLAN, plan_id?, search?, trial_ending_days?}
    every company with plan, effective status, employees vs limit, storage, overrides."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        d = request.data
        qs = Organization.objects.all().order_by("organization_name")
        if d.get("search"):
            s = str(d.get("search")).strip()
            qs = qs.filter(Q(organization_name__icontains=s) | Q(organization_code__icontains=s))
        if d.get("plan_id"):
            qs = qs.filter(subscription__plan_id=d.get("plan_id"))
        snap = svc.latest_scan()
        storage = {r.get("organization_id"): r.get("bytes", 0) for r in (snap.by_organization if snap else [])}
        want = str(d.get("status") or "").upper()
        ending = d.get("trial_ending_days")
        rows = []
        for org in qs[:1000]:
            ent = svc.entitlement(org)
            eff = ent["effective_status"] if ent["has_subscription"] else "NO_PLAN"
            if want and want != eff:
                continue
            if ending not in (None, "") and not (ent["trial_days_left"] is not None and ent["status"] == "TRIAL"
                                                 and ent["trial_days_left"] <= int(ending)):
                continue
            active = svc.active_employees(org)
            used = storage.get(org.id, 0)
            rows.append({
                "organization_id": org.id, "organization_name": org.organization_name,
                "organization_code": org.organization_code, "company_status": org.status,
                "plan": ent["plan"], "status": eff, "read_only": ent["read_only"],
                "trial_ends_on": ent["trial_ends_on"], "trial_days_left": ent["trial_days_left"],
                "current_period_end": ent["current_period_end"],
                "employees": {"active": active, "limit": ent["employee_limit"]},
                "over_employee_limit": ent["employee_limit"] is not None and active > ent["employee_limit"],
                "storage_mb": round(used / 1048576, 1), "storage_quota_mb": ent["storage_quota_mb"],
                "over_storage": bool(ent["storage_quota_mb"]) and used > ent["storage_quota_mb"] * 1048576,
                "overrides": len(ent["overrides"]),
            })
        return self.ok("Companies fetched.", rows)


class SuCompanyDetailAPIView(_SuBase):
    """#SU {organization_id} entitlement + all overrides (also removed) + full history + storage."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        org, err = self.company(request)
        if err:
            return err
        data = _ent_row(org, su=True)
        data["organization"] = {"id": org.id, "name": org.organization_name, "code": org.organization_code,
                                "company_status": org.status}
        data["all_overrides"] = [svc.override_row(o) for o in SubscriptionOverride.objects.filter(organization=org)
                                 .select_related("created_by", "removed_by")[:200]]
        data["history"] = [svc.event_row(e, su=True) for e in SubscriptionEvent.objects.filter(organization=org)
                           .select_related("created_by")[:200]]
        data["storage"] = svc.storage_for(org)
        return self.ok("Company plan fetched.", data)


class SuAssignPlanAPIView(_SuBase):
    """#SU {organization_id, plan_id, status? ACTIVE (default) | TRIAL, trial_days?, period_end? (renewal date),
    reason?}. Overrides stay."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        org, err = self.company(request)
        if err:
            return err
        plan = Plan.objects.filter(id=request.data.get("plan_id") or 0).first()
        if plan is None:
            return self.fail("Validation failed.", {"plan_id": ["Plan not found."]})
        try:
            sub = svc.assign_plan(org, plan, request.user, status=str(request.data.get("status") or "ACTIVE").upper(),
                                  trial_days=request.data.get("trial_days"),
                                  period_end=self.date(request, "period_end"),
                                  reason=str(request.data.get("reason") or ""))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        _audit(request, "UPDATE", "Subscription", sub.id, f"{org.organization_name}: plan {plan.name} ({sub.status}).",
               org=org)
        return self.ok("Plan assigned.", _ent_row(org, su=True))


class SuExtendTrialAPIView(_SuBase):
    """#SU {organization_id, days | until (YYYY-MM-DD), reason?} (status becomes TRIAL)."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        org, err = self.company(request)
        if err:
            return err
        try:
            until = self.date(request, "until")
            sub = svc.extend_trial(org, request.user, days=request.data.get("days"), until=until,
                                   reason=str(request.data.get("reason") or ""))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        _audit(request, "UPDATE", "Subscription", sub.id,
               f"{org.organization_name}: trial extended to {sub.trial_ends_on}.", org=org)
        return self.ok("Trial extended.", _ent_row(org, su=True))


class SuSetStatusAPIView(_SuBase):
    """#SU {organization_id, status ACTIVE|PAST_DUE|EXPIRED|CANCELLED, period_end? (renewal date), reason?}.
    Until online payments (batch 55) this is how a paid company is marked active."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        org, err = self.company(request)
        if err:
            return err
        try:
            sub = svc.set_status(org, str(request.data.get("status") or "").upper(), request.user,
                                 period_end=self.date(request, "period_end"),
                                 reason=str(request.data.get("reason") or ""))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        _audit(request, "UPDATE", "Subscription", sub.id, f"{org.organization_name}: status {sub.status}.", org=org)
        return self.ok("Status changed.", _ent_row(org, su=True))


class SuOverrideAddAPIView(_SuBase):
    """#SU {organization_id, kind MODULE_GRANT|MODULE_REMOVE|EMPLOYEE_LIMIT|STORAGE_QUOTA|PRICE, module?,
    value? (number | UNLIMITED | amount), ends_on? (last day), reason}. A newer override of the same kind
    (same module for module kinds) replaces the old one."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        org, err = self.company(request)
        if err:
            return err
        try:
            with transaction.atomic():
                o = svc.add_override(org, request.user, str(request.data.get("kind") or "").upper(),
                                     str(request.data.get("reason") or ""),
                                     module=str(request.data.get("module") or "").strip(),
                                     value=request.data.get("value"), ends_on=self.date(request, "ends_on"))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        _audit(request, "CREATE", "SubscriptionOverride", o.id,
               f"{org.organization_name}: override {o.kind} {o.module or o.value}.", org=org)
        return self.ok("Override added.", {"override": svc.override_row(o), "plan": _ent_row(org, su=True)},
                       http_status=status.HTTP_201_CREATED)


class SuOverrideRemoveAPIView(_SuBase):
    """#SU {override_id, reason}."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        o = SubscriptionOverride.objects.select_related("organization").filter(
            id=request.data.get("override_id") or 0).first()
        if o is None:
            return self.fail("Override not found.", http_status=status.HTTP_404_NOT_FOUND)
        try:
            svc.remove_override(o, request.user, str(request.data.get("reason") or ""))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        _audit(request, "UPDATE", "SubscriptionOverride", o.id, f"{o.organization.organization_name}: override removed.",
               org=o.organization)
        return self.ok("Override removed.", {"override": svc.override_row(o),
                                             "plan": _ent_row(o.organization, su=True)})


class SuCompanyStorageAPIView(_SuBase):
    """#SU {organization_id} the company's storage from the latest scan (by type, largest files) + history."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        org, err = self.company(request)
        if err:
            return err
        return self.ok("Storage fetched.", {**svc.storage_for(org), "history": svc.storage_history(org)})


class SuDashboardAPIView(_SuBase):
    """#SU counts by status and plan, trials ending within 7 days, companies over limits."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        by_status, by_plan = {}, {}
        ending, over = [], []
        snap = svc.latest_scan()
        storage = {r.get("organization_id"): r.get("bytes", 0) for r in (snap.by_organization if snap else [])}
        for org in Organization.objects.all()[:5000]:
            ent = svc.entitlement(org)
            eff = ent["effective_status"] if ent["has_subscription"] else "NO_PLAN"
            by_status[eff] = by_status.get(eff, 0) + 1
            if ent["plan"]:
                by_plan[ent["plan"]["name"]] = by_plan.get(ent["plan"]["name"], 0) + 1
            if ent["status"] == "TRIAL" and ent["trial_days_left"] is not None and ent["effective_status"] == "TRIAL" \
                    and ent["trial_days_left"] <= 7:
                ending.append({"organization_id": org.id, "organization_name": org.organization_name,
                               "trial_ends_on": ent["trial_ends_on"], "trial_days_left": ent["trial_days_left"]})
            if ent["has_subscription"]:
                active = svc.active_employees(org)
                lim, quota = ent["employee_limit"], ent["storage_quota_mb"]
                if (lim is not None and active > lim) or (quota and storage.get(org.id, 0) > quota * 1048576):
                    over.append({"organization_id": org.id, "organization_name": org.organization_name,
                                 "employees": active, "employee_limit": lim,
                                 "storage_mb": round(storage.get(org.id, 0) / 1048576, 1), "storage_quota_mb": quota})
        return self.ok("Dashboard fetched.", {
            "by_status": by_status, "by_plan": by_plan,
            "trials_ending": sorted(ending, key=lambda r: r["trial_days_left"]), "over_limits": over,
            "plans": Plan.objects.filter(is_active=True).count()})


# =========================================================
# COMPANY ADMIN
# =========================================================
class MyPlanAPIView(_AdminBase):
    """#A perm settings.manage: plan, status, trial / renewal, modules (with source), employees vs limit,
    storage vs quota, extras added for the company."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        data = _ent_row(org)
        st = svc.storage_for(org)
        data["storage"] = {k: st[k] for k in ("scanned_at", "bytes", "mb", "files", "quota_mb", "used_percent",
                                              "level")}
        return self.ok("Plan fetched.", data)


class PlanCompareAPIView(_AdminBase):
    """#A perm settings.manage: public active plans side by side; current marked."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        ent = svc.entitlement(org)
        current = ent["plan"]["id"] if ent["plan"] else None
        plans = list(Plan.objects.filter(is_active=True).filter(Q(is_public=True) | Q(id=current)))
        return self.ok("Plans fetched.", {
            "current_plan_id": current, "core": CORE_AREAS,
            "modules": [{"code": c, "label": LABELS[c]} for c in MODULE_CODES],
            "plans": [{**svc.plan_row(p, full=False), "is_current": p.id == current,
                       "module_codes": p.modules} for p in plans]})


class PlanHistoryAPIView(_AdminBase):
    """#A perm settings.manage: plan changes, trial, extras added / removed (prices hidden)."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        rows = SubscriptionEvent.objects.filter(organization=org, visible_to_company=True)[:200]
        return self.ok("History fetched.", [svc.event_row(e) for e in rows])


class PlanChangeRequestAPIView(_AdminBase):
    """#A perm settings.manage {plan_id?, modules? [codes], employee_limit?, note?}: asks the platform team
    for an upgrade / extra (until online payments). Super admins are notified."""

    def post(self, request):
        from app.communications.notification_service import notify
        org, err = self.org_admin(request)
        if err:
            return err
        d = request.data
        plan = Plan.objects.filter(id=d.get("plan_id") or 0, is_active=True).first() if d.get("plan_id") else None
        if d.get("plan_id") and plan is None:
            return self.fail("Validation failed.", {"plan_id": ["Plan not found."]})
        mods = d.get("modules") or []
        if isinstance(mods, str):
            mods = [m.strip() for m in mods.split(",") if m.strip()]
        mods = [m for m in mods if m in LABELS]
        note = str(d.get("note") or "").strip()[:1000]
        if not plan and not mods and not d.get("employee_limit") and not note:
            return self.fail("Say what you need: plan_id, modules, employee_limit or a note.")
        parts = ([f"plan {plan.name}"] if plan else []) + ([", ".join(LABELS[m] for m in mods)] if mods else []) \
            + ([f"{d.get('employee_limit')} employees"] if d.get("employee_limit") else [])
        text = f"{org.organization_name} asked for " + ("; ".join(parts) or "a change") + "."
        ev = svc.event(org, "CHANGE_REQUESTED", text, request.user,
                       {"plan_id": plan.id if plan else None, "modules": mods,
                        "employee_limit": d.get("employee_limit"), "note": note})
        admins = list(User.objects.filter(is_superuser=True, is_active=True))
        if admins:
            transaction.on_commit(lambda: notify(users=admins, event_code="PLAN_CHANGE_REQUEST",
                                                 title="Plan change request", body=text + (f" Note: {note}" if note else ""),
                                                 reference_type="organization", reference_id=org.id))
        return self.ok("Request sent to the platform team.", svc.event_row(ev),
                       http_status=status.HTTP_201_CREATED)


class StorageSummaryAPIView(_AdminBase):
    """#A perm settings.manage: used vs quota (latest scan), level OK / WARNING (80%) / FULL."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        st = svc.storage_for(org)
        return self.ok("Storage fetched.", {k: st[k] for k in ("scanned_at", "bytes", "mb", "files", "quota_mb",
                                                              "used_percent", "level")})


class StorageBreakdownAPIView(_AdminBase):
    """#A perm settings.manage: by type [{category, label, bytes, mb, files}]."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        st = svc.storage_for(org)
        cats = [{**c, "mb": round(c.get("bytes", 0) / 1048576, 1)} for c in st["categories"]]
        return self.ok("Storage fetched.", {"scanned_at": st["scanned_at"], "bytes": st["bytes"], "categories": cats})


class StorageLargestFilesAPIView(_AdminBase):
    """#A perm settings.manage {category?}: the company's largest files (up to 20 from the latest scan)."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        st = svc.storage_for(org)
        rows = st["largest"]
        if request.data.get("category"):
            rows = [r for r in rows if r.get("category") == request.data.get("category")]
        return self.ok("Files fetched.", {"scanned_at": st["scanned_at"],
                                          "files": [{**r, "mb": round(r.get("bytes", 0) / 1048576, 2)} for r in rows]})


class StorageHistoryAPIView(_AdminBase):
    """#A perm settings.manage: one point per month (latest scan of each month), newest first."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        return self.ok("Storage history fetched.", svc.storage_history(org))


# =========================================================
# EVERYONE (apps)
# =========================================================
class MyAccessAPIView(_Base):
    """#E #A modules switched on for my company + read-only flag (hide what the plan does not include)."""

    def post(self, request):
        org, err = get_user_organization(request)
        if err:
            return err
        return self.ok("Access fetched.", svc.public_access(org))
