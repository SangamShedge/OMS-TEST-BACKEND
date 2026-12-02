"""
Run the payout sweep without Celery (batch 19 v2).

    python manage.py reconcile_disbursements              # one pass (cron every 2 min)
    python manage.py reconcile_disbursements --loop 120   # keep running (systemd)
    python manage.py reconcile_disbursements --now        # ignore grace periods (manual check)
    python manage.py reconcile_disbursements --organization 3

Same code as the Celery Beat task and the API self-healing sweep:
RESERVED payouts the worker never picked up are submitted (claimed under a row
lock, never twice); UNKNOWN / PENDING are re-checked with the provider.
"""
import time

from django.core.management.base import BaseCommand

from app.disbursements.dispatcher import reconcile_due


class Command(BaseCommand):
    help = "Submit / reconcile direct payouts without Celery."

    def add_arguments(self, parser):
        parser.add_argument("--loop", type=int, default=0, help="Repeat every N seconds (0 = run once).")
        parser.add_argument("--now", action="store_true", help="Ignore grace periods.")
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument("--organization", type=int, help="Only this organization id.")

    def handle(self, *args, **options):
        while True:
            results = reconcile_due(organization_id=options.get("organization"), limit=options["limit"],
                                    force=options["now"])
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            if results:
                for payout_id, state in results.items():
                    self.stdout.write(f"{stamp} {payout_id}: {state}")
            else:
                self.stdout.write(f"{stamp} nothing to reconcile")
            if not options["loop"]:
                break
            time.sleep(max(options["loop"], 10))
