from django.core.management.base import BaseCommand

from app.accounts.models import Organization
from common.numbering import company_code, suggest_letters


class Command(BaseCommand):
    help = ("Batch 51: give every company without letters its letters (initials, unique) and the new company code "
            "(letters + creation date, e.g. QS261023). Employee and document codes already given are not touched. "
            "--dry-run only prints.")

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **o):
        n = 0
        for org in Organization.objects.filter(code_prefix__isnull=True).order_by("id"):
            letters = suggest_letters(org.organization_name, org)
            code = company_code(letters, org.created_at)
            self.stdout.write(f"[{org.id}] {org.organization_name}: {org.organization_code} -> {code} (letters {letters})")
            if not o["dry_run"]:
                org.code_prefix, org.organization_code = letters, code
                org.save(update_fields=["code_prefix", "organization_code"])
            n += 1
        self.stdout.write(f"{n} compan{'y' if n == 1 else 'ies'} {'would be ' if o['dry_run'] else ''}updated.")
