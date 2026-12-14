"""
TDS on salary (batch 30). Pure calculation; no writes.

annual_worksheet(employee, organization, tax_year, regime=None, current=None)
    -> the full working: income (paid + this month + projected + previous employer),
       exemptions, deductions, taxable income, slab tax, rebate, surcharge, cess,
       TDS deducted so far, what is left and this month's TDS.
compare_regimes(...) -> both regimes side by side.
payroll_tds_line(...) -> the TDS line for compute_payslip_data when PayrollSettings.tds_mode = AUTO.

Method (the usual payroll method): annual tax on the projected yearly income, minus TDS
already deducted (this employer + previous employer), spread evenly over the months left
in the tax year including this one. Taxable income and tax are rounded to the nearest ₹10.
"""
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Q
from django.utils import timezone

from .models import TaxDeclaration, TaxRule, TaxSettings

ZERO = Decimal("0")
HUNDRED = Decimal("100")
SECTION_LABELS = {
    "SEC_123": "Section 123 (old 80C)",
    "SEC_124": "Section 124 (old 80CCD(1B))",
    "SEC_126_SELF": "Section 126 (old 80D) self / family",
    "SEC_126_PARENTS": "Section 126 (old 80D) parents",
    "OTHER": "Other deductions",
}


class TaxError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def q2(v):
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def r1(v):
    return Decimal(v).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def r10(v):
    return (Decimal(v) / 10).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * 10


# =========================================================
# YEARS AND MONTHS
# =========================================================

def tax_year_for(d):
    return d.year if d.month >= 4 else d.year - 1


def year_bounds(tax_year):
    return date(tax_year, 4, 1), date(tax_year + 1, 3, 31)


def year_label(tax_year):
    return f"{tax_year}-{(tax_year + 1) % 100:02d}"


def month_no(d):
    """April = 1 ... March = 12."""
    return (d.month - 4) % 12 + 1


def month_start(tax_year, n):
    m = (n + 2) % 12 + 1
    return date(tax_year if m >= 4 else tax_year + 1, m, 1)


def age_on(dob, on):
    if not dob:
        return None
    return on.year - dob.year - ((on.month, on.day) < (dob.month, dob.day))


# =========================================================
# RULES AND SLABS
# =========================================================

def get_rule(tax_year, regime):
    rule = TaxRule.objects.filter(tax_year=tax_year, regime=regime).first()
    if rule is None:
        raise TaxError(f"Tax rules for {year_label(tax_year)} ({regime.lower()} regime) are not set up. "
                       f"Ask the platform admin to run seed_tax_rules or add them.")
    return rule


def get_slabs(tax_year, regime):
    from app.payroll.models import StatutorySlab
    start, _end = year_bounds(tax_year)
    rows = list(StatutorySlab.objects.filter(slab_type=f"TDS_{regime}_REGIME", state__isnull=True,
                                              effective_from__lte=start)
                .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=start)).order_by("income_from", "id"))
    # Batch 49b: only the latest set in force (an older year's slabs left without an end date are ignored),
    # identical rows counted once, and overlapping bands refused instead of taxing the same income twice.
    if rows:
        latest = max(r.effective_from for r in rows)
        rows = [r for r in rows if r.effective_from == latest]
    slabs, seen = [], set()
    for s in rows:
        lower = (Decimal(s.income_from) / 100).quantize(Decimal("1"), rounding="ROUND_FLOOR") * 100
        band = (lower, Decimal(s.income_to) if s.income_to is not None else None, Decimal(s.rate_percentage or 0))
        if band in seen:
            continue
        seen.add(band)
        slabs.append(band)
    if not slabs:
        raise TaxError(f"Income tax slabs for {year_label(tax_year)} ({regime.lower()} regime) are not set up.")
    for (lo1, hi1, _r1), (lo2, _hi2, _r2) in zip(slabs, slabs[1:]):
        if hi1 is None or lo2 < hi1 - 1:
            raise TaxError(f"Income tax slabs for {year_label(tax_year)} ({regime.lower()} regime) overlap "
                           f"(band from {q2(lo1)} and band from {q2(lo2)}). Fix them in payroll statutory slabs.")
    return slabs


def _rate(v):
    v = Decimal(v).normalize()
    return f"{v:f}"


