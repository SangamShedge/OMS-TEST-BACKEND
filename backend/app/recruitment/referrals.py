"""
Batch 46: employee referral rewards.

Applicant with source REFERRAL and referred_by, converted to an employee, referral rewards enabled
-> ReferralReward WAITING, eligible_on = joining date + eligible_after_days, amount from the settings.
Daily check: still employed on eligible_on -> DUE (HR and the referrer are told); left before -> CANCELLED.
HR approves -> a one-time payroll earning "Referral reward" (source REFERRAL) for the referrer -> APPROVED;
that payroll run finalised -> PAID (reopened -> APPROVED again). Reject -> REJECTED.
"""
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from .models import ReferralReward, ReferralSettings


class ReferralError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def get_settings(organization):
    st, _ = ReferralSettings.objects.get_or_create(organization=organization)
    return st


def create_for_conversion(applicant, employee):
    if applicant.source != "REFERRAL" or not applicant.referred_by_id:
        return None
    st = get_settings(applicant.organization)
    if not st.enabled or st.reward_amount <= 0:
        return None
    if applicant.referred_by_id == employee.id:
        return None
    joined = applicant.joining_date or timezone.localdate()
    reward, _ = ReferralReward.objects.get_or_create(
        applicant=applicant,
        defaults={"organization": applicant.organization, "referrer_id": applicant.referred_by_id,
                  "referred_employee": employee, "amount": st.reward_amount,
                  "eligible_on": joined + timedelta(days=st.eligible_after_days)})
    return reward


def check_eligibility(organization=None, today=None):
    """WAITING -> DUE / CANCELLED. Returns (due, cancelled)."""
    from app.approvals.engine import _users_with_code
    from app.communications.notification_service import notify
    today = today or timezone.localdate()
    qs = ReferralReward.objects.filter(status="WAITING", eligible_on__lte=today,
                                       organization__is_active=True) \
        .select_related("referred_employee", "referrer", "referrer__user", "organization")
    if organization is not None:
        qs = qs.filter(organization=organization)
    due = cancelled = 0
    for r in qs:
        emp = r.referred_employee
        if emp is None or not emp.is_active or emp.employment_status != "ACTIVE":
            r.status, r.note = "CANCELLED", "The referred person left before the reward became due."
            r.save(update_fields=["status", "note", "updated_at"])
            cancelled += 1
            continue
        r.status = "DUE"
        r.save(update_fields=["status", "updated_at"])
        due += 1
        name = f"{emp.first_name} {emp.last_name or ''}".strip()
        hr = [u for u in _users_with_code(r.organization, "applicant.update") if u.id != r.referrer.user_id]
        with transaction.atomic():
            if hr:
                notify(users=hr, event_code="REFERRAL_REWARD_DUE", title="Referral reward due",
                       body=f"{r.referrer.first_name} {r.referrer.last_name or ''} referred {name}; "
                            f"reward Rs. {r.amount} is due. Approve it to pay with salary.",
                       reference_type="referral_reward", reference_id=r.id)
            if r.referrer.user_id:
                notify(users=[r.referrer.user], event_code="REFERRAL_REWARD_DUE", title="Your referral reward",
                       body=f"Your referral of {name} completed the required period. HR will review the reward.",
                       reference_type="referral_reward", reference_id=r.id)
    return due, cancelled


@transaction.atomic
def review(reward, approve, user, note="", amount=None):
    from app.payroll.models import PayrollAdjustment
    reward = ReferralReward.objects.select_for_update().select_related("referrer", "organization").get(pk=reward.pk)
    if reward.status != "DUE":
        raise ReferralError(f"This reward is {reward.get_status_display().lower()}; only a due reward can be reviewed.")
    if not reward.referrer.is_active:
        raise ReferralError("The referrer is no longer an active employee; reject it or pay it in full & final.")
    if amount not in (None, ""):
        try:
            amount = Decimal(str(amount)).quantize(Decimal("0.01"))
        except Exception:
            raise ReferralError("Validation failed.", {"amount": ["Enter an amount."]})
        if amount <= 0:
            raise ReferralError("Validation failed.", {"amount": ["Must be more than 0."]})
        reward.amount = amount
    reward.reviewed_by, reward.reviewed_at = user, timezone.now()
    reward.note = (note or "")[:255]
    if not approve:
        reward.status = "REJECTED"
        reward.save()
        return reward
    adj = PayrollAdjustment.objects.create(
        organization=reward.organization, employee=reward.referrer, adjustment_type="EARNING", code="REFERRAL",
        name="Referral reward", amount=reward.amount, due_on=timezone.localdate(), is_taxable=True,
        source_type="REFERRAL", source_id=reward.id,
        note=f"Referral of applicant {reward.applicant.applicant_code}"[:255], created_by=user)
    reward.status, reward.adjustment = "APPROVED", adj
    reward.save()
    return reward


def sync_from_adjustments(adjustments):
    """Called by payroll when REFERRAL lines are applied (PAID) or put back (APPROVED)."""
    for a in adjustments:
        r = ReferralReward.objects.filter(id=a.source_id, adjustment=a).first()
        if r is None:
            continue
        new = "PAID" if a.status == "APPLIED" else ("APPROVED" if a.status == "PENDING" else r.status)
        if a.status == "CANCELLED":
            new = "REJECTED"
        if new != r.status:
            r.status = new
            r.save(update_fields=["status", "updated_at"])


def row(r):
    def brief(e):
        return {"id": e.id, "employee_code": e.employee_code,
                "name": f"{e.first_name} {e.last_name or ''}".strip()} if e else None
    a = r.applicant
    return {
        "id": r.id, "status": r.status, "status_label": r.get_status_display(), "amount": str(r.amount),
        "eligible_on": r.eligible_on, "referrer": brief(r.referrer), "referred_employee": brief(r.referred_employee),
        "applicant": {"id": a.id, "applicant_code": a.applicant_code, "name": f"{a.first_name} {a.last_name}".strip()},
        "adjustment_id": r.adjustment_id, "note": r.note,
        "reviewed_by_name": (r.reviewed_by.get_full_name() or r.reviewed_by.username) if r.reviewed_by else None,
        "reviewed_at": r.reviewed_at, "created_at": r.created_at,
    }
