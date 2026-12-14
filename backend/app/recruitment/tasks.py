from celery import shared_task


@shared_task
def referral_rewards_check_task():
    """Batch 46: daily referral reward eligibility check."""
    from .referrals import check_eligibility
    return check_eligibility()
