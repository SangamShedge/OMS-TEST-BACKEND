import logging
import re
from decimal import InvalidOperation

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from app.accounts.models import Organization
from app.audit.services import log_activity
from app.communications.notification_service import notify
from app.expenses.models import EmployeeReimbursement, Expense, RecurringExpenseEntry
from app.payroll.models import PayrollRecord
from app.payroll.services.payments import record_payment
from common.permissions import get_user_employee, has_perm

from .models import DisbursementAttempt, DisbursementTransaction, OrganizationPaymentConfiguration
from .providers import decrypt, encrypt, get_provider
from .providers.base import ProviderError

logger = logging.getLogger(__name__)
S = DisbursementAttempt.Status
# AWAITING_APPROVAL holds the amount too (batch 28), so nobody can pay it twice meanwhile.
OPEN = (S.RESERVED, S.PENDING, S.UNKNOWN, S.REVIEW_REQUIRED, S.AWAITING_APPROVAL)
SOURCE_PERMISSIONS = {
    "SALARY": "payroll.finalize",
    "EXPENSE": "expense.manage",
    "REIMBURSEMENT": "reimbursement.pay",
    "RECURRING_EXPENSE": "expense.manage",
    "SETTLEMENT": "fnf.approve",            # batch 33
    "LOAN": "loan.manage",                  # batch 39
}
SOURCE_LABELS = {"SALARY": "Salary", "REIMBURSEMENT": "Reimbursements", "EXPENSE": "Vendor expenses",
                 "RECURRING_EXPENSE": "Recurring expenses", "SETTLEMENT": "Full & final settlement",
                 "LOAN": "Loans and salary advances"}
FLAG_FIELDS = {"SALARY": "salary", "REIMBURSEMENT": "reimbursement", "EXPENSE": "expense",
               "RECURRING_EXPENSE": "recurring_expense", "SETTLEMENT": "settlement", "LOAN": "loan"}
LEGACY_SOURCES = ("SALARY", "REIMBURSEMENT", "EXPENSE", "RECURRING_EXPENSE")


# =========================================================
# DIRECT PAY SETTINGS (batch 33)
# =========================================================

def active_configuration(organization):
    return OrganizationPaymentConfiguration.objects.filter(organization=organization, is_active=True).first()


def direct_pay_flags(organization):
    """{source_type: bool}. No settings row yet: on for the four existing types only when the
    organization already had an active provider (it was paying directly before batch 33)."""
    from .models import DirectPaySettings
    row = DirectPaySettings.objects.filter(organization=organization).first()
    if row is not None:
        return {k: bool(getattr(row, f)) for k, f in FLAG_FIELDS.items()}
    legacy = active_configuration(organization) is not None
    return {k: (legacy and k in LEGACY_SOURCES) for k in FLAG_FIELDS}


def ensure_direct_pay_settings(organization):
    """Store the current flags as a row (keeps legacy organizations on, new ones off)."""
    from .models import DirectPaySettings
    row = DirectPaySettings.objects.filter(organization=organization).first()
    if row is None:
        flags = direct_pay_flags(organization)
        row = DirectPaySettings.objects.create(organization=organization,
                                               **{FLAG_FIELDS[k]: v for k, v in flags.items()})
    return row


class DirectPayDisabled(APIException):
    status_code = 400
    default_detail = "Direct pay is not enabled for this payment type."


def require_direct_pay(organization, kind):
    if not direct_pay_flags(organization).get(kind):
        raise DirectPayDisabled(f"Direct pay is not enabled for {SOURCE_LABELS[kind].lower()}. "
                                f"Use manual pay, or turn it on in payment settings.")


class PayoutConflict(APIException):
    status_code = 409
    default_detail = "This record has a direct payout that protects its payment details."


def lock_organization(organization_id):
    Organization.objects.select_for_update().get(pk=organization_id)


