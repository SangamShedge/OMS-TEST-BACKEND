"""
Batch 45: remind about employee documents that expire soon (or have expired).

    python manage.py document_expiry_reminders            (default: within 30 days)
    python manage.py document_expiry_reminders --days 15 --dry-run

One reminder per expiry date (expiry_reminder_sent_for): changing the expiry date reminds again.
The employee and the organization's employee.update holders are told. Daily from Celery beat:
app.employees.tasks.document_expiry_reminder_task.
"""
from django.core.management.base import BaseCommand

from app.employees.documents import send_expiry_reminders


class Command(BaseCommand):
    help = "Notify about employee documents expiring within N days."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=30)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **o):
        n = send_expiry_reminders(days=o["days"], dry_run=o["dry_run"])
        self.stdout.write(self.style.SUCCESS(f"{'Would remind' if o['dry_run'] else 'Reminded'}: {n} document(s)."))
