from django.core.management.base import BaseCommand

from app.accounts.models import OrganizationMembership
from app.employees.models import Employee


class Command(BaseCommand):
    help = ("Batch 51: every active employee with a login gets an active membership of their company (without it "
            "they sign in but see no company). --dry-run only lists.")

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **o):
        fixed = 0
        for e in Employee.objects.filter(user__isnull=False, is_active=True).select_related("user", "organization"):
            ok = OrganizationMembership.objects.filter(organization_id=e.organization_id, user_id=e.user_id,
                                                       is_active=True).exists()
            if ok:
                continue
            self.stdout.write(f"{e.employee_code} ({e.organization.organization_name}): no active membership")
            if not o["dry_run"]:
                OrganizationMembership.objects.update_or_create(organization_id=e.organization_id, user_id=e.user_id,
                                                                defaults={"is_active": True})
            fixed += 1
        self.stdout.write(f"{fixed} membership(s) {'missing' if o['dry_run'] else 'fixed'}.")
