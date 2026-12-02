"""
Dual-mode payout processing (batch 19 v2).

Direct Pay must work with or without Redis / Celery:

  1. dispatch_disbursement()  after a payout is reserved:
       - Redis reachable  -> queue submit_disbursement for the Celery worker
       - Redis down / slow -> submit to the provider right here (same code)
  2. Self-healing sweep (reconcile_due) for "Redis up but no worker", a crash,
     or a missing Beat. It runs from:
       - Celery Beat (reconcile_disbursements task, every 120 s), when running
       - the API itself: initiate / bulk-initiate / status / list call it for
         the organization (at most once per SWEEP_EVERY seconds)
       - python manage.py reconcile_disbursements [--loop 120]  (cron / systemd)
  3. process_disbursement() is the ONE submit function. It claims the attempt
     under a row lock (RESERVED -> UNKNOWN, committed before the network call),
     so the worker, the inline fallback and the sweep can never submit the
     same payout twice. A claimed (UNKNOWN) payout is only ever re-checked with
     the provider, never re-submitted; if the provider still has no record of
     it after UNKNOWN_REVIEW_AFTER it goes to REVIEW_REQUIRED for finance.

All timings can be overridden in settings (optional, defaults below).
"""
import logging
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from .models import DisbursementAttempt
from .providers import decrypt, get_provider
from .providers.base import ProviderError

logger = logging.getLogger(__name__)
S = DisbursementAttempt.Status


def _setting(name, default):
    return getattr(settings, name, default)


RESERVED_GRACE = lambda: _setting("DISBURSEMENTS_RESERVED_GRACE_SECONDS", 60)        # noqa: E731
RECHECK_EVERY = lambda: _setting("DISBURSEMENTS_RECHECK_SECONDS", 120)               # noqa: E731
UNKNOWN_REVIEW_AFTER = lambda: _setting("DISBURSEMENTS_UNKNOWN_REVIEW_MINUTES", 30)  # noqa: E731
SWEEP_EVERY = lambda: _setting("DISBURSEMENTS_SWEEP_SECONDS", 60)                    # noqa: E731
BROKER_TIMEOUT = lambda: _setting("DISBURSEMENTS_BROKER_TIMEOUT_SECONDS", 2)         # noqa: E731
INLINE_BULK_LIMIT = lambda: _setting("DISBURSEMENTS_INLINE_BULK_LIMIT", 25)          # noqa: E731


# =========================================================
# SUBMIT (one implementation for worker, fallback and sweep)
# =========================================================

def process_disbursement(attempt_id):
    """
    Submit a RESERVED payout to the provider. Safe to call from anywhere and
    any number of times: only the caller that moves RESERVED -> UNKNOWN under
    the row lock submits. Returns the attempt's status afterwards.
    """
    from .services import apply_provider_response

    with transaction.atomic():
        attempt = (
            DisbursementAttempt.objects.select_for_update()
            .select_related("configuration").filter(pk=attempt_id).first()
        )
        if attempt is None:
            return None
        if attempt.status != S.RESERVED:
            return attempt.status                       # someone else claimed it
        if not attempt.configuration.sandbox and not settings.DISBURSEMENTS_LIVE_ENABLED:
            return attempt.status
        provider = get_provider(attempt.configuration)
        beneficiary = decrypt(attempt.encrypted_beneficiary)
        # Claim: committed before the network call. Never submitted again.
        attempt.status = S.UNKNOWN
        attempt.save(update_fields=["status", "updated_at"])
    try:
        apply_provider_response(attempt, provider, provider.submit(attempt, beneficiary))
    except (ProviderError, ValueError, KeyError, TypeError):
        logger.warning("Payout %s submission requires reconciliation.", attempt.pk)
    return DisbursementAttempt.objects.filter(pk=attempt.pk).values_list("status", flat=True).first()


# =========================================================
# CHECK ONE PAYOUT WITH THE PROVIDER
# =========================================================

