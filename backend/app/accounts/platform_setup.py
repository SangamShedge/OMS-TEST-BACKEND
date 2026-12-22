"""
Batch 52: platform data the super admin needs once (and can re-check any time). Like a seed: adds only what is
missing, never deletes, never changes a row (one opt-in exception: fix_outdated closes an old PF ceiling row).

run_setup(apply=False)   preview: what is there / what would be added (rolled back, changes nothing)
run_setup(apply=True)    adds the missing parts

Items
  roles             Role "Admin", "Employee"
  permissions       permission catalog synced from the code (new permissions after an update appear here)
  tax_rules         income tax rules + TDS slab bands of the current tax year (old + new regime)
  statutory_rates   platform PF / EPS / EDLI / ESI rates and wage ceilings
                      PF 12% + 12% (EPS 8.33% inside the employer 12%), EDLI 0.5%: ceiling 15,000 from 1 Sep 2014,
                      25,000 from 17 Sep 2026 (S.O. 5109(E)); ESI 0.75% / 3.25%, wage limit 21,000
  pt_maharashtra    Maharashtra PT slabs: men / everyone 0-7,500 nil, 7,501-10,000 175, above 10,000 200
                      (300 in February); women 0-25,000 nil, above 25,000 200 (300 in February), from 1 Apr 2023
  lwf               batch 58: Maharashtra LWF slab: employee 25, employer 75, deducted in June and December
                      (Maharashtra Labour Welfare Fund (Amendment) Act 2024, from 18 Mar 2024). Applies only to
                      companies that switch LWF on in their statutory settings.
  support_settings  platform support ticket timings
  storage_policies  storage cleanup rules
  company_settings  every company's settings records (see company_defaults.py)
  user_links        imported platform rows whose created_by / updated_by user does not exist here -> cleared
  location          information only: counts of states / districts / talukas / pincodes (imported by SQL)
"""
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

D = Decimal
PF_OLD_FROM, PF_OLD_TO, PF_NEW_FROM = date(2014, 9, 1), date(2026, 9, 16), date(2026, 9, 17)
PF_CEILING_OLD, PF_CEILING_NEW = D("15000"), D("25000")
PF_RATES = [("PF_EMPLOYEE", D("12")), ("PF_EMPLOYER", D("12")), ("EPS", D("8.33")), ("EDLI", D("0.5"))]
ESI_RATES = [("ESI_EMPLOYEE", D("0.75")), ("ESI_EMPLOYER", D("3.25"))]
ESI_FROM, ESI_CEILING = date(2019, 7, 1), D("21000")
PT_FROM = date(2023, 4, 1)
PT_MH_EVERYONE = [(D("0"), D("7500"), D("0")), (D("7500.01"), D("10000"), D("175")), (D("10000.01"), None, D("200"))]
PT_MH_WOMEN = [(D("0"), D("25000"), D("0")), (D("25000.01"), None, D("200"))]
PF_REF = "S.O. 5109(E) dated 17 Sep 2026 (wage ceiling 25,000)"


def _item(key, label, state, detail, added=None):
    return {"key": key, "label": label, "status": state, "detail": detail, "added": added or []}


# ---------------------------------------------------------------- items
def _roles():
    from .models import Role
    added = []
    for name in ("Admin", "Employee"):
        if not Role.objects.filter(name__iexact=name).exists():
            Role.objects.create(name=name, is_active=True)
            added.append(f"Role {name}")
    inactive = list(Role.objects.filter(name__in=["Admin", "Employee"], is_active=False).values_list("name", flat=True))
    if inactive:
        return _item("roles", "Roles Admin / Employee", "warning",
                     f"Inactive: {', '.join(inactive)} (activate them in the role screen).", added)
    return _item("roles", "Roles Admin / Employee", "ok" if not added else "added", "Admin and Employee exist.", added)


