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
from django.utils import timezone  # batch 62
from rest_framework import status

from app.accounts.models import Organization, User
from app.accounts.services import is_super_admin
from app.audit.services import log_activity
from common.permissions import OrgAPIView, has_perm
from common.services import get_user_organization

from . import services as svc
from .models import PlatformSubscriptionSettings, Plan, Subscription, SubscriptionEvent, SubscriptionOverride
from .modules import CORE_AREAS, LABELS, MODULE_CODES, MODULES
from common.links import public_base, public_url  # batch 64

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
                     "enabled": c in ent["modules"]} for c in svc.available_modules()],
        "employees": {"active": active, "limit": limit, "plan_limit": ent.get("plan_employee_limit"),
                      "room": room, "level": _lvl(active, limit)},
        "storage_quota_mb": ent["storage_quota_mb"], "plan_storage_quota_mb": ent.get("plan_storage_quota_mb"),
        "price": ent.get("plan_price"),
    }
    row.update(svc.billing_flags(org))        # batch 55: payment_due, cancel_at_period_end, scheduled_plan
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
        off = set(svc.disabled_modules())
        return self.ok("Modules fetched.", {"core": CORE_AREAS, "modules": [
            {"code": c, "label": label, "url_prefixes": prefixes, "available": c not in off}
            for c, label, prefixes in MODULES]})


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
        if cycle is not None and cycle not in ("MONTHLY", "QUARTERLY", "HALF_YEARLY", "YEARLY"):
            errors["billing_cycle"] = ["MONTHLY, QUARTERLY, HALF_YEARLY or YEARLY."]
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
    trial_reminder_days?, signup_mode?, disabled_modules? (batch 58b: list of module codes switched off for
    the whole platform; default ["social_media"]), enforce_legal_acceptance? (batch 62: 428 until accepted)}."""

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
        if "enforce_legal_acceptance" in d:       # batch 62
            cfg.enforce_legal_acceptance, changed = bool(self.parse_bool(d.get("enforce_legal_acceptance"))), True
        if "public_signup_enabled" in d:          # batch 56 (kept: true = OPEN, false = CLOSED)
            cfg.public_signup_enabled, changed = bool(self.parse_bool(d.get("public_signup_enabled"))), True
            cfg.signup_mode = "OPEN" if cfg.public_signup_enabled else "CLOSED"
        if "signup_mode" in d:                    # batch 57
            mode = str(d.get("signup_mode") or "").upper()
            if mode not in ("CLOSED", "REQUEST", "OPEN"):
                errors["signup_mode"] = ["CLOSED, REQUEST or OPEN."]
            else:
                cfg.signup_mode, cfg.public_signup_enabled, changed = mode, mode == "OPEN", True
        if "disabled_modules" in d:               # batch 58b: modules switched off for the whole platform
            from common.services import data_list
            codes = data_list(d, "disabled_modules")
            bad = [c for c in codes if c not in LABELS]
            if bad:
                errors["disabled_modules"] = ["Unknown module: " + ", ".join(map(str, bad))]
            else:
                cfg.disabled_modules, changed = [c for c in MODULE_CODES if c in codes], True
        if "deletion_warning_days" in d:
            parts = [x.strip() for x in str(d.get("deletion_warning_days") or "").split(",") if x.strip()]
            if not all(x.isdigit() and int(x) <= 365 for x in parts):
                errors["deletion_warning_days"] = ['Days before deletion, e.g. "30,7".']
            else:
                cfg.deletion_warning_days, changed = ",".join(parts), True
        for key, lo, hi in (("trial_days", 1, 365), ("grace_days", 0, 90), ("trial_reminder_days", 0, 30),
                            ("data_retention_days", 30, 3650), ("export_expiry_days", 1, 30)):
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
            "trial_reminder_days": cfg.trial_reminder_days, "public_signup_enabled": cfg.public_signup_enabled,
            "signup_mode": cfg.signup_mode, "enforce_legal_acceptance": cfg.enforce_legal_acceptance,
            "data_retention_days": cfg.data_retention_days, "deletion_warning_days": cfg.deletion_warning_days,
            "export_expiry_days": cfg.export_expiry_days,
            "disabled_modules": cfg.disabled_modules or [],
            "modules": [{"code": c, "label": LABELS[c], "available": c not in (cfg.disabled_modules or [])}
                        for c in MODULE_CODES],
            "updated_at": cfg.updated_at})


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
            "modules": [{"code": c, "label": LABELS[c]} for c in svc.available_modules()],
            "plans": [{**svc.plan_row(p, full=False), "is_current": p.id == current,
                       "module_codes": [c for c in p.modules if c in svc.available_modules()]} for p in plans]})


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
        try:                                                    # batch 59: email when switched on
            from app.platform_support.alerts import _email
            transaction.on_commit(lambda: _email("PLAN_CHANGE_REQUEST", f"Plan change request: {org.organization_name}",
                                                 text + (f" Note: {note}" if note else "")))
        except Exception:
            pass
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
        return self.ok("Access fetched.", {**svc.public_access(org),
                                           "legal_to_accept": svc.legal_flags(request.user, org)})


# =========================================================
# BATCH 55: BILLING
# =========================================================
from django.http import HttpResponse  # noqa: E402
from rest_framework.permissions import AllowAny  # noqa: E402

from . import billing  # noqa: E402
from . import gateway  # noqa: E402
from .models import BillingProfile, CompanyBillingDetails, Invoice, Payment  # noqa: E402

BUYER_FIELDS = ("billing_name", "gstin", "address", "state_name", "email", "phone")
SELLER_FIELDS = ("legal_name", "trade_name", "address", "state_name", "gstin", "pan", "email", "phone", "sac_code",
                 "invoice_prefix", "bank_details", "footer_note")


def _gstin_ok(v):
    import re
    return not v or bool(re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]", v))


def _pdf_response(inv):
    data = billing.invoice_pdf(inv)
    name = (inv.number or f"PROFORMA-{inv.id}").replace("/", "-")
    resp = HttpResponse(data, content_type="application/pdf")
    resp["Content-Disposition"] = f'attachment; filename="{name}.pdf"'
    return resp


# ---------------------------------------------------------------- company admin
class _BillingBase(_AdminBase):
    def invoice(self, request, org):
        inv = Invoice.objects.select_related("plan").filter(organization=org, id=request.data.get("invoice_id") or 0) \
            .first()
        if inv is None:
            return None, self.fail("Invoice not found.", http_status=status.HTTP_404_NOT_FOUND)
        return inv, None

    def plan_arg(self, request):
        plan = Plan.objects.filter(id=request.data.get("plan_id") or 0, is_active=True).first()
        if plan is None:
            return None, self.fail("Validation failed.", {"plan_id": ["Active plan not found."]})
        return plan, None


class BillingDetailsAPIView(_BillingBase):
    """#A perm settings.manage: get (empty body) / save the company's invoice details {billing_name?, gstin?,
    address?, state_name?, email?, phone?}. Empty fields fall back to the company profile."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        sent = {k: str(request.data.get(k) or "").strip() for k in BUYER_FIELDS if k in request.data}
        if sent:
            if "gstin" in sent:
                sent["gstin"] = sent["gstin"].upper()
                if not _gstin_ok(sent["gstin"]):
                    return self.fail("Validation failed.", {"gstin": ["Not a valid GSTIN (15 characters)."]})
            d, _ = CompanyBillingDetails.objects.get_or_create(organization=org)
            for k, v in sent.items():
                setattr(d, k, v)
            d.updated_by = request.user
            d.save()
            _audit(request, "UPDATE", "CompanyBillingDetails", d.id, "Billing details updated.", org=org, new=sent)
        d = CompanyBillingDetails.objects.filter(organization=org).first()
        return self.ok("Saved." if sent else "Billing details fetched.", {
            "saved": {k: getattr(d, k) if d else "" for k in BUYER_FIELDS},
            "on_invoice": billing.buyer_details(org)})


