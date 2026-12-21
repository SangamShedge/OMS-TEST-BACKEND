from common.pagination import page_or_cap
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from app.disbursements.services import PayoutConflict, lock_organization, protect_payment
from .models import (
    Expense,
    ExpenseDocument,
    RecurringExpense,
    RecurringExpenseEntry,
    RecurringExpenseEntryDocument,
    EmployeeReimbursement,
    EmployeeReimbursementDocument,
)
from .serializers import (
    ExpenseCreateSerializer, ExpenseListSerializer, ExpenseDetailSerializer, ExpenseUpdateSerializer,
    RecurringExpenseCreateSerializer, RecurringExpenseListSerializer, RecurringExpenseDetailSerializer,
    RecurringExpenseUpdateSerializer, RecurringExpenseEntryCreateSerializer,
    RecurringExpenseEntryDetailSerializer, RecurringExpenseEntryUpdateSerializer,
    EmployeeReimbursementCreateSerializer, EmployeeReimbursementListSerializer, EmployeeReimbursementDetailSerializer,
    EmployeeReimbursementReviewSerializer, EmployeeReimbursementMarkPaidSerializer,
)
from common.services import get_user_organization, get_current_employee
from common.permissions import (
    RequiredPermsMixin, has_any_perm, get_user_employee, permission_denied, own_request_denied,
    get_approver_users,
)

REIMBURSEMENT_ADMIN_PERMS = ("reimbursement.review", "reimbursement.pay")
from common.s3_utils import upload_to_s3, delete_from_s3
from common.code_generators import (
    generate_expense_code,
    generate_reimbursement_code,
)
from app.communications.notification_service import notify
from app.audit.services import log_activity
from common.services import data_list  # batch 53


