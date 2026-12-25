from celery import shared_task


@shared_task
def referral_rewards_check_task():
    """Batch 46: daily referral reward eligibility check."""
    from .referrals import check_eligibility
    return check_eligibility()


@shared_task
def interview_reminders_task():
    """Batch 62: every 15 minutes — 1-hour reminders to the candidate and the interviewer."""
    from .interviews import send_reminders
    return send_reminders()
