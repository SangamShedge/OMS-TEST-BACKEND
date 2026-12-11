"""
Batch 41: delete audit entries older than the retention period.
    python manage.py purge_audit_logs [--days 365] [--dry-run]
Default days: settings.AUDIT_RETENTION_DAYS (365). Daily task: app.audit.tasks.purge_audit_logs_task.
"""
from django.core.management.base import BaseCommand

from app.audit.services import purge_old_entries


class Command(BaseCommand):
    help = "Delete audit entries older than the retention period."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int)
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opt):
        n, days = purge_old_entries(opt.get("days"), dry_run=opt["dry_run"])
        self.stdout.write(f"{'Would delete' if opt['dry_run'] else 'Deleted'} {n} entr(y/ies) older than {days} days.")
