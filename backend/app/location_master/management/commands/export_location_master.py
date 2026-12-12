"""
Export the whole location master (states, districts, talukas, pincode directory) to one Excel file
or to four CSV files. Read-only: nothing in the database changes.

    python manage.py export_location_master              -> backend/data/outputs/location_master_YYYYMMDD.xlsx
    python manage.py export_location_master --out loc.xlsx              -> backend/data/outputs/loc.xlsx
    python manage.py export_location_master --out D:/exports/loc.xlsx   (absolute path: used as given)
    python manage.py export_location_master --format csv                -> backend/data/outputs/location_master_YYYYMMDD/ (4 csv)
    python manage.py export_location_master --only states,districts --include-inactive
    python manage.py export_location_master --state-id 21                        (one state only)

Excel: sheets Summary, States, Districts, Talukas, Pincodes. Every row carries its own id and the ids AND
names of its parents, so the file can be edited and uploaded to the #SU import API.
CSV files are UTF-8 with BOM so Excel opens them correctly.
--include-inactive   also export rows with is_active = False (default: active only; pincodes have no flag)
--only               comma list of states,districts,talukas,pincodes (default: all four)
"""
import os
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from app.location_master import exporter


def output_dir():
    """backend/data/outputs (created when missing)."""
    d = Path(settings.BASE_DIR) / "data" / "outputs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def resolve(out, default_name):
    """Relative / empty --out goes under backend/data/outputs; an absolute path is used as given."""
    p = Path(out) if out else Path(default_name)
    return p if p.is_absolute() else output_dir() / p


class Command(BaseCommand):
    help = "Export states, districts, talukas and the pincode directory to Excel (default) or CSV."

    def add_arguments(self, parser):
        parser.add_argument("--format", choices=["xlsx", "csv"], default="xlsx")
        parser.add_argument("--out", default="", help="xlsx: file path; csv: folder path")
        parser.add_argument("--only", default="", help="comma list of " + ",".join(exporter.PARTS))
        parser.add_argument("--include-inactive", action="store_true")
        parser.add_argument("--state-id", type=int, default=None)
        parser.add_argument("--district-id", type=int, default=None)

    def handle(self, *args, **o):
        parts = [p.strip().lower() for p in o["only"].split(",") if p.strip()] or list(exporter.PARTS)
        bad = [p for p in parts if p not in exporter.PARTS]
        if bad:
            raise CommandError(f"Unknown part(s): {', '.join(bad)}. Use: {', '.join(exporter.PARTS)}")
        parts = [p for p in exporter.PARTS if p in parts]
        inc = o["include_inactive"]
        qsets = exporter.querysets(inc, o["state_id"], o["district_id"])

        if o["format"] == "csv":
            folder = str(resolve(o["out"], f"location_master_{exporter.stamp()}"))
            os.makedirs(folder, exist_ok=True)
            for part in parts:
                path = os.path.join(folder, f"{part}.csv")
                with open(path, "w", newline="", encoding="utf-8-sig") as fh:
                    n = exporter.write_csv(fh, part, qsets[part])
                self.stdout.write(f"  {part:<10} {n:>8,} rows -> {path}")
            self.stdout.write(self.style.SUCCESS(f"Exported to folder {os.path.abspath(folder)}"))
            return

        try:
            import openpyxl  # noqa: F401
        except ImportError:
            raise CommandError("openpyxl is not installed (pip install openpyxl) or use --format csv.")
        path = str(resolve(o["out"], f"location_master_{exporter.stamp()}.xlsx"))
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        counts = exporter.write_xlsx(path, parts, qsets,
                                     "active + inactive" if inc else "active only (pincodes: all)")
        for part in parts:
            self.stdout.write(f"  {part:<10} {counts[part]:>8,} rows")
        self.stdout.write(self.style.SUCCESS(f"Exported to {os.path.abspath(path)}"))