def _permissions():
    from .models import Permission
    from .permission_catalog import PERMISSIONS
    from .services import sync_permissions
    have = set(Permission.objects.values_list("code", flat=True))
    missing = [c for c, _g, _l in PERMISSIONS if c not in have]
    if missing:
        sync_permissions()
    detail = f"{len(PERMISSIONS)} permissions in the catalog."
    return _item("permissions", "Permission catalog", "added" if missing else "ok", detail,
                 [f"{len(missing)} permission(s) added"] if missing else [])


def _tax_rules():
    from app.tax.engine import tax_year_for, year_label
    from app.tax.management.commands.seed_tax_rules import seed_tax_year
    year = tax_year_for(timezone.localdate())
    added = [t for t, was_added in seed_tax_year(year) if was_added]
    return _item("tax_rules", f"Income tax {year_label(year)} (rules + TDS slabs)", "added" if added else "ok",
                 "Old and new regime rules and slab bands.", added)


def _rate(code, rate, base, ceiling, start, end=None, note=None):
    from app.payroll.models import StatutoryRateConfig
    return StatutoryRateConfig.objects.create(organization=None, component_code=code, rate_percentage=rate,
                                              wage_ceiling=ceiling, calculation_base=base, effective_from=start,
                                              effective_to=end, notification_reference=note)


def _covering(code, day):
    from app.payroll.models import StatutoryRateConfig
    return (StatutoryRateConfig.objects.filter(organization__isnull=True, component_code=code,
                                               effective_from__lte=day)
            .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=day)).order_by("-effective_from").first())


def _statutory_rates(fix_outdated=False):
    from app.payroll.models import StatutoryRateConfig
    today = timezone.localdate()
    added, warnings = [], []
    for code, rate in PF_RATES:
        rows = StatutoryRateConfig.objects.filter(organization__isnull=True, component_code=code)
        if not rows.exists():
            _rate(code, rate, "PF_ELIGIBLE", PF_CEILING_OLD, PF_OLD_FROM, PF_OLD_TO)
            _rate(code, rate, "PF_ELIGIBLE", PF_CEILING_NEW, PF_NEW_FROM, note=PF_REF)
            added.append(f"{code} {rate}% (ceiling 15,000 to 16 Sep 2026, 25,000 from 17 Sep 2026)")
            continue
        cur = _covering(code, today)
        if cur is None:
            if rows.filter(Q(effective_to__isnull=True) | Q(effective_to__gte=PF_NEW_FROM)).exists():
                warnings.append(f"{code}: no rate covers today and an existing row overlaps 17 Sep 2026 - fix it "
                                f"in the statutory rate screen.")
            else:
                _rate(code, rate, "PF_ELIGIBLE", PF_CEILING_NEW, PF_NEW_FROM, note=PF_REF)
                added.append(f"{code} {rate}% ceiling 25,000 from 17 Sep 2026")
            continue
        if today >= PF_NEW_FROM and cur.wage_ceiling != PF_CEILING_NEW and cur.effective_from < PF_NEW_FROM:
            if fix_outdated:
                cur.effective_to = PF_OLD_TO
                cur.save(update_fields=["effective_to", "updated_at"])
                _rate(code, cur.rate_percentage, cur.calculation_base, PF_CEILING_NEW, PF_NEW_FROM, note=PF_REF)
                added.append(f"{code}: old row closed on 16 Sep 2026, ceiling 25,000 from 17 Sep 2026")
            else:
                warnings.append(f"{code}: wage ceiling is {cur.wage_ceiling:,.0f}; the law says 25,000 from "
                                f"17 Sep 2026 (send fix_outdated: true to close the old row and add the new one).")
    for code, rate in ESI_RATES:
        rows = StatutoryRateConfig.objects.filter(organization__isnull=True, component_code=code)
        if not rows.exists():
            _rate(code, rate, "ESI_ELIGIBLE", ESI_CEILING, ESI_FROM)
            added.append(f"{code} {rate}% (wage limit 21,000)")
        elif _covering(code, today) is None:
            warnings.append(f"{code}: no rate covers today - add one in the statutory rate screen.")
    state = "warning" if warnings else ("added" if added else "ok")
    detail = " ".join(warnings) or "PF 12% + 12%, EPS 8.33%, EDLI 0.5% (ceiling 25,000); ESI 0.75% / 3.25% (21,000)."
    return _item("statutory_rates", "PF / EPS / EDLI / ESI rates", state, detail, added)