# =========================================================
# CREATE EXPENSE
# =========================================================
class ExpenseCreateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        data = request.data.copy()
        data.pop("organization_id", None)

        serializer = ExpenseCreateSerializer(data=data)

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        vendor = serializer.validated_data.get("vendor")
        project = serializer.validated_data.get("project")

        if vendor and vendor.organization_id != organization.id:
            return Response(
                {
                    "status": False,
                    "message": "Selected vendor does not belong to this organization.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if project and project.organization_id != organization.id:
            return Response(
                {
                    "status": False,
                    "message": "Selected project does not belong to this organization.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        expense = serializer.save(
            organization=organization,
            created_by=request.user,
            updated_by=request.user,
            expense_number=generate_expense_code(organization),     # batch 51: given at save time
        )

        files = request.FILES.getlist("documents")
        uploaded_documents = []

        for file in files:
            file_path = upload_to_s3(
                file=file,
                folder="expenses/documents",
            )

            document = ExpenseDocument.objects.create(
                expense=expense,
                title=file.name,
                file=file_path,
                uploaded_by=request.user,
            )

            uploaded_documents.append(
                {
                    "id": document.id,
                    "title": document.title,
                    "file": document.file.name,
                }
            )

        log_activity(
            request=request,
            action="CREATE",
            module="EXPENSE",
            object_type="Expense",
            object_id=expense.id,
            description=f"Expense {expense.expense_number} created.",
            new_data={
                "expense_number": expense.expense_number,
                "title": expense.title,
                "description": expense.description,
                "expense_type": expense.expense_type,
                "amount": expense.amount,
                "expense_date": expense.expense_date,
                "due_date": expense.due_date,
                "vendor": expense.vendor_id,
                "project": expense.project_id,
                "organization_id": organization.id,
                "payment_status": expense.payment_status,
                "payment_date": expense.payment_date,
                "payment_method": expense.payment_method,
                "reference_number": expense.reference_number,
                "notes": expense.notes,
                "documents": uploaded_documents,
            },
        )

        return Response(
            {
                "status": True,
                "message": "Expense created successfully.",
                "data": ExpenseDetailSerializer(
                    expense,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# EXPENSE LIST
# =========================================================
class ExpenseListAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        expenses = (
            Expense.objects.filter(
                organization=organization,
                is_active=True,
            )
            .select_related("vendor", "project")
            .prefetch_related("documents")
        )

        search = request.data.get("search")

        if search:
            search = search.strip()
            expenses = expenses.filter(
                Q(expense_number__codecontains=search)
                | Q(title__icontains=search)
                | Q(description__icontains=search)
                | Q(vendor__vendor_name__icontains=search)
                | Q(project__project_name__icontains=search)
                | Q(reference_number__icontains=search)
            )

        expense_type = request.data.get("expense_type")
        payment_status = request.data.get("payment_status")
        vendor_id = request.data.get("vendor_id")
        project_id = request.data.get("project_id")
        expense_date_from = request.data.get("expense_date_from")
        expense_date_to = request.data.get("expense_date_to")

        if expense_type:
            expenses = expenses.filter(expense_type=expense_type)

        if payment_status:
            expenses = expenses.filter(payment_status=payment_status)

        if vendor_id:
            expenses = expenses.filter(vendor_id=vendor_id)

        if project_id:
            expenses = expenses.filter(project_id=project_id)

        if expense_date_from:
            expenses = expenses.filter(
                expense_date__gte=expense_date_from
            )

        if expense_date_to:
            expenses = expenses.filter(
                expense_date__lte=expense_date_to
            )

        expenses = expenses.order_by(
            "-expense_date",
            "-created_at",
        )

        # Batch 29: optional pagination (only when "page" is sent).
        from common.pagination import PaginationError, paginate
        try:
            expenses, pagination = paginate(request, expenses)
        except PaginationError as exc:
            return Response({"status": False, "message": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        serializer = ExpenseListSerializer(
            expenses,
            many=True,
            context={"request": request},
        )

        body = {
            "status": True,
            "message": "Expenses fetched successfully.",
            "data": serializer.data,
        }
        if pagination:
            body["pagination"] = pagination
        return Response(body, status=status.HTTP_200_OK)


# =========================================================
# EXPENSE DETAIL
# =========================================================
class ExpenseDetailAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        expense_id = request.data.get("expense_id")
        if not expense_id:
            return Response(
                {"status": False, "message": "expense_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        expense = (
            Expense.objects.filter(
                id=expense_id,
                organization=organization,
                is_active=True,
            )
            .select_related("vendor", "project")
            .prefetch_related("documents")
            .first()
        )
        if not expense:
            return Response(
                {"status": False, "message": "Expense not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        log_activity(
            request=request, action="VIEW", module="EXPENSE", object_type="Expense", object_id=expense.id,
            description=f"Expense {expense.expense_number} details viewed.",
        )

        return Response(
            {
                "status": True,
                "message": "Expense details fetched successfully.",
                "data": ExpenseDetailSerializer(expense, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# UPDATE EXPENSE
# =========================================================
class ExpenseUpdateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        expense_id = request.data.get("expense_id")
        if not expense_id:
            return Response(
                {"status": False, "message": "expense_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        lock_organization(organization.id)
        expense = (
            Expense.objects.filter(
                id=expense_id,
                organization=organization,
                is_active=True,
            )
            .select_related("vendor", "project")
            .first()
        )

        if not expense:
            return Response(
                {"status": False, "message": "Expense not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            for payout_source_id in (expense.pk,):
                protect_payment(organization.id, "EXPENSE", payout_source_id)
        except PayoutConflict as exc:
            return Response({"status": False, "message": str(exc.detail)}, status=status.HTTP_409_CONFLICT)

        old_data = {
            "title": expense.title,
            "description": expense.description,
            "expense_type": expense.expense_type,
            "amount": expense.amount,
            "expense_date": expense.expense_date,
            "due_date": expense.due_date,
            "vendor": expense.vendor_id,
            "project": expense.project_id,
            "payment_status": expense.payment_status,
            "payment_date": expense.payment_date,
            "payment_method": expense.payment_method,
            "reference_number": expense.reference_number,
            "notes": expense.notes,
        }

        serializer = ExpenseUpdateSerializer(expense, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(
                {"status": False, "message": "Validation failed.", "errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )
        expense = serializer.save(updated_by=request.user)

        remove_document_ids = data_list(request.data, "remove_document_ids", ints=True)
        removed_documents = []
        for document_id in remove_document_ids:
            document = ExpenseDocument.objects.filter(id=document_id, expense=expense).first()
            if not document:
                continue
            removed_documents.append({"id": document.id, "title": document.title, "file": document.file.name if document.file else None})
            if document.file:
                delete_from_s3(document.file)
            document.delete()

        files = request.FILES.getlist("documents")
        added_documents = []
        for file in files:
            file_path = upload_to_s3(file=file, folder="expenses/documents")
            document = ExpenseDocument.objects.create(
                expense=expense, title=file.name, file=file_path, uploaded_by=request.user,
            )
            added_documents.append({"id": document.id, "title": document.title, "file": document.file.name})

        new_data = {
            "title": expense.title,
            "description": expense.description,
            "expense_type": expense.expense_type,
            "amount": expense.amount,
            "expense_date": expense.expense_date,
            "due_date": expense.due_date,
            "vendor": expense.vendor_id,
            "project": expense.project_id,
            "payment_status": expense.payment_status,
            "payment_date": expense.payment_date,
            "payment_method": expense.payment_method,
            "reference_number": expense.reference_number,
            "notes": expense.notes,
        }
        if added_documents:
            new_data["documents_added"] = added_documents
        if removed_documents:
            new_data["documents_removed"] = removed_documents

        log_activity(
            request=request, action="UPDATE", module="EXPENSE", object_type="Expense", object_id=expense.id,
            description=f"Expense {expense.expense_number} updated.",
            old_data=old_data, new_data=new_data,
        )

        return Response(
            {
                "status": True,
                "message": "Expense updated successfully.",
                "data": ExpenseDetailSerializer(expense, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# DEACTIVATE EXPENSE
# =========================================================
class ExpenseDeactivateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        expense_id = request.data.get("expense_id")
        if not expense_id:
            return Response(
                {"status": False, "message": "expense_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        lock_organization(organization.id)
        expense = Expense.objects.filter(
            id=expense_id,
            organization=organization,
            is_active=True,
        ).first()

        if not expense:
            return Response(
                {"status": False, "message": "Expense not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            for payout_source_id in (expense.pk,):
                protect_payment(organization.id, "EXPENSE", payout_source_id)
        except PayoutConflict as exc:
            return Response({"status": False, "message": str(exc.detail)}, status=status.HTTP_409_CONFLICT)

        old_data = {"is_active": expense.is_active}
        expense.is_active = False
        expense.updated_by = request.user
        expense.save(update_fields=["is_active", "updated_by", "updated_at"])

        log_activity(
            request=request, action="DELETE", module="EXPENSE", object_type="Expense", object_id=expense.id,
            description=f"Expense {expense.expense_number} deactivated.",
            old_data=old_data, new_data={"is_active": False},
        )

        return Response(
            {"status": True, "message": "Expense deactivated successfully."},
            status=status.HTTP_200_OK,
        )


# =========================================================
# CREATE RECURRING EXPENSE
# =========================================================
class RecurringExpenseCreateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        data = request.data.copy()
        data.pop("organization_id", None)

        serializer = RecurringExpenseCreateSerializer(data=data)

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        vendor = serializer.validated_data.get("vendor")
        project = serializer.validated_data.get("project")

        if vendor and vendor.organization_id != organization.id:
            return Response(
                {
                    "status": False,
                    "message": "Selected vendor does not belong to this organization.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if project and project.organization_id != organization.id:
            return Response(
                {
                    "status": False,
                    "message": "Selected project does not belong to this organization.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        recurring_expense = serializer.save(
            organization=organization,
            created_by=request.user,
            updated_by=request.user,
        )

        log_activity(
            request=request,
            action="CREATE",
            module="RECURRING_EXPENSE",
            object_type="RecurringExpense",
            object_id=recurring_expense.id,
            description=(
                f"Recurring expense {recurring_expense.title} created."
            ),
            new_data={
                "title": recurring_expense.title,
                "description": recurring_expense.description,
                "expense_type": recurring_expense.expense_type,
                "vendor": recurring_expense.vendor_id,
                "project": recurring_expense.project_id,
                "organization_id": organization.id,
                "frequency": recurring_expense.frequency,
                "start_date": recurring_expense.start_date,
                "end_date": recurring_expense.end_date,
                "notes": recurring_expense.notes,
            },
        )

        return Response(
            {
                "status": True,
                "message": "Recurring expense created successfully.",
                "data": RecurringExpenseDetailSerializer(
                    recurring_expense,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# RECURRING EXPENSE LIST
# =========================================================
class RecurringExpenseListAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        recurring_expenses = (
            RecurringExpense.objects.filter(
                organization=organization,
                is_active=True,
            )
            .select_related("vendor", "project")
            .prefetch_related("entries")
            .order_by("-created_at")
        )

        search = request.data.get("search")

        if search:
            search = search.strip()
            recurring_expenses = recurring_expenses.filter(
                Q(title__icontains=search)
                | Q(description__icontains=search)
                | Q(vendor__vendor_name__icontains=search)
                | Q(project__project_name__icontains=search)
            )

        expense_type = request.data.get("expense_type")
        frequency = request.data.get("frequency")
        vendor_id = request.data.get("vendor_id")
        project_id = request.data.get("project_id")

        if expense_type:
            recurring_expenses = recurring_expenses.filter(
                expense_type=expense_type
            )

        if frequency:
            recurring_expenses = recurring_expenses.filter(
                frequency=frequency
            )

        if vendor_id:
            recurring_expenses = recurring_expenses.filter(
                vendor_id=vendor_id
            )

        if project_id:
            recurring_expenses = recurring_expenses.filter(
                project_id=project_id
            )

        serializer = RecurringExpenseListSerializer(
            recurring_expenses,
            many=True,
            context={"request": request},
        )

        return Response(
            {
                "status": True,
                "message": "Recurring expenses fetched successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# RECURRING EXPENSE DETAIL
# =========================================================
class RecurringExpenseDetailAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    def post(self, request):
        recurring_expense_id = request.data.get("recurring_expense_id")
        if not recurring_expense_id:
            return Response(
                {"status": False, "message": "recurring_expense_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        recurring_expense = (
            RecurringExpense.objects.filter(
                id=recurring_expense_id,
                organization=organization,
                is_active=True,
            )
            .select_related("vendor", "project")
            .prefetch_related("entries__documents")
            .first()
        )

        if not recurring_expense:
            return Response(
                {"status": False, "message": "Recurring expense not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        log_activity(
            request=request, action="VIEW", module="RECURRING_EXPENSE", object_type="RecurringExpense",
            object_id=recurring_expense.id,
            description=f"Recurring expense {recurring_expense.title} details viewed.",
        )

        return Response(
            {
                "status": True,
                "message": "Recurring expense details fetched successfully.",
                "data": RecurringExpenseDetailSerializer(recurring_expense, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# UPDATE RECURRING EXPENSE
# =========================================================
class RecurringExpenseUpdateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        recurring_expense_id = request.data.get("recurring_expense_id")
        if not recurring_expense_id:
            return Response(
                {"status": False, "message": "recurring_expense_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        lock_organization(organization.id)
        recurring_expense = (
            RecurringExpense.objects.filter(
                id=recurring_expense_id,
                organization=organization,
                is_active=True,
            )
            .select_related("vendor", "project")
            .first()
        )

        if not recurring_expense:
            return Response(
                {"status": False, "message": "Recurring expense not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            for payout_source_id in recurring_expense.entries.values_list("id", flat=True):
                protect_payment(organization.id, "RECURRING_EXPENSE", payout_source_id)
        except PayoutConflict as exc:
            return Response({"status": False, "message": str(exc.detail)}, status=status.HTTP_409_CONFLICT)

        old_data = {
            "title": recurring_expense.title,
            "description": recurring_expense.description,
            "expense_type": recurring_expense.expense_type,
            "vendor": recurring_expense.vendor_id,
            "project": recurring_expense.project_id,
            "frequency": recurring_expense.frequency,
            "start_date": recurring_expense.start_date,
            "end_date": recurring_expense.end_date,
            "notes": recurring_expense.notes,
        }

        serializer = RecurringExpenseUpdateSerializer(recurring_expense, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(
                {"status": False, "message": "Validation failed.", "errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )
        recurring_expense = serializer.save(updated_by=request.user)

        new_data = {
            "title": recurring_expense.title,
            "description": recurring_expense.description,
            "expense_type": recurring_expense.expense_type,
            "vendor": recurring_expense.vendor_id,
            "project": recurring_expense.project_id,
            "frequency": recurring_expense.frequency,
            "start_date": recurring_expense.start_date,
            "end_date": recurring_expense.end_date,
            "notes": recurring_expense.notes,
        }

        log_activity(
            request=request, action="UPDATE", module="RECURRING_EXPENSE", object_type="RecurringExpense",
            object_id=recurring_expense.id,
            description=f"Recurring expense {recurring_expense.title} updated.",
            old_data=old_data, new_data=new_data,
        )

        return Response(
            {
                "status": True,
                "message": "Recurring expense updated successfully.",
                "data": RecurringExpenseDetailSerializer(recurring_expense, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# DEACTIVATE RECURRING EXPENSE
# =========================================================
class RecurringExpenseDeactivateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        recurring_expense_id = request.data.get("recurring_expense_id")
        if not recurring_expense_id:
            return Response(
                {"status": False, "message": "recurring_expense_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        lock_organization(organization.id)
        recurring_expense = RecurringExpense.objects.filter(
            id=recurring_expense_id,
            organization=organization,
            is_active=True,
        ).first()

        if not recurring_expense:
            return Response(
                {"status": False, "message": "Recurring expense not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            for payout_source_id in recurring_expense.entries.values_list("id", flat=True):
                protect_payment(organization.id, "RECURRING_EXPENSE", payout_source_id)
        except PayoutConflict as exc:
            return Response({"status": False, "message": str(exc.detail)}, status=status.HTTP_409_CONFLICT)

        old_data = {"is_active": recurring_expense.is_active}
        recurring_expense.is_active = False
        recurring_expense.updated_by = request.user
        recurring_expense.save(update_fields=["is_active", "updated_by", "updated_at"])

        log_activity(
            request=request, action="DELETE", module="RECURRING_EXPENSE", object_type="RecurringExpense",
            object_id=recurring_expense.id,
            description=f"Recurring expense {recurring_expense.title} deactivated.",
            old_data=old_data, new_data={"is_active": False},
        )

        return Response(
            {"status": True, "message": "Recurring expense deactivated successfully."},
            status=status.HTTP_200_OK,
        )


# =========================================================
# CREATE RECURRING EXPENSE ENTRY
# =========================================================
class RecurringExpenseEntryCreateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        serializer = RecurringExpenseEntryCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"status": False, "message": "Validation failed.", "errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        recurring_expense = serializer.validated_data["recurring_expense"]

        if recurring_expense.organization_id != organization.id:
            return Response(
                {
                    "status": False,
                    "message": "Recurring expense does not belong to this organization.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not recurring_expense.is_active:
            return Response(
                {
                    "status": False,
                    "message": "Cannot add an entry to an inactive recurring expense.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            entry = serializer.save(created_by=request.user, updated_by=request.user)
        except Exception as error:
            if "unique" in str(error).lower():
                return Response(
                    {"status": False, "message": "An entry already exists for this recurring expense and month."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            raise

        files = request.FILES.getlist("documents")
        uploaded_documents = []
        for file in files:
            file_path = upload_to_s3(file=file, folder="expenses/recurring_entries/documents")
            document = RecurringExpenseEntryDocument.objects.create(
                recurring_expense_entry=entry, title=file.name, file=file_path, uploaded_by=request.user,
            )
            uploaded_documents.append({"id": document.id, "title": document.title, "file": document.file.name})

        log_activity(
            request=request, action="CREATE", module="RECURRING_EXPENSE_ENTRY", object_type="RecurringExpenseEntry",
            object_id=entry.id,
            description=f"Recurring expense entry for {entry.recurring_expense.title} {entry.month}/{entry.year} created.",
            new_data={
                "recurring_expense": entry.recurring_expense_id,
                "year": entry.year,
                "month": entry.month,
                "amount": entry.amount,
                "due_date": entry.due_date,
                "payment_status": entry.payment_status,
                "payment_date": entry.payment_date,
                "payment_method": entry.payment_method,
                "reference_number": entry.reference_number,
                "notes": entry.notes,
                "documents": uploaded_documents,
            },
        )

        return Response(
            {
                "status": True,
                "message": "Recurring expense entry created successfully.",
                "data": RecurringExpenseEntryDetailSerializer(entry, context={"request": request}).data,
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# UPDATE RECURRING EXPENSE ENTRY
# =========================================================
class RecurringExpenseEntryUpdateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        entry_id = request.data.get("entry_id")
        if not entry_id:
            return Response(
                {"status": False, "message": "entry_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        lock_organization(organization.id)
        entry = (
            RecurringExpenseEntry.objects.filter(
                id=entry_id,
                recurring_expense__organization=organization,
                recurring_expense__is_active=True,
            )
            .select_related("recurring_expense")
            .first()
        )

        if not entry:
            return Response(
                {"status": False, "message": "Recurring expense entry not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            for payout_source_id in (entry.pk,):
                protect_payment(organization.id, "RECURRING_EXPENSE", payout_source_id)
        except PayoutConflict as exc:
            return Response({"status": False, "message": str(exc.detail)}, status=status.HTTP_409_CONFLICT)

        old_data = {
            "recurring_expense": entry.recurring_expense_id,
            "year": entry.year,
            "month": entry.month,
            "amount": entry.amount,
            "due_date": entry.due_date,
            "payment_status": entry.payment_status,
            "payment_date": entry.payment_date,
            "payment_method": entry.payment_method,
            "reference_number": entry.reference_number,
            "notes": entry.notes,
        }

        serializer = RecurringExpenseEntryUpdateSerializer(entry, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(
                {"status": False, "message": "Validation failed.", "errors": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            entry = serializer.save(updated_by=request.user)
        except Exception as error:
            if "unique" in str(error).lower():
                return Response(
                    {"status": False, "message": "An entry already exists for this recurring expense and month."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            raise

        remove_document_ids = data_list(request.data, "remove_document_ids", ints=True)
        removed_documents = []
        for document_id in remove_document_ids:
            document = RecurringExpenseEntryDocument.objects.filter(
                id=document_id, recurring_expense_entry=entry
            ).first()
            if not document:
                continue
            removed_documents.append({"id": document.id, "title": document.title, "file": document.file.name if document.file else None})
            if document.file:
                delete_from_s3(document.file)
            document.delete()

        files = request.FILES.getlist("documents")
        added_documents = []
        for file in files:
            file_path = upload_to_s3(file=file, folder="expenses/recurring_entries/documents")
            document = RecurringExpenseEntryDocument.objects.create(
                recurring_expense_entry=entry, title=file.name, file=file_path, uploaded_by=request.user,
            )
            added_documents.append({"id": document.id, "title": document.title, "file": document.file.name})

        new_data = {
            "recurring_expense": entry.recurring_expense_id,
            "year": entry.year,
            "month": entry.month,
            "amount": entry.amount,
            "due_date": entry.due_date,
            "payment_status": entry.payment_status,
            "payment_date": entry.payment_date,
            "payment_method": entry.payment_method,
            "reference_number": entry.reference_number,
            "notes": entry.notes,
        }
        if added_documents:
            new_data["documents_added"] = added_documents
        if removed_documents:
            new_data["documents_removed"] = removed_documents

        log_activity(
            request=request, action="UPDATE", module="RECURRING_EXPENSE_ENTRY", object_type="RecurringExpenseEntry",
            object_id=entry.id,
            description=f"Recurring expense entry {entry.id} updated.",
            old_data=old_data, new_data=new_data,
        )

        return Response(
            {
                "status": True,
                "message": "Recurring expense entry updated successfully.",
                "data": RecurringExpenseEntryDetailSerializer(entry, context={"request": request}).data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# DEACTIVATE / DELETE RECURRING EXPENSE ENTRY
# =========================================================
class RecurringExpenseEntryDeactivateAPIView(RequiredPermsMixin, APIView):
    required_perms = ("expense.manage",)
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        entry_id = request.data.get("entry_id")
        if not entry_id:
            return Response(
                {"status": False, "message": "entry_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        lock_organization(organization.id)
        entry = (
            RecurringExpenseEntry.objects.filter(
                id=entry_id,
                recurring_expense__organization=organization,
                recurring_expense__is_active=True,
            )
            .select_related("recurring_expense")
            .first()
        )

        if not entry:
            return Response(
                {"status": False, "message": "Recurring expense entry not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            for payout_source_id in (entry.pk,):
                protect_payment(organization.id, "RECURRING_EXPENSE", payout_source_id)
        except PayoutConflict as exc:
            return Response({"status": False, "message": str(exc.detail)}, status=status.HTTP_409_CONFLICT)

        old_data = {
            "recurring_expense": entry.recurring_expense_id,
            "year": entry.year,
            "month": entry.month,
            "amount": entry.amount,
            "payment_status": entry.payment_status,
        }

        documents = RecurringExpenseEntryDocument.objects.filter(recurring_expense_entry=entry)
        deleted_documents = []
        for document in documents:
            deleted_documents.append({"id": document.id, "title": document.title, "file": document.file.name if document.file else None})
            if document.file:
                delete_from_s3(document.file)

        entry.delete()

        log_activity(
            request=request, action="DELETE", module="RECURRING_EXPENSE_ENTRY", object_type="RecurringExpenseEntry",
            object_id=entry_id,
            description=f"Recurring expense entry {entry_id} deleted.",
            old_data={**old_data, "documents": deleted_documents}, new_data=None,
        )

        return Response(
            {"status": True, "message": "Recurring expense entry deleted successfully."},
            status=status.HTTP_200_OK,
        )


# =========================================================
# CREATE REIMBURSEMENT (EMPLOYEE)
# =========================================================
class EmployeeReimbursementCreateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        employee, error_response = get_current_employee(request)
        if error_response:
            return error_response

        if employee.organization_id != organization.id:
            return Response(
                {
                    "status": False,
                    "message": (
                        "Your employee profile does not belong to "
                        "this organization."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        data = request.data.copy()
        data.pop("organization_id", None)

        serializer = EmployeeReimbursementCreateSerializer(
            data=data,
            context={"organization": organization},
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

        # Resolve payee_upi_id: request wins, else fall back to Employee.upi_id
        payee_upi_id = serializer.validated_data.get("payee_upi_id")
        if not payee_upi_id:
            payee_upi_id = employee.upi_id

        reimbursement = serializer.save(
            organization=organization,
            employee=employee,
            payee_upi_id=payee_upi_id,
            reimbursement_number=generate_reimbursement_code(organization),
            status="PENDING",
            created_by=request.user,
            updated_by=request.user,
        )

        files = request.FILES.getlist("documents")
        uploaded_documents = []

        for file in files:
            file_path = upload_to_s3(
                file=file,
                folder="expenses/reimbursements/documents",
            )

            document = EmployeeReimbursementDocument.objects.create(
                reimbursement=reimbursement,
                title=file.name,
                file=file_path,
                uploaded_by=request.user,
            )

            uploaded_documents.append(
                {
                    "id": document.id,
                    "title": document.title,
                    "file": document.file.name,
                }
            )

        log_activity(
            request=request,
            action="CREATE",
            module="REIMBURSEMENT",
            object_type="EmployeeReimbursement",
            object_id=reimbursement.id,
            description=(
                f"Reimbursement {reimbursement.reimbursement_number} "
                f"submitted by {employee.employee_code}."
            ),
            new_data={
                "reimbursement_number": reimbursement.reimbursement_number,
                "employee": employee.id,
                "employee_code": employee.employee_code,
                "title": reimbursement.title,
                "expense_type": reimbursement.expense_type,
                "amount": reimbursement.amount,
                "expense_date": reimbursement.expense_date,
                "project": reimbursement.project_id,
                "organization_id": organization.id,
                "payee_upi_id": reimbursement.payee_upi_id,
                "status": reimbursement.status,
                "documents": uploaded_documents,
            },
        )

        # ---- Notify the people who can approve it (batch 4.2) ----
        approvers = get_approver_users(organization, employee, "reimbursement.review")

        if approvers:
            transaction.on_commit(lambda: notify(
                users=approvers,
                event_code="REIMBURSEMENT_SUBMITTED",
                title="Reimbursement claim submitted",
                body=(
                    f"{employee.employee_code} submitted a claim of "
                    f"₹{reimbursement.amount} for "
                    f"'{reimbursement.title}'."
                ),
                reference_type="reimbursement",
                reference_id=reimbursement.id,
                priority="HIGH",
            ))

        return Response(
            {
                "status": True,
                "message": "Reimbursement claim submitted successfully.",
                "data": EmployeeReimbursementDetailSerializer(
                    reimbursement,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# MY REIMBURSEMENTS (EMPLOYEE)
# =========================================================
class EmployeeReimbursementMyListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        employee, error_response = get_current_employee(request)
        if error_response:
            return error_response

        reimbursements = (
            EmployeeReimbursement.objects.filter(
                organization=organization,
                employee=employee,
                is_active=True,
            )
            .select_related("employee", "project")
            .order_by("-expense_date", "-created_at")
        )

        status_filter = request.data.get("status")
        expense_type = request.data.get("expense_type")
        search = request.data.get("search")

        if status_filter:
            reimbursements = reimbursements.filter(status=status_filter)

        if expense_type:
            reimbursements = reimbursements.filter(
                expense_type=expense_type
            )

        if search:
            search = search.strip()
            reimbursements = reimbursements.filter(
                Q(reimbursement_number__codecontains=search)
                | Q(title__icontains=search)
                | Q(description__icontains=search)
            )

        _rows, _pagination = page_or_cap(request, reimbursements)  # batch 52: page / safety cap
        serializer = EmployeeReimbursementListSerializer(
            _rows,
            many=True,
            context={"request": request},
        )

        _resp = Response(
            {
                "status": True,
                "message": "Reimbursements fetched successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp


# =========================================================
# REIMBURSEMENT DETAIL (EMPLOYEE + ADMIN)
# =========================================================
class EmployeeReimbursementDetailAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        reimbursement_id = request.data.get("reimbursement_id")
        if not reimbursement_id:
            return Response(
                {"status": False, "message": "reimbursement_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        queryset = (
            EmployeeReimbursement.objects.filter(
                id=reimbursement_id,
                organization=organization,
                is_active=True,
            )
            .select_related(
                "employee",
                "project",
                "reviewed_by",
                "paid_by",
            )
            .prefetch_related("documents")
        )

        is_admin = (
            request.user.is_superuser
            or organization.owner_id == request.user.id
            or has_any_perm(request, organization, REIMBURSEMENT_ADMIN_PERMS)
        )

        if not is_admin:
            employee = getattr(request.user, "employee_profile", None)

            if not employee or not employee.is_active:
                return Response(
                    {
                        "status": False,
                        "message": (
                            "No active employee profile linked to "
                            "your account."
                        ),
                    },
                    status=status.HTTP_404_NOT_FOUND,
                )

            queryset = queryset.filter(employee=employee)

        reimbursement = queryset.first()

        if not reimbursement:
            return Response(
                {"status": False, "message": "Reimbursement not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(
            {
                "status": True,
                "message": "Reimbursement details fetched successfully.",
                "data": EmployeeReimbursementDetailSerializer(
                    reimbursement,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# CANCEL MY REIMBURSEMENT (EMPLOYEE)
# =========================================================
class EmployeeReimbursementCancelAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        reimbursement_id = request.data.get("reimbursement_id")
        if not reimbursement_id:
            return Response(
                {"status": False, "message": "reimbursement_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        employee, error_response = get_current_employee(request)
        if error_response:
            return error_response

        lock_organization(organization.id)
        reimbursement = (
            EmployeeReimbursement.objects.filter(
                id=reimbursement_id,
                organization=organization,
                employee=employee,
                is_active=True,
            )
            .select_related("employee")
            .first()
        )

        if not reimbursement:
            return Response(
                {"status": False, "message": "Reimbursement not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if reimbursement.status != "PENDING":
            return Response(
                {
                    "status": False,
                    "message": (
                        "Only PENDING reimbursements can be cancelled. "
                        f"Current status: {reimbursement.status}."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_status = reimbursement.status
        reimbursement.status = "CANCELLED"
        reimbursement.updated_by = request.user
        reimbursement.save(
            update_fields=["status", "updated_by", "updated_at"]
        )

        log_activity(
            request=request,
            action="UPDATE",
            module="REIMBURSEMENT",
            object_type="EmployeeReimbursement",
            object_id=reimbursement.id,
            description=(
                f"Reimbursement {reimbursement.reimbursement_number} "
                "cancelled by employee."
            ),
            old_data={"status": old_status},
            new_data={"status": "CANCELLED"},
        )

        return Response(
            {
                "status": True,
                "message": "Reimbursement cancelled successfully.",
                "data": EmployeeReimbursementDetailSerializer(
                    reimbursement,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# REIMBURSEMENT LIST (ADMIN)
# =========================================================
class EmployeeReimbursementListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        reimbursements = (
            EmployeeReimbursement.objects.filter(
                organization=organization,
                is_active=True,
            )
            .select_related("employee", "project")
            .order_by("-expense_date", "-created_at")
        )

        # Scope (batch 2): reviewers / payers see all, others only their own.
        requested_scope = (request.data.get("scope") or "").strip().lower()
        if requested_scope and requested_scope not in ("self", "team", "all"):
            return Response(
                {"status": False, "message": "scope must be self, team or all."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        own_employee = get_user_employee(request.user, organization)
        if has_any_perm(request, organization, REIMBURSEMENT_ADMIN_PERMS) and requested_scope in ("", "all"):
            scope_applied = "all"
        elif own_employee:
            scope_applied = "self"
            reimbursements = reimbursements.filter(employee=own_employee)
        else:
            return permission_denied()

        status_filter = request.data.get("status")
        expense_type = request.data.get("expense_type")
        employee_id = request.data.get("employee_id")
        project_id = request.data.get("project_id")
        expense_date_from = request.data.get("expense_date_from")
        expense_date_to = request.data.get("expense_date_to")
        search = request.data.get("search")

        if status_filter:
            reimbursements = reimbursements.filter(status=status_filter)

        if expense_type:
            reimbursements = reimbursements.filter(
                expense_type=expense_type
            )

        if employee_id:
            reimbursements = reimbursements.filter(employee_id=employee_id)

        if project_id:
            reimbursements = reimbursements.filter(project_id=project_id)

        if expense_date_from:
            reimbursements = reimbursements.filter(
                expense_date__gte=expense_date_from
            )

        if expense_date_to:
            reimbursements = reimbursements.filter(
                expense_date__lte=expense_date_to
            )

        if search:
            search = search.strip()
            reimbursements = reimbursements.filter(
                Q(reimbursement_number__codecontains=search)
                | Q(title__icontains=search)
                | Q(description__icontains=search)
                | Q(employee__employee_code__codecontains=search)
                | Q(employee__first_name__icontains=search)
                | Q(employee__last_name__icontains=search)
            )

        # Batch 29: optional pagination (only when "page" is sent).
        from common.pagination import PaginationError, paginate
        try:
            reimbursements, pagination = paginate(request, reimbursements)
        except PaginationError as exc:
            return Response({"status": False, "message": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        serializer = EmployeeReimbursementListSerializer(
            reimbursements,
            many=True,
            context={"request": request},
        )

        body = {
            "status": True,
            "message": "Reimbursements fetched successfully.",
            "data": serializer.data,
            "scope_applied": scope_applied,
        }
        if pagination:
            body["pagination"] = pagination
        return Response(body, status=status.HTTP_200_OK)


# =========================================================
# REVIEW REIMBURSEMENT (ADMIN)
# =========================================================
class EmployeeReimbursementReviewAPIView(RequiredPermsMixin, APIView):
    permission_classes = [IsAuthenticated]
    # Batch 28: reimbursement.approve_final for stage 2 when the organization uses 2 levels.
    required_perms = ("reimbursement.review", "reimbursement.approve_final")

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        serializer = EmployeeReimbursementReviewSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        lock_organization(organization.id)
        reimbursement = (
            EmployeeReimbursement.objects.filter(
                id=serializer.validated_data["reimbursement_id"],
                organization=organization,
                is_active=True,
            )
            .select_related("employee", "project")
            .first()
        )

        if not reimbursement:
            return Response(
                {"status": False, "message": "Reimbursement not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        own_employee = get_user_employee(request.user, organization)
        if own_employee and reimbursement.employee_id == own_employee.id:
            return own_request_denied()

        if reimbursement.status != "PENDING":
            return Response(
                {
                    "status": False,
                    "message": (
                        "Only PENDING reimbursements can be reviewed. "
                        f"Current status: {reimbursement.status}."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        approve = serializer.validated_data["approve"]
        review_notes = serializer.validated_data.get("review_notes") or ""
        rejection_reason = (
            serializer.validated_data.get("rejection_reason") or ""
        )

        # Batch 28: approval engine (1 or 2 levels).
        from app.approvals import engine as approvals
        try:
            gate = approvals.review_gate(
                request, organization, "REIMBURSEMENT", reimbursement.id, employee=reimbursement.employee,
                approve=approve, note=review_notes or rejection_reason,
                summary=f"{reimbursement.employee.employee_code}: {reimbursement.reimbursement_number} "
                        f"INR {reimbursement.amount} {reimbursement.title}",
            )
        except approvals.ApprovalError as exc:
            return Response({"status": False, "message": str(exc)}, status=exc.http_status)
        if not gate.final:
            approvals.notify_final_approvers(organization, gate.request, reimbursement.employee)
            return Response({"status": True, "message": gate.message,
                             "data": EmployeeReimbursementDetailSerializer(reimbursement).data})

        old_data = {
            "status": reimbursement.status,
            "review_notes": reimbursement.review_notes,
            "rejection_reason": reimbursement.rejection_reason,
        }

        reimbursement.reviewed_by = request.user
        reimbursement.reviewed_at = timezone.now()
        reimbursement.review_notes = review_notes
        reimbursement.updated_by = request.user

        if approve:
            reimbursement.status = "APPROVED"
            reimbursement.rejection_reason = None
        else:
            reimbursement.status = "REJECTED"
            reimbursement.rejection_reason = rejection_reason

        reimbursement.save(
            update_fields=[
                "status",
                "reviewed_by",
                "reviewed_at",
                "review_notes",
                "rejection_reason",
                "updated_by",
                "updated_at",
            ]
        )
        gate.close()

        log_activity(
            request=request,
            action="UPDATE",
            module="REIMBURSEMENT",
            object_type="EmployeeReimbursement",
            object_id=reimbursement.id,
            description=(
                f"Reimbursement {reimbursement.reimbursement_number} "
                f"{'approved' if approve else 'rejected'}."
            ),
            old_data=old_data,
            new_data={
                "status": reimbursement.status,
                "review_notes": reimbursement.review_notes,
                "rejection_reason": reimbursement.rejection_reason,
            },
        )

        # ---- Notify employee of review outcome ----
        if reimbursement.employee.user_id:
            if approve:
                notif_title = "Reimbursement approved"
                notif_body = (
                    f"Your claim of ₹{reimbursement.amount} for "
                    f"'{reimbursement.title}' has been approved. "
                    f"Payment will be processed shortly."
                )
                notif_priority = "NORMAL"
            else:
                notif_title = "Reimbursement rejected"
                notif_body = (
                    f"Your claim of ₹{reimbursement.amount} for "
                    f"'{reimbursement.title}' was rejected."
                )
                if rejection_reason:
                    notif_body += f" Reason: {rejection_reason}"
                notif_priority = "HIGH"

            transaction.on_commit(lambda: notify(
                users=reimbursement.employee.user,
                event_code=(
                    "REIMBURSEMENT_APPROVED" if approve
                    else "REIMBURSEMENT_REJECTED"
                ),
                title=notif_title,
                body=notif_body,
                reference_type="reimbursement",
                reference_id=reimbursement.id,
                priority=notif_priority,
            ))

        return Response(
            {
                "status": True,
                "message": (
                    "Reimbursement approved."
                    if approve
                    else "Reimbursement rejected."
                ),
                "data": EmployeeReimbursementDetailSerializer(
                    reimbursement,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# MARK REIMBURSEMENT AS PAID (ADMIN)
# =========================================================
class EmployeeReimbursementMarkPaidAPIView(RequiredPermsMixin, APIView):
    permission_classes = [IsAuthenticated]
    required_perms = ("reimbursement.pay",)

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response

        serializer = EmployeeReimbursementMarkPaidSerializer(
            data=request.data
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

        lock_organization(organization.id)
        reimbursement = (
            EmployeeReimbursement.objects.filter(
                id=serializer.validated_data["reimbursement_id"],
                organization=organization,
                is_active=True,
            )
            .select_related("employee", "project")
            .first()
        )

        if not reimbursement:
            return Response(
                {"status": False, "message": "Reimbursement not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        own_employee = get_user_employee(request.user, organization)
        if own_employee and reimbursement.employee_id == own_employee.id:
            return own_request_denied()

        if reimbursement.status != "APPROVED":
            return Response(
                {
                    "status": False,
                    "message": (
                        "Only APPROVED reimbursements can be marked paid. "
                        f"Current status: {reimbursement.status}."
                    ),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            for payout_source_id in (reimbursement.pk,):
                protect_payment(organization.id, "REIMBURSEMENT", payout_source_id)
        except PayoutConflict as exc:
            return Response({"status": False, "message": str(exc.detail)}, status=status.HTTP_409_CONFLICT)

        old_data = {
            "status": reimbursement.status,
            "payment_date": reimbursement.payment_date,
            "payment_method": reimbursement.payment_method,
            "payment_reference": reimbursement.payment_reference,
        }

        reimbursement.status = "PAID"
        reimbursement.payment_date = serializer.validated_data[
            "payment_date"
        ]
        reimbursement.payment_method = serializer.validated_data[
            "payment_method"
        ]
        reimbursement.payment_reference = (
            serializer.validated_data.get("payment_reference") or None
        )
        reimbursement.paid_by = request.user
        reimbursement.updated_by = request.user

        reimbursement.save(
            update_fields=[
                "status",
                "payment_date",
                "payment_method",
                "payment_reference",
                "paid_by",
                "updated_by",
                "updated_at",
            ]
        )

        log_activity(
            request=request,
            action="UPDATE",
            module="REIMBURSEMENT",
            object_type="EmployeeReimbursement",
            object_id=reimbursement.id,
            description=(
                f"Reimbursement {reimbursement.reimbursement_number} "
                "marked as paid."
            ),
            old_data=old_data,
            new_data={
                "status": reimbursement.status,
                "payment_date": str(reimbursement.payment_date),
                "payment_method": reimbursement.payment_method,
                "payment_reference": reimbursement.payment_reference,
            },
        )

        # ---- Notify employee that reimbursement was paid ----
        if reimbursement.employee.user_id:
            payment_method_display = (
                reimbursement.get_payment_method_display()
                if reimbursement.payment_method
                else "the recorded payment method"
            )

            transaction.on_commit(lambda: notify(
                users=reimbursement.employee.user,
                event_code="REIMBURSEMENT_PAID",
                title="Reimbursement paid",
                body=(
                    f"₹{reimbursement.amount} has been paid for "
                    f"'{reimbursement.title}' via "
                    f"{payment_method_display}."
                ),
                reference_type="reimbursement",
                reference_id=reimbursement.id,
                priority="HIGH",
            ))

        return Response(
            {
                "status": True,
                "message": "Reimbursement marked as paid.",
                "data": EmployeeReimbursementDetailSerializer(
                    reimbursement,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )
