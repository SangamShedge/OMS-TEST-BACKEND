import json
from uuid import UUID

from cryptography.fernet import InvalidToken
from django.db import transaction
from django.urls import reverse
from rest_framework import status
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from app.audit.services import log_activity
from common.permissions import RequiredPermsMixin, has_perm
from common.services import get_user_organization

from .models import DisbursementAttempt, OrganizationPaymentConfiguration
from .providers import encrypt, get_provider
from .providers.base import ProviderError
from .serializers import (
    BulkDisbursementSerializer, ConfigurationSerializer, DisbursementStatusSerializer,
    InitiateDisbursementSerializer,
)
from .services import SOURCE_PERMISSIONS, apply_provider_response, enqueue, lock_organization, reserve
from . import dispatcher
from .dispatcher import reconcile_attempt, sweep_organization


def success(message, data, code=200):
    return Response({"status": True, "message": message, "data": data}, status=code)


def failure(message, code=400, errors=None):
    payload = {"status": False, "message": message}
    if errors is not None:
        payload["errors"] = errors
    return Response(payload, status=code)


def serialize_configuration(configuration):
    return {
        "provider": configuration.provider,
        "sandbox": configuration.sandbox,
        "webhook_path": reverse("disbursement-webhook") + f"?key={configuration.webhook_key}",
    }


def serialize_attempt(attempt):
    payment = getattr(attempt, "disbursementtransaction", None)
    return {
        "payout_id": str(attempt.pk),
        "source_type": attempt.source_type,
        "source_id": attempt.source_id,
        "amount": str(attempt.amount),
        "payment_mode": attempt.payment_mode,
        "provider": attempt.configuration.provider,
        "sandbox": attempt.configuration.sandbox,
        "status": attempt.status,
        "provider_reference": payment.provider_reference if payment else "",
        "created_at": attempt.created_at.isoformat() if attempt.created_at else None,
        "updated_at": attempt.updated_at.isoformat() if attempt.updated_at else None,
        "approval": _payout_approval(attempt),
    }


def _payout_approval(attempt):
    """Batch 28: maker-checker block; null for payouts that never needed it."""
    from app.approvals import engine as approvals
    from app.approvals.models import ApprovalRequest
    req = (ApprovalRequest.objects.filter(organization_id=attempt.organization_id, module="PAYOUT",
                                          object_key=str(attempt.pk)).prefetch_related("actions__by")
           .order_by("-id").first())
    return approvals.describe(req) if req else None


def _hold_for_checker(request, organization, attempt):
    from app.approvals import engine as approvals
    req, _ = approvals.maker_request(
        request, organization, "PAYOUT", attempt.pk,
        summary=f"{attempt.source_type} {attempt.source_id}: INR {attempt.amount} ({attempt.payment_mode})",
        payload={"source_type": attempt.source_type, "source_id": attempt.source_id, "amount": str(attempt.amount)},
    )
    approvals.notify_final_approvers(organization, req)
    return req


class DisbursementAPIView(RequiredPermsMixin, APIView):
    permission_classes = [IsAuthenticated]

    def handle_exception(self, exc):
        response = super().handle_exception(exc)
        if isinstance(exc, APIException):
            detail = exc.detail
            message = str(detail) if isinstance(detail, str) else "Validation failed."
            response.data = {"status": False, "message": message}
            if not isinstance(detail, str):
                response.data["errors"] = detail
        return response


class ConfigurationSaveAPIView(DisbursementAPIView):
    required_perms = ("disbursement.configure",)

    @transaction.atomic
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        serializer = ConfigurationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        credentials = dict(serializer.validated_data)
        provider = credentials.pop("provider")
        try:
            encrypted = encrypt(credentials)
        except ValueError:
            return failure("Payout encryption is unavailable.", 503)
        lock_organization(organization.id)
        OrganizationPaymentConfiguration.objects.filter(organization=organization, is_active=True).update(is_active=False)
        configuration = OrganizationPaymentConfiguration.objects.create(
            organization=organization, provider=provider, encrypted_credentials=encrypted,
            sandbox=credentials["sandbox"], is_active=True,
        )
        log_activity(request=request, module="DISBURSEMENTS", action="CREATE",
                     object_type="OrganizationPaymentConfiguration", object_id=configuration.pk,
                     description=f"Payout configuration saved for {provider}.")
        return success("Provider configuration saved.", serialize_configuration(configuration))


class ConfigurationDetailAPIView(DisbursementAPIView):
    required_perms = ("disbursement.configure",)

    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        configuration = OrganizationPaymentConfiguration.objects.filter(
            organization=organization, is_active=True,
        ).first()
        data = {"organization_id": organization.pk, "configured": configuration is not None}
        if configuration:
            data.update(serialize_configuration(configuration))
        return success("Provider configuration details.", data)