def _pt_rows(state, gender, rows):
    from app.payroll.models import StatutorySlab
    note = "Maharashtra PT" + (" (women)" if gender == "FEMALE" else "")
    for lo, hi, amount in rows:
        StatutorySlab.objects.create(slab_type="PT", state=state, gender=gender, income_from=lo, income_to=hi,
                                     fixed_amount=amount, frequency="MONTHLY", effective_from=PT_FROM, notes=note)
    lo = rows[-1][0]
    StatutorySlab.objects.create(slab_type="PT", state=state, gender=gender, income_from=lo, income_to=None,
                                 fixed_amount=None, is_february_override=True, additional_amount=D("100"),
                                 frequency="MONTHLY", effective_from=PT_FROM, notes=note + ": 300 in February")


def _pt_maharashtra():
    from app.location_master.models import StateMaster
    from app.payroll.models import StatutorySlab
    label = "Professional Tax - Maharashtra"
    state = StateMaster.objects.filter(state_name__iexact="Maharashtra").first()
    if state is None:
        return _item("pt_maharashtra", label, "warning", "Maharashtra is not in the location master yet - import "
                     "the location tables first, then run again.")
    today = timezone.localdate()

    def has(gender):
        return StatutorySlab.objects.filter(slab_type="PT", state=state, gender=gender, effective_from__lte=today) \
            .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=today)).exists()
    added = []
    if not has(""):
        _pt_rows(state, "", PT_MH_EVERYONE)
        added.append("Slabs 0-7,500 nil / 7,501-10,000 175 / above 10,000 200 (300 in February)")
    if not has("FEMALE"):
        _pt_rows(state, "FEMALE", PT_MH_WOMEN)
        added.append("Women: 0-25,000 nil / above 25,000 200 (300 in February)")
    return _item("pt_maharashtra", label, "added" if added else "ok",
                 "Men / everyone and women's slabs in place.", added)


def _support_and_storage():
    from app.platform_support.models import PlatformSupportSettings
    from app.platform_support.services import get_settings
    from app.storage_manager.models import StoragePolicy
    from app.storage_manager.services import DELETABLE, get_policies
    out = []
    had = PlatformSupportSettings.objects.exists()
    get_settings()
    out.append(_item("support_settings", "Support ticket timings", "ok" if had else "added", "Platform support settings.",
                     [] if had else ["Default timings"]))
    have = StoragePolicy.objects.count()
    get_policies()
    new = StoragePolicy.objects.count() - have
    out.append(_item("storage_policies", "Storage cleanup rules", "added" if new else "ok",
                     f"{len(DELETABLE)} cleanup rules (off by default).", [f"{new} rule(s)"] if new else []))
    return out


def _company_settings():
    from .company_defaults import ensure_company_settings
    from .models import Organization
    fixed = []
    for org in Organization.objects.order_by("id"):
        added = ensure_company_settings(org)
        if added:
            fixed.append(f"{org.organization_name}: {len(added)} record(s)")
    return _item("company_settings", "Company settings records", "added" if fixed else "ok",
                 "Every company has all its settings records (auto-absent and reminders need them).", fixed)


def _user_links():
    from django.contrib.auth import get_user_model
    from app.payroll.models import StatutoryRateConfig, StatutorySlab
    from app.tax.models import TaxRule
    users = get_user_model().objects.values("id")
    cleared = 0
    for model, fields in ((TaxRule, ["updated_by"]), (StatutoryRateConfig, ["created_by", "updated_by"]),
                          (StatutorySlab, ["created_by", "updated_by"])):
        for f in fields:
            n = model.objects.filter(**{f"{f}__isnull": False}).exclude(**{f"{f}_id__in": users}).update(**{f: None})
            cleared += n
    return _item("user_links", "Imported rows pointing at missing users", "added" if cleared else "ok",
                 "created_by / updated_by of imported tax and statutory rows.",
                 [f"{cleared} link(s) cleared"] if cleared else [])


