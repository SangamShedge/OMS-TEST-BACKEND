"""
Statutory explanations (batch 29). Each PF / ESI / PT / LWF line item gets
the working behind its amount, saved with the payslip so a later rate change
never rewrites history:

  {"wage_base", "ceiling", "rate", "slab", "effective_from", "source", "explanation"}
"""
from decimal import Decimal

from django.db.models import Q

from .common import get_statutory_rate, q2

HUNDRED = Decimal("100")


def _money(v):
    return f"₹{q2(v):,}"


def _pct(v):
    s = f"{Decimal(v).normalize():f}"
    return f"{s}%"


def _src(cfg):
    who = "organization rate" if cfg.organization_id else "platform rate"
    ref = f", {cfg.notification_reference}" if cfg.notification_reference else ""
    return f"{who} #{cfg.id}{ref}"


def _rate_cfg(statutory_settings, code, as_of_date):
    org = statutory_settings.organization
    if code.startswith("PF") or code in ("EPS", "EDLI"):
        if statutory_settings.pf_contribution_type == "COMPANY_SPECIFIC":
            return get_statutory_rate(code, as_of_date, organization=org)
        return get_statutory_rate(code, as_of_date, organization=None) or \
            get_statutory_rate(code, as_of_date, organization=org)
    return get_statutory_rate(code, as_of_date, organization=org)


def pf_details(statutory_settings, base, amount, as_of_date):
    cfg = _rate_cfg(statutory_settings, "PF_EMPLOYEE", as_of_date)
    if cfg is None:
        return {}
    capped = cfg.wage_ceiling is not None and base > cfg.wage_ceiling
    wage = cfg.wage_ceiling if capped else base
    note = f" (PF wage ceiling; earned PF wage {_money(base)})" if capped else " (earned PF wage)"
    return {
        "wage_base": str(q2(base)), "ceiling": str(cfg.wage_ceiling) if cfg.wage_ceiling is not None else None,
        "rate": str(cfg.rate_percentage), "effective_from": str(cfg.effective_from), "source": _src(cfg),
        "explanation": f"{_pct(cfg.rate_percentage)} of {_money(wage)}{note} = {_money(amount)}",
    }


def esi_details(statutory_settings, base, amount, as_of_date):
    cfg = get_statutory_rate("ESI_EMPLOYEE", as_of_date, organization=statutory_settings.organization)
    if cfg is None:
        return {}
    return {
        "wage_base": str(q2(base)), "ceiling": str(cfg.wage_ceiling) if cfg.wage_ceiling is not None else None,
        "rate": str(cfg.rate_percentage), "effective_from": str(cfg.effective_from), "source": _src(cfg),
        "explanation": (f"{_pct(cfg.rate_percentage)} of {_money(base)} (earned ESI wage, within the "
                        f"{_money(cfg.wage_ceiling)} limit) = {_money(amount)}") if cfg.wage_ceiling is not None
        else f"{_pct(cfg.rate_percentage)} of {_money(base)} (earned ESI wage) = {_money(amount)}",
    }


def lwf_details(statutory_settings, base, amount, as_of_date):
    cfg = get_statutory_rate("LWF_EMPLOYEE", as_of_date, organization=statutory_settings.organization)
    if cfg is None or cfg.rate_percentage is None:
        return {}
    return {
        "wage_base": str(q2(base)), "rate": str(cfg.rate_percentage), "effective_from": str(cfg.effective_from),
        "source": _src(cfg), "explanation": f"{_pct(cfg.rate_percentage)} of {_money(base)} = {_money(amount)}",
    }


def pt_details(state, gross, amount, as_of_date, is_february, gender=None):
    from ..models import StatutorySlab
    from .common import pt_slab_gender
    if state is None:
        return {}
    slab = (StatutorySlab.objects.filter(slab_type="PT", state=state, effective_from__lte=as_of_date,
                                         is_february_override=False, income_from__lte=gross,
                                         gender=pt_slab_gender(state, gender, as_of_date))
            .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=as_of_date))
            .filter(Q(income_to__isnull=True) | Q(income_to__gte=gross))
            .order_by("-effective_from").first())
    if slab is None:
        return {}
    upper = f"{_money(slab.income_to)}" if slab.income_to is not None else "and above"
    band = f"{_money(slab.income_from)} – {upper}" if slab.income_to is not None else f"{_money(slab.income_from)} and above"
    state_name = getattr(state, "state_name", str(state))
    feb = " (February amount)" if is_february and amount != q2(slab.fixed_amount or 0) else ""
    return {
        "wage_base": str(q2(gross)), "slab": band, "effective_from": str(slab.effective_from),
        "source": f"platform PT slab #{slab.id} ({state_name})",
        "explanation": f"{state_name} PT slab {band}: {_money(amount)} for gross {_money(gross)}{feb}",
    }


def effective_rates(organization, as_of_date):
    """Read-only view of what applies to this organization on a date."""
    from ..models import CompanyStatutorySettings, StatutorySlab
    st = CompanyStatutorySettings.objects.filter(organization=organization).first()
    rows = []
    for code in ("PF_EMPLOYEE", "PF_EMPLOYER", "EPS", "EDLI", "ESI_EMPLOYEE", "ESI_EMPLOYER",
                 "LWF_EMPLOYEE", "LWF_EMPLOYER"):
        cfg = _rate_cfg(st, code, as_of_date) if st else get_statutory_rate(code, as_of_date, organization)
        rows.append({
            "component_code": code,
            "rate": str(cfg.rate_percentage) if cfg and cfg.rate_percentage is not None else None,
            "wage_ceiling": str(cfg.wage_ceiling) if cfg and cfg.wage_ceiling is not None else None,
            "calculation_base": cfg.calculation_base if cfg else None,
            "effective_from": cfg.effective_from if cfg else None,
            "effective_to": cfg.effective_to if cfg else None,
            "set_by": ("organization" if cfg.organization_id else "platform") if cfg else None,
            "notification_reference": cfg.notification_reference if cfg else None,
        })
    applies = {
        "pf": bool(st and st.is_pf_applicable), "esi": bool(st and st.is_esi_applicable),
        "pt": bool(st and st.is_pt_applicable), "lwf": bool(st and st.is_lwf_applicable),
        "tds": bool(st and getattr(st, "is_tds_applicable", False)),
    }
    states = set()
    if st and st.pt_state_id:
        states.add(st.pt_state_id)
    from app.employees.models import Employee
    states |= set(Employee.objects.filter(organization=organization, is_active=True, work_state__isnull=False)
                  .values_list("work_state_id", flat=True))
    pt = []
    for s in (StatutorySlab.objects.filter(slab_type="PT", state_id__in=states, effective_from__lte=as_of_date)
              .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=as_of_date))
              .select_related("state").order_by("state__state_name", "gender", "income_from", "is_february_override")):
        pt.append({"state": getattr(s.state, "state_name", None), "income_from": str(s.income_from),
                   "income_to": str(s.income_to) if s.income_to is not None else None,
                   "amount": str(s.fixed_amount) if s.fixed_amount is not None else None,
                   "february_override": s.is_february_override,
                   "additional_amount": str(s.additional_amount), "effective_from": s.effective_from,
                   "gender": s.gender})
    return {"as_of_date": as_of_date, "applies": applies, "rates": rows, "pt_slabs": pt,
            "pt_default_state": getattr(getattr(st, "pt_state", None), "state_name", None) if st else None}