class BillingQuoteAPIView(_BillingBase):
    """#A {plan_id} what choosing the plan costs now: NEW | RENEW | UPGRADE (pro-rated) | DOWNGRADE (at renewal)."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        plan, err = self.plan_arg(request)
        if err:
            return err
        try:
            return self.ok("Quote ready.", billing.quote(org, plan))
        except svc.SubscriptionError as exc:
            return self.err(exc)


class BillingCheckoutAPIView(_BillingBase):
    """#A {plan_id}: DOWNGRADE is scheduled (no payment); zero amount applies at once; otherwise an invoice +
    a Razorpay order -> data.checkout for Razorpay Checkout (key_id, order_id, amount in paise, prefill ...).
    After the payment call billing/verify/."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        plan, err = self.plan_arg(request)
        if err:
            return err
        try:
            out = billing.checkout(org, plan, request.user)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        msg = {"DOWNGRADE": "Plan change scheduled for your renewal."}.get(out["type"]) or (
            "Plan updated." if out.get("applied") else "Complete the payment.")
        return self.ok(msg, out)


class BillingPayInvoiceAPIView(_BillingBase):
    """#A {invoice_id} start paying an unpaid invoice (e.g. a renewal) -> data.checkout."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        inv, err = self.invoice(request, org)
        if err:
            return err
        try:
            return self.ok("Complete the payment.", {"invoice": billing.invoice_row(inv),
                                                     "checkout": billing.pay_invoice(inv, request.user)})
        except svc.SubscriptionError as exc:
            return self.err(exc)


class BillingVerifyAPIView(_BillingBase):
    """#A {razorpay_order_id, razorpay_payment_id, razorpay_signature} (from Razorpay Checkout's handler).
    The webhook confirms the same payment too, so a closed browser never loses a payment."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        d = request.data
        try:
            inv = billing.verify_checkout(org, str(d.get("razorpay_order_id") or ""),
                                          str(d.get("razorpay_payment_id") or ""),
                                          str(d.get("razorpay_signature") or ""), request.user)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        return self.ok("Payment received. Thank you!", {"invoice": billing.invoice_row(inv),
                                                        "plan": _ent_row(org)})


class BillingFailedAPIView(_BillingBase):
    """#A {razorpay_order_id, reason?} the Checkout's payment.failed handler: records the failure (banner)."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        pay = Payment.objects.filter(organization=org, gateway_order_id=request.data.get("razorpay_order_id") or "-") \
            .first()
        if pay is None:
            return self.fail("Payment not found.", http_status=status.HTTP_404_NOT_FOUND)
        billing.payment_failed(pay, str(request.data.get("reason") or "Payment failed."))
        return self.ok("Payment marked as failed. You can try again.", billing.payment_row(pay))


class BillingInvoiceListAPIView(_BillingBase):
    """#A {status? DUE|PAID|VOID|REFUNDED} the company's invoices."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        qs = Invoice.objects.select_related("plan").filter(organization=org)
        if request.data.get("status"):
            qs = qs.filter(status=str(request.data.get("status")).upper())
        return self.ok("Invoices fetched.", [billing.invoice_row(i) for i in qs[:500]])


class BillingInvoiceDetailAPIView(_BillingBase):
    """#A {invoice_id} lines, taxes, seller / buyer, payments."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        inv, err = self.invoice(request, org)
        if err:
            return err
        return self.ok("Invoice fetched.", billing.invoice_row(inv, full=True))


class BillingInvoicePdfAPIView(_BillingBase):
    """#A {invoice_id} -> PDF (tax invoice when paid; proforma while due)."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        inv, err = self.invoice(request, org)
        if err:
            return err
        try:
            return _pdf_response(inv)
        except svc.SubscriptionError as exc:
            return self.err(exc)


class BillingPaymentListAPIView(_BillingBase):
    """#A payments (online + recorded), failed attempts included."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        rows = Payment.objects.select_related("invoice").filter(organization=org).exclude(status="CREATED")[:500]
        return self.ok("Payments fetched.", [billing.payment_row(p) for p in rows])


class BillingCancelDowngradeAPIView(_BillingBase):
    """#A cancel a scheduled move to a cheaper plan."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        try:
            billing.cancel_downgrade(org, request.user)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        return self.ok("Scheduled change cancelled.", _ent_row(org))


class BillingCancelAPIView(_BillingBase):
    """#A {reason?} end the subscription at the end of the paid period (no renewal). Owner only."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        if org.owner_id != request.user.id:
            return self.fail("Only the company owner can cancel the subscription.",
                             http_status=status.HTTP_403_FORBIDDEN)
        try:
            billing.cancel_at_end(org, request.user, str(request.data.get("reason") or "").strip()[:500])
        except svc.SubscriptionError as exc:
            return self.err(exc)
        return self.ok("The subscription will end at the end of the paid period.", _ent_row(org))


class BillingResumeAPIView(_BillingBase):
    """#A undo a cancellation before the period ends."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        try:
            billing.resume(org, request.user)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        return self.ok("The subscription renews as usual.", _ent_row(org))


# ---------------------------------------------------------------- public webhook
class RazorpayWebhookAPIView(OrgAPIView):
    """#PUB Razorpay webhook (payment.captured, order.paid, payment.failed). Header X-Razorpay-Signature."""
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        import json
        raw = request._request.body
        if not gateway.verify_webhook(raw, request.META.get("HTTP_X_RAZORPAY_SIGNATURE")):
            return self.fail("Invalid signature.", http_status=status.HTTP_400_BAD_REQUEST)
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            return self.fail("Bad body.")
        try:
            result = billing.handle_webhook(payload)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Razorpay webhook failed")
            return self.fail("Could not process.", http_status=500)
        return self.ok(result)


