from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Batch 29: expire unused comp-off days past their expiry date (oldest credit first)."

    def handle(self, *args, **options):
        from app.leave.comp_off import expire_comp_offs
        self.stdout.write(f"Comp-off days expired: {expire_comp_offs()}")