def _location():
    from app.location_master.models import DistrictMaster, PincodeOffice, StateMaster, TalukaMaster
    c = {"states": StateMaster.objects.count(), "districts": DistrictMaster.objects.count(),
         "talukas": TalukaMaster.objects.count(), "pincodes": PincodeOffice.objects.count()}
    ok = c["states"] and c["pincodes"]
    detail = f"{c['states']} states, {c['districts']} districts, {c['talukas']} talukas, {c['pincodes']} pincodes."
    if not ok:
        detail += " Import the location tables by SQL (not created here)."
    return _item("location", "Location master", "ok" if ok else "warning", detail)


LWF_MH_FROM = date(2024, 3, 18)


def _lwf_maharashtra():
    from app.location_master.models import StateMaster
    from app.payroll.models import StatutorySlab
    label = "Labour Welfare Fund - Maharashtra"
    state = StateMaster.objects.filter(state_name__iexact="Maharashtra").first()
    if state is None:
        return _item("lwf", label, "warning", "Maharashtra is not in the location master yet - import "
                     "the location tables first, then run again.")
    today = timezone.localdate()
    exists = StatutorySlab.objects.filter(slab_type="LWF", state=state, effective_from__lte=today) \
        .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=today)).exists()
    detail = ("Employee 25, employer 75, deducted in June and December. Used only by companies with LWF switched "
              "on in their statutory settings.")
    if exists:
        return _item("lwf", label, "ok", detail)
    StatutorySlab.objects.create(slab_type="LWF", state=state, income_from=D("0"), income_to=None,
                                 fixed_amount=D("25"), employer_amount=D("75"), frequency="HALF_YEARLY",
                                 deduct_in_months="6,12", effective_from=LWF_MH_FROM,
                                 notes="Maharashtra LWF, Act 25 of 2024: employee 25 / employer 75 each half-year")
    return _item("lwf", label, "added", detail, ["Slab: employee 25 / employer 75 in June and December"])


def _encryption():
    """Batch 57: PAN / bank account encryption key."""
    from common.fields import encryption_on
    if encryption_on():
        return _item("encryption", "Encryption of PAN / bank account numbers", "ok",
                     "FIELD_ENCRYPTION_KEY is set. Run encrypt_sensitive_fields once for older rows.")
    return _item("encryption", "Encryption of PAN / bank account numbers", "warning",
                 "FIELD_ENCRYPTION_KEY is not set in .env: PAN / bank numbers are stored as plain text.")


def _plans():
    """Batch 54: default plans Basic / Standard / Pro and the trial plan for new companies."""
    from django.apps import apps as _apps
    if not _apps.is_installed("app.subscriptions"):
        return _item("plans", "Plans (subscriptions)", "warning",
                     "The subscriptions app is not in INSTALLED_APPS yet.")
    from app.subscriptions.services import seed_default_plans
    rows = seed_default_plans(apply=True)
    added = [text for text, new in rows if new]
    return _item("plans", "Plans (Basic / Standard / Pro) and the trial plan for new companies",
                 "added" if added else "ok", "Plans can be changed in Plans (super admin).", added)


# ---------------------------------------------------------------- run
def run_setup(apply=False, fix_outdated=False):
    with transaction.atomic():
        items = [_roles(), _permissions(), _tax_rules(), _statutory_rates(fix_outdated), _pt_maharashtra(),
                 _lwf_maharashtra(), *_support_and_storage(), _company_settings(), _user_links(), _location(),
                 _plans(), _encryption()]
        if not apply:
            transaction.set_rollback(True)
    missing = [i for i in items if i["added"]]
    warnings = [i for i in items if i["status"] == "warning"]
    if not apply:
        for i in items:              # preview wording: nothing was added yet
            if i["status"] == "added":
                i["status"] = "missing"
    return {"applied": bool(apply), "items": items, "to_add": len(missing) if not apply else 0,
            "added": len(missing) if apply else 0, "warnings": len(warnings)}