class ConfigurationTestAPIView(DisbursementAPIView):
    required_perms = ("disbursement.configure",)

    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        configuration = OrganizationPaymentConfiguration.objects.filter(organization=organization, is_active=True).first()
        if not configuration:
            return failure("Select an active payout provider first.")
        try:
            get_provider(configuration).test()
        except (ProviderError, ValueError, InvalidToken):
            return failure("Unable to verify the provider configuration.", 502)
        return success("Provider connection verified.", {"provider": configuration.provider})


class InitiateDisbursementAPIView(DisbursementAPIView):
    required_perms = ("disbursement.initiate",)

    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        serializer = InitiateDisbursementSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            key = UUID(request.headers.get("Idempotency-Key", ""))
        except ValueError as exc:
            raise ValidationError("Idempotency-Key must be a UUID.") from exc
        from app.approvals import engine as approvals
        hold = approvals.levels_for(organization, "PAYOUT") >= 2
        with transaction.atomic():
            attempt, created = reserve(request, organization, serializer.validated_data, key, hold=hold)
            if created and hold:
                _hold_for_checker(request, organization, attempt)
        if created and not hold:
            # Celery when Redis answers, otherwise submitted right here (batch 19 v2).
            enqueue(attempt.pk)
        attempt = DisbursementAttempt.objects.select_related(
            "configuration", "disbursementtransaction").get(pk=attempt.pk)
        sweep_organization(organization.id)
        if created and hold:
            return success("Payout reserved; waiting for a second person to approve it.", serialize_attempt(attempt), 202)
        return success("Payout accepted." if created else "Existing payout.", serialize_attempt(attempt), 202 if created else 200)


class BulkInitiateDisbursementAPIView(DisbursementAPIView):
    required_perms = ("disbursement.initiate",)

    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        if not has_perm(request, organization, SOURCE_PERMISSIONS["SALARY"]):
            return failure("Payroll payment permission is required.", 403)
        serializer = BulkDisbursementSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        from .dispatcher import INLINE_BULK_LIMIT, dispatch_disbursement

        from app.approvals import engine as approvals
        hold = approvals.levels_for(organization, "PAYOUT") >= 2
        broker_ok = False if hold else dispatcher.broker_available()   # checked once for the whole batch
        inline_left = INLINE_BULK_LIMIT()
        results = []
        for item in serializer.validated_data["items"]:
            try:
                with transaction.atomic():
                    attempt, created = reserve(request, organization, item, item["idempotency_key"], hold=hold)
                    if created and hold:
                        _hold_for_checker(request, organization, attempt)
            except APIException as exc:
                results.append({"source_id": item["source_id"], "status_code": exc.status_code, "error": exc.detail})
                continue
            if created and hold:
                attempt = DisbursementAttempt.objects.select_related(
                    "configuration", "disbursementtransaction").get(pk=attempt.pk)
            elif created:
                if broker_ok or inline_left > 0:
                    try:
                        if dispatch_disbursement(attempt.pk, broker_ok=broker_ok) == "inline":
                            inline_left -= 1
                    except Exception:
                        pass                     # stays RESERVED; the sweep submits it
                # Redis down and inline limit reached: stays RESERVED for the sweep.
                attempt = DisbursementAttempt.objects.select_related(
                    "configuration", "disbursementtransaction").get(pk=attempt.pk)
            results.append(serialize_attempt(attempt))
        return success("Bulk payouts reserved; waiting for a second person to approve them." if hold
                       else "Bulk payout request handled.", {"items": results}, 202)


class DisbursementStatusAPIView(DisbursementAPIView):
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        serializer = DisbursementStatusSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        attempt = DisbursementAttempt.objects.filter(
            organization=organization, pk=serializer.validated_data["payout_id"],
        ).select_related("configuration", "disbursementtransaction").first()
        if not attempt:
            return failure("Payout not found.", 404)
        if not has_perm(request, organization, SOURCE_PERMISSIONS[attempt.source_type]):
            return failure("You do not have permission for this payment source.", 403)
        # Self-healing: submit / re-check this payout if the worker or Beat is not running.
        reconcile_attempt(attempt)
        sweep_organization(organization.id)
        attempt = DisbursementAttempt.objects.select_related(
            "configuration", "disbursementtransaction").get(pk=attempt.pk)
        return success("Payout status.", serialize_attempt(attempt))