# ---------------------------------------------------------------- super admin
class SuBillingProfileAPIView(_SuBase):
    """#SU get / save the seller details on every invoice {legal_name, trade_name, address, state_name, gstin, pan,
    email, phone, sac_code, invoice_prefix, gst_rate, invoice_days_before, reminder_days ("0,1,3,5"),
    suspend_after_days, bank_details, footer_note} + gateway status (no secrets)."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        p = BillingProfile.get()
        d, errors, changed = request.data, {}, False
        for k in SELLER_FIELDS:
            if k in d:
                v = str(d.get(k) or "").strip()
                if k in ("gstin", "pan", "invoice_prefix"):
                    v = v.upper()
                setattr(p, k, v)
                changed = True
        if not _gstin_ok(p.gstin):
            errors["gstin"] = ["Not a valid GSTIN (15 characters)."]
        if "gst_rate" in d:
            try:
                r = Decimal(str(d.get("gst_rate")))
                if not 0 <= r <= 28:
                    raise InvalidOperation
                p.gst_rate, changed = r, True
            except (InvalidOperation, ValueError):
                errors["gst_rate"] = ["0 to 28."]
        for k, lo, hi in (("invoice_days_before", 0, 30), ("suspend_after_days", 1, 365)):
            if k in d:
                v = str(d.get(k))
                if not v.isdigit() or not lo <= int(v) <= hi:
                    errors[k] = [f"{lo} to {hi}."]
                else:
                    setattr(p, k, int(v))
                    changed = True
        if "reminder_days" in d:
            parts = [x.strip() for x in str(d.get("reminder_days") or "").split(",") if x.strip()]
            if not all(x.isdigit() and int(x) <= 60 for x in parts):
                errors["reminder_days"] = ['Days after the due date, e.g. "0,1,3,5".']
            else:
                p.reminder_days, changed = ",".join(str(int(x)) for x in parts), True
        if errors:
            return self.fail("Validation failed.", errors)
        if changed:
            p.updated_by = request.user
            p.save()
            _audit(request, "UPDATE", "BillingProfile", p.id, "Billing profile updated.")
        data = {k: getattr(p, k) for k in SELLER_FIELDS}
        data.update({"gst_rate": str(p.gst_rate), "invoice_days_before": p.invoice_days_before,
                     "reminder_days": p.reminder_days, "suspend_after_days": p.suspend_after_days,
                     "updated_at": p.updated_at,
                     "gateway": {"provider": "RAZORPAY", "configured": gateway.is_configured(), "mode": gateway.mode(),
                                 "webhook_secret_set": bool(gateway._cfg("RAZORPAY_WEBHOOK_SECRET")),
                                 "webhook_path": "/subscriptions/billing/webhook/"}})
        return self.ok("Saved." if changed else "Billing profile fetched.", data)


class SuInvoiceListAPIView(_SuBase):
    """#SU {organization_id?, status?, kind?, from?, to? (issued), overdue? (true)} newest first (max 1000)."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        d = request.data
        qs = Invoice.objects.select_related("plan", "organization")
        if d.get("organization_id"):
            qs = qs.filter(organization_id=d.get("organization_id"))
        if d.get("status"):
            qs = qs.filter(status=str(d.get("status")).upper())
        if d.get("kind"):
            qs = qs.filter(kind=str(d.get("kind")).upper())
        try:
            if d.get("from"):
                qs = qs.filter(issued_on__gte=self.date(request, "from"))
            if d.get("to"):
                qs = qs.filter(issued_on__lte=self.date(request, "to"))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        if self.parse_bool(d.get("overdue")):
            qs = qs.filter(status="DUE", due_on__lt=svc.today())
        rows = [{**billing.invoice_row(i), "organization_id": i.organization_id,
                 "organization_name": i.organization.organization_name} for i in qs[:1000]]
        return self.ok("Invoices fetched.", rows)


class SuInvoiceDetailAPIView(_SuBase):
    """#SU {invoice_id}."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        inv = Invoice.objects.select_related("plan", "organization").filter(id=request.data.get("invoice_id") or 0) \
            .first()
        if inv is None:
            return self.fail("Invoice not found.", http_status=status.HTTP_404_NOT_FOUND)
        row = billing.invoice_row(inv, full=True)
        row["payments"] = [billing.payment_row(p, su=True) for p in inv.payments.all()]
        row["organization"] = {"id": inv.organization_id, "name": inv.organization.organization_name}
        return self.ok("Invoice fetched.", row)


class SuInvoicePdfAPIView(_SuBase):
    """#SU {invoice_id} -> PDF."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        inv = Invoice.objects.filter(id=request.data.get("invoice_id") or 0).first()
        if inv is None:
            return self.fail("Invoice not found.", http_status=status.HTTP_404_NOT_FOUND)
        return _pdf_response(inv)


class SuInvoiceCreateAPIView(_SuBase):
    """#SU {organization_id, lines [{description, quantity?, rate}] | description + amount, due_on?, notes?}
    a one-off charge (MANUAL). GST is added as usual."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        org, err = self.company(request)
        if err:
            return err
        d = request.data
        raw = d.get("lines") or ([{"description": d.get("description"), "quantity": 1, "rate": d.get("amount")}]
                                 if d.get("description") else [])
        lines = []
        try:
            for l in raw:
                qn = int(l.get("quantity") or 1)
                rate = billing.q2(Decimal(str(l.get("rate"))))
                if not str(l.get("description") or "").strip() or qn < 1 or rate <= 0:
                    raise ValueError
                lines.append({"description": str(l["description"]).strip()[:200], "quantity": qn, "rate": str(rate),
                              "amount": str(billing.q2(rate * qn))})
        except (TypeError, ValueError, InvalidOperation, AttributeError):
            return self.fail("Validation failed.", {"lines": ["Each line needs description, rate > 0, quantity >= 1."]})
        if not lines:
            return self.fail("Validation failed.", {"lines": ["Add at least one line."]})
        try:
            due = self.date(request, "due_on") or svc.today()
        except svc.SubscriptionError as exc:
            return self.err(exc)
        inv = billing.create_invoice(org, "MANUAL", lines, request.user, due_on=due,
                                     notes=str(d.get("notes") or "")[:1000])
        _audit(request, "CREATE", "Invoice", inv.id, f"{org.organization_name}: manual invoice ₹{inv.total}.", org=org)
        return self.ok("Invoice created.", billing.invoice_row(inv, full=True), http_status=status.HTTP_201_CREATED)


class SuInvoiceVoidAPIView(_SuBase):
    """#SU {invoice_id, reason} cancel an unpaid invoice."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        inv = Invoice.objects.select_related("organization").filter(id=request.data.get("invoice_id") or 0).first()
        if inv is None:
            return self.fail("Invoice not found.", http_status=status.HTTP_404_NOT_FOUND)
        try:
            billing.void_invoice(inv, str(request.data.get("reason") or ""), request.user)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        _audit(request, "UPDATE", "Invoice", inv.id, f"Invoice {inv.id} cancelled.", org=inv.organization)
        return self.ok("Invoice cancelled.", billing.invoice_row(inv))


class SuInvoiceRecordPaymentAPIView(_SuBase):
    """#SU {invoice_id, reference (UTR / cheque), paid_on?, note?} a payment received outside Razorpay: same
    effect as an online payment (plan / period applied, suspension for non-payment lifted)."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        inv = Invoice.objects.select_related("organization", "plan").filter(id=request.data.get("invoice_id") or 0) \
            .first()
        if inv is None:
            return self.fail("Invoice not found.", http_status=status.HTTP_404_NOT_FOUND)
        try:
            inv, pay = billing.record_offline(inv, request.user, str(request.data.get("reference") or ""),
                                              paid_on=self.date(request, "paid_on"),
                                              note=str(request.data.get("note") or ""))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        _audit(request, "UPDATE", "Invoice", inv.id, f"Offline payment recorded for {inv.number}.",
               org=inv.organization)
        return self.ok("Payment recorded.", billing.invoice_row(inv, full=True))


class SuInvoiceReminderAPIView(_SuBase):
    """#SU {invoice_id} send a payment reminder now."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        inv = Invoice.objects.select_related("organization").filter(id=request.data.get("invoice_id") or 0,
                                                                    status="DUE").first()
        if inv is None:
            return self.fail("Unpaid invoice not found.", http_status=status.HTTP_404_NOT_FOUND)
        svc.event(inv.organization, "PAYMENT_REMINDER", f"Reminder sent: ₹{inv.total} due {inv.due_on:%d %b %Y}.",
                  request.user, {"invoice_id": inv.id, "manual": True})
        billing._tell_company(inv.organization, "PAYMENT_REMINDER", "Payment due",
                              f"₹{inv.total} is due ({inv.due_on:%d %b %Y}). Pay from Plan & billing.")
        return self.ok("Reminder sent.")