def attempts_for(organization_id, source_type, source_id):
    return DisbursementAttempt.objects.filter(
        organization_id=organization_id, source_type=source_type, source_id=source_id,
        configuration__sandbox=False,
    )


def protect_payment(organization_id, source_type, source_id):
    if attempts_for(organization_id, source_type, source_id).filter(status__in=(*OPEN, S.SUCCEEDED)).exists():
        raise PayoutConflict()


def get_source(organization_id, kind, source_id):
    if kind == "SALARY":
        source = PayrollRecord.objects.filter(pk=source_id, organization_id=organization_id).select_related(
            "employee", "payroll_run",
        ).first()
    elif kind == "RECURRING_EXPENSE":
        source = RecurringExpenseEntry.objects.filter(
            pk=source_id, recurring_expense__organization_id=organization_id,
        ).select_related("recurring_expense__vendor").first()
    elif kind == "EXPENSE":
        source = Expense.objects.filter(pk=source_id, organization_id=organization_id).select_related("vendor").first()
    elif kind == "SETTLEMENT":
        from app.exits.models import FnFSettlement
        source = FnFSettlement.objects.filter(pk=source_id, organization_id=organization_id).select_related(
            "employee", "exit").first()
    elif kind == "LOAN":
        from app.loans.models import EmployeeLoan
        source = EmployeeLoan.objects.filter(pk=source_id, organization_id=organization_id).select_related(
            "employee").first()
    else:
        source = EmployeeReimbursement.objects.filter(pk=source_id, organization_id=organization_id).select_related(
            "employee",
        ).first()
    if source is None:
        raise NotFound("Payout source not found.")
    return source


def get_payable_and_beneficiary(request, organization, kind, source, mode):
    employee = kind in {"SALARY", "REIMBURSEMENT", "SETTLEMENT", "LOAN"}
    if kind == "LOAN":
        own_employee = get_user_employee(request.user, organization)
        if own_employee and own_employee.id == source.employee_id:
            raise PermissionDenied("You cannot pay out your own loan / advance.")
        if source.status != "APPROVED":
            raise ValidationError("An approved loan / advance that is not paid out yet is required.")
        payable = source.amount
        payee = source.employee
        upi = payee.upi_id
    elif kind == "SETTLEMENT":
        own_employee = get_user_employee(request.user, organization)
        if own_employee and own_employee.id == source.employee_id:
            raise PermissionDenied("You cannot pay your own settlement.")
        if source.status != "APPROVED":
            raise ValidationError("An approved, unpaid full & final settlement is required.")
        if source.net_payable <= 0:
            raise ValidationError("Nothing is payable to the employee in this settlement (net is zero or a recovery).")
        payable = source.net_payable
        payee = source.employee
        upi = payee.upi_id
    elif kind == "SALARY":
        if source.payroll_run.status != "FINALIZED" or source.generation_status != "GENERATED":
            raise ValidationError("A generated record in a finalized payroll run is required.")
        payable = source.net - (source.payments.aggregate(total=Sum("amount"))["total"] or 0)
        payee = source.employee
        upi = payee.upi_id
    elif kind == "REIMBURSEMENT":
        own_employee = get_user_employee(request.user, organization)
        if own_employee and own_employee.id == source.employee_id:
            raise PermissionDenied("You cannot pay your own reimbursement.")
        if source.status != "APPROVED" or not source.is_active:
            raise ValidationError("An active approved reimbursement is required.")
        payable = source.amount
        payee = source.employee
        upi = (source.payee_upi_id or "").strip() or payee.upi_id
    else:
        parent = source.recurring_expense if kind == "RECURRING_EXPENSE" else source
        if not source.is_active or not parent.is_active or source.payment_status != "unpaid":
            raise ValidationError("An active unpaid expense is required.")
        if source.amount is None:                                   # batch 62: auto entry still waiting for the bill
            raise ValidationError({"amount": "Enter the bill amount for this entry first."})
        payable = source.amount
        payee = parent.vendor
        if payee is None:
            raise ValidationError({"beneficiary": "No payout beneficiary is saved. Link a vendor with payout details or record an external payment using Manual Pay."})
        if not payee.is_active or payee.organization_id != organization.id:
            raise ValidationError({"beneficiary": "The linked vendor must be active and belong to this organization."})
        upi = payee.upi_id

    if employee:
        name = f"{payee.first_name} {payee.last_name}".strip()
    else:
        name = (payee.bank_account_holder_name if mode == "BANK_TRANSFER" else "") or payee.vendor_name
    upi = (upi or "").strip()
    account = (payee.bank_account_number or "").strip()
    ifsc = (payee.bank_ifsc or "").strip().upper()
    if mode == "UPI" and not re.fullmatch(r"[A-Za-z0-9._-]+@[A-Za-z0-9]+", upi):
        raise ValidationError({"beneficiary": "A valid saved UPI ID is required for this beneficiary."})
    if mode == "BANK_TRANSFER" and (
        not account or not ifsc or (not employee and not payee.bank_account_holder_name)
    ):
        raise ValidationError("Complete saved bank details are required.")
    return payable, {"name": name, "account": account, "ifsc": ifsc, "upi_id": upi, "employee": employee}


