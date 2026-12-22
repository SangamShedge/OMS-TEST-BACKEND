"""
Batch 58b: give social accounts / posts from before batch 58b their company.

    python manage.py social_set_organization --dry-run
    python manage.py social_set_organization

A row gets the company of its creator when the creator belongs to exactly one active company.
Rows whose creator is in several companies (or none) are listed and left alone (they stay visible to their
creator only).
"""
from django.core.management.base import BaseCommand
from django.db import transaction


class Command(BaseCommand):
    help = "Set organization on social accounts / posts created before batch 58b."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opts):
        from app.accounts.models import OrganizationMembership
        from app.social_media.models import SocialAccount, SocialPost
        done, skipped = 0, []
        with transaction.atomic():
            for model in (SocialAccount, SocialPost):
                for row in model.objects.filter(organization__isnull=True).select_related("created_by"):
                    orgs = list(OrganizationMembership.objects.filter(user_id=row.created_by_id, is_active=True)
                                .values_list("organization_id", flat=True).distinct()) if row.created_by_id else []
                    if len(orgs) != 1:
                        skipped.append(f"{model.__name__} #{row.id} (creator in {len(orgs)} companies)")
                        continue
                    if not opts["dry_run"]:
                        model.objects.filter(id=row.id).update(organization_id=orgs[0])
                    done += 1
            if opts["dry_run"]:
                transaction.set_rollback(True)
        self.stdout.write(f"{'Would set' if opts['dry_run'] else 'Set'} the company on {done} row(s).")
        for s in skipped:
            self.stdout.write(f"  left alone: {s}")
