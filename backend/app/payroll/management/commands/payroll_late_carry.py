"""
Batch 63: carry the old late switches over to the new late rule.

The batch 63 migration removes payroll_settings.late_deduction_enabled and
payroll_settings.adjust_late_with_overtime and adds late_penalty_mode / overtime_covers_late.
Run this around the migration so every company keeps the same behaviour:

    python manage.py payroll_late_carry --save     # BEFORE migrate (reads the old columns)
    python manage.py migrate
    python manage.py payroll_late_carry --apply    # AFTER migrate (writes the new fields)

--save writes late_settings_carry.json next to manage.py (organization ids + the two old values).
--apply: late_deduction_enabled true -> late_penalty_mode PER_MINUTE; adjust_late_with_overtime true ->
overtime_covers_late true. Companies with both off are left as they are (NONE, the default).
Safe to run --apply again.
"""
import json
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

FILE = Path(settings.BASE_DIR) / "late_settings_carry.json"


class Command(BaseCommand):
    help = "Carry the old payroll late switches to the batch 63 late rule (--save before migrate, --apply after)."

    def add_arguments(self, parser):
        parser.add_argument("--save", action="store_true", help="Read the old columns (before migrate).")
        parser.add_argument("--apply", action="store_true", help="Write the new fields (after migrate).")
        parser.add_argument("--file", default=str(FILE))

    def handle(self, *args, **opts):
        path = Path(opts["file"])
        if opts["save"] == opts["apply"]:
            raise CommandError("Use exactly one of --save or --apply.")
        if opts["save"]:
            with connection.cursor() as cur:
                cols = {c.name for c in connection.introspection.get_table_description(cur, "payroll_settings")}
                if "late_deduction_enabled" not in cols:
                    raise CommandError("The old columns are already gone (migrate ran). Nothing to save.")
                adj = "adjust_late_with_overtime" if "adjust_late_with_overtime" in cols else "0"
                cur.execute(f"SELECT organization_id, late_deduction_enabled, {adj} FROM payroll_settings")
                rows = [{"organization_id": r[0], "late_deduction_enabled": bool(r[1]),
                         "adjust_late_with_overtime": bool(r[2])} for r in cur.fetchall()]
            keep = [r for r in rows if r["late_deduction_enabled"] or r["adjust_late_with_overtime"]]
            path.write_text(json.dumps(keep, indent=1), encoding="utf-8")
            self.stdout.write(f"Saved {len(keep)} of {len(rows)} companies with a late switch on -> {path}")
            return
        if not path.exists():
            raise CommandError(f"{path} not found. Run --save before migrate.")
        from app.payroll.models import PayrollSettings
        rows = json.loads(path.read_text(encoding="utf-8"))
        done = 0
        with transaction.atomic():
            for r in rows:
                ps = PayrollSettings.objects.filter(organization_id=r["organization_id"]).first()
                if ps is None:
                    continue
                if r["late_deduction_enabled"]:
                    ps.late_penalty_mode = "PER_MINUTE"
                if r["adjust_late_with_overtime"]:
                    ps.overtime_covers_late = True
                ps.save(update_fields=["late_penalty_mode", "overtime_covers_late", "updated_at"])
                done += 1
        self.stdout.write(f"Applied to {done} companies.")
