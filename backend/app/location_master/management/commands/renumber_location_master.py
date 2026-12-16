"""
Renumber the tables copied to live by SQL to clean ids 1, 2, 3 ... (MySQL / MariaDB only). Run on your PC, before
the export. The same as the super admin API accounts/platform/renumber/ (batch 52).

    python manage.py renumber_location_master                  dry run: location tables
    python manage.py renumber_location_master --all            dry run: location + tax_rules, statutory_rate_configs,
                                                               statutory_slabs (current rows numbered first)
    python manage.py renumber_location_master [--all] --apply  does it (take a database backup first)

Every column pointing at these tables follows the new ids. Never run it on live once companies use it.
See app/location_master/renumber.py for the order.
"""
from django.core.management.base import BaseCommand, CommandError

from app.location_master.renumber import LOCATION_KEYS, PLATFORM_KEYS, RenumberError, renumber


class Command(BaseCommand):
    help = "Renumber location (and with --all the platform tax / statutory tables) to 1, 2, 3 ... Dry run unless --apply."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Make the change (default: dry run).")
        parser.add_argument("--all", action="store_true", help="Also tax_rules, statutory_rate_configs, statutory_slabs.")

    def handle(self, *args, **opts):
        keys = LOCATION_KEYS + (PLATFORM_KEYS if opts["all"] else ())
        try:
            report = renumber(apply=opts["apply"], keys=keys)
        except RenumberError as exc:
            raise CommandError(str(exc))
        self.stdout.write("Tables:")
        for t in report["tables"]:
            gap = f"ids up to {t['max_id']}" if t["rows"] else "empty"
            self.stdout.write(f"  {t['table']:24} {t['rows']:>7} rows, {gap:>18} -> 1..{t['rows']}   "
                              f"({t['ids_changing']} ids change)")
        self.stdout.write("References that follow the new ids:")
        for r in report["references"]:
            self.stdout.write(f"  {r['table']}.{r['column']}: {r['rows']} row(s)")
        if report["applied"]:
            self.stdout.write(self.style.SUCCESS("Done: numbered 1, 2, 3 ... and all references follow."))
        elif report["changes"] == 0:
            self.stdout.write(self.style.SUCCESS("Already numbered 1, 2, 3 ... nothing to do."))
        else:
            self.stdout.write(self.style.WARNING("Dry run: nothing changed. Add --apply to do it "
                                                 "(take a database backup first)."))
