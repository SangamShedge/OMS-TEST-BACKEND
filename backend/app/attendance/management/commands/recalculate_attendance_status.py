"""
Batch 44: work out PRESENT / HALF_DAY / ABSENT again for finished days, with the current attendance settings
(for example after changing absent_threshold_minutes or the half-day thresholds).

    python manage.py recalculate_attendance_status --org 3 --from 2026-12-01 --to 2026-12-14 --dry-run
    python manage.py recalculate_attendance_status --org 3 --from 2026-12-01 --to 2026-12-14
    python manage.py recalculate_attendance_status --org 3 --from 2026-12-01 --to 2026-12-14 --employee EMP-0007

Only records with a check-in AND a check-out whose status is PRESENT, HALF_DAY or ABSENT are touched.
Skipped (listed in the summary):
  - a status set by an approved correction (an admin decision is final)
  - days inside a payroll period that is already finalised for that employee
  - leave / holiday / weekly-off and unfinished records (other statuses)
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from app.accounts.models import Organization
from app.attendance.models import AttendanceRecord
from app.attendance.services import calculate_attendance

STATUSES = ("PRESENT", "HALF_DAY", "ABSENT")
MAX_DAYS = 366


def _date(v, name):
    try:
        return date.fromisoformat(v)
    except (TypeError, ValueError):
        raise CommandError(f"--{name} must be YYYY-MM-DD.")


class Command(BaseCommand):
    help = "Recalculate PRESENT / HALF_DAY / ABSENT for finished days with the current attendance settings."

    def add_arguments(self, parser):
        parser.add_argument("--org", type=int, required=True, help="organization id")
        parser.add_argument("--from", dest="date_from", required=True)
        parser.add_argument("--to", dest="date_to", required=True)
        parser.add_argument("--employee", default="", help="employee code (optional)")
        parser.add_argument("--dry-run", action="store_true", help="show what would change, save nothing")

    def handle(self, *args, **o):
        org = Organization.objects.filter(id=o["org"]).first()
        if org is None:
            raise CommandError("Organization not found.")
        d1, d2 = _date(o["date_from"], "from"), _date(o["date_to"], "to")
        if d2 < d1:
            raise CommandError("--to is before --from.")
        if (d2 - d1).days >= MAX_DAYS:
            raise CommandError(f"At most {MAX_DAYS} days per run.")
        from app.leave.services import payroll_closed_period

        qs = (AttendanceRecord.objects.filter(organization=org, work_date__range=(d1, d2), status__in=STATUSES,
                                              check_in__isnull=False, check_out__isnull=False)
              .select_related("employee").order_by("work_date", "employee_id"))
        if o["employee"]:
            qs = qs.filter(employee__employee_code=o["employee"])
            if not qs.exists():
                self.stdout.write("No matching records for that employee code.")
        decided = set(AttendanceRecord.objects.filter(
            id__in=qs.values("id"), corrections__field_name="STATUS",
            corrections__status__in=("APPROVED", "APPLIED")).values_list("id", flat=True))
        closed_cache = {}
        counts = {"checked": 0, "changed": 0, "unchanged": 0, "skipped_correction": 0, "skipped_payroll": 0}
        moves = {}
        examples = []
        try:
            with transaction.atomic():
                for rec in qs.iterator(chunk_size=500):
                    counts["checked"] += 1
                    if rec.id in decided:
                        counts["skipped_correction"] += 1
                        continue
                    key = (rec.employee_id, rec.work_date)
                    if key not in closed_cache:
                        closed_cache[key] = payroll_closed_period(rec.employee, rec.work_date, rec.work_date)
                    if closed_cache[key]:
                        counts["skipped_payroll"] += 1
                        continue
                    before = rec.status
                    calculate_attendance(rec)
                    if rec.status == before:
                        counts["unchanged"] += 1
                        continue
                    counts["changed"] += 1
                    moves[f"{before} -> {rec.status}"] = moves.get(f"{before} -> {rec.status}", 0) + 1
                    if len(examples) < 20:
                        examples.append(f"  {rec.work_date} {rec.employee.employee_code}: {before} -> {rec.status} "
                                        f"({rec.net_work_minutes} min)")
                if o["dry_run"]:
                    raise _DryRun
        except _DryRun:
            pass
        self.stdout.write(f"{'DRY RUN — nothing saved. ' if o['dry_run'] else ''}{org} {d1} to {d2}")
        for k, v in counts.items():
            self.stdout.write(f"  {k:<20} {v}")
        for k, v in sorted(moves.items()):
            self.stdout.write(f"  {k:<20} {v}")
        if examples:
            self.stdout.write("Examples:")
            for line in examples:
                self.stdout.write(line)
        self.stdout.write(self.style.SUCCESS("Done."))


class _DryRun(Exception):
    pass