@transaction.atomic
def reserve(request, organization, data, key, hold=False):
    lock_organization(organization.id)
    kind = data["source_type"]
    if not has_perm(request, organization, SOURCE_PERMISSIONS[kind]):
        raise PermissionDenied("You do not have permission to pay this source.")
    previous = DisbursementAttempt.objects.filter(organization=organization, idempotency_key=key).first()
    if previous is None:
        require_direct_pay(organization, kind)      # batch 33: identical retries still answer
    if previous:
        if (previous.source_type, previous.source_id, previous.payment_mode, previous.requested_amount) != (
            kind, data["source_id"], data["payment_mode"], data.get("amount"),
        ):
            raise PayoutConflict("This idempotency key was used with different payment details.")
        return previous, False
    configuration = OrganizationPaymentConfiguration.objects.filter(
        organization=organization, is_active=True,
    ).first()
    if not configuration:
        raise ValidationError("Select an active payout provider first.")
    if not configuration.sandbox and not settings.DISBURSEMENTS_LIVE_ENABLED:
        raise PermissionDenied("Live payouts are disabled.")
    source = get_source(organization.id, kind, data["source_id"])
    payable, beneficiary = get_payable_and_beneficiary(request, organization, kind, source, data["payment_mode"])
    pending = DisbursementAttempt.objects.filter(
        organization=organization, source_type=kind, source_id=source.pk,
        configuration__sandbox=configuration.sandbox, status__in=OPEN,
    ).aggregate(total=Sum("amount"))["total"] or 0
    if pending and kind != "SALARY":
        raise PayoutConflict()
    requested = data.get("amount")
    amount = payable - pending if requested is None else requested
    if amount < 1 or amount > payable - pending or (kind != "SALARY" and amount != payable):
        raise ValidationError("Amount must be at least INR 1 and within the available payable balance. Expenses and reimbursements require full payment.")
    try:
        encrypted_beneficiary = encrypt(beneficiary)
    except ValueError as exc:
        raise ValidationError("Payout encryption is unavailable.") from exc
    attempt = DisbursementAttempt.objects.create(
        organization=organization, configuration=configuration, requested_by=request.user,
        source_type=kind, source_id=source.pk, amount=amount, requested_amount=requested,
        payment_mode=data["payment_mode"], idempotency_key=key, encrypted_beneficiary=encrypted_beneficiary,
        status=S.AWAITING_APPROVAL if hold else S.RESERVED,
    )
    log_activity(request=request, module="DISBURSEMENTS", action="CREATE",
                 object_type="DisbursementAttempt", object_id=attempt.pk, description="Payout reserved.")
    return attempt, True