class SuPaymentRefundAPIView(_SuBase):
    """#SU {payment_id, amount? (default: all that is left), reason}. Online payments are refunded through
    Razorpay; offline ones are only recorded (pay back yourself)."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        pay = Payment.objects.select_related("organization").filter(id=request.data.get("payment_id") or 0).first()
        if pay is None:
            return self.fail("Payment not found.", http_status=status.HTTP_404_NOT_FOUND)
        try:
            pay = billing.refund_payment(pay, request.data.get("amount"), str(request.data.get("reason") or ""),
                                         request.user)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        _audit(request, "UPDATE", "Payment", pay.id, f"Refund on payment {pay.id}.", org=pay.organization)
        return self.ok("Refund done.", billing.payment_row(pay, su=True))


class SuRevenueAPIView(_SuBase):
    """#SU {from?, to?} collected, refunded, outstanding, MRR estimate (active paid plans), by plan, by month."""

    def post(self, request):
        from collections import defaultdict
        if (e := self.guard(request)):
            return e
        try:
            frm = self.date(request, "from") or svc.today().replace(day=1)
            to = self.date(request, "to") or svc.today()
        except svc.SubscriptionError as exc:
            return self.err(exc)
        paid = list(Payment.objects.filter(status__in=("CAPTURED", "REFUNDED", "PARTIALLY_REFUNDED"),
                                           paid_at__gte=_start(frm), paid_at__lt=_start(to + timedelta(days=1))))
        collected = sum((p.amount for p in paid), Decimal("0"))
        refunded = sum((p.refunded_amount for p in paid), Decimal("0"))
        due = Invoice.objects.filter(status="DUE")
        mrr, by_plan = Decimal("0"), defaultdict(lambda: {"companies": 0, "mrr": Decimal("0")})
        for sub in Subscription.objects.select_related("plan", "organization").filter(status__in=("ACTIVE", "PAST_DUE")):
            price = billing.cycle_price(sub.organization, sub.plan)
            monthly = price / billing.CYCLE_MONTHS.get(sub.plan.billing_cycle, 1)
            mrr += monthly
            by_plan[sub.plan.name]["companies"] += 1
            by_plan[sub.plan.name]["mrr"] += monthly
        return self.ok("Revenue fetched.", {
            "from": frm, "to": to, "collected": str(billing.q2(collected)), "refunded": str(billing.q2(refunded)),
            "net": str(billing.q2(collected - refunded)), "payments": len(paid),
            "outstanding": str(billing.q2(sum((i.total for i in due), Decimal("0")))),
            "overdue_invoices": due.filter(due_on__lt=svc.today()).count(),
            "mrr_estimate": str(billing.q2(mrr)),
            "by_plan": {k: {"companies": v["companies"], "mrr": str(billing.q2(v["mrr"]))} for k, v in by_plan.items()},
            "note": "MRR excludes GST; yearly plans count as 1/12 per month."})


def _start(d):
    from django.utils import timezone as tz
    return tz.make_aware(tz.datetime.combine(d, tz.datetime.min.time()))


# =========================================================
# BATCH 56: SIGN-UP, TERMS, DATA EXPORT, DATA DELETION
# =========================================================
from rest_framework.throttling import AnonRateThrottle  # noqa: E402

from . import dataprivacy  # noqa: E402
from . import signup  # noqa: E402
from .models import DataExport, LegalDocument, OrganizationPurge, SignupRequest  # noqa: E402


class SignupThrottle(AnonRateThrottle):
    scope = "signup"
    rate = "30/hour"


def _start_job(task, *args):
    """Queue after commit; run inline when the worker cannot be reached."""
    import logging

    def go():
        try:
            task.delay(*args)
        except Exception:
            logging.getLogger(__name__).warning("Celery not reachable; running %s inline", task.name)
            task(*args)
    transaction.on_commit(go)