def slab_tax(income, slabs, nil_upto=None):
    """Tax on income by bands. nil_upto raises the nil band (old regime seniors)."""
    total, rows = ZERO, []
    for lower, upper, rate in slabs:
        lo = max(lower, nil_upto) if (nil_upto and rate > 0) else lower
        hi = upper if upper is not None else None
        if hi is not None and lo >= hi:
            continue
        portion = (min(income, hi) if hi is not None else income) - lo
        if portion <= 0:
            rows.append({"from": str(q2(lo)), "to": str(q2(hi)) if hi is not None else None, "rate": _rate(rate),
                         "taxable": "0.00", "tax": "0.00"})
            continue
        t = q2(portion * rate / HUNDRED)
        total += t
        rows.append({"from": str(q2(lo)), "to": str(q2(hi)) if hi is not None else None, "rate": _rate(rate),
                     "taxable": str(q2(portion)), "tax": str(t)})
    return q2(total), rows


def compute_tax(taxable, rule, slabs, age=None):
    nil_upto = None
    if rule.regime == "OLD" and age is not None:
        if age >= 80 and rule.super_senior_exemption_limit:
            nil_upto = rule.super_senior_exemption_limit
        elif age >= 60 and rule.senior_exemption_limit:
            nil_upto = rule.senior_exemption_limit
    base, rows = slab_tax(taxable, slabs, nil_upto)

    rebate = ZERO
    if taxable <= rule.rebate_income_limit:
        rebate = min(base, rule.rebate_max)
    elif rule.rebate_marginal_relief and rule.rebate_income_limit > 0:
        over = taxable - rule.rebate_income_limit
        if base > over:
            rebate = q2(base - over)
    after_rebate = q2(base - rebate)

    surcharge, s_rate, s_relief = ZERO, ZERO, ZERO
    steps = sorted(rule.surcharge_slabs or [], key=lambda x: Decimal(str(x["above"])))
    prev_rate = ZERO
    for st in steps:
        above, rate = Decimal(str(st["above"])), Decimal(str(st["rate"]))
        if taxable > above:
            s_rate, threshold, lower_rate = rate, above, prev_rate
        prev_rate = rate
    if s_rate > 0:
        surcharge = q2(after_rebate * s_rate / HUNDRED)
        t_at, _ = slab_tax(threshold, slabs, nil_upto)
        cap = q2(t_at * (1 + lower_rate / HUNDRED) + (taxable - threshold))
        if after_rebate + surcharge > cap:
            s_relief = q2(after_rebate + surcharge - cap)
            surcharge = max(q2(surcharge - s_relief), ZERO)
    cess = q2((after_rebate + surcharge) * rule.cess_percentage / HUNDRED)
    total = r10(after_rebate + surcharge + cess)
    return {"slab_tax": str(q2(base)), "slabs": rows, "nil_band_upto": str(q2(nil_upto)) if nil_upto else None,
            "rebate": str(q2(rebate)), "tax_after_rebate": str(q2(after_rebate)),
            "surcharge_rate": _rate(s_rate), "surcharge": str(q2(surcharge)),
            "surcharge_marginal_relief": str(q2(s_relief)), "cess_rate": _rate(rule.cess_percentage),
            "cess": str(q2(cess)), "total_tax": str(total)}, total


# =========================================================
# SALARY FACTS
# =========================================================

def _components(organization):
    from app.payroll.models import SalaryComponent
    return {c.code: c for c in SalaryComponent.objects.filter(organization=organization)}


def _split_items(items, comps, earned_ratio=None, component_amounts=None):
    """taxable earnings, basic (+DA), HRA from line items [{code, type, amount}]."""
    taxable = basic = hra = ZERO
    for code, ctype, amount in items:
        if ctype != "EARNING":
            continue
        comp = comps.get(code)
        if comp is None or comp.is_taxable:
            taxable += amount
        if comp is not None and comp.component_role in ("BASIC", "DA"):
            basic += amount
        if comp is not None and comp.component_role == "HRA":
            hra += amount
    if basic == ZERO and hra == ZERO and component_amounts and earned_ratio is not None:
        # SIMPLE payslips show one GROSS line: split it by the structure.
        for code, amount in component_amounts.items():
            comp = comps.get(code)
            if comp is None:
                continue
            if comp.component_role in ("BASIC", "DA"):
                basic += q2(Decimal(amount) * Decimal(earned_ratio))
            elif comp.component_role == "HRA":
                hra += q2(Decimal(amount) * Decimal(earned_ratio))
    return q2(taxable), q2(basic), q2(hra)