def enqueue(attempt_id):
    """Queue on Celery when Redis answers, otherwise submit directly (dispatcher)."""
    from .dispatcher import dispatch_disbursement

    try:
        return dispatch_disbursement(attempt_id)
    except Exception:
        # The payout stays RESERVED; the sweep (API calls / Beat / command) submits it.
        logger.warning("Payout %s awaits the reconciliation sweep.", attempt_id)
        return "deferred"


def apply_provider_response(attempt, provider, payload):
    if not payload:
        return
    try:
        reference, provider_id, provider_status, outcome, utr, amount, currency = provider.normalize(payload)
    except (InvalidOperation, KeyError, TypeError, ValueError) as exc:
        raise ProviderError("Invalid provider payout response.") from exc
    if outcome not in {S.PENDING, S.SUCCEEDED, S.FAILED, "REVERSED"}:
        raise ProviderError("Invalid provider payout outcome.")
    if reference != attempt.id.hex or amount != attempt.amount or currency != "INR" or not provider_id:
        raise ProviderError("Provider payment identity, currency, or amount does not match.")

    with transaction.atomic():
        lock_organization(attempt.organization_id)
        attempt = DisbursementAttempt.objects.select_for_update().get(pk=attempt.pk)
        payment, _ = DisbursementTransaction.objects.get_or_create(
            attempt=attempt, defaults={"provider_transaction_id": provider_id, "provider_status": provider_status},
        )
        if payment.provider_transaction_id != provider_id:
            raise ProviderError("Provider payout ID does not match.")
        if attempt.status == S.REVIEW_REQUIRED:
            return
        if attempt.status == S.SUCCEEDED and outcome != "REVERSED":
            return
        if attempt.status == S.FAILED and outcome not in {S.SUCCEEDED, "REVERSED"}:
            return
        if outcome == "REVERSED" or (attempt.status == S.FAILED and outcome == "SUCCEEDED"):
            outcome = S.REVIEW_REQUIRED
        if outcome == S.SUCCEEDED:
            payment.confirmed_at = timezone.now()
            if not attempt.configuration.sandbox:
                try:
                    with transaction.atomic():
                        payment.payroll_payment = settle(attempt, utr, timezone.localdate(payment.confirmed_at))
                except (ValueError, APIException):
                    outcome = S.REVIEW_REQUIRED
        payment.provider_status = provider_status
        payment.provider_reference = utr
        payment.save()
        attempt.status = outcome
        attempt.save(update_fields=["status", "updated_at"])
        log_activity(user=attempt.requested_by, module="DISBURSEMENTS", action="UPDATE",
                     object_type="DisbursementAttempt", object_id=attempt.pk,
                     description=f"Payout status changed to {outcome}.")


