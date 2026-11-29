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
    }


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
        attempt, created = reserve(request, organization, serializer.validated_data, key)
        if created:
            transaction.on_commit(lambda: enqueue(attempt.pk))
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
        results = []
        for item in serializer.validated_data["items"]:
            try:
                attempt, created = reserve(request, organization, item, item["idempotency_key"])
            except APIException as exc:
                results.append({"source_id": item["source_id"], "status_code": exc.status_code, "error": exc.detail})
                continue
            if created:
                transaction.on_commit(lambda attempt_id=attempt.pk: enqueue(attempt_id))
            results.append(serialize_attempt(attempt))
        return success("Bulk payout request handled.", {"items": results}, 202)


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
        return success("Payout status.", serialize_attempt(attempt))


class DisbursementWebhookAPIView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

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
