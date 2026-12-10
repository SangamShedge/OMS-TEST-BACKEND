from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Batch 29: notify HR / reporting manager about probations ending within 7 days (once per end date)."

    def handle(self, *args, **options):
        from app.employees.probation import send_probation_reminders
        self.stdout.write(f"Probation reminders sent: {send_probation_reminders()}")
