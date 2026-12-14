from django.core.management.base import BaseCommand, CommandError

from app.storage_manager import services as svc
from app.storage_manager.models import StorageUsageSnapshot


class Command(BaseCommand):
    help = ("Storage management (batch 48). usage = scan the bucket; cleanup = run the policies that are on "
            "(or one --category); orphans = delete orphan files. --dry-run only counts.")

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["usage", "cleanup", "orphans"])
        parser.add_argument("--category", default=None)
        parser.add_argument("--days", type=int, default=None, help="cleanup: older than N days (default: policy)")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **o):
        if o["action"] == "usage":
            s = svc.take_snapshot(StorageUsageSnapshot.objects.create())
            self.stdout.write(f"Scan {s.status}: {s.total_files} files, {s.total_bytes} bytes, "
                              f"{s.orphan_files} orphan files ({s.orphan_bytes} bytes).")
            for c in s.by_category:
                self.stdout.write(f"  {c['category']:<26} {c['files']:>8} files {c['bytes']:>14} bytes")
            return
        if o["action"] == "orphans":
            if o["dry_run"]:
                s = StorageUsageSnapshot.objects.filter(status="DONE").first()
                self.stdout.write(f"Last scan: {s.orphan_files if s else 0} orphan files. Run 'usage' first for "
                                  f"fresh numbers.")
                return
            log = svc.delete_orphans(svc.start_log("ORPHAN"))
            self.stdout.write(f"Orphans {log.status}: {log.files_deleted} deleted, {log.bytes_freed} bytes.")
            return
        policies = {p.category: p for p in svc.get_policies()}
        cats = [o["category"]] if o["category"] else [c for c, p in policies.items() if p.enabled]
        for cat in cats:
            if cat not in policies:
                raise CommandError(f"Unknown or protected category {cat}.")
            p = policies[cat]
            days = None if cat == "DB_BACKUPS" else (o["days"] or p.retention_days)
            keep = p.keep_last if cat == "DB_BACKUPS" else None
            if o["dry_run"]:
                n = len(svc.targets(cat, days, None, keep))
                self.stdout.write(f"{cat}: {n} files would be deleted.")
                continue
            log = svc.run_cleanup(svc.start_log("AUTO", category=cat, days=days,
                                                details={"keep_last": keep} if keep else {}), keep_last=keep)
            self.stdout.write(f"{cat}: {log.status}, {log.files_deleted} deleted, {log.bytes_freed} bytes.")
