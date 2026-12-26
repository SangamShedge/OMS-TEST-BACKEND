from common.pagination import page_or_cap
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from common.permissions import RequiredPermsMixin

from .models import (
    ProjectPayment,
    ProjectPaymentTransaction,
    ProjectPaymentDocument,
)
from app.clients.models import Client
from app.projects.models import Project
from .serializers import (
    ProjectPaymentCreateSerializer,
    ProjectPaymentListSerializer,
    ProjectPaymentDetailSerializer,
    ProjectPaymentUpdateSerializer,
    ProjectPaymentTransactionCreateSerializer,
    ProjectPaymentTransactionUpdateSerializer,
    ProjectPaymentReminderSerializer,
)
from common.services import get_user_organization
from .utils import recalculate_project_payment
from app.projects.models import Project
from common.s3_utils import upload_to_s3, delete_from_s3
from app.audit.services import log_activity

from .services import send_project_payment_reminder_emails, generate_project_invoice_pdf
from common.services import data_list  # batch 53




# =========================================================
# CREATE PROJECT PAYMENT
# =========================================================

class ProjectPaymentCreateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        project_id = request.data.get("project")

        if not project_id:
            return Response(
                {
                    "status": False,
                    "message": "project is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        project = (
            Project.objects
            .select_for_update()
            .filter(
                id=project_id,
                organization=organization,
                is_active=True,
            )
            .first()
        )

        if not project:
            return Response(
                {
                    "status": False,
                    "message": "Project not found in the selected organization.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # Do not allow the client to choose or override the organization.
        serializer_data = request.data.copy()
        serializer_data.pop("organization_id", None)
        serializer_data.pop("organization", None)

        serializer = ProjectPaymentCreateSerializer(
            data=serializer_data
        )

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer.validated_data["project"] = project

        if serializer.validated_data["payment_type"] == "INSTALLMENT":
            installment_number = serializer.validated_data.get(
                "installment_number"
            )

            if installment_number is None:
                last_installment = (
                    ProjectPayment.objects
                    .filter(
                        project=project,
                        payment_type="INSTALLMENT",
                        is_active=True,
                    )
                    .exclude(status="CANCELLED")
                    .order_by("-installment_number")
                    .first()
                )

                serializer.validated_data["installment_number"] = (
                    last_installment.installment_number + 1
                    if last_installment
                    else 1
                )

        payment = serializer.save(
            organization=organization,
            created_by=request.user,
            updated_by=request.user,
        )

        uploaded_documents = []

        files = request.FILES.getlist("documents")

        for file in files:
            file_path = upload_to_s3(
                file=file,
                folder="projects/payments/documents",
            )

            document = ProjectPaymentDocument.objects.create(
                payment=payment,
                title=file.name,
                file=file_path,
                uploaded_by=request.user,
            )

            uploaded_documents.append(
                {
                    "id": document.id,
                    "title": document.title,
                    "file": document.file.name if document.file else None,
                }
            )

        log_activity(
            request=request,
            action="CREATE",
            module="PROJECT_PAYMENT",
            object_type="ProjectPayment",
            object_id=payment.id,
            description=(
                f"Payment created for project {project.project_name}."
            ),
            new_data={
                "organization_id": organization.id,
                "project_id": project.id,
                "project_name": project.project_name,
                "payment_type": payment.payment_type,
                "installment_number": payment.installment_number,
                "title": payment.title,
                "amount": str(payment.amount),
                "paid_amount": str(payment.paid_amount),
                "outstanding_amount": str(payment.outstanding_amount),
                "due_date": (
                    str(payment.due_date) if payment.due_date else None
                ),
                "paid_date": (
                    str(payment.paid_date) if payment.paid_date else None
                ),
                "status": payment.status,
                "notes": payment.notes,
                "documents": uploaded_documents,
            },
        )

        payment = (
            ProjectPayment.objects
            .select_related("project", "organization")
            .prefetch_related("transactions", "documents")
            .get(id=payment.id)
        )

        response_data = ProjectPaymentDetailSerializer(
            payment,
            context={"request": request},
        ).data

        return Response(
            {
                "status": True,
                "message": "Project payment created successfully.",
                "data": response_data,
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# LIST PROJECT PAYMENTS
# =========================================================

class ProjectPaymentListAPIView(RequiredPermsMixin, APIView):
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        payments = (
            ProjectPayment.objects
            .filter(
                project__organization=organization,
                project__is_active=True,
                is_active=True,
            )
            .select_related("project", "organization")
            .prefetch_related("transactions", "documents")
        )

        project_id = request.data.get("project_id")
        if project_id:
            payments = payments.filter(project_id=project_id)

        payment_type = request.data.get("payment_type")
        if payment_type:
            payments = payments.filter(payment_type=payment_type)

        payment_status = request.data.get("status")
        if payment_status:
            payments = payments.filter(status=payment_status)

        installment_number = request.data.get("installment_number")
        if installment_number:
            payments = payments.filter(
                installment_number=installment_number
            )

        search = request.data.get("search")
        if search:
            search = search.strip()

            if search:
                payments = payments.filter(
                    Q(project__project_name__icontains=search)
                    | Q(title__icontains=search)
                    | Q(
                        transactions__reference_number__icontains=search
                    )
                    | Q(transactions__utr_number__icontains=search)
                    | Q(transactions__cheque_number__icontains=search)
                    | Q(
                        transactions__gateway_transaction_id__icontains=search
                    )
                ).distinct()

        payments = payments.order_by(
            "project_id",
            "payment_type",
            "installment_number",
            "-created_at",
        )

        _rows, _pagination = page_or_cap(request, payments)  # batch 52: page / safety cap
        serializer = ProjectPaymentListSerializer(
            _rows,
            many=True,
            context={"request": request},
        )

        _resp = Response(
            {
                "status": True,
                "message": "Project payments fetched successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp


# =========================================================
# PROJECT PAYMENT DETAIL
# =========================================================
class ProjectPaymentDetailAPIView(RequiredPermsMixin, APIView):
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        payment_id = request.data.get("payment_id")
        if not payment_id:
            return Response(
                {
                    "status": False,
                    "message": "payment_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        payment = (
            ProjectPayment.objects
            .filter(
                id=payment_id,
                project__organization=organization,
                project__is_active=True,
                is_active=True,
            )
            .select_related("project")
            .prefetch_related("transactions", "documents")
            .first()
        )

        if not payment:
            return Response(
                {
                    "status": False,
                    "message": "Project payment not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = ProjectPaymentDetailSerializer(payment, context={"request": request})
        return Response(
            {
                "status": True,
                "message": "Project payment details fetched successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# UPDATE PROJECT PAYMENT
# =========================================================
class ProjectPaymentUpdateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        payment_id = request.data.get("payment_id")
        if not payment_id:
            return Response(
                {
                    "status": False,
                    "message": "payment_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        payment = (
            ProjectPayment.objects
            .select_for_update()
            .filter(
                id=payment_id,
                project__organization=organization,
                project__is_active=True,
                is_active=True,
            )
            .select_related("project")
            .prefetch_related("transactions", "documents")
            .first()
        )

        if not payment:
            return Response(
                {
                    "status": False,
                    "message": "Project payment not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        old_data = {
            "project_id": payment.project.id,
            "project_name": payment.project.project_name,
            "payment_type": payment.payment_type,
            "installment_number": payment.installment_number,
            "title": payment.title,
            "amount": str(payment.amount),
            "paid_amount": str(payment.paid_amount),
            "outstanding_amount": str(payment.outstanding_amount),
            "due_date": str(payment.due_date) if payment.due_date else None,
            "paid_date": str(payment.paid_date) if payment.paid_date else None,
            "status": payment.status,
            "notes": payment.notes,
            "documents": [
                {"id": doc.id, "title": doc.title, "file": doc.file.name if doc.file else None}
                for doc in payment.documents.all()
            ],
        }

        delete_document_ids = data_list(request.data, "delete_document_ids", ints=True)

        serializer = ProjectPaymentUpdateSerializer(payment, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        validated_delete_ids = serializer.validated_data.get("delete_document_ids", [])
        payment = serializer.save(updated_by=request.user)

        deleted_documents = []
        if validated_delete_ids:
            documents = ProjectPaymentDocument.objects.filter(payment=payment, id__in=validated_delete_ids)
            for document in documents:
                doc_data = {
                    "id": document.id,
                    "title": document.title,
                    "file": document.file.name if document.file else None,
                }
                if document.file:
                    delete_from_s3(document.file)
                document.delete()
                deleted_documents.append(doc_data)

        uploaded_documents = []
        files = request.FILES.getlist("documents")
        for file in files:
            file_path = upload_to_s3(file=file, folder="projects/payments/documents")
            document = ProjectPaymentDocument.objects.create(
                payment=payment,
                title=file.name,
                file=file_path,
                uploaded_by=request.user,
            )
            uploaded_documents.append({
                "id": document.id,
                "title": document.title,
                "file": document.file.name if document.file else None,
            })

        payment = recalculate_project_payment(payment)
        payment.updated_by = request.user
        payment.save(update_fields=["updated_by", "updated_at"])
        payment.refresh_from_db()

        new_data = {
            "project_id": payment.project.id,
            "project_name": payment.project.project_name,
            "payment_type": payment.payment_type,
            "installment_number": payment.installment_number,
            "title": payment.title,
            "amount": str(payment.amount),
            "paid_amount": str(payment.paid_amount),
            "outstanding_amount": str(payment.outstanding_amount),
            "due_date": str(payment.due_date) if payment.due_date else None,
            "paid_date": str(payment.paid_date) if payment.paid_date else None,
            "status": payment.status,
            "notes": payment.notes,
        }
        if uploaded_documents:
            new_data["documents_added"] = uploaded_documents
        if deleted_documents:
            new_data["documents_removed"] = deleted_documents

        log_activity(
            request=request,
            action="UPDATE",
            module="PROJECT_PAYMENT",
            object_type="ProjectPayment",
            object_id=payment.id,
            description=f"Payment for project {payment.project.project_name} updated.",
            old_data=old_data,
            new_data=new_data,
        )

        payment = (
            ProjectPayment.objects
            .select_related("project")
            .prefetch_related("transactions", "documents")
            .get(id=payment.id)
        )
        response_data = ProjectPaymentDetailSerializer(payment, context={"request": request}).data

        return Response(
            {
                "status": True,
                "message": "Project payment updated successfully.",
                "data": response_data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# CREATE PAYMENT TRANSACTION
# =========================================================
class ProjectPaymentTransactionCreateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        payment_id = request.data.get("payment_id")
        if not payment_id:
            return Response(
                {
                    "status": False,
                    "message": "payment_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        payment = (
            ProjectPayment.objects
            .select_for_update()
            .filter(
                id=payment_id,
                project__organization=organization,
                project__is_active=True,
                is_active=True,
            )
            .select_related("project")
            .first()
        )

        if not payment:
            return Response(
                {
                    "status": False,
                    "message": "Project payment not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = ProjectPaymentTransactionCreateSerializer(data=request.data, context={"payment": payment})
        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        payment_transaction = serializer.save(payment=payment, received_by=request.user)

        payment = recalculate_project_payment(payment)
        payment.updated_by = request.user
        payment.save(update_fields=["updated_by", "updated_at"])

        log_activity(
            request=request,
            action="CREATE",
            module="PROJECT_PAYMENT_TRANSACTION",
            object_type="ProjectPaymentTransaction",
            object_id=payment_transaction.id,
            description=f"Payment transaction added for project {payment.project.project_name}.",
            new_data={
                "payment_id": payment.id,
                "transaction_id": payment_transaction.id,
                "amount": str(payment_transaction.amount),
                "payment_method": payment_transaction.payment_method,
                "transaction_date": str(payment_transaction.transaction_date),
                "reference_number": payment_transaction.reference_number,
                "utr_number": payment_transaction.utr_number,
                "bank_name": payment_transaction.bank_name,
                "cheque_number": payment_transaction.cheque_number,
                "cheque_date": str(payment_transaction.cheque_date) if payment_transaction.cheque_date else None,
                "gateway_transaction_id": payment_transaction.gateway_transaction_id,
                "gateway_order_id": payment_transaction.gateway_order_id,
                "status": payment_transaction.status,
                "payment_paid_amount": str(payment.paid_amount),
                "payment_outstanding_amount": str(payment.outstanding_amount),
                "payment_status": payment.status,
                "payment_paid_date": str(payment.paid_date) if payment.paid_date else None,
            },
        )

        payment = (
            ProjectPayment.objects
            .select_related("project")
            .prefetch_related("transactions", "documents")
            .get(id=payment.id)
        )
        response_data = ProjectPaymentDetailSerializer(payment, context={"request": request}).data

        return Response(
            {
                "status": True,
                "message": "Payment transaction added successfully.",
                "data": response_data,
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# UPDATE PAYMENT TRANSACTION
# =========================================================
class ProjectPaymentTransactionUpdateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        transaction_id = request.data.get("transaction_id")
        if not transaction_id:
            return Response(
                {
                    "status": False,
                    "message": "transaction_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        payment_transaction = (
            ProjectPaymentTransaction.objects
            .select_for_update()
            .select_related("payment", "payment__project")
            .filter(
                id=transaction_id,
                payment__project__organization=organization,
                payment__project__is_active=True,
                payment__is_active=True,
            )
            .first()
        )

        if not payment_transaction:
            return Response(
                {
                    "status": False,
                    "message": "Payment transaction not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        payment = (
            ProjectPayment.objects
            .select_for_update()
            .select_related("project")
            .get(id=payment_transaction.payment_id)
        )

        old_data = {
            "transaction_id": payment_transaction.id,
            "payment_id": payment.id,
            "amount": str(payment_transaction.amount),
            "payment_method": payment_transaction.payment_method,
            "transaction_date": str(payment_transaction.transaction_date),
            "reference_number": payment_transaction.reference_number,
            "utr_number": payment_transaction.utr_number,
            "bank_name": payment_transaction.bank_name,
            "cheque_number": payment_transaction.cheque_number,
            "cheque_date": str(payment_transaction.cheque_date) if payment_transaction.cheque_date else None,
            "gateway_transaction_id": payment_transaction.gateway_transaction_id,
            "gateway_order_id": payment_transaction.gateway_order_id,
            "status": payment_transaction.status,
            "notes": payment_transaction.notes,
        }

        serializer = ProjectPaymentTransactionUpdateSerializer(payment_transaction, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        payment_transaction = serializer.save()
        payment = recalculate_project_payment(payment)
        payment.updated_by = request.user
        payment.save(update_fields=["updated_by", "updated_at"])

        new_data = {
            "transaction_id": payment_transaction.id,
            "payment_id": payment.id,
            "amount": str(payment_transaction.amount),
            "payment_method": payment_transaction.payment_method,
            "transaction_date": str(payment_transaction.transaction_date),
            "reference_number": payment_transaction.reference_number,
            "utr_number": payment_transaction.utr_number,
            "bank_name": payment_transaction.bank_name,
            "cheque_number": payment_transaction.cheque_number,
            "cheque_date": str(payment_transaction.cheque_date) if payment_transaction.cheque_date else None,
            "gateway_transaction_id": payment_transaction.gateway_transaction_id,
            "gateway_order_id": payment_transaction.gateway_order_id,
            "status": payment_transaction.status,
            "notes": payment_transaction.notes,
            "payment_paid_amount": str(payment.paid_amount),
            "payment_outstanding_amount": str(payment.outstanding_amount),
            "payment_status": payment.status,
            "payment_paid_date": str(payment.paid_date) if payment.paid_date else None,
        }

        log_activity(
            request=request,
            action="UPDATE",
            module="PROJECT_PAYMENT_TRANSACTION",
            object_type="ProjectPaymentTransaction",
            object_id=payment_transaction.id,
            description=f"Payment transaction updated for project {payment.project.project_name}.",
            old_data=old_data,
            new_data=new_data,
        )

        payment = (
            ProjectPayment.objects
            .select_related("project")
            .prefetch_related("transactions", "documents")
            .get(id=payment.id)
        )
        response_data = ProjectPaymentDetailSerializer(payment, context={"request": request}).data

        return Response(
            {
                "status": True,
                "message": "Payment transaction updated successfully.",
                "data": response_data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# CANCEL PROJECT PAYMENT
# =========================================================
class ProjectPaymentDeactivateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        payment_id = request.data.get("payment_id")
        if not payment_id:
            return Response(
                {
                    "status": False,
                    "message": "payment_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        payment = (
            ProjectPayment.objects
            .select_for_update()
            .filter(
                id=payment_id,
                project__organization=organization,
                project__is_active=True,
                is_active=True,
            )
            .select_related("project")
            .first()
        )

        if not payment:
            return Response(
                {
                    "status": False,
                    "message": "Project payment not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        if payment.status == "CANCELLED":
            return Response(
                {
                    "status": False,
                    "message": "Payment is already cancelled.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        payment = recalculate_project_payment(payment)

        if payment.paid_amount > Decimal("0"):
            return Response(
                {
                    "status": False,
                    "message": "A payment with received amount cannot be cancelled.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_data = {
            "project_id": payment.project.id,
            "project_name": payment.project.project_name,
            "payment_type": payment.payment_type,
            "installment_number": payment.installment_number,
            "amount": str(payment.amount),
            "paid_amount": str(payment.paid_amount),
            "outstanding_amount": str(payment.outstanding_amount),
            "paid_date": str(payment.paid_date) if payment.paid_date else None,
            "status": payment.status,
            "is_active": payment.is_active,
        }

        payment.is_active = False
        payment.status = "CANCELLED"
        payment.updated_by = request.user
        payment.save(update_fields=["is_active", "status", "updated_by", "updated_at"])

        log_activity(
            request=request,
            action="DELETE",
            module="PROJECT_PAYMENT",
            object_type="ProjectPayment",
            object_id=payment.id,
            description=f"Payment cancelled for project {payment.project.project_name}.",
            old_data=old_data,
            new_data={"status": "CANCELLED", "is_active": False},
        )

        return Response(
            {
                "status": True,
                "message": "Project payment cancelled successfully.",
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# PROJECT PAYMENTS WITH TRANSACTIONS
# =========================================================
class ProjectPaymentsByProjectAPIView(RequiredPermsMixin, APIView):
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        project_id = request.data.get("project_id")
        if not project_id:
            return Response(
                {
                    "status": False,
                    "message": "project_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        project = (
            Project.objects
            .filter(
                id=project_id,
                organization=organization,
                is_active=True,
            )
            .first()
        )

        if not project:
            return Response(
                {
                    "status": False,
                    "message": "Project not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        payments = (
            ProjectPayment.objects
            .filter(
                project=project,
                is_active=True,
            )
            .select_related("project")
            .prefetch_related(
                "transactions",
                "documents",
            )
            .order_by(
                "payment_type",
                "installment_number",
                "-created_at",
            )
        )

        serializer = ProjectPaymentDetailSerializer(
            payments,
            many=True,
            context={
                "request": request,
            },
        )

        return Response(
            {
                "status": True,
                "message": (
                    "Project payments and transactions "
                    "fetched successfully."
                ),
                "data": {
                    "project": {
                        "id": project.id,
                        "project_name": project.project_name,
                        "total_cost": str(project.total_cost),
                    },
                    "payments": serializer.data,
                },
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# SEND PROJECT PAYMENT REMINDER EMAIL
# =========================================================

class ProjectPaymentReminderAPIView(RequiredPermsMixin, APIView):
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        serializer = ProjectPaymentReminderSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"status": False, "message": "Validation failed.", "errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        data = serializer.validated_data
        project_ids = data["project_ids"]
        include_transaction_history = data.get("include_transaction_history", False)

        projects = (
            Project.objects
            .filter(
                id__in=project_ids,
                organization=organization,
                is_active=True,
            )
            .select_related("client", "organization")
            .order_by("-created_at")
        )

        accessible_ids = set(projects.values_list("id", flat=True))
        unauthorized = set(project_ids) - accessible_ids
        if unauthorized:
            return Response(
                {
                    "status": False,
                    "message": "You do not have access to one or more selected projects.",
                    "errors": {
                        "project_ids": [f"Project ID {pid} is not accessible." for pid in sorted(unauthorized)]
                    },
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        if not projects.exists():
            return Response(
                {"status": False, "message": "No accessible active projects were found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            result = send_project_payment_reminder_emails(
                projects=projects,
                include_transaction_history=include_transaction_history,
            )
        except Exception as exc:
            return Response(
                {"status": False, "message": "Failed to process payment reminder emails.", "error": str(exc)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        try:                                                    # batch 64: reminder log
            from .plans import log_manual
            log_manual(list(projects.select_related("client", "organization")), result, request.user)
        except Exception:
            pass

        if result["total_emails_sent"] == 0 and result["total_clients"] > 0:
            # Nothing to send because of the data (no email, no payment rows)
            # -> 400; the mail server failed for at least one client -> 502.
            send_errors = any(
                f.get("failure_type") == "SEND_ERROR" for f in result["failed_clients"]
            )
            return Response(
                {
                    "status": False,
                    "message": (
                        "Payment reminder emails could not be sent."
                        if send_errors
                        else "No payment reminder emails were sent: check the reasons below."
                    ),
                    "data": {
                        "total_clients": result["total_clients"],
                        "total_emails_sent": 0,
                        "successful_clients": [],
                        "failed_clients": result["failed_clients"],
                    },
                },
                status=status.HTTP_502_BAD_GATEWAY if send_errors else status.HTTP_400_BAD_REQUEST,
            )

        message = (
            "Payment reminder emails processed with some failures."
            if result["failed_clients"]
            else "Payment reminder emails sent successfully."
        )

        return Response(
            {
                "status": True,
                "message": message,
                "data": {
                    "total_clients": result["total_clients"],
                    "total_emails_sent": result["total_emails_sent"],
                    "total_projects": result["total_projects"],
                    "include_transaction_history": result["include_transaction_history"],
                    "summary": {
                        "total_amount": str(result["total_amount"]),
                        "total_paid": str(result["total_paid"]),
                        "total_outstanding": str(result["total_outstanding"]),
                        "total_overdue": str(result["total_overdue"]),
                    },
                    "successful_clients": [
                        {
                            "organization_id": item.get("organization_id"),
                            "organization_name": item.get("organization_name"),
                            "client_id": item["client_id"],
                            "client_name": item["client_name"],
                            "email": item["email"],
                            "project_ids": item["project_ids"],
                            "total_projects": item["total_projects"],
                            "total_amount": str(item["total_amount"]),
                            "total_paid": str(item["total_paid"]),
                            "total_outstanding": str(item["total_outstanding"]),
                            "total_overdue": str(item["total_overdue"]),
                        }
                        for item in result["successful_clients"]
                    ],
                    "failed_clients": result["failed_clients"],
                },
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# GENERATE PROJECT INVOICE PDF
# =========================================================
class ProjectInvoicePDFAPIView(RequiredPermsMixin, APIView):
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        project_id = request.data.get("project_id")

        if project_id is None:
            return Response(
                {"status": False, "message": "The 'project_id' field is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            project_id = int(project_id)
        except (ValueError, TypeError):
            return Response(
                {"status": False, "message": "project_id must be a valid integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        project = (
            Project.objects
            .filter(
                id=project_id,
                organization=organization,
                is_active=True,
            )
            .select_related("client", "organization")
            .first()
        )

        if not project:
            return Response(
                {
                    "status": False,
                    "message": "Project not found or you do not have permission to access it.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            pdf_file, invoice_number = generate_project_invoice_pdf(project)
        except Exception as error:
            return Response(
                {
                    "status": False,
                    "message": "An error occurred while generating the invoice PDF.",
                    "error": str(error),
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        response = HttpResponse(pdf_file, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{invoice_number}.pdf"'
        return response



# =========================================================
# BATCH 64: PAYMENT PLAN / RECEIVE PAYMENT / AUTOMATIC REMINDERS
# =========================================================
def _b64_ok(message, data=None, http=status.HTTP_200_OK):
    return Response({"status": True, "message": message, "data": data}, status=http)


def _b64_fail(message, errors=None, http=status.HTTP_400_BAD_REQUEST, data=None):
    body = {"status": False, "message": message, "data": data}
    if errors:
        body["errors"] = errors
    return Response(body, status=http)


def _b64_yes(v):
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _b64_project(request, organization, lock=False):
    pid = request.data.get("project") or request.data.get("project_id")
    if not pid:
        return None, _b64_fail("project is required.", {"project": ["Required."]})
    qs = Project.objects.filter(id=pid, organization=organization, is_active=True).select_related("client")
    p = (qs.select_for_update() if lock else qs).first()
    if p is None:
        return None, _b64_fail("Project not found.", http=status.HTTP_404_NOT_FOUND)
    return p, None


class ProjectPaymentPlanAPIView(RequiredPermsMixin, APIView):
    """Advance + every installment at once. Their sum = project total cost (rounding on the last one).
    Re-plan: rows with money received stay, rows with nothing received are cancelled and replaced.
    preview=true changes nothing."""
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .plans import PlanError, apply_plan, build_plan, public_plan, row
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response
        preview = _b64_yes(request.data.get("preview"))
        with transaction.atomic():
            project, err = _b64_project(request, organization, lock=not preview)
            if err:
                return err
            try:
                plan = build_plan(project, request.data)
            except PlanError as exc:
                return _b64_fail(exc.message, exc.errors)
            if preview:
                return _b64_ok("Preview of the payment plan. Nothing saved yet.", {**public_plan(plan), "preview": True})
            made = apply_plan(project, plan, request.user)
            log_activity(request=request, action="UPDATE", module="PROJECT_PAYMENT", object_type="Project",
                         object_id=project.id,
                         description=(f"Payment plan set for project {project.project_name}: {len(made)} new, "
                                      f"{len(plan['_cancel'])} cancelled, {len(plan['kept'])} kept."),
                         new_data=public_plan(plan))
        return _b64_ok("Payment plan saved.", {**public_plan(plan), "preview": False,
                                               "created": [row(p) for p in made]})


class ProjectReceivePaymentAPIView(RequiredPermsMixin, APIView):
    """Any amount, applied oldest first (advance, then by due date). Same method fields as transaction/create/.
    More than the project's outstanding is refused. preview=true shows the split only."""
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .plans import PlanError, allocation, money, new_receipt, project_outstanding, title_of
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response
        preview = _b64_yes(request.data.get("preview"))
        try:
            amount = money(request.data.get("amount"), "amount")
        except PlanError as exc:
            return _b64_fail(exc.message, exc.errors)
        if amount <= Decimal("0"):
            return _b64_fail("Amount must be more than 0.", {"amount": ["More than 0."]})
        base = {k: request.data.get(k) for k in (
            "payment_method", "transaction_date", "reference_number", "utr_number", "bank_name", "cheque_number",
            "cheque_date", "gateway_transaction_id", "gateway_order_id", "notes") if request.data.get(k) not in (None, "")}
        with transaction.atomic():
            project, err = _b64_project(request, organization, lock=not preview)
            if err:
                return err
            try:
                parts, total_out = allocation(project, amount, lock=not preview)
            except PlanError as exc:
                return _b64_fail(exc.message, exc.errors)
            split = [{"payment_id": p.id, "title": title_of(p), "due_date": str(p.due_date) if p.due_date else None,
                      "outstanding_before": str(out), "amount_applied": str(part)} for p, part, out in parts]
            if preview:
                return _b64_ok("Preview: how this amount will be applied. Nothing saved yet.", {
                    "amount": str(amount), "project_outstanding": str(total_out),
                    "outstanding_after": str(total_out - amount), "split": split, "preview": True})
            receipt = new_receipt()
            for (p, part, _out), info in zip(parts, split):
                ser = ProjectPaymentTransactionCreateSerializer(data={**base, "amount": str(part)},
                                                                context={"payment": p})
                if not ser.is_valid():
                    transaction.set_rollback(True)
                    return _b64_fail("Validation failed.", ser.errors)
                ser.save(payment=p, received_by=request.user, receipt_group=receipt)
                p = recalculate_project_payment(p)
                p.updated_by = request.user
                p.save(update_fields=["updated_by", "updated_at"])
                info.update({"status_after": p.status, "outstanding_after": str(p.outstanding_amount)})
            left = project_outstanding(project)
            log_activity(request=request, action="CREATE", module="PROJECT_PAYMENT", object_type="Project",
                         object_id=project.id,
                         description=f"Payment {amount} received for project {project.project_name} ({receipt}).",
                         new_data={"receipt": receipt, "amount": str(amount), "split": split})
        return _b64_ok(f"Payment of {amount} recorded across {len(split)} installment(s).", {
            "receipt": receipt, "amount": str(amount), "split": split,
            "project_outstanding": str(left), "preview": False})


class PaymentReminderSettingsAPIView(RequiredPermsMixin, APIView):
    """Get (no fields) or change the company's automatic client payment reminder settings."""
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]
    FIELDS = ("auto_reminders", "days_before", "on_due_date", "overdue_every_days", "include_transaction_history")

    def post(self, request):
        from .plans import reminder_settings
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response
        st = reminder_settings(organization)
        changed = []
        for f in self.FIELDS:
            if f not in request.data:
                continue
            v = request.data.get(f)
            if f in ("days_before", "overdue_every_days"):
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    return _b64_fail(f"{f} must be a whole number.", {f: ["Whole number."]})
                if v < 0 or v > 60:
                    return _b64_fail(f"{f} must be between 0 and 60.", {f: ["0 to 60."]})
            else:
                v = _b64_yes(v)
            setattr(st, f, v)
            changed.append(f)
        if changed:
            st.updated_by = request.user
            st.save()
            log_activity(request=request, action="UPDATE", module="PROJECT_PAYMENT",
                         object_type="PaymentReminderSettings", object_id=st.id,
                         description="Payment reminder settings changed: " + ", ".join(changed) + ".")
        data = {f: getattr(st, f) for f in self.FIELDS}
        data["how_it_works"] = (
            "Once a day an email goes to the client of each project with money due: "
            f"{st.days_before} day(s) before a due date" if st.days_before else "Once a day an email goes to the client: ")
        data["how_it_works"] += (", on the due date" if st.on_due_date else "") + (
            f", and every {st.overdue_every_days} day(s) while overdue." if st.overdue_every_days else ".")
        data["how_it_works"] += " In-house (Self client) projects, projects switched off and clients without email are skipped."
        return _b64_ok("Settings saved." if changed else "Payment reminder settings.", data)


class ProjectPaymentRemindersSwitchAPIView(RequiredPermsMixin, APIView):
    """{project, enabled} turns automatic reminders off / on for one project. Without enabled: shows it."""
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response
        project, err = _b64_project(request, organization)
        if err:
            return err
        if "enabled" in request.data:
            project.payment_reminders = _b64_yes(request.data.get("enabled"))
            project.save(update_fields=["payment_reminders", "updated_at"])
            log_activity(request=request, action="UPDATE", module="PROJECT_PAYMENT", object_type="Project",
                         object_id=project.id,
                         description=(f"Automatic payment reminders turned {'on' if project.payment_reminders else 'off'}"
                                      f" for project {project.project_name}."))
        is_self = bool(project.client_id and getattr(project.client, "is_self", False))
        return _b64_ok("Saved." if "enabled" in request.data else "Reminder switch.", {
            "project_id": project.id, "enabled": project.payment_reminders, "is_self_client": is_self,
            "note": "In-house project: reminders are never sent." if is_self else None})


class PaymentReminderLogAPIView(RequiredPermsMixin, APIView):
    """Reminders sent / failed / skipped, newest first. Filters: project, status, trigger."""
    required_perms = ("payment.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .models import PaymentReminderLog
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response
        qs = PaymentReminderLog.objects.filter(organization=organization).select_related("project", "payment")
        if request.data.get("project"):
            qs = qs.filter(project_id=request.data.get("project"))
        for f in ("status", "trigger"):
            if request.data.get(f):
                qs = qs.filter(**{f: str(request.data.get(f)).upper()})
        rows, meta = page_or_cap(request, qs)
        out = [{"id": r.id, "project_id": r.project_id, "project_name": r.project.project_name,
                "payment_id": r.payment_id, "payment_title": (r.payment.title or None) if r.payment_id else None,
                "trigger": r.trigger, "run_date": str(r.run_date), "email": r.email, "status": r.status,
                "reason": r.reason, "created_at": r.created_at} for r in rows]
        resp = _b64_ok("Payment reminder log.", out)
        if meta:
            resp.data["pagination"] = meta
        return resp
