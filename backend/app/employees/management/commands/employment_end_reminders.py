"""
Batch 46: remind HR and the person when an internship / contract end date is near (default 30 days).

    python manage.py employment_end_reminders [--days 30] [--dry-run]

Once per end date (changing the date reminds again). Daily Celery task:
app.employees.tasks.employment_end_reminder_task.
"""
from django.core.management.base import BaseCommand

from app.employees.lifecycle import send_end_reminders


class Command(BaseCommand):
    help = "Notify about internships / contracts ending within N days."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=30)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **o):
        n = send_end_reminders(days=o["days"], dry_run=o["dry_run"])
        self.stdout.write(self.style.SUCCESS(f"{'Would remind' if o['dry_run'] else 'Reminded'}: {n} employee(s)."))
