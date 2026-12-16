"""
python manage.py seed_tax_rules [--year 2026] [--update]

Adds the income tax rules and slab bands of a tax year (default: the current one)
when they are missing. Existing slab bands are never changed; existing rules are
changed only with --update. Values: tax year 2026-27 (Budget 2026 kept the
2025-26 rates), Income-tax Act, 2025.
"""
from datetime import date
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

D = Decimal
NEW_SLABS = [(0, 400000, 0), (400000, 800000, 5), (800000, 1200000, 10), (1200000, 1600000, 15),
             (1600000, 2000000, 20), (2000000, 2400000, 25), (2400000, None, 30)]
OLD_SLABS = [(0, 250000, 0), (250000, 500000, 5), (500000, 1000000, 20), (1000000, None, 30)]
RULES = {
    "NEW": {"standard_deduction": D("75000"), "rebate_income_limit": D("1200000"), "rebate_max": D("60000"),
            "rebate_marginal_relief": True, "cess_percentage": D("4"),
            "surcharge_slabs": [{"above": 5000000, "rate": 10}, {"above": 10000000, "rate": 15},
                                {"above": 20000000, "rate": 25}],
            "senior_exemption_limit": None, "super_senior_exemption_limit": None, "deduction_limits": {},
            "allow_chapter_deductions": False, "allow_hra_exemption": False, "allow_home_loan_interest": False,
            "allow_professional_tax": False,
            "notes": "New regime (section 202). Standard deduction 75,000; rebate (section 156) up to 60,000 "
                     "for taxable income up to 12 lakh, with marginal relief."},
    "OLD": {"standard_deduction": D("50000"), "rebate_income_limit": D("500000"), "rebate_max": D("12500"),
            "rebate_marginal_relief": False, "cess_percentage": D("4"),
            "surcharge_slabs": [{"above": 5000000, "rate": 10}, {"above": 10000000, "rate": 15},
                                {"above": 20000000, "rate": 25}, {"above": 50000000, "rate": 37}],
            "senior_exemption_limit": D("300000"), "super_senior_exemption_limit": D("500000"),
            "deduction_limits": {"SEC_123": 150000, "SEC_124": 50000, "SEC_126_SELF": 25000,
                                 "SEC_126_SELF_SENIOR": 50000, "SEC_126_PARENTS": 25000,
                                 "SEC_126_PARENTS_SENIOR": 50000, "HOME_LOAN_INTEREST": 200000},
            "allow_chapter_deductions": True, "allow_hra_exemption": True, "allow_home_loan_interest": True,
            "allow_professional_tax": True,
            "notes": "Old regime (opted out of section 202). Standard deduction 50,000; rebate up to 12,500 "
                     "for taxable income up to 5 lakh; sections 123 / 124 / 126, HRA, home loan interest."},
}


def seed_tax_year(year=None, update=False):
    """Add the year's rules and slab bands when missing (batch 52: shared with the super admin setup API).
    Returns [(text, added?)]."""
    from app.payroll.models import StatutorySlab
    from app.tax.engine import tax_year_for, year_label
    from app.tax.models import TaxRule

    year = year or tax_year_for(timezone.localdate())
    start = date(year, 4, 1)
    out = []
    for regime, values in RULES.items():
        rule = TaxRule.objects.filter(tax_year=year, regime=regime).first()
        if rule is None:
            TaxRule.objects.create(tax_year=year, regime=regime, **values)
            out.append((f"{year_label(year)} {regime}: rule added.", True))
        elif update:
            for k, v in values.items():
                setattr(rule, k, v)
            rule.save()
            out.append((f"{year_label(year)} {regime}: rule updated.", True))
        else:
            out.append((f"{year_label(year)} {regime}: rule exists, kept.", False))

        slab_type = f"TDS_{regime}_REGIME"
        exists = StatutorySlab.objects.filter(slab_type=slab_type, state__isnull=True, effective_from__lte=start) \
            .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=start)).exists()
        if exists:
            out.append((f"{year_label(year)} {regime}: slab bands exist, kept.", False))
            continue
        for lo, hi, rate in (NEW_SLABS if regime == "NEW" else OLD_SLABS):
            StatutorySlab.objects.create(slab_type=slab_type, income_from=D(lo),
                                         income_to=D(hi) if hi is not None else None,
                                         rate_percentage=D(rate), frequency="ANNUAL", effective_from=start,
                                         notes=f"Income tax {year_label(year)}, {regime.lower()} regime")
        out.append((f"{year_label(year)} {regime}: slab bands added.", True))
    return out


class Command(BaseCommand):
    help = "Add the income tax rules and slab bands of a tax year when missing."

    def add_arguments(self, parser):
        parser.add_argument("--year", type=int, default=None, help="Starting year, e.g. 2026 for 2026-27.")
        parser.add_argument("--update", action="store_true", help="Overwrite existing rules with these values.")

    @transaction.atomic
    def handle(self, *args, **opts):
        for text, _added in seed_tax_year(opts["year"], opts["update"]):
            self.stdout.write(text)