def past_records(employee, tax_year, before=None):
    from app.payroll.models import PayrollRecord
    start, end = year_bounds(tax_year)
    qs = PayrollRecord.objects.filter(employee=employee, generation_status="GENERATED",
                                      payroll_run__status__in=("GENERATED", "FINALIZED"),
                                      payroll_run__period_end__gte=start, payroll_run__period_end__lte=end)
    if before is not None:
        qs = qs.filter(payroll_run__period_end__lt=before)
    return list(qs.select_related("payroll_run").prefetch_related("line_items").order_by("payroll_run__period_start"))


def monthly_package(employee, organization, on):
    """Full monthly taxable gross / basic / HRA from the salary assignment on a date."""
    from app.payroll.models import EmployeeSalaryAssignment
    from app.payroll.services.computation import STATUTORY_COMPONENT_ROLES, _resolve_component_amounts
    a = (EmployeeSalaryAssignment.objects.filter(organization=organization, employee=employee, effective_from__lte=on)
         .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=on)).select_related("salary_structure")
         .order_by("-effective_from").first())
    if a is None:
        return None
    amounts, entries = _resolve_component_amounts(a.salary_structure, monthly_gross=a.monthly_gross)
    taxable = basic = hra = ZERO
    for e in entries:
        c = e.salary_component
        if c.component_type != "EARNING" or c.component_role in STATUTORY_COMPONENT_ROLES:
            continue
        amt = amounts.get(c.code, ZERO)
        if c.is_taxable:
            taxable += amt
        if c.component_role in ("BASIC", "DA"):
            basic += amt
        elif c.component_role == "HRA":
            hra += amt
    return {"taxable": q2(taxable), "basic": q2(basic), "hra": q2(hra)}


# =========================================================
# DECLARATIONS
# =========================================================

def get_settings(organization):
    obj, _ = TaxSettings.objects.get_or_create(organization=organization)
    return obj


def proofs_closed(st, today=None):
    today = today or timezone.localdate()
    return bool(st.proof_window_end and today > st.proof_window_end)


def item_amount(item, closed):
    """Amount counted for TDS: approved proof, else declared until proofs close."""
    if item.proof_status == "APPROVED":
        return q2(item.approved_amount or 0)
    if item.proof_status == "REJECTED" or closed:
        return ZERO
    return q2(item.declared_amount)


def default_regime(employee):
    return "OLD" if (getattr(employee, "tax_regime", None) or "NEW") == "OLD" else "NEW"


def declaration_for(employee, tax_year):
    return TaxDeclaration.objects.filter(employee=employee, tax_year=tax_year).prefetch_related("items").first()


# =========================================================
# WORKSHEET
# =========================================================