def reconcile_attempt(attempt, force=False):
    """
    Bring one payout up to date:
      RESERVED older than the grace period -> submit (worker never picked it)
      UNKNOWN / PENDING (not checked for RECHECK_EVERY) -> fetch provider state
      UNKNOWN that the provider does not know after UNKNOWN_REVIEW_AFTER
        -> REVIEW_REQUIRED (never auto re-submitted)
    force=True skips the age checks (management command --now, tests).
    """
    from .services import apply_provider_response

    now = timezone.now()
    if attempt.status == S.RESERVED:
        if force or attempt.created_at <= now - timedelta(seconds=RESERVED_GRACE()):
            return process_disbursement(attempt.pk)
        return attempt.status
    if attempt.status not in (S.UNKNOWN, S.PENDING):
        return attempt.status
    if not force and attempt.updated_at > now - timedelta(seconds=RECHECK_EVERY()):
        return attempt.status

    try:
        provider = get_provider(attempt.configuration)
        payment = getattr(attempt, "disbursementtransaction", None)
        payload = provider.fetch(attempt, payment.provider_transaction_id if payment else None)
        if payload:
            apply_provider_response(attempt, provider, payload)
        elif attempt.status == S.UNKNOWN and attempt.created_at <= now - timedelta(minutes=UNKNOWN_REVIEW_AFTER()):
            with transaction.atomic():
                locked = DisbursementAttempt.objects.select_for_update().get(pk=attempt.pk)
                if locked.status == S.UNKNOWN:
                    locked.status = S.REVIEW_REQUIRED
                    locked.save(update_fields=["status", "updated_at"])
                    from app.audit.services import log_activity
                    log_activity(user=locked.requested_by, module="DISBURSEMENTS", action="UPDATE",
                                 object_type="DisbursementAttempt", object_id=locked.pk,
                                 description="Provider has no record of the payout; finance review required.")
    except Exception:
        logger.warning("Payout %s could not be reconciled.", attempt.pk)
    finally:
        DisbursementAttempt.objects.filter(pk=attempt.pk, status__in=(S.UNKNOWN, S.PENDING)) \
            .update(updated_at=timezone.now())
    return DisbursementAttempt.objects.filter(pk=attempt.pk).values_list("status", flat=True).first()


def reconcile_due(organization_id=None, limit=100, force=False):
    """Sweep payouts that need attention (all organizations, or one)."""
    qs = DisbursementAttempt.objects.filter(status__in=(S.RESERVED, S.UNKNOWN, S.PENDING))
    if organization_id is not None:
        qs = qs.filter(organization_id=organization_id)
    if not force:
        now = timezone.now()
        from django.db.models import Q
        qs = qs.filter(
            Q(status=S.RESERVED, created_at__lte=now - timedelta(seconds=RESERVED_GRACE()))
            | Q(status__in=(S.UNKNOWN, S.PENDING), updated_at__lte=now - timedelta(seconds=RECHECK_EVERY()))
        )
    attempts = list(qs.select_related("configuration", "disbursementtransaction").order_by("updated_at")[:limit])
    results = {}
    for attempt in attempts:
        # One bad payout (e.g. credentials saved with an older encryption key,
        # provider down) must not stop the sweep for the others.
        try:
            results[str(attempt.pk)] = reconcile_attempt(attempt, force=force)
        except Exception as exc:
            logger.warning("Payout %s skipped by the sweep: %s", attempt.pk, exc.__class__.__name__)
            results[str(attempt.pk)] = f"ERROR: {exc.__class__.__name__}"
    return results


def sweep_organization(organization_id):
    """Cheap self-healing hook for API calls: at most once per SWEEP_EVERY per organization."""
    key = f"disbursements:sweep:{organization_id}"
    try:
        if not cache.add(key, 1, SWEEP_EVERY()):
            return
    except Exception:
        pass
    try:
        reconcile_due(organization_id=organization_id, limit=20)
    except Exception:
        logger.warning("Payout sweep failed for organization %s.", organization_id)


# =========================================================
# DISPATCH (Celery if reachable, otherwise inline)
# =========================================================

def broker_available():
    """True when the Celery broker (Redis) answers within BROKER_TIMEOUT seconds."""
    try:
        from config.celery import app as celery_app

        with celery_app.connection_for_write() as conn:
            conn.ensure_connection(max_retries=1, interval_start=0, interval_step=0, timeout=BROKER_TIMEOUT())
        return True
    except Exception:
        return False


def _queue(attempt_id):
    from .tasks import submit_disbursement

    submit_disbursement.apply_async(args=[str(attempt_id)], retry=False)


def dispatch_disbursement(attempt_id, broker_ok=None):
    """
    Returns "queued" or "inline". Inline means the provider was called in this
    request (Redis down). If the worker is down while Redis is up, the sweep
    submits the payout after the grace period.
    """
    if broker_ok is None:
        broker_ok = broker_available()
    if broker_ok:
        try:
            _queue(attempt_id)
            return "queued"
        except Exception:
            logger.warning("Queueing payout %s failed; submitting directly.", attempt_id)
    process_disbursement(attempt_id)
    return "inline"