class _PublicBase(OrgAPIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [SignupThrottle]

    def err(self, exc):
        return self.fail(exc.message, exc.errors, http_status=exc.http_status)


def _google_signup_open(cfg):
    try:
        from app.accounts import google_auth
        from app.accounts.models import PlatformSecuritySettings
        p = PlatformSecuritySettings.get()
        return bool(cfg.signup_mode == "OPEN" and p.google_login_enabled and p.google_signup_enabled
                    and google_auth.configured())
    except Exception:                                          # noqa: BLE001
        return False


class PublicPlansAPIView(_PublicBase):
    """#PUB pricing page: public active plans + module catalogue + trial days + whether sign-up is open."""

    def post(self, request):
        cfg = PlatformSubscriptionSettings.get()
        return self.ok("Plans fetched.", {
            "signup_open": cfg.signup_mode == "OPEN", "signup_mode": cfg.signup_mode,
            "google_signup_open": _google_signup_open(cfg),                                  # batch 61
            "request_open": cfg.signup_mode == "REQUEST",
            "trial_days": cfg.trial_days if cfg.new_company_trial else 0,
            "trial_plan": cfg.default_plan.name if cfg.default_plan_id else None, "core": CORE_AREAS,
            "modules": [{"code": c, "label": LABELS[c]} for c in svc.available_modules()],
            "plans": [{**svc.plan_row(p, full=False),
                       "module_codes": [c for c in p.modules if c in svc.available_modules()]}
                      for p in Plan.objects.filter(is_active=True, is_public=True)]})


class PublicLegalAPIView(_PublicBase):
    """#PUB current Terms of Service and Privacy Policy {kind?} (with text)."""

    def post(self, request):
        docs = signup.current_documents()
        kind = str(request.data.get("kind") or "").upper()
        rows = [signup.document_row(d, full=True) for k, d in sorted(docs.items()) if not kind or k == kind]
        return self.ok("Documents fetched.", rows)


class SignupStartAPIView(_PublicBase):
    """#PUB {organization_name, first_name, last_name?, email, mobile, password, accept_terms: true} -> emails a
    6-digit code; data.signup_token for the next step. 403 when sign-up is closed."""

    def post(self, request):
        try:
            req = signup.start(request.data, request)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        return self.ok(f"We sent a 6-digit code to {req.email}. It is valid for {signup.OTP_MINUTES} minutes.",
                       {"signup_token": req.token, "email": req.email, "expires_in_minutes": signup.OTP_MINUTES},
                       http_status=status.HTTP_201_CREATED)


class SignupResendAPIView(_PublicBase):
    """#PUB {signup_token} new code (once a minute, 5 times)."""

    def post(self, request):
        try:
            req = signup.resend(request.data.get("signup_token"))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        return self.ok(f"A new code was sent to {req.email}.")


class SignupVerifyAPIView(_PublicBase):
    """#PUB {signup_token, code} -> company + owner login + trial; returns access / refresh tokens (signed in)."""

    def post(self, request):
        from rest_framework_simplejwt.tokens import RefreshToken
        from app.accounts.serializers import UserSerializer
        try:
            user, org = signup.verify(request.data.get("signup_token"), request.data.get("code"), request)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        refresh = RefreshToken.for_user(user)
        log_activity(request=request, user=user, action="CREATE", module="SIGNUP", object_type="Organization",
                     object_id=org.id, description=f"Company '{org.organization_name}' created by sign-up.",
                     organization=org)
        return self.ok("Your company is ready. Welcome!", {
            "access": str(refresh.access_token), "refresh": str(refresh), "user": UserSerializer(user).data,
            "organization": {"id": org.id, "name": org.organization_name, "code": org.organization_code},
            "plan": svc.public_access(org)}, http_status=status.HTTP_201_CREATED)


class SignupGoogleAPIView(_PublicBase):
    """#PUB batch 61 {id_token, organization_name, mobile, first_name?, last_name?, accept_terms: true} sign up with
    Google (email already verified by Google, no code) -> company + owner login + trial; signed in (tokens).
    The owner has no password yet: "Forgot password" sets one; Google sign-in works at once."""

    def post(self, request):
        from rest_framework_simplejwt.tokens import RefreshToken
        from app.accounts.serializers import UserSerializer
        try:
            user, org = signup.google_signup(request.data, request)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        refresh = RefreshToken.for_user(user)
        log_activity(request=request, user=user, action="CREATE", module="SIGNUP", object_type="Organization",
                     object_id=org.id, description=f"Company '{org.organization_name}' created by sign-up with Google.",
                     organization=org)
        return self.ok("Your company is ready. Welcome!", {
            "access": str(refresh.access_token), "refresh": str(refresh), "user": UserSerializer(user).data,
            "organization": {"id": org.id, "name": org.organization_name, "code": org.organization_code},
            "plan": svc.public_access(org), "has_password": False}, http_status=status.HTTP_201_CREATED)


class LegalAcceptAPIView(_Base):
    """#A #E {kinds? [TERMS, PRIVACY]} accept the current versions (owner: clears plan_access.legal_to_accept)."""

    def post(self, request):
        org, err = get_user_organization(request)
        if err:
            return err
        kinds = request.data.get("kinds")
        if isinstance(kinds, str):
            kinds = [k.strip().upper() for k in kinds.split(",") if k.strip()]
        done = signup.accept_current(request.user, org, request, kinds=kinds or None)
        from .legal import status_for
        return self.ok("Thank you.", {"accepted": done, "legal_to_accept": svc.legal_flags(request.user, org),
                                      "legal": status_for(request.user, org)})


class MyLegalAPIView(_Base):
    """#E #A batch 62: documents I still have to accept, with their text {}. blocking true = the app must show
    the accept screen now (other APIs answer 428 LEGAL_ACCEPTANCE_REQUIRED)."""

    def post(self, request):
        org, err = get_user_organization(request)
        if err:
            return err
        from .legal import status_for
        from .models import LegalDocument as _LD
        rows = status_for(request.user, org)
        docs = {d.id: d for d in _LD.objects.filter(id__in=[r["document_id"] for r in rows])}
        for r in rows:
            r["content"] = docs[r["document_id"]].content if r["document_id"] in docs else ""
        return self.ok("Fetched.", {"to_accept": rows, "blocking": any(r["blocking"] for r in rows)})


class SuLegalReportAPIView(_SuBase):
    """#SU batch 62 {document_id? | kind?} who accepted a document: totals + per company (default: the kind's
    document in force)."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        from .legal import effective_documents, report
        doc = None
        if request.data.get("document_id"):
            doc = LegalDocument.objects.filter(id=request.data.get("document_id")).first()
        elif request.data.get("kind"):
            doc = effective_documents().get(str(request.data.get("kind")).upper())
        if doc is None:
            return self.fail("Document not found.", http_status=status.HTTP_404_NOT_FOUND)
        return self.ok("Report fetched.", report(doc))


class DataExportRequestAPIView(_AdminBase):
    """#A owner only: start a ZIP of all company data (ready within minutes; owner is told)."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        if org.owner_id != request.user.id:
            return self.fail("Only the company owner can download all company data.",
                             http_status=status.HTTP_403_FORBIDDEN)
        try:
            e = dataprivacy.request_export(org, request.user)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        from .tasks import data_export_task
        _start_job(data_export_task, e.id)
        _audit(request, "CREATE", "DataExport", e.id, "Company data export requested.", org=org)
        return self.ok("Preparing your data. You will be told when it is ready.", dataprivacy.export_row(e),
                       http_status=status.HTTP_201_CREATED)


class DataExportListAPIView(_AdminBase):
    """#A owner only: exports with status and expiry."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        if org.owner_id != request.user.id:
            return self.fail("Only the company owner can see data exports.", http_status=status.HTTP_403_FORBIDDEN)
        return self.ok("Exports fetched.", [dataprivacy.export_row(e) for e in
                                            DataExport.objects.filter(organization=org)[:50]])


def _export_download(view, request, export):
    if export is None or export.status != "DONE" or not export.file_key:
        return view.fail("This export is not ready (or has expired).", http_status=status.HTTP_404_NOT_FOUND)
    fh = dataprivacy.open_file(export.file_key)
    data = fh.read()
    fh.close()
    DataExport.objects.filter(id=export.id).update(downloads=export.downloads + 1)
    _audit(request, "DOWNLOAD", "DataExport", export.id, "Company data export downloaded.", org=export.organization)
    resp = HttpResponse(data, content_type="application/zip")
    resp["Content-Disposition"] = f'attachment; filename="company-data-{export.organization_id}-{export.id}.zip"'
    return resp


class DataExportDownloadAPIView(_AdminBase):
    """#A owner only {export_id} -> ZIP."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        if org.owner_id != request.user.id:
            return self.fail("Only the company owner can download company data.", http_status=status.HTTP_403_FORBIDDEN)
        return _export_download(self, request, DataExport.objects.filter(
            organization=org, id=request.data.get("export_id") or 0).first())


# ---------------------------------------------------------------- super admin
class SuLegalListAPIView(_SuBase):
    """#SU all versions {kind?} with acceptance counts."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        qs = LegalDocument.objects.annotate(accepted=Count("acceptances"))
        if request.data.get("kind"):
            qs = qs.filter(kind=str(request.data.get("kind")).upper())
        return self.ok("Documents fetched.", [{**signup.document_row(d, full=True), "acceptances": d.accepted}
                                              for d in qs])


class SuLegalPublishAPIView(_SuBase):
    """#SU {kind TERMS|PRIVACY|BILLING|DPA|USER_TERMS|BIOMETRIC, version, title, content? | url?, audience?
    OWNER|ADMINS|ALL (default by kind), requires_acceptance? (true), effective_from? (date/time; blank = now),
    grace_days? (0-60), major_change? (true; false = earlier acceptance still counts), change_summary?}."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        d = request.data
        eff = None
        if d.get("effective_from"):                                   # batch 62
            from django.utils.dateparse import parse_date, parse_datetime
            raw = str(d.get("effective_from"))
            eff = parse_datetime(raw)
            if eff is None and parse_date(raw):
                from datetime import datetime, time as dtime
                eff = datetime.combine(parse_date(raw), dtime.min)
            if eff is None:
                return self.fail("Validation failed.", {"effective_from": ["YYYY-MM-DD or YYYY-MM-DDTHH:MM."]})
            if timezone.is_naive(eff):
                eff = timezone.make_aware(eff)
        try:
            doc = signup.publish(str(d.get("kind") or "").upper(), str(d.get("version") or ""),
                                 str(d.get("title") or ""), str(d.get("content") or ""), str(d.get("url") or ""),
                                 request.user, audience=d.get("audience"),
                                 requires_acceptance=self.parse_bool(d.get("requires_acceptance")) is not False,
                                 effective_from=eff, grace_days=d.get("grace_days") or 0,
                                 major_change=self.parse_bool(d.get("major_change")) is not False,
                                 change_summary=str(d.get("change_summary") or ""))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        _audit(request, "CREATE", "LegalDocument", doc.id, f"{doc.get_kind_display()} {doc.version} published.")
        return self.ok("Published.", signup.document_row(doc, full=True), http_status=status.HTTP_201_CREATED)


class SuSignupListAPIView(_SuBase):
    """#SU {status? PENDING|DONE|EXPIRED, search?} recent sign-ups."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        qs = SignupRequest.objects.all()
        if request.data.get("status"):
            qs = qs.filter(status=str(request.data.get("status")).upper())
        if request.data.get("search"):
            s = str(request.data.get("search"))
            qs = qs.filter(Q(email__icontains=s) | Q(organization_name__icontains=s) | Q(mobile__icontains=s))
        return self.ok("Sign-ups fetched.", [signup.signup_row(r) for r in qs[:500]])


class SuDataExportRequestAPIView(_SuBase):
    """#SU {organization_id} export a company's data (also a closed / suspended one)."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        org, err = self.company(request)
        if err:
            return err
        try:
            ex = dataprivacy.request_export(org, request.user)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        from .tasks import data_export_task
        _start_job(data_export_task, ex.id)
        _audit(request, "CREATE", "DataExport", ex.id, f"{org.organization_name}: data export by super admin.", org=org)
        return self.ok("Export started.", dataprivacy.export_row(ex), http_status=status.HTTP_201_CREATED)