class DisbursementWebhookAPIView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = []        # provider callbacks; the signature is the protection

    def post(self, request):
        try:
            key = UUID(request.query_params.get("key", ""))
        except ValueError:
            return failure("Webhook configuration not found.", 404)
        configuration = OrganizationPaymentConfiguration.objects.filter(webhook_key=key).first()
        if not configuration:
            return failure("Webhook configuration not found.", 404)
        try:
            provider = get_provider(configuration)
        except (ValueError, InvalidToken):
            return failure("Webhook verification unavailable.", 503)
        body = request.body
        if not provider.verify(body, request.headers):
            return failure("Invalid webhook signature.", 403)
        try:
            event = provider.event(json.loads(body))
            if event is not None:
                reference, provider_id = provider.event_identity(event)
                attempt = DisbursementAttempt.objects.filter(pk=UUID(reference), configuration=configuration).first()
                if attempt:
                    # Fetch current provider state so an older callback cannot settle stale status.
                    apply_provider_response(attempt, provider, provider.fetch(attempt, provider_id))
        except ProviderError:
            return failure("Unable to reconcile provider state.", 503)
        except (ValueError, KeyError, TypeError, AttributeError):
            return failure("Invalid payout webhook data.")
        return success("Webhook received.", {})


# =========================================================
# BATCH 19 v2 — LIST + FINANCE REVIEW
# =========================================================

class DisbursementListAPIView(DisbursementAPIView):
    """Payout history. Only source types the caller may pay are listed."""

    def post(self, request):
        from datetime import datetime, time

        from django.utils import timezone
        from django.utils.dateparse import parse_date

        organization, error = get_user_organization(request)
        if error:
            return error
        allowed = [k for k, code in SOURCE_PERMISSIONS.items() if has_perm(request, organization, code)]
        if not allowed:
            return failure("You do not have permission to view payouts.", 403)
        sweep_organization(organization.id)

        data = request.data
        qs = DisbursementAttempt.objects.filter(organization=organization, source_type__in=allowed)
        source_type = (data.get("source_type") or "").upper()
        if source_type:
            if source_type not in SOURCE_PERMISSIONS:
                return failure("Invalid source_type.", errors={"source_type": list(SOURCE_PERMISSIONS)})
            qs = qs.filter(source_type=source_type)
        if data.get("source_id"):
            try:
                qs = qs.filter(source_id=int(data.get("source_id")))
            except (TypeError, ValueError):
                return failure("source_id must be a number.")
        statuses = data.get("status")
        if statuses:
            statuses = [statuses] if isinstance(statuses, str) else list(statuses)
            bad = [x for x in statuses if x not in DisbursementAttempt.Status.values]
            if bad:
                return failure("Invalid status.", errors={"status": DisbursementAttempt.Status.values})
            qs = qs.filter(status__in=statuses)
        if "sandbox" in data and data.get("sandbox") not in (None, ""):
            qs = qs.filter(configuration__sandbox=str(data.get("sandbox")).lower() in ("true", "1", "yes"))
        tz = timezone.get_current_timezone()
        for field, op in (("from_date", "gte"), ("to_date", "lt")):
            if data.get(field):
                day = parse_date(str(data.get(field)))
                if day is None:
                    return failure(f"{field} must be YYYY-MM-DD.")
                if field == "to_date":
                    from datetime import timedelta
                    day = day + timedelta(days=1)
                bound = timezone.make_aware(datetime.combine(day, time.min), tz)
                qs = qs.filter(**{f"created_at__{op}": bound})
        try:
            page = max(int(data.get("page") or 1), 1)
            size = min(max(int(data.get("page_size") or 50), 1), 200)
        except (TypeError, ValueError):
            return failure("page and page_size must be numbers.")
        total = qs.count()
        rows = qs.select_related("configuration", "disbursementtransaction", "requested_by") \
            .order_by("-created_at")[(page - 1) * size: page * size]
        items = []
        for attempt in rows:
            item = serialize_attempt(attempt)
            user = attempt.requested_by
            item["requested_by"] = {"id": user.id, "name": (f"{user.first_name} {user.last_name}".strip()
                                                             or user.username)} if user else None
            items.append(item)
        return success("Payouts.", {
            "items": items,
            "pagination": {"page": page, "page_size": size, "total": total,
                           "total_pages": (total + size - 1) // size if total else 0},
        })


class DisbursementReviewResolveAPIView(DisbursementAPIView):
    required_perms = ("disbursement.initiate",)

    def post(self, request):
        from .services import resolve_review

        organization, error = get_user_organization(request)
        if error:
            return error
        data = request.data
        try:
            attempt_id = UUID(str(data.get("payout_id") or ""))
        except ValueError:
            return failure("payout_id must be a UUID.")
        outcome = str(data.get("outcome") or "").upper()
        if outcome not in ("SUCCEEDED", "FAILED"):
            return failure("outcome must be SUCCEEDED or FAILED.")
        reason = (data.get("reason") or "").strip()
        if not reason:
            return failure("reason is required.")
        attempt, changed = resolve_review(request, organization, attempt_id, outcome, reason,
                                          (data.get("reference") or "").strip())
        attempt = DisbursementAttempt.objects.select_related(
            "configuration", "disbursementtransaction").get(pk=attempt.pk)
        return success("Payout review resolved.", {**serialize_attempt(attempt), "erp_change": changed})

