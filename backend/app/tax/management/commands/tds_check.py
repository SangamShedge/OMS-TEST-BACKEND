from decimal import Decimal

from django.core.management.base import BaseCommand

from app.accounts.models import Organization
from app.payroll.models import PayrollRecord
from app.tax.engine import TaxError, annual_worksheet
from app.tax.services import parse_year


class Command(BaseCommand):
    help = ("Batch 51: check TDS for a tax year (read only). Lists employees whose TDS so far is more than their "
            "whole-year tax (EXCESS) or clearly ahead of schedule for the months paid (AHEAD), e.g. after wrong "
            "slabs. Later months correct it automatically (TDS is worked out on the whole year); EXCESS cases may "
            "need a refund in payroll or through the return.")

    def add_arguments(self, parser):
        parser.add_argument("--year", default=None, help="2026 or 2026-27 (default: current tax year)")
        parser.add_argument("--org", type=int, default=None, help="organization id (default: all)")
        parser.add_argument("--all", action="store_true", help="list every employee, not only problems")

    def handle(self, *args, **o):
        year = parse_year(o["year"])
        orgs = Organization.objects.filter(is_active=True)
        if o["org"]:
            orgs = orgs.filter(id=o["org"])
        found = checked = 0
        self.stdout.write(f"TDS check {year}-{str(year + 1)[2:]}")
        for org in orgs.order_by("id"):
            emp_ids = set(PayrollRecord.objects.filter(
                organization=org, generation_status="GENERATED", payroll_run__status__in=("GENERATED", "FINALIZED"),
                payroll_run__period_start__year__in=(year, year + 1)).values_list("employee_id", flat=True))
            if not emp_ids:
                continue
            from app.employees.models import Employee
            for e in Employee.objects.filter(id__in=emp_ids).order_by("id"):
                try:
                    ws = annual_worksheet(e, org, year)
                except TaxError as exc:
                    self.stdout.write(f"  [{org.id}] {e.employee_code}: cannot compute - {exc}")
                    continue
                checked += 1
                annual = Decimal(str(ws["tax"]["total_tax"]))
                done = Decimal(ws["tds"]["deducted_so_far"]) + Decimal(ws["tds"]["previous_employer_tds"])
                excess = Decimal(ws["tds"]["excess_deducted"])
                months = len(ws["income"]["paid_months"]) or 1
                due_so_far = annual * months / 12
                flag = "EXCESS" if excess > 0 else ("AHEAD" if done > due_so_far * Decimal("1.25") + 100 else "")
                if flag or o["all"]:
                    found += bool(flag)
                    self.stdout.write(
                        f"  [{org.id}] {e.employee_code:<12} {ws['employee']['name'][:24]:<24} {ws['regime']:<4} "
                        f"year tax {annual:>12,.2f}  deducted {done:>12,.2f}  ({months} month(s) paid)  "
                        f"{flag + (' by ' + format(excess, ',.2f') if flag == 'EXCESS' else '')}")
        self.stdout.write(f"{checked} employee(s) checked, {found} to look at.")