def settle(attempt, reference, payment_date):
    source = get_source(attempt.organization_id, attempt.source_type, attempt.source_id)
    if attempt.source_type == "LOAN":
        from app.loans import services as loan_svc
        if source.status != "APPROVED" or source.amount != attempt.amount:
            raise ValueError("Loan changed during payout.")
        try:
            loan_svc.disburse(source, attempt.requested_by, payment_date, "DIRECT", reference)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        employee_user = source.employee.user if source.employee.user_id else None
        if employee_user:
            transaction.on_commit(lambda: notify(
                users=employee_user, event_code="LOAN_DISBURSED", title="Loan / advance paid out",
                body=f"INR {attempt.amount} was paid; recovery starts in payroll.", reference_type="loan",
                reference_id=source.pk, priority="HIGH",
            ), robust=True)
        return None
    if attempt.source_type == "SETTLEMENT":
        from app.exits import fnf as fnf_svc
        if source.status != "APPROVED" or source.net_payable != attempt.amount:
            raise ValueError("Settlement changed during payout.")
        try:
            fnf_svc.mark_paid(source, attempt.requested_by, payment_date, attempt.payment_mode, reference)
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        employee_user = source.employee.user if source.employee.user_id else None
        if employee_user:
            transaction.on_commit(lambda: notify(
                users=employee_user, event_code="FNF_PAID", title="Final settlement paid",
                body=f"INR {attempt.amount} was paid.", reference_type="exit",
                reference_id=source.exit_id, priority="HIGH",
            ), robust=True)
        return None
    if attempt.source_type == "SALARY":
        payment = record_payment(
            source, attempt.amount, payment_date, attempt.payment_mode,
            transaction_reference=reference, recorded_by=attempt.requested_by, direct_payout=True,
        )
        employee_id = source.employee.user_id
        event, title, kind = "PAYMENT_RECORDED", "Payment received", "payroll_record"
    else:
        if not source.is_active or (
            attempt.source_type == "RECURRING_EXPENSE" and not source.recurring_expense.is_active
        ):
            raise ValueError("The payout source became inactive.")
        payment = None
        source.payment_date = payment_date
        source.payment_method = attempt.payment_mode.lower()
        source.updated_by = attempt.requested_by
        employee_id = None
        if attempt.source_type == "REIMBURSEMENT":
            if source.status != "APPROVED" or source.amount != attempt.amount:
                raise ValueError("Reimbursement changed during payout.")
            source.status = "PAID"
            source.payment_reference = reference
            source.paid_by = attempt.requested_by
            employee_id = source.employee.user_id
            event, title, kind = "REIMBURSEMENT_PAID", "Reimbursement paid", "reimbursement"
        else:
            if source.payment_status != "unpaid" or source.amount != attempt.amount:
                raise ValueError("Expense changed during payout.")
            source.payment_status = "paid"
            source.reference_number = reference
        source.save()
    if employee_id:
        employee_user = source.employee.user
        transaction.on_commit(lambda: notify(
            users=employee_user, event_code=event, title=title,
            body=f"INR {attempt.amount} was paid.", reference_type=kind,
            reference_id=source.pk, priority="HIGH",
        ), robust=True)
    return payment


# =========================================================
# FINANCE REVIEW (batch 19 v2)
# =========================================================

def _undo_settlement(attempt, payment, user, reason):
    """Reverse what settle() did for a payout that finally failed / was reversed."""
    from app.payroll.services.payments import update_payment_status

    source = get_source(attempt.organization_id, attempt.source_type, attempt.source_id)
    if attempt.source_type == "LOAN":
        from app.loans import services as loan_svc
        try:
            return loan_svc.undo_disburse(source, user, reason)
        except loan_svc.LoanError as exc:
            raise ValidationError(str(exc)) from exc
    if attempt.source_type == "SETTLEMENT":
        from app.exits import fnf as fnf_svc
        return fnf_svc.unmark_paid(source, user, reason)
    if attempt.source_type == "SALARY":
        payroll_payment = payment.payroll_payment if payment else None
        if payroll_payment is None:
            return False
        record = payroll_payment.payroll_record
        payment.payroll_payment = None
        payment.save(update_fields=["payroll_payment", "updated_at"])
        payroll_payment.delete()
        record.refresh_from_db()
        update_payment_status(record)
        return True
    if attempt.source_type == "REIMBURSEMENT":
        if source.status != "PAID":
            return False
        source.status = "APPROVED"
        source.payment_date = None
        source.payment_reference = None
        source.payment_method = None
        source.paid_by = None
    else:
        if source.payment_status != "paid":
            return False
        source.payment_status = "unpaid"
        source.payment_date = None
        source.payment_method = None
        source.reference_number = None
    source.updated_by = user
    source.save()
    return True


def _is_settled(attempt, payment):
    if attempt.configuration.sandbox or payment is None or payment.confirmed_at is None:
        return False
    if attempt.source_type == "SALARY":
        return payment.payroll_payment_id is not None
    source = get_source(attempt.organization_id, attempt.source_type, attempt.source_id)
    if attempt.source_type == "REIMBURSEMENT":
        return source.status == "PAID"
    if attempt.source_type == "SETTLEMENT":
        return source.status == "PAID"
    if attempt.source_type == "LOAN":
        return source.status in ("ACTIVE", "CLOSED") and source.disbursement_mode == "DIRECT"
    return source.payment_status == "paid"