def annual_worksheet(employee, organization, tax_year, regime=None, current=None, today=None):
    """
    current (payroll month): {"period_start", "period_end", "taxable", "basic", "hra", "pf", "pt",
                              "full_taxable", "full_basic", "full_hra"}.
    """
    today = today or timezone.localdate()
    decl = declaration_for(employee, tax_year)
    regime = regime or (decl.regime if decl else default_regime(employee))
    rule, slabs = get_rule(tax_year, regime), get_slabs(tax_year, regime)
    st = get_settings(organization)
    closed = proofs_closed(st, today)
    y_start, y_end = year_bounds(tax_year)
    comps = _components(organization)

    # ---- paid months (this employer) ----
    before = current["period_start"] if current else None
    records = past_records(employee, tax_year, before)
    paid = {"taxable": ZERO, "basic": ZERO, "hra": ZERO, "pf": ZERO, "pt": ZERO, "tds": ZERO}
    months_paid = []
    for rec in records:
        items = [(li.component_code, li.component_type, li.amount) for li in rec.line_items.all()]
        bd = rec.breakdown or {}
        t, b, h = _split_items(items, comps, bd.get("earned_ratio"), bd.get("component_amounts"))
        paid["taxable"] += t
        paid["basic"] += b
        paid["hra"] += h
        paid["pf"] += (rec.pf_employee or ZERO) + (rec.vpf_employee or ZERO)
        paid["pt"] += rec.pt or ZERO
        paid["tds"] += rec.tds or ZERO
        months_paid.append(f"{rec.payroll_run.period_start:%b %Y}")

    # ---- months still to come ----
    exit_date = getattr(employee, "resignation_date", None)
    last_no = month_no(exit_date) if (exit_date and y_start <= exit_date <= y_end) else 12
    if exit_date and exit_date < y_start:
        last_no = 0
    if current:
        cur_no = month_no(current["period_end"])
        first_future = cur_no + 1
    else:
        cur_no = None
        last_paid = month_no(records[-1].payroll_run.period_end) if records else 0
        first_future = max(last_paid + 1, month_no(today) if y_start <= today <= y_end else (1 if today < y_start else 13))
        join = getattr(employee, "joining_date", None)
        if join and y_start <= join <= y_end:
            first_future = max(first_future, month_no(join))
    future_months = max(0, last_no - first_future + 1)

    ref_day = current["period_end"] if current else (month_start(tax_year, min(first_future, 12))
                                                    if future_months else today)
    pkg = None
    if current:
        pkg = {"taxable": current["full_taxable"], "basic": current["full_basic"], "hra": current["full_hra"]}
    elif future_months:
        pkg = monthly_package(employee, organization, ref_day)
    pkg = pkg or {"taxable": ZERO, "basic": ZERO, "hra": ZERO}
    last = records[-1] if records else None
    m_pf = current["pf"] if current else ((last.pf_employee or ZERO) + (last.vpf_employee or ZERO) if last else ZERO)
    m_pt = current["pt"] if current else (last.pt or ZERO if last else ZERO)
    proj = {k: q2(pkg[k] * future_months) for k in ("taxable", "basic", "hra")}
    proj["pf"], proj["pt"] = q2(m_pf * future_months), q2(m_pt * future_months)
    cur = {k: q2(current[k]) for k in ("taxable", "basic", "hra", "pf", "pt")} if current else \
        {k: ZERO for k in ("taxable", "basic", "hra", "pf", "pt")}

    prev = {"salary": q2(decl.prev_taxable_salary) if decl else ZERO, "tds": q2(decl.prev_tds) if decl else ZERO,
            "pt": q2(decl.prev_professional_tax) if decl else ZERO, "pf": q2(decl.prev_pf) if decl else ZERO}
    gross = q2(paid["taxable"] + cur["taxable"] + proj["taxable"] + prev["salary"])
    basic_y = q2(paid["basic"] + cur["basic"] + proj["basic"])
    hra_y = q2(paid["hra"] + cur["hra"] + proj["hra"])
    pf_y = q2(paid["pf"] + cur["pf"] + proj["pf"] + prev["pf"])
    pt_y = q2(paid["pt"] + cur["pt"] + proj["pt"] + prev["pt"])

    items = list(decl.items.all()) if decl else []
    by_sec = {}
    for it in items:
        by_sec.setdefault(it.section, []).append(it)

    # ---- exemptions: HRA (old regime) ----
    hra_exempt, hra_work = ZERO, None
    if rule.allow_hra_exemption and by_sec.get("RENT"):
        rent = q2(sum(item_amount(i, closed) for i in by_sec["RENT"]))
        if rent > 0 and hra_y > 0:
            pct = Decimal("50") if (decl and decl.metro_city) else Decimal("40")
            a, b, c = hra_y, max(q2(rent - basic_y / 10), ZERO), q2(basic_y * pct / HUNDRED)
            hra_exempt = min(a, b, c)
            hra_work = {"hra_received": str(a), "rent_minus_10pct_basic": str(b),
                        f"{int(pct)}pct_of_basic": str(c), "rent_paid": str(rent), "basic": str(basic_y),
                        "metro_city": bool(decl and decl.metro_city), "exempt": str(hra_exempt),
                        "explanation": f"Least of HRA received ₹{a}, rent ₹{rent} − 10% of basic ₹{q2(basic_y / 10)}"
                                       f" = ₹{b}, and {int(pct)}% of basic ₹{c}"}

    # ---- deductions ----
    limits = {k: Decimal(str(v)) for k, v in (rule.deduction_limits or {}).items()}
    age = age_on(getattr(employee, "date_of_birth", None), y_end)
    std = min(rule.standard_deduction, max(gross - hra_exempt, ZERO))
    pt_ded = pt_y if rule.allow_professional_tax else ZERO
    chapter, chapter_total = [], ZERO
    if rule.allow_chapter_deductions:
        def add(section, declared, considered, limit, note=""):
            nonlocal chapter_total
            used = min(considered, limit) if limit is not None else considered
            chapter_total += used
            chapter.append({"section": section, "label": SECTION_LABELS.get(section, section),
                            "declared": str(q2(declared)), "considered": str(q2(considered)),
                            "limit": str(q2(limit)) if limit is not None else None, "allowed": str(q2(used)),
                            "note": note})
        s123 = by_sec.get("SEC_123", [])
        add("SEC_123", sum((i.declared_amount for i in s123), ZERO) + pf_y,
            sum((item_amount(i, closed) for i in s123), ZERO) + pf_y, limits.get("SEC_123"),
            f"Includes employee PF ₹{pf_y} from payroll." if pf_y else "")
        for sec in ("SEC_124",):
            if by_sec.get(sec):
                add(sec, sum(i.declared_amount for i in by_sec[sec]),
                    sum(item_amount(i, closed) for i in by_sec[sec]), limits.get(sec))
        for sec in ("SEC_126_SELF", "SEC_126_PARENTS"):
            if by_sec.get(sec):
                senior = any(i.is_senior_citizen for i in by_sec[sec]) or (sec == "SEC_126_SELF" and (age or 0) >= 60)
                add(sec, sum(i.declared_amount for i in by_sec[sec]), sum(item_amount(i, closed) for i in by_sec[sec]),
                    limits.get(sec + "_SENIOR") if senior and (sec + "_SENIOR") in limits else limits.get(sec))
        if by_sec.get("OTHER"):
            add("OTHER", sum(i.declared_amount for i in by_sec["OTHER"]),
                sum(item_amount(i, closed) for i in by_sec["OTHER"]), None,
                "; ".join(i.description for i in by_sec["OTHER"] if i.description)[:200])
    home_loan = ZERO
    if rule.allow_home_loan_interest and by_sec.get("HOME_LOAN_INTEREST"):
        hl = sum(item_amount(i, closed) for i in by_sec["HOME_LOAN_INTEREST"])
        lim = limits.get("HOME_LOAN_INTEREST")
        home_loan = q2(min(hl, lim) if lim is not None else hl)

    taxable = r10(max(gross - hra_exempt - std - pt_ded - chapter_total - home_loan, ZERO))
    tax_detail, annual_tax = compute_tax(taxable, rule, slabs, age)

    deducted = q2(paid["tds"] + prev["tds"])
    remaining = q2(annual_tax - deducted)
    months_left = future_months + (1 if current else 0)
    this_month = ZERO
    if current and remaining > 0 and months_left > 0:
        this_month = r1(remaining / months_left)

    return {
        "tax_year": year_label(tax_year), "regime": regime,
        "employee": {"id": employee.id, "employee_code": employee.employee_code,
                     "name": f"{employee.first_name} {employee.last_name or ''}".strip(),
                     "pan": getattr(employee, "pan_number", None) or None, "age": age},
        "basis": "approved proofs" if closed else "declared amounts (approved proofs where reviewed)",
        "income": {
            "paid_months": months_paid, "salary_paid": str(q2(paid["taxable"])),
            "current_month": str(cur["taxable"]) if current else None,
            "projected_months": future_months, "projected_monthly": str(pkg["taxable"]),
            "projected": str(proj["taxable"]), "previous_employer": str(prev["salary"]),
            "previous_employer_name": decl.prev_employer_name if decl else "",
            "gross_salary": str(gross),
        },
        "exemptions": {"hra": str(q2(hra_exempt)), "hra_working": hra_work},
        "deductions": {"standard_deduction": str(std), "professional_tax": str(pt_ded),
                       "chapter": chapter, "chapter_total": str(q2(chapter_total)),
                       "home_loan_interest": str(q2(home_loan))},
        "taxable_income": str(taxable),
        "tax": tax_detail,
        "tds": {"deducted_so_far": str(q2(paid["tds"])), "previous_employer_tds": str(prev["tds"]),
                "remaining": str(q2(max(remaining, ZERO))), "excess_deducted": str(q2(max(-remaining, ZERO))),
                "months_left": months_left, "this_month": str(this_month) if current else None,
                "monthly_estimate": str(r1(remaining / months_left)) if remaining > 0 and months_left else "0"},
        "rule": {"standard_deduction": str(rule.standard_deduction), "rebate_income_limit": str(rule.rebate_income_limit),
                 "rebate_max": str(rule.rebate_max), "cess_percentage": str(rule.cess_percentage)},
    }


