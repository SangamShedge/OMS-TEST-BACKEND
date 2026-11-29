import logging

from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import DisbursementAttempt
from .providers import decrypt, get_provider
from .providers.base import ProviderError
from .services import S, apply_provider_response


logger = logging.getLogger(__name__)


@shared_task
def submit_disbursement(attempt_id):
    with transaction.atomic():
        attempt = DisbursementAttempt.objects.select_for_update().get(pk=attempt_id)
        if attempt.status != S.RESERVED:
            return
        if not attempt.configuration.sandbox and not settings.DISBURSEMENTS_LIVE_ENABLED:
            return
        provider = get_provider(attempt.configuration)
        beneficiary = decrypt(attempt.encrypted_beneficiary)
        # Commit the uncertain state before the network call. Never reissue on timeout.
        attempt.status = S.UNKNOWN
        attempt.save(update_fields=["status", "updated_at"])
    try:
        apply_provider_response(attempt, provider, provider.submit(attempt, beneficiary))
    except (ProviderError, ValueError, KeyError, TypeError):
        logger.warning("Payout %s submission requires reconciliation.", attempt.pk)


@shared_task
def reconcile_disbursements():
    attempts = DisbursementAttempt.objects.filter(
        status__in=(S.RESERVED, S.UNKNOWN, S.PENDING),
    ).select_related("configuration", "disbursementtransaction").order_by("updated_at")[:100]
    for attempt in attempts:
        try:
            if attempt.status == S.RESERVED:
                submit_disbursement(str(attempt.pk))
            else:
                provider = get_provider(attempt.configuration)
                payment = getattr(attempt, "disbursementtransaction", None)
                payload = provider.fetch(attempt, payment.provider_transaction_id if payment else None)
                apply_provider_response(attempt, provider, payload)
        except Exception:
            logger.warning("Payout %s could not be reconciled.", attempt.pk)
        finally:
            DisbursementAttempt.objects.filter(pk=attempt.pk).update(updated_at=timezone.now())