class SuDataExportListAPIView(_SuBase):
    """#SU {organization_id}."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        org, err = self.company(request)
        if err:
            return err
        return self.ok("Exports fetched.", [dataprivacy.export_row(x) for x in
                                            DataExport.objects.filter(organization=org)[:50]])


class SuDataExportDownloadAPIView(_SuBase):
    """#SU {export_id} -> ZIP."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        return _export_download(self, request, DataExport.objects.select_related("organization").filter(
            id=request.data.get("export_id") or 0).first())


class SuDeletionListAPIView(_SuBase):
    """#SU closed companies with their deletion state (WAITING days_left / DUE / DELETED) + deletion history."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        rows = []
        for org in Organization.objects.filter(status="CLOSED").order_by("organization_name"):
            rows.append({"organization_id": org.id, "organization_name": org.organization_name,
                         "organization_code": org.organization_code, **dataprivacy.deletion_state(org)})
        return self.ok("Closed companies fetched.", {
            "companies": rows, "history": [dataprivacy.purge_row(p) for p in OrganizationPurge.objects.all()[:200]],
            "retention_days": PlatformSubscriptionSettings.get().data_retention_days})


class SuDeletionPreviewAPIView(_SuBase):
    """#SU {organization_id} what would be deleted (rows per table, files, logins) and what is kept."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        org, err = self.company(request)
        if err:
            return err
        return self.ok("Preview ready.", dataprivacy.preview(org))


class SuDeletionRunAPIView(_SuBase):
    """#SU {organization_id, confirm_name (exact company name), reason, before_retention? (false)} delete a closed
    company's data for good. Cannot be undone. Runs in the background; see su/deletion/list/."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        org, err = self.company(request)
        if err:
            return err
        try:
            p = dataprivacy.start_purge(org, request.user, request.data.get("confirm_name"),
                                        str(request.data.get("reason") or ""),
                                        force=bool(self.parse_bool(request.data.get("before_retention"))))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        from .tasks import organization_purge_task
        _start_job(organization_purge_task, p.id)
        _audit(request, "DELETE", "Organization", org.id, f"Data deletion started for {org.organization_name}.",
               org=org, new={"purge_id": p.id, "reason": p.reason})
        return self.ok("Deletion started. It cannot be undone.", dataprivacy.purge_row(p),
                       http_status=status.HTTP_201_CREATED)



# =========================================================
# BATCH 57: DEMO / TRIAL REQUESTS (LEADS)
# =========================================================
from . import leads  # noqa: E402
from .models import DemoRequest  # noqa: E402


class LeadSubmitAPIView(_PublicBase):
    """#PUB {company_name, contact_name, email, mobile, employee_count?, city?, preferred_time?, message?, source?}
    -> emails a code (only when signup_mode is REQUEST). Nothing is created; it becomes a request for the team."""

    def post(self, request):
        try:
            lead = leads.submit(request.data, request)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        return self.ok(f"We sent a 6-digit code to {lead.email} to confirm your email.",
                       {"request_token": lead.token, "email": lead.email, "expires_in_minutes": leads.CODE_MINUTES},
                       http_status=status.HTTP_201_CREATED)


class LeadVerifyAPIView(_PublicBase):
    """#PUB {request_token, code} -> request sent to the team (super admins notified)."""

    def post(self, request):
        try:
            leads.verify(request.data.get("request_token"), request.data.get("code"))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        return self.ok("Thank you! Our team will contact you soon.")


class LeadResendAPIView(_PublicBase):
    """#PUB {request_token} new code."""

    def post(self, request):
        try:
            lead = leads.resend(request.data.get("request_token"))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        return self.ok(f"A new code was sent to {lead.email}.")


class _LeadBase(_SuBase):
    def lead(self, request):
        lead = DemoRequest.objects.filter(id=request.data.get("lead_id") or 0).first()
        if lead is None:
            return None, self.fail("Request not found.", http_status=status.HTTP_404_NOT_FOUND)
        return lead, None


class SuLeadListAPIView(_LeadBase):
    """#SU {status? (default: all confirmed), search?, follow_up_due? (true), include_unverified?} + counts."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        d = request.data
        qs = DemoRequest.objects.all()
        if not self.parse_bool(d.get("include_unverified")):
            qs = qs.exclude(status="UNVERIFIED")
        if d.get("status"):
            qs = qs.filter(status=str(d.get("status")).upper())
        if d.get("search"):
            s_ = str(d.get("search"))
            qs = qs.filter(Q(company_name__icontains=s_) | Q(contact_name__icontains=s_) | Q(email__icontains=s_)
                           | Q(mobile__icontains=s_))
        if self.parse_bool(d.get("follow_up_due")):
            qs = qs.filter(follow_up_on__lte=svc.today())
        counts = {k: DemoRequest.objects.filter(status=k).count() for k in ("NEW", "CONTACTED", "DEMO_DONE",
                                                                             "APPROVED", "REJECTED")}
        return self.ok("Requests fetched.", {"counts": counts, "rows": [leads.lead_row(x) for x in qs[:500]]})


class SuLeadDetailAPIView(_LeadBase):
    """#SU {lead_id}."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        lead, err = self.lead(request)
        if err:
            return err
        return self.ok("Request fetched.", leads.lead_row(lead, full=True))


