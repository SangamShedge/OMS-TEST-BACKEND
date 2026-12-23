"""Batch 54: daily — trial ending reminders, trial ended / expired notices (to owner + settings.manage holders)."""
import logging

from django.utils import timezone

from .models import Subscription, SubscriptionEvent
from .services import entitlement, event

logger = logging.getLogger(__name__)


def _people(org):
    from app.accounts.models import OrganizationMembership
    from common.permissions import get_permission_codes
    users = []
    for m in OrganizationMembership.objects.filter(organization=org, is_active=True, user__is_active=True) \
            .select_related("user"):
        try:
            if org.owner_id == m.user_id or "settings.manage" in get_permission_codes(m.user, org):
                users.append(m.user)
        except Exception:
            if org.owner_id == m.user_id:
                users.append(m.user)
    return users


def _tell(org, code, title, body):
    from app.communications.notification_service import notify
    users = _people(org)
    if users:
        try:
            notify(users=users, event_code=code, title=title, body=body, reference_type="subscription",
                   reference_id=org.id, priority="HIGH")
        except Exception:
            logger.exception("Plan notice failed for organization %s", org.id)


def run_daily(dry_run=False):
    from .models import PlatformSubscriptionSettings
    cfg = PlatformSubscriptionSettings.get()
    today = timezone.localdate()
    out = {"reminders": 0, "trial_ended": 0, "expired": 0}
    for sub in Subscription.objects.select_related("organization", "plan").filter(organization__is_active=True):
        org = sub.organization
        ent = entitlement(org, on=today)
        if sub.status == "TRIAL" and ent["effective_status"] == "TRIAL" and ent["trial_days_left"] is not None \
                and ent["trial_days_left"] <= cfg.trial_reminder_days:
            key = f"trial-{sub.trial_ends_on}"
            if not SubscriptionEvent.objects.filter(organization=org, event_type="TRIAL_REMINDER",
                                                    details__key=key).exists():
                out["reminders"] += 1
                if not dry_run:
                    event(org, "TRIAL_REMINDER", f"Trial ends on {sub.trial_ends_on:%d %b %Y}.", details={"key": key})
                    _tell(org, "PLAN_TRIAL_ENDING", "Your trial is ending",
                          f"Your {sub.plan.name} trial ends on {sub.trial_ends_on:%d %b %Y}. "
                          f"Choose a plan to keep using everything.")
        if ent["effective_status"] == "EXPIRED" and sub.status in ("TRIAL", "ACTIVE", "PAST_DUE"):
            # store the real status once, so lists and reports agree
            was = sub.status
            if not dry_run:
                sub.status = "EXPIRED"
                sub.save(update_fields=["status", "updated_at"])
                event(org, "STATUS_CHANGED", ("Trial ended" if was == "TRIAL" else "Subscription expired")
                      + ": the company is read-only until a plan is active.", details={"from": was, "to": "EXPIRED"})
                _tell(org, "PLAN_EXPIRED", "Company is read-only",
                      ("Your trial has ended" if was == "TRIAL" else "Your subscription has expired")
                      + ". You can still view and download. Ask the platform team to activate a plan.")
            out["trial_ended" if was == "TRIAL" else "expired"] += 1
    # Batch 55: renewal invoices, reminders, end of cancelled plans, suspension for non-payment
    from .billing import run_billing_daily
    out["billing"] = run_billing_daily(dry_run=dry_run)
    # Batch 56: deletion warnings / due for closed companies, expired data exports
    if not dry_run:
        from .dataprivacy import deletion_daily, expire_exports
        out["data"] = deletion_daily()
        out["exports_expired"] = expire_exports()
        # Batch 59: lead follow-ups, storage warnings, daily digest
        try:
            from app.platform_support.alerts import run_daily as platform_daily
            out["platform"] = platform_daily()
        except Exception:
            logger.exception("Platform daily alerts failed")
    return out
