"""
Batch 57: encrypt existing plain PAN / bank account numbers of employees (run once after setting
FIELD_ENCRYPTION_KEY and migrating). Safe to run again: encrypted values are skipped.

    python manage.py encrypt_sensitive_fields --dry-run
    python manage.py encrypt_sensitive_fields
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from app.employees.models import Employee
from common.fields import PREFIX, encryption_on

FIELDS = ("pan_number", "bank_account_number")


class Command(BaseCommand):
    help = "Encrypt plain PAN / bank account numbers already in the database."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opts):
        if not encryption_on():
            raise CommandError("FIELD_ENCRYPTION_KEY is not set. Add it to .env first (see common/fields.py).")
        table = Employee._meta.db_table
        cols = ", ".join(connection.ops.quote_name(f) for f in FIELDS)
        with connection.cursor() as cur:
            cur.execute(f"SELECT id, {cols} FROM {connection.ops.quote_name(table)}")
            rows = cur.fetchall()
        todo = []
        for row in rows:
            pk, values = row[0], row[1:]
            changes = {f: v for f, v in zip(FIELDS, values) if v not in (None, "") and not str(v).startswith(PREFIX)}
            if changes:
                todo.append((pk, changes))
        self.stdout.write(f"{len(todo)} employees have plain values ({len(rows)} checked).")
        if opts["dry_run"]:
            return
        with transaction.atomic():
            for pk, changes in todo:
                Employee.objects.filter(pk=pk).update(**changes)     # update() encrypts through the field
        self.stdout.write(self.style.SUCCESS(f"Encrypted {len(todo)} employees."))