class SuLeadUpdateAPIView(_LeadBase):
    """#SU {lead_id, status? NEW|CONTACTED|DEMO_DONE, follow_up_on? (YYYY-MM-DD, empty clears), note?}."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        lead, err = self.lead(request)
        if err:
            return err
        d = request.data
        try:
            fu = self.date(request, "follow_up_on") if d.get("follow_up_on") else None
            leads.update(lead, request.user, status=str(d.get("status") or "").upper() or None, follow_up_on=fu,
                         note=str(d.get("note") or "").strip() or None,
                         clear_follow_up="follow_up_on" in d and not d.get("follow_up_on"))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        return self.ok("Saved.", leads.lead_row(lead, full=True))


class SuLeadApproveAPIView(_LeadBase):
    """#SU {lead_id, plan_id, trial_days? (0 = no trial), period_end? (paid offline -> ACTIVE until then),
    organization_name? (default: the request's)} -> company + owner (set-password link emailed). No trial and no
    period_end = the plan waits for the first payment."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        lead, err = self.lead(request)
        if err:
            return err
        plan = Plan.objects.filter(id=request.data.get("plan_id") or 0).first()
        if plan is None:
            return self.fail("Validation failed.", {"plan_id": ["Plan not found."]})
        td = str(request.data.get("trial_days") or "0")
        if not td.isdigit() or int(td) > 365:
            return self.fail("Validation failed.", {"trial_days": ["0 to 365."]})
        try:
            org = leads.approve(lead, request.user, plan, trial_days=int(td), period_end=self.date(request, "period_end"),
                                organization_name=request.data.get("organization_name"),
                                base_url=public_base(request))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        _audit(request, "CREATE", "Organization", org.id, f"Company created from demo request {lead.id}.", org=org)
        return self.ok("Company created; the owner was emailed sign-in details.",
                       {"lead": leads.lead_row(lead, full=True), "organization_id": org.id,
                        "organization_code": org.organization_code, "plan": _ent_row(org, su=True)},
                       http_status=status.HTTP_201_CREATED)


class SuLeadRejectAPIView(_LeadBase):
    """#SU {lead_id, reason, send_email? (false)}."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        lead, err = self.lead(request)
        if err:
            return err
        try:
            leads.reject(lead, request.user, str(request.data.get("reason") or ""),
                         send_email=bool(self.parse_bool(request.data.get("send_email"))))
        except svc.SubscriptionError as exc:
            return self.err(exc)
        return self.ok("Request rejected.", leads.lead_row(lead, full=True))


class SuLeadLinkAPIView(_LeadBase):
    """#SU {lead_id, organization_id} the company was created by hand: mark the request done and link it."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        lead, err = self.lead(request)
        if err:
            return err
        org, err = self.company(request)
        if err:
            return err
        try:
            leads.link(lead, org, request.user)
        except svc.SubscriptionError as exc:
            return self.err(exc)
        return self.ok("Linked.", leads.lead_row(lead, full=True))


# =========================================================
# BATCH 59: companies without a plan, storage clean-up requests, delete a data export
# =========================================================

class SuNoPlanListAPIView(_SuBase):
    """#SU companies with no subscription yet (all modules, no limits): {search?, include_inactive?}."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        from app.accounts.models import Organization
        qs = Organization.objects.exclude(id__in=Subscription.objects.values("organization_id")).select_related("owner")
        if not self.parse_bool(request.data.get("include_inactive")):
            qs = qs.filter(is_active=True)
        q = str(request.data.get("search") or "").strip()
        if q:
            qs = qs.filter(Q(organization_name__icontains=q) | Q(owner__email__icontains=q))
        rows = [{"organization_id": o.id, "organization_name": o.organization_name,
                 "organization_code": getattr(o, "organization_code", None), "is_active": o.is_active,
                 "status": getattr(o, "status", None), "created_at": o.created_at,
                 "employees": svc.active_employees(o),
                 "owner": ({"id": o.owner_id, "name": f"{o.owner.first_name} {o.owner.last_name}".strip(),
                            "email": o.owner.email, "mobile": o.owner.mobile} if o.owner_id else None)}
                for o in qs.order_by("-created_at")[:500]]
        return self.ok("Companies without a plan fetched.", {"rows": rows, "count": len(rows)})


class SuNoPlanAssignAPIView(_SuBase):
    """#SU bulk: {organization_ids, plan_id, start: TRIAL | ACTIVE | UNPAID, trial_days?, period_end? (ACTIVE),
    reason?} for companies that have no plan yet (others are skipped)."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        from app.accounts.models import Organization
        from common.services import data_list
        try:
            ids = [int(x) for x in data_list(request.data, "organization_ids")]
        except (TypeError, ValueError):
            return self.fail("Validation failed.", {"organization_ids": ["A list of company ids."]})
        if not ids:
            return self.fail("Validation failed.", {"organization_ids": ["Choose at least one company."]})
        plan = Plan.objects.filter(id=request.data.get("plan_id") or 0).first()
        if plan is None:
            return self.fail("Validation failed.", {"plan_id": ["Plan not found."]})
        start = str(request.data.get("start") or "TRIAL").upper()
        if start not in ("TRIAL", "ACTIVE", "UNPAID"):
            return self.fail("Validation failed.", {"start": ["TRIAL, ACTIVE or UNPAID."]})
        try:
            period_end = self.date(request, "period_end")
        except svc.SubscriptionError as exc:
            return self.err(exc)
        if start == "ACTIVE" and not period_end:
            return self.fail("Validation failed.", {"period_end": ["Paid until which date?"]})
        reason = str(request.data.get("reason") or "Plan assigned to a company without a plan")[:200]
        done, skipped = [], []
        for org in Organization.objects.filter(id__in=ids):
            if Subscription.objects.filter(organization=org).exists():
                skipped.append({"organization_id": org.id, "reason": "Already has a plan"})
                continue
            try:
                with transaction.atomic():
                    if start == "UNPAID":
                        svc.start_unpaid(org, plan=plan, user=request.user, reason=reason)
                    else:
                        svc.assign_plan(org, plan, request.user, status=start,
                                        trial_days=request.data.get("trial_days") if start == "TRIAL" else None,
                                        period_end=period_end if start == "ACTIVE" else None, reason=reason)
                done.append({"organization_id": org.id, "organization_name": org.organization_name})
                _audit(request, "UPDATE", "Subscription", None,
                       f"{org.organization_name}: plan {plan.name} ({start}) — company had no plan.", org=org)
            except svc.SubscriptionError as exc:
                skipped.append({"organization_id": org.id, "reason": str(exc), "errors": getattr(exc, "errors", None)})
        missing = sorted(set(ids) - {r["organization_id"] for r in done + skipped})
        skipped += [{"organization_id": i, "reason": "Company not found"} for i in missing]
        return self.ok(f"Plan assigned to {len(done)} compan{'y' if len(done) == 1 else 'ies'}; {len(skipped)} skipped.",
                       {"assigned": done, "skipped": skipped})


CLEANUP_REQUEST_TYPES = ("ATTENDANCE_SELFIES", "CHAT_FILES", "VISITOR_PHOTOS", "HELPDESK_FILES", "SUPPORT_FILES",
                         "REJECTED_APPLICANT_FILES", "WORKLOG_FILES", "DATA_EXPORTS")


class StorageRequestCleanupAPIView(_AdminBase):
    """#A perm settings.manage. {} -> the types that may be requested; {types, older_than_days, note?} -> a platform
    support ticket (category STORAGE) for the platform team, with the details filled in."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        from app.storage_manager.services import label_for
        from common.services import data_list
        options = [{"code": c, "label": label_for(c)} for c in CLEANUP_REQUEST_TYPES]
        types = [str(t).strip().upper() for t in data_list(request.data, "types") if str(t).strip()]
        if not types:
            return self.ok("Clean-up options fetched.", {"types": options, "min_days": 7,
                                                         "note": "Employee documents, bills, payment / project / "
                                                                 "client documents and tax proofs are never deleted."})
        errors = {}
        bad = [t for t in types if t not in CLEANUP_REQUEST_TYPES]
        if bad:
            errors["types"] = [f"Not allowed: {', '.join(bad)}"]
        try:
            days = int(request.data.get("older_than_days"))
            if not 7 <= days <= 3650:
                raise ValueError
        except (TypeError, ValueError):
            errors["older_than_days"] = ["7 to 3650 days."]
        if errors:
            return self.fail("Validation failed.", errors)
        from app.platform_support import services as support
        labels = ", ".join(label_for(t) for t in types)
        note = str(request.data.get("note") or "").strip()[:2000]
        try:
            with transaction.atomic():
                t = support.create_ticket(org, request.user, {
                    "category": "STORAGE", "priority": "NORMAL", "source": "WEB", "module": "Storage",
                    "subject": f"Storage clean-up request: {labels}"[:200],
                    "description": (f"Please delete these files older than {days} days: {labels}."
                                    + (f"\n\nNote: {note}" if note else ""))}, [])
                t.request_details = {"kind": "STORAGE_CLEANUP", "types": types, "older_than_days": days,
                                     "note": note}
                t.save(update_fields=["request_details"])
        except support.SupportError as exc:
            return self.fail(str(exc), exc.errors)
        _audit(request, "CREATE", "PlatformTicket", t.id, f"Storage clean-up requested ({labels}, {days} days).",
               org=org)
        return self.ok("Clean-up request sent to the platform team.",
                       {"ticket_id": t.id, "number": t.number, "types": types, "older_than_days": days},
                       http_status=status.HTTP_201_CREATED)


def _delete_export(view, request, export, org):
    if export is None:
        return view.fail("Export not found.", http_status=status.HTTP_404_NOT_FOUND)
    if export.status in ("QUEUED", "RUNNING"):
        return view.fail("This export is still being prepared.")
    if export.file_key:
        dataprivacy.delete_files([export.file_key])
    DataExport.objects.filter(id=export.id).update(status="DELETED", file_key="")
    _audit(request, "DELETE", "DataExport", export.id, "Company data export deleted.", org=org)
    return view.ok("Export deleted.", {"export_id": export.id, "status": "DELETED"})


class DataExportDeleteAPIView(_AdminBase):
    """#A owner only {export_id}: delete the ZIP now (no need to wait for it to expire)."""

    def post(self, request):
        org, err = self.org_admin(request)
        if err:
            return err
        if org.owner_id != request.user.id:
            return self.fail("Only the company owner can delete company data exports.",
                             http_status=status.HTTP_403_FORBIDDEN)
        return _delete_export(self, request, DataExport.objects.filter(
            organization=org, id=request.data.get("export_id") or 0).first(), org)