@transaction.atomic
def resolve_review(request, organization, attempt_id, outcome, reason, reference=""):
    """
    Finance decision for a REVIEW_REQUIRED payout (reversed, failed-then-
    succeeded, or unknown to the provider):
      SUCCEEDED -> money reached the payee: keep / record the ERP payment
      FAILED    -> money did not reach the payee (or came back): undo the ERP
                   payment so the record can be paid again
    """
    lock_organization(organization.id)
    attempt = (
        DisbursementAttempt.objects.select_for_update().select_related("configuration")
        .filter(organization=organization, pk=attempt_id).first()
    )
    if attempt is None:
        raise NotFound("Payout not found.")
    if not has_perm(request, organization, SOURCE_PERMISSIONS[attempt.source_type]):
        raise PermissionDenied("You do not have permission for this payment source.")
    if attempt.status != S.REVIEW_REQUIRED:
        raise ValidationError(f"Only REVIEW_REQUIRED payouts can be resolved. This payout is {attempt.status}.")
    payment = DisbursementTransaction.objects.select_for_update().filter(attempt=attempt).first()
    settled = _is_settled(attempt, payment)
    changed = "no ERP change"

    if outcome == S.SUCCEEDED:
        if not settled and not attempt.configuration.sandbox:
            reference = (reference or (payment.provider_reference if payment else "") or "").strip()
            if not reference:
                raise ValidationError({"reference": "Bank reference (UTR) is required to record this payment."})
            if payment is None:
                payment = DisbursementTransaction.objects.create(
                    attempt=attempt, provider_transaction_id=f"manual-{attempt.pk.hex}",
                    provider_status="MANUAL_REVIEW",
                )
            payment.confirmed_at = timezone.now()
            payment.provider_reference = reference
            try:
                payment.payroll_payment = settle(attempt, reference, timezone.localdate())
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
            payment.save()
            changed = "payment recorded"
    else:
        if settled:
            _undo_settlement(attempt, payment, request.user, reason)
            changed = "payment removed"

    attempt.status = outcome
    attempt.save(update_fields=["status", "updated_at"])
    log_activity(request=request, module="DISBURSEMENTS", action="UPDATE",
                 object_type="DisbursementAttempt", object_id=attempt.pk,
                 description=f"Payout review resolved as {outcome} ({changed}). Reason: {reason}",
                 new_data={"status": outcome, "reason": reason, "reference": reference, "erp": changed})
    return attempt, changed



# =========================================================
# MAKER-CHECKER (batch 28)
# =========================================================

def release_held(request, organization, attempt_id, approve):
    """
    Checker decision on a payout held for approval: approve -> RESERVED and
    submitted (Celery or inline, as usual); reject -> CANCELLED (amount free again).
    """
    attempt = DisbursementAttempt.objects.select_for_update().filter(
        pk=attempt_id, organization=organization).first()
    if attempt is None:
        raise ValidationError("Payout not found.")
    if attempt.status != S.AWAITING_APPROVAL:
        raise ValidationError(f"This payout is {attempt.status}, not waiting for approval.")
    if not has_perm(request, organization, SOURCE_PERMISSIONS[attempt.source_type]):
        raise PermissionDenied("You do not have permission to pay this source.")
    if approve:
        require_direct_pay(organization, attempt.source_type)   # batch 33: switched off meanwhile
        attempt.status = S.RESERVED
        attempt.save(update_fields=["status", "updated_at"])
        transaction.on_commit(lambda: enqueue(attempt.pk))
    else:
        attempt.status = S.CANCELLED
        attempt.save(update_fields=["status", "updated_at"])
    log_activity(request=request, module="DISBURSEMENTS", action="UPDATE", object_type="DisbursementAttempt",
                 object_id=attempt.pk, description=f"Payout {'approved' if approve else 'rejected'} by checker.")
    return attempt
