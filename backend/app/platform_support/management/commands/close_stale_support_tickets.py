"""python manage.py close_stale_support_tickets — same as the daily Celery task (no Celery Beat needed)."""
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Close platform support tickets waiting on the customer / resolved with no activity for auto_close_days."

    def handle(self, *args, **opts):
        from app.platform_support.services import auto_close
        self.stdout.write(f"Closed {auto_close()} ticket(s).")