class SuDataExportDeleteAPIView(_SuBase):
    """#SU {export_id}"""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        ex = DataExport.objects.select_related("organization").filter(id=request.data.get("export_id") or 0).first()
        return _delete_export(self, request, ex, ex.organization if ex else None)


# =========================================================
# Batch 68: maintenance notices (#SU) + system status (#PUB, every app)
# =========================================================
def _maint_validate(d, n=None):
    from django.utils.dateparse import parse_datetime
    from common.services import data_list
    from .maintenance import APPS, module_labels
    errors, out = {}, {}
    if n is None or "title" in d:
        t = str(d.get("title") or "").strip()
        if not t:
            errors["title"] = ["Required."]
        out["title"] = t[:120]
    if "message" in d:
        out["message"] = str(d.get("message") or "").strip()[:300]
    if n is None or "modules" in d:
        mods = [str(m) for m in data_list(d, "modules")]
        labels = module_labels()
        bad = [m for m in mods if m not in labels]
        if not mods:
            errors["modules"] = ["Choose at least one module, or ALL for the whole site."]
        elif bad:
            errors["modules"] = ["Unknown: " + ", ".join(bad)]
        out["modules"] = ["ALL"] if "ALL" in mods else [m for m in MODULE_CODES if m in mods]
    if "apps" in d:
        apps = [str(a).upper() for a in data_list(d, "apps")]
        if [a for a in apps if a not in APPS]:
            errors["apps"] = ["EMPLOYEE, ADMIN and / or KIOSK (empty = all)."]
        out["apps"] = [a for a in APPS if a in apps]
    if "organization_ids" in d:
        ids = data_list(d, "organization_ids")
        try:
            ids = sorted({int(i) for i in ids})
        except (TypeError, ValueError):
            errors["organization_ids"] = ["Numbers only."]
            ids = []
        if ids and Organization.objects.filter(id__in=ids).count() != len(ids):
            errors["organization_ids"] = ["Company not found."]
        out["organization_ids"] = ids
    for f in ("starts_at", "ends_at"):
        if f in d:
            v = d.get(f)
            if v in (None, ""):
                out[f] = None
                continue
            dt = parse_datetime(str(v))
            if dt is None:
                errors[f] = ["Use a date-time like 2027-01-10T14:00:00+05:30."]
                continue
            out[f] = timezone.make_aware(dt, timezone.get_current_timezone()) if timezone.is_naive(dt) else dt
    if "banner_hours_before" in d:
        try:
            out["banner_hours_before"] = max(0, min(int(d.get("banner_hours_before")), 168))
        except (TypeError, ValueError):
            errors["banner_hours_before"] = ["0-168 hours."]
    starts = out.get("starts_at", n.starts_at if n else None) or timezone.now()
    out["starts_at"] = starts
    ends = out.get("ends_at", n.ends_at if n else None)
    if ends is not None and ends <= starts:
        errors["ends_at"] = ["Must be after the start."]
    return out, errors


class SuMaintenanceListAPIView(_SuBase):
    """#SU {state?: ACTIVE | SCHEDULED | ENDED} maintenance notices, newest first."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        from .maintenance import notice_row
        from .models import MaintenanceNotice
        rows = [notice_row(n, su=True) for n in MaintenanceNotice.objects.select_related("created_by")[:300]]
        state = str(request.data.get("state") or "").upper()
        if state:
            rows = [r for r in rows if r["state"] == state]
        return self.ok("Maintenance notices.", rows)


class SuMaintenanceSaveAPIView(_SuBase):
    """#SU create / update {notice_id?, title, message?, modules: [codes] | ["ALL"], apps?: [EMPLOYEE, ADMIN, KIOSK]
    ([] = all), organization_ids? ([] = all), starts_at? (now), ends_at? (empty = until ended), banner_hours_before?}"""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        from .maintenance import clear, notice_row
        from .models import MaintenanceNotice
        n = None
        if request.data.get("notice_id"):
            n = MaintenanceNotice.objects.filter(id=request.data.get("notice_id")).first()
            if n is None:
                return self.fail("Notice not found.", http_status=status.HTTP_404_NOT_FOUND)
            if not n.is_active:
                return self.fail("This notice has ended. Create a new one.")
        data, errors = _maint_validate(request.data, n)
        if errors:
            return self.fail("Validation failed.", errors)
        if n is None:
            n = MaintenanceNotice(created_by=request.user, **data)
        else:
            for k, v in data.items():
                setattr(n, k, v)
        n.save()
        clear()
        _audit(request, "UPDATE" if request.data.get("notice_id") else "CREATE", "MaintenanceNotice", n.id,
               f"Maintenance notice '{n.title}' saved.", new={"modules": n.modules, "apps": n.apps,
                                                              "starts_at": str(n.starts_at), "ends_at": str(n.ends_at)})
        return self.ok("Maintenance notice saved.", notice_row(n, su=True))


class SuMaintenanceEndAPIView(_SuBase):
    """#SU {notice_id} end now (or cancel a scheduled one)."""

    def post(self, request):
        if (e := self.guard(request)):
            return e
        from .maintenance import clear, notice_row
        from .models import MaintenanceNotice
        n = MaintenanceNotice.objects.filter(id=request.data.get("notice_id") or 0).first()
        if n is None:
            return self.fail("Notice not found.", http_status=status.HTTP_404_NOT_FOUND)
        if n.is_active:
            n.is_active, n.ended_at, n.ended_by = False, timezone.now(), request.user
            n.save(update_fields=["is_active", "ended_at", "ended_by", "updated_at"])
            clear()
            _audit(request, "UPDATE", "MaintenanceNotice", n.id, f"Maintenance notice '{n.title}' ended.")
        return self.ok("Maintenance ended.", notice_row(n, su=True))


class SystemStatusAPIView(_Base):
    """#PUB (token optional) {app?: EMPLOYEE | ADMIN | KIOSK}: maintenance in force now (show that section as
    unavailable) and upcoming (banner). Signed-in callers also get notices only for their company."""
    permission_classes = [AllowAny]

    def post(self, request):
        from .enforce import _organization
        from .maintenance import APPS, status as maint_status
        app = str(request.data.get("app") or "").upper() or None
        if app and app not in APPS:
            return self.fail("Validation failed.", {"app": ["EMPLOYEE, ADMIN or KIOSK."]})
        org_id = None
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            org = _organization(request)
            org_id = org.id if org else None
        return self.ok("System status.", maint_status(app, org_id))

    def get(self, request):
        return self.post(request)