def compare_regimes(employee, organization, tax_year, today=None):
    decl = declaration_for(employee, tax_year)
    selected = decl.regime if decl else default_regime(employee)
    out, errors = {}, {}
    for regime in ("OLD", "NEW"):
        try:
            out[regime.lower()] = annual_worksheet(employee, organization, tax_year, regime, today=today)
        except TaxError as exc:
            errors[regime.lower()] = str(exc)
    rec, saving = None, None
    if "old" in out and "new" in out:
        a, b = Decimal(out["old"]["tax"]["total_tax"]), Decimal(out["new"]["tax"]["total_tax"])
        rec = "NEW" if b <= a else "OLD"
        saving = str(abs(a - b))
    return {"tax_year": year_label(tax_year), "selected_regime": selected, "recommended_regime": rec,
            "saving_with_recommended": saving, "old": out.get("old"), "new": out.get("new"),
            "errors": errors or None}


# =========================================================
# PAYROLL HOOK
# =========================================================

def payroll_tds_line(employee, organization, payroll_settings, period_start, period_end, line_items,
                     component_amounts, entries, earned_ratio, pf_amount, pt_amount):
    """(line, note) for AUTO mode; (None, None) when TDS is not automatic here."""
    from app.payroll.models import CompanyStatutorySettings
    from app.payroll.services.computation import STATUTORY_COMPONENT_ROLES

    if getattr(payroll_settings, "tds_mode", "MANUAL") != "AUTO":
        return None, None
    st = CompanyStatutorySettings.objects.filter(organization=organization).first()
    if st is None or not st.is_tds_applicable:
        return None, None
    comps = _components(organization)
    items = [(li["component_code"], li["component_type"], li["amount"]) for li in line_items]
    taxable, basic, hra = _split_items(items, comps, earned_ratio, component_amounts)
    full_t = full_b = full_h = ZERO
    for e in entries:
        c = e.salary_component
        if c.component_type != "EARNING" or c.component_role in STATUTORY_COMPONENT_ROLES:
            continue
        amt = component_amounts.get(c.code, ZERO)
        if c.is_taxable:
            full_t += amt
        if c.component_role in ("BASIC", "DA"):
            full_b += amt
        elif c.component_role == "HRA":
            full_h += amt
    current = {"period_start": period_start, "period_end": period_end, "taxable": taxable, "basic": basic,
               "hra": hra, "pf": pf_amount, "pt": pt_amount, "full_taxable": q2(full_t), "full_basic": q2(full_b),
               "full_hra": q2(full_h)}
    tax_year = tax_year_for(period_end)
    try:
        ws = annual_worksheet(employee, organization, tax_year, current=current)
    except TaxError as exc:
        return None, f"TDS not calculated: {exc}"
    amount = Decimal(ws["tds"]["this_month"] or 0)
    explanation = (f"{ws['regime'].title()} regime {ws['tax_year']}: yearly tax ₹{ws['tax']['total_tax']} on taxable "
                   f"₹{ws['taxable_income']}; deducted so far ₹{q2(Decimal(ws['tds']['deducted_so_far']) + Decimal(ws['tds']['previous_employer_tds']))}"
                   f"; ₹{ws['tds']['remaining']} left over {ws['tds']['months_left']} month(s)")
    details = {"source": "auto", "regime": ws["regime"], "tax_year": ws["tax_year"],
               "gross_salary": ws["income"]["gross_salary"], "taxable_income": ws["taxable_income"],
               "annual_tax": ws["tax"]["total_tax"], "deducted_so_far": ws["tds"]["deducted_so_far"],
               "previous_employer_tds": ws["tds"]["previous_employer_tds"], "remaining": ws["tds"]["remaining"],
               "months_left": ws["tds"]["months_left"], "explanation": explanation}
    if amount <= 0:
        return None, None
    return {"component_code": "TDS", "component_name": "TDS (income tax)", "component_type": "DEDUCTION",
            "amount": q2(amount), "calculation_details": details}, None
