"""
Batch 41: give old audit entries their company.
    python manage.py backfill_audit_organization [--dry-run]
An entry gets the company of its user when that user belongs to exactly one company; others stay
platform level (organization empty). Safe to run more than once.
"""
from collections import defaultdict

from django.core.management.base import BaseCommand

from app.accounts.models import OrganizationMembership
from app.audit.models import ActivityLog


class Command(BaseCommand):
    help = "Fill organization on audit entries that do not have one."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opt):
        orgs = defaultdict(set)
        for uid, oid in OrganizationMembership.objects.filter(is_active=True).values_list("user_id", "organization_id"):
            orgs[uid].add(oid)
        single = {uid: next(iter(o)) for uid, o in orgs.items() if len(o) == 1}
        todo = ActivityLog.objects.filter(organization__isnull=True, user__isnull=False)
        by_org = defaultdict(list)
        for uid in todo.values_list("user_id", flat=True).distinct():
            if uid in single:
                by_org[single[uid]].append(uid)
        total = 0
        for oid, uids in by_org.items():
            qs = todo.filter(user_id__in=uids)
            n = qs.count()
            total += n
            if not opt["dry_run"]:
                qs.update(organization_id=oid)
        left = ActivityLog.objects.filter(organization__isnull=True).count() - (total if opt["dry_run"] else 0)
        self.stdout.write(f"{'Would update' if opt['dry_run'] else 'Updated'} {total} entr(y/ies); "
                          f"{left} stay platform level.")
