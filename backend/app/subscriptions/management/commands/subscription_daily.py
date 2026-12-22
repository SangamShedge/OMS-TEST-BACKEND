from django.core.management.base import BaseCommand

from app.subscriptions.daily import run_daily


class Command(BaseCommand):
    help = "Batch 54: trial ending reminders and marking ended trials / expired subscriptions (read-only)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opts):
        out = run_daily(dry_run=opts["dry_run"])
        self.stdout.write(("DRY RUN " if opts["dry_run"] else "") + str(out))
