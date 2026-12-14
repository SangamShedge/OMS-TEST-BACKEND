"""
Batch 46: move referral rewards from WAITING to DUE (referred person still employed on the eligible date) or
CANCELLED (left before). HR and the referrer are told about due rewards.

    python manage.py referral_rewards_check

Daily Celery task: app.recruitment.tasks.referral_rewards_check_task. The referral list also runs it.
"""
from django.core.management.base import BaseCommand

from app.recruitment.referrals import check_eligibility


class Command(BaseCommand):
    help = "Referral rewards: WAITING -> DUE / CANCELLED."

    def handle(self, *args, **o):
        due, cancelled = check_eligibility()
        self.stdout.write(self.style.SUCCESS(f"Due: {due}, cancelled: {cancelled}."))
