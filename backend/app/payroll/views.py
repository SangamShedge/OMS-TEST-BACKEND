"""
Payroll API views.

36 endpoints:
  Super admin (8)     — statutory rate configs + slabs, gated by is_superuser
  Org admin (25)      — full payroll lifecycle
  Employee (3)        — self-service

All POST. All return {status, message, data?, errors?}.
All org-scoped views use get_user_organization.
All writes call log_activity.
"""
from common.pagination import page_or_cap


from django.db.models.functions import Length  # batch 51: QS999 before QS1000
from datetime import date as date_type
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone

from rest_framework import status
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from common.services import get_user_organization
from common.permissions import RequiredPermsMixin
from app.audit.services import log_activity
from app.communications.notification_service import notify
from app.employees.models import Employee

from .models import (
    PayrollSettings,
    CompanyStatutorySettings,
    SalaryComponent,
    SalaryStructure,
    SalaryStructureComponent,
    EmployeeSalaryAssignment,
    StatutoryRateConfig,
    StatutorySlab,
    PayrollRun,
    PayrollRecord,
    PayrollLineItem,
    PayrollPayment,
)
from .serializers import (
    PayrollSettingsSerializer,
    CompanyStatutorySettingsSerializer,
    SalaryComponentSerializer,
    SalaryStructureSerializer,
    SalaryStructureComponentInputSerializer,
    EmployeeSalaryAssignmentSerializer,
    StatutoryRateConfigSerializer,
    StatutorySlabSerializer,
    PayrollRunSerializer,
    PayrollRecordSerializer,
    PayrollPaymentSerializer,
)
from .services import (
    compute_cycle_period,
    compute_payslip_data,
    generate_payroll,
    finalize_payroll,
    recompute_payroll_record,
    update_payroll_record_deductions,
    bulk_assign_salary,
    bulk_close_salary_assignments,
    record_payment,
    bulk_record_payment_for_run,
    simulate_payslip,
    download_payslip_response,
)


# =========================================================
# BASE VIEWS
# =========================================================

class PayrollBaseAPIView(RequiredPermsMixin, APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]

    def get_organization(self, request):
        org, err = get_user_organization(request)
        if err:
            return None, err
        return org, None

    def success(self, message, data=None, http_status=status.HTTP_200_OK):
        payload = {"status": True, "message": message}
        if data is not None:
            payload["data"] = data
        return Response(payload, status=http_status)

    def failure(self, message, http_status=status.HTTP_400_BAD_REQUEST, errors=None):
        payload = {"status": False, "message": message}
        if errors is not None:
            payload["errors"] = errors
        return Response(payload, status=http_status)

    def get_employee(self, request, organization):
        return Employee.objects.filter(
            user=request.user,
            organization=organization,
            is_active=True,
            employment_status="ACTIVE",
        ).first()

    def parse_date(self, value, field_name):
        if not value:
            return None
        try:
            return date_type.fromisoformat(str(value))
        except (TypeError, ValueError):
            raise ValueError(f"{field_name} must use YYYY-MM-DD format.")

    def parse_int(self, value, field_name):
        if value is None or value == "":
            raise ValueError(f"{field_name} is required.")
        try:
            return int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{field_name} must be an integer.")

    def parse_decimal(self, value, field_name):
        if value is None or value == "":
            raise ValueError(f"{field_name} is required.")
        try:
            return Decimal(str(value))
        except (TypeError, ValueError, InvalidOperation):
            raise ValueError(f"{field_name} must be a valid number.")

    def parse_bool(self, value, field_name):
        """
        Accept real bools and 'true'/'false'/'1'/'0' strings.
        Reject anything else with a clear error.
        """
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            v = value.strip().lower()
            if v in {"true", "1"}:
                return True
            if v in {"false", "0", ""}:
                return False
        raise ValueError(f"{field_name} must be true or false.")

    def audit(self, **kwargs):
        try:
            log_activity(**kwargs)
        except Exception:
            pass


class SuperAdminBaseAPIView(PayrollBaseAPIView):
    """Base for super-admin-only endpoints."""

    def require_super_admin(self, request):
        if not request.user.is_superuser:
            return self.failure(
                "Only super administrators can access this resource.",
                status.HTTP_403_FORBIDDEN,
            )
        return None


# =========================================================
# =========================================================
# SUPER ADMIN — STATUTORY RATE CONFIGS (3 endpoints)
# =========================================================
# =========================================================

class StatutoryRateConfigListAPIView(SuperAdminBaseAPIView):

    def post(self, request):
        err = self.require_super_admin(request)
        if err:
            return err

        queryset = StatutoryRateConfig.objects.all().select_related("organization")

        component_code = request.data.get("component_code")
        organization_id = request.data.get("organization_id")
        include_federal = request.data.get("include_federal", True)

        if component_code:
            queryset = queryset.filter(component_code=component_code)

        if organization_id:
            queryset = queryset.filter(organization_id=organization_id)
        elif not include_federal:
            queryset = queryset.filter(organization__isnull=False)

        queryset = queryset.order_by("component_code", "-effective_from")

        serializer = StatutoryRateConfigSerializer(queryset, many=True)
        return self.success("Statutory rate configs fetched.", serializer.data)


class StatutoryRateConfigCreateAPIView(SuperAdminBaseAPIView):

    @transaction.atomic
    def post(self, request):
        err = self.require_super_admin(request)
        if err:
            return err

        data = request.data.copy()
        data.pop("id", None)

        serializer = StatutoryRateConfigSerializer(data=data)
        if not serializer.is_valid():
            return self.failure(
                "Invalid statutory rate config.", errors=serializer.errors,
            )

        config = serializer.save(
            created_by=request.user,
            updated_by=request.user,
        )

        self.audit(
            request=request,
            user=request.user,
            action="CREATE",
            module="PAYROLL",
            object_type="StatutoryRateConfig",
            object_id=config.id,
            description=(
                f"Statutory rate config created: {config.component_code} "
                f"= {config.rate_percentage}% from {config.effective_from}."
            ),
            new_data=StatutoryRateConfigSerializer(config).data,
        )

        return self.success(
            "Statutory rate config created.",
            StatutoryRateConfigSerializer(config).data,
            status.HTTP_201_CREATED,
        )


class StatutoryRateConfigUpdateAPIView(SuperAdminBaseAPIView):

    @transaction.atomic
    def post(self, request):
        err = self.require_super_admin(request)
        if err:
            return err

        try:
            config_id = self.parse_int(request.data.get("id"), "id")
        except ValueError as exc:
            return self.failure(str(exc))

        config = StatutoryRateConfig.objects.filter(id=config_id).first()
        if not config:
            return self.failure(
                "Statutory rate config not found.",
                status.HTTP_404_NOT_FOUND,
            )

        old_data = StatutoryRateConfigSerializer(config).data

        serializer = StatutoryRateConfigSerializer(
            config, data=request.data, partial=True,
        )
        if not serializer.is_valid():
            return self.failure(
                "Invalid statutory rate config.", errors=serializer.errors,
            )

        config = serializer.save(updated_by=request.user)

        self.audit(
            request=request,
            user=request.user,
            action="UPDATE",
            module="PAYROLL",
            object_type="StatutoryRateConfig",
            object_id=config.id,
            description=f"Statutory rate config updated: {config.component_code}.",
            old_data=old_data,
            new_data=StatutoryRateConfigSerializer(config).data,
        )

        return self.success(
            "Statutory rate config updated.",
            StatutoryRateConfigSerializer(config).data,
        )


# =========================================================
# =========================================================
# SUPER ADMIN — STATUTORY SLABS (3 endpoints)
# =========================================================
# =========================================================

class StatutorySlabListAPIView(SuperAdminBaseAPIView):

    def post(self, request):
        err = self.require_super_admin(request)
        if err:
            return err

        queryset = StatutorySlab.objects.all().select_related("state")

        slab_type = request.data.get("slab_type")
        state_id = request.data.get("state_id")

        if slab_type:
            queryset = queryset.filter(slab_type=slab_type)
        if state_id:
            queryset = queryset.filter(state_id=state_id)

        queryset = queryset.order_by("slab_type", "state", "income_from")

        serializer = StatutorySlabSerializer(queryset, many=True)
        return self.success("Statutory slabs fetched.", serializer.data)


class StatutorySlabCreateAPIView(SuperAdminBaseAPIView):

    @transaction.atomic
    def post(self, request):
        err = self.require_super_admin(request)
        if err:
            return err

        data = request.data.copy()
        data.pop("id", None)

        serializer = StatutorySlabSerializer(data=data)
        if not serializer.is_valid():
            return self.failure(
                "Invalid statutory slab.", errors=serializer.errors,
            )

        slab = serializer.save(
            created_by=request.user,
            updated_by=request.user,
        )

        self.audit(
            request=request,
            user=request.user,
            action="CREATE",
            module="PAYROLL",
            object_type="StatutorySlab",
            object_id=slab.id,
            description=(
                f"Statutory slab created: {slab.slab_type} "
                f"({slab.income_from} - {slab.income_to or '∞'})."
            ),
            new_data=StatutorySlabSerializer(slab).data,
        )

        return self.success(
            "Statutory slab created.",
            StatutorySlabSerializer(slab).data,
            status.HTTP_201_CREATED,
        )


class StatutorySlabUpdateAPIView(SuperAdminBaseAPIView):

    @transaction.atomic
    def post(self, request):
        err = self.require_super_admin(request)
        if err:
            return err

        try:
            slab_id = self.parse_int(request.data.get("id"), "id")
        except ValueError as exc:
            return self.failure(str(exc))

        slab = StatutorySlab.objects.filter(id=slab_id).first()
        if not slab:
            return self.failure(
                "Statutory slab not found.", status.HTTP_404_NOT_FOUND,
            )

        old_data = StatutorySlabSerializer(slab).data

        serializer = StatutorySlabSerializer(slab, data=request.data, partial=True)
        if not serializer.is_valid():
            return self.failure(
                "Invalid statutory slab.", errors=serializer.errors,
            )

        slab = serializer.save(updated_by=request.user)

        self.audit(
            request=request,
            user=request.user,
            action="UPDATE",
            module="PAYROLL",
            object_type="StatutorySlab",
            object_id=slab.id,
            description=f"Statutory slab updated: {slab.slab_type}.",
            old_data=old_data,
            new_data=StatutorySlabSerializer(slab).data,
        )

        return self.success(
            "Statutory slab updated.",
            StatutorySlabSerializer(slab).data,
        )


# =========================================================
# =========================================================
# ORG ADMIN — PAYROLL SETTINGS (1 endpoint, get or update)
# =========================================================
# =========================================================

class PayrollSettingsAPIView(PayrollBaseAPIView):
    required_perms = ("settings.manage", "payroll.generate")

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        settings_obj, _ = PayrollSettings.objects.get_or_create(
            organization=organization,
        )

        body_keys = set(request.data.keys())
        if not body_keys or body_keys <= {"organization_id"}:
            return self.success(
                "Payroll settings fetched.",
                PayrollSettingsSerializer(settings_obj).data,
            )

        old_data = PayrollSettingsSerializer(settings_obj).data

        serializer = PayrollSettingsSerializer(
            settings_obj, data=request.data, partial=True,
        )
        if not serializer.is_valid():
            return self.failure(
                "Invalid payroll settings.", errors=serializer.errors,
            )

        settings_obj = serializer.save(updated_by=request.user)

        self.audit(
            request=request,
            user=request.user,
            action="UPDATE",
            module="PAYROLL",
            object_type="PayrollSettings",
            object_id=settings_obj.id,
            description="Payroll settings updated.",
            old_data=old_data,
            new_data=PayrollSettingsSerializer(settings_obj).data,
        )

        return self.success(
            "Payroll settings updated.",
            PayrollSettingsSerializer(settings_obj).data,
        )


# =========================================================
# =========================================================
# ORG ADMIN — COMPANY STATUTORY SETTINGS (1 endpoint, get or update)
# =========================================================
# =========================================================

class CompanyStatutorySettingsAPIView(PayrollBaseAPIView):
    required_perms = ("settings.manage", "payroll.generate")

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        settings_obj, _ = CompanyStatutorySettings.objects.get_or_create(
            organization=organization,
        )

        body_keys = set(request.data.keys())
        if not body_keys or body_keys <= {"organization_id"}:
            return self.success(
                "Statutory settings fetched.",
                CompanyStatutorySettingsSerializer(settings_obj).data,
            )

        old_data = CompanyStatutorySettingsSerializer(settings_obj).data

        serializer = CompanyStatutorySettingsSerializer(
            settings_obj, data=request.data, partial=True,
        )
        if not serializer.is_valid():
            return self.failure(
                "Invalid statutory settings.", errors=serializer.errors,
            )

        settings_obj = serializer.save(updated_by=request.user)

        self.audit(
            request=request,
            user=request.user,
            action="UPDATE",
            module="PAYROLL",
            object_type="CompanyStatutorySettings",
            object_id=settings_obj.id,
            description="Company statutory settings updated.",
            old_data=old_data,
            new_data=CompanyStatutorySettingsSerializer(settings_obj).data,
        )

        return self.success(
            "Statutory settings updated.",
            CompanyStatutorySettingsSerializer(settings_obj).data,
        )


# =========================================================
# =========================================================
# ORG ADMIN — SALARY COMPONENTS (2 endpoints: list + create)
# =========================================================
# =========================================================

class SalaryComponentListAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign", "payroll.generate")

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        queryset = SalaryComponent.objects.filter(
            Q(organization__isnull=True) | Q(organization=organization)
        ).select_related("organization")

        component_type = request.data.get("component_type")
        if component_type:
            queryset = queryset.filter(component_type=component_type)

        is_active = request.data.get("is_active")
        if is_active is not None:
            try:
                is_active_bool = self.parse_bool(is_active, "is_active")
            except ValueError as exc:
                return self.failure(str(exc))
            queryset = queryset.filter(is_active=is_active_bool)

        queryset = queryset.order_by("display_order", "name")

        serializer = SalaryComponentSerializer(
            queryset, many=True,
            context={"organization": organization},
        )
        return self.success("Salary components fetched.", serializer.data)


class SalaryComponentCreateAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign", "payroll.generate")

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        data = request.data.copy()
        data.pop("organization_id", None)
        data["organization"] = organization.id

        serializer = SalaryComponentSerializer(
            data=data,
            context={"organization": organization, "request": request},
        )
        if not serializer.is_valid():
            return self.failure(
                "Invalid salary component.", errors=serializer.errors,
            )

        component = serializer.save(
            organization=organization,
            created_by=request.user,
            updated_by=request.user,
        )

        self.audit(
            request=request,
            user=request.user,
            action="CREATE",
            module="PAYROLL",
            object_type="SalaryComponent",
            object_id=component.id,
            description=(
                f"Salary component created: {component.name} "
                f"({component.code})."
            ),
            new_data=SalaryComponentSerializer(
                component, context={"organization": organization},
            ).data,
        )

        return self.success(
            "Salary component created.",
            SalaryComponentSerializer(
                component, context={"organization": organization},
            ).data,
            status.HTTP_201_CREATED,
        )


# =========================================================
# =========================================================
# ORG ADMIN — SALARY STRUCTURES (5 endpoints)
# =========================================================
# =========================================================

class SalaryStructureListAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign", "payroll.generate")

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        queryset = SalaryStructure.objects.filter(
            organization=organization,
        ).prefetch_related("components__salary_component")

        is_active = request.data.get("is_active")
        if is_active is not None:
            try:
                is_active_bool = self.parse_bool(is_active, "is_active")
            except ValueError as exc:
                return self.failure(str(exc))
            queryset = queryset.filter(is_active=is_active_bool)

        queryset = queryset.order_by("name")

        serializer = SalaryStructureSerializer(queryset, many=True)
        return self.success("Salary structures fetched.", serializer.data)


class SalaryStructureCreateAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign", "payroll.generate")

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        components_data = request.data.get("components", [])

        if not isinstance(components_data, list) or not components_data:
            return self.failure(
                "components must be a non-empty list.",
            )

        header_data = {
            k: v for k, v in request.data.items()
            if k in {"name", "code", "description", "is_active",
                     "apply_pf", "apply_esi", "apply_pt", "apply_lwf"}          # batch 46
        }

        struct_serializer = SalaryStructureSerializer(
            data=header_data,
            context={"organization": organization, "request": request},
        )
        if not struct_serializer.is_valid():
            return self.failure(
                "Invalid salary structure.",
                errors=struct_serializer.errors,
            )

        comp_serializer = SalaryStructureComponentInputSerializer(
            data=components_data,
            many=True,
            context={"organization": organization},
        )
        if not comp_serializer.is_valid():
            return self.failure(
                "Invalid structure components.",
                errors=comp_serializer.errors,
            )

        # Duplicate component check
        seen = set()
        for entry in comp_serializer.validated_data:
            cid = entry["salary_component"]
            if cid in seen:
                return self.failure(
                    f"Duplicate component ID {cid} in structure.",
                )
            seen.add(cid)

        if sum(1 for e in comp_serializer.validated_data if e.get("is_balancing")) > 1:
            return self.failure("Only one component can be the balancing component.")

        structure = struct_serializer.save(
            organization=organization,
            created_by=request.user,
            updated_by=request.user,
        )

        for comp_data in comp_serializer.validated_data:
            SalaryStructureComponent.objects.create(
                salary_structure=structure,
                salary_component_id=comp_data["salary_component"],
                amount=comp_data.get("amount"),
                percentage=comp_data.get("percentage"),
                is_balancing=comp_data.get("is_balancing", False),
            )

        self.audit(
            request=request,
            user=request.user,
            action="CREATE",
            module="PAYROLL",
            object_type="SalaryStructure",
            object_id=structure.id,
            description=(
                f"Salary structure created: {structure.name} "
                f"({structure.code})."
            ),
            new_data=SalaryStructureSerializer(structure).data,
        )

        return self.success(
            "Salary structure created.",
            SalaryStructureSerializer(structure).data,
            status.HTTP_201_CREATED,
        )


class SalaryStructureDetailAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign", "payroll.generate")

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        try:
            structure_id = self.parse_int(
                request.data.get("structure_id"), "structure_id",
            )
        except ValueError as exc:
            return self.failure(str(exc))

        structure = SalaryStructure.objects.filter(
            id=structure_id,
            organization=organization,
        ).prefetch_related("components__salary_component").first()

        if not structure:
            return self.failure(
                "Salary structure not found.",
                status.HTTP_404_NOT_FOUND,
            )

        return self.success(
            "Salary structure fetched.",
            SalaryStructureSerializer(structure).data,
        )


class SalaryStructureUpdateAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign", "payroll.generate")

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        try:
            structure_id = self.parse_int(
                request.data.get("structure_id"), "structure_id",
            )
        except ValueError as exc:
            return self.failure(str(exc))

        structure = SalaryStructure.objects.filter(
            id=structure_id,
            organization=organization,
        ).first()

        if not structure:
            return self.failure(
                "Salary structure not found.",
                status.HTTP_404_NOT_FOUND,
            )

        # ---- STEP 1: validate header (NO SAVE) ----
        header_data = {
            k: v for k, v in request.data.items()
            if k in {"name", "code", "description", "is_active",
                     "apply_pf", "apply_esi", "apply_pt", "apply_lwf"}          # batch 46
        }

        serializer = SalaryStructureSerializer(
            structure, data=header_data, partial=True,
            context={"organization": organization, "request": request},
        )
        if not serializer.is_valid():
            return self.failure(
                "Invalid salary structure.",
                errors=serializer.errors,
            )

        # ---- STEP 2: validate components if provided (NO SAVE) ----
        components_data = request.data.get("components", None)
        comp_serializer = None

        if components_data is not None:
            if not isinstance(components_data, list):
                return self.failure("components must be a list.")

            comp_serializer = SalaryStructureComponentInputSerializer(
                data=components_data,
                many=True,
                context={"organization": organization},
            )
            if not comp_serializer.is_valid():
                return self.failure(
                    "Invalid structure components.",
                    errors=comp_serializer.errors,
                )

            seen = set()
            for entry in comp_serializer.validated_data:
                cid = entry["salary_component"]
                if cid in seen:
                    return self.failure(
                        f"Duplicate component ID {cid} in structure.",
                    )
                seen.add(cid)

            if sum(1 for e in comp_serializer.validated_data if e.get("is_balancing")) > 1:
                return self.failure("Only one component can be the balancing component.")

        # ---- STEP 3: all validations passed — NOW save ----
        old_data = SalaryStructureSerializer(structure).data

        structure = serializer.save(updated_by=request.user)

        if comp_serializer is not None:
            structure.components.all().delete()
            for comp_data in comp_serializer.validated_data:
                SalaryStructureComponent.objects.create(
                    salary_structure=structure,
                    salary_component_id=comp_data["salary_component"],
                    amount=comp_data.get("amount"),
                    percentage=comp_data.get("percentage"),
                    is_balancing=comp_data.get("is_balancing", False),
                )

        self.audit(
            request=request,
            user=request.user,
            action="UPDATE",
            module="PAYROLL",
            object_type="SalaryStructure",
            object_id=structure.id,
            description=f"Salary structure updated: {structure.name}.",
            old_data=old_data,
            new_data=SalaryStructureSerializer(structure).data,
        )

        return self.success(
            "Salary structure updated.",
            SalaryStructureSerializer(structure).data,
        )


class SalaryStructureDeactivateAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign", "payroll.generate")

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        try:
            structure_id = self.parse_int(
                request.data.get("structure_id"), "structure_id",
            )
        except ValueError as exc:
            return self.failure(str(exc))

        structure = SalaryStructure.objects.filter(
            id=structure_id,
            organization=organization,
        ).first()

        if not structure:
            return self.failure(
                "Salary structure not found.",
                status.HTTP_404_NOT_FOUND,
            )

        if not structure.is_active:
            return self.failure("Salary structure is already inactive.")

        structure.is_active = False
        structure.updated_by = request.user
        structure.save(update_fields=["is_active", "updated_by", "updated_at"])

        self.audit(
            request=request,
            user=request.user,
            action="UPDATE",
            module="PAYROLL",
            object_type="SalaryStructure",
            object_id=structure.id,
            description=f"Salary structure deactivated: {structure.name}.",
            new_data={"is_active": False},
        )

        return self.success("Salary structure deactivated.")


# =========================================================
# =========================================================
# ORG ADMIN — SALARY ASSIGNMENTS (5 endpoints)
# =========================================================
# =========================================================

class SalaryAssignmentListAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign", "payroll.view_all")

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        queryset = EmployeeSalaryAssignment.objects.filter(
            organization=organization,
        ).select_related("employee", "salary_structure")

        employee_id = request.data.get("employee_id")
        if employee_id:
            queryset = queryset.filter(employee_id=employee_id)

        as_of_date_raw = request.data.get("as_of_date")
        if as_of_date_raw:
            try:
                as_of = self.parse_date(as_of_date_raw, "as_of_date")
            except ValueError as exc:
                return self.failure(str(exc))

            if as_of is None:
                return self.failure("as_of_date is required.")

            queryset = queryset.filter(
                effective_from__lte=as_of,
            ).filter(
                Q(effective_to__isnull=True) | Q(effective_to__gte=as_of)
            )

        queryset = queryset.order_by("-effective_from")

        _rows, _pagination = page_or_cap(request, queryset)  # batch 52: page / safety cap
        serializer = EmployeeSalaryAssignmentSerializer(_rows, many=True)
        _resp = self.success("Salary assignments fetched.", serializer.data)
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp


class SalaryAssignmentCreateAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        data = request.data.copy()
        data.pop("organization_id", None)

        serializer = EmployeeSalaryAssignmentSerializer(
            data=data,
            context={"organization": organization, "request": request},
        )
        if not serializer.is_valid():
            return self.failure(
                "Invalid salary assignment.",
                errors=serializer.errors,
            )

        assignment = serializer.save(
            organization=organization,
            assigned_by=request.user,
        )

        self.audit(
            request=request,
            user=request.user,
            action="CREATE",
            module="PAYROLL",
            object_type="EmployeeSalaryAssignment",
            object_id=assignment.id,
            description=(
                f"Salary assignment created for "
                f"{assignment.employee.employee_code} → "
                f"{assignment.salary_structure.name}."
            ),
            new_data=EmployeeSalaryAssignmentSerializer(assignment).data,
        )

        return self.success(
            "Salary assignment created.",
            EmployeeSalaryAssignmentSerializer(assignment).data,
            status.HTTP_201_CREATED,
        )


class SalaryAssignmentUpdateAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        try:
            assignment_id = self.parse_int(
                request.data.get("assignment_id"), "assignment_id",
            )
        except ValueError as exc:
            return self.failure(str(exc))

        assignment = EmployeeSalaryAssignment.objects.filter(
            id=assignment_id,
            organization=organization,
        ).first()

        if not assignment:
            return self.failure(
                "Salary assignment not found.",
                status.HTTP_404_NOT_FOUND,
            )

        # ---- Guard: block structural edits on assignments already
        #      used in a FINALIZED payroll run ----
        overlap_end = assignment.effective_to or date_type.max
        used_in_finalized = PayrollRecord.objects.filter(
            organization=organization,
            employee=assignment.employee,
            payroll_run__status="FINALIZED",
            payroll_run__period_start__lte=overlap_end,
            payroll_run__period_end__gte=assignment.effective_from,
        ).exists()

        if used_in_finalized:
            structural_fields = {"salary_structure", "effective_from"}
            attempted = structural_fields & set(request.data.keys())
            if attempted:
                return self.failure(
                    "Cannot change salary_structure or effective_from on "
                    "an assignment already used in a finalized payroll "
                    "run. Close this assignment (set effective_to) and "
                    "create a new assignment for the revision.",
                )

        old_data = EmployeeSalaryAssignmentSerializer(assignment).data

        data = request.data.copy()
        data.pop("assignment_id", None)
        data.pop("organization_id", None)

        serializer = EmployeeSalaryAssignmentSerializer(
            assignment, data=data, partial=True,
            context={"organization": organization, "request": request},
        )
        if not serializer.is_valid():
            return self.failure(
                "Invalid salary assignment.",
                errors=serializer.errors,
            )

        assignment = serializer.save()

        self.audit(
            request=request,
            user=request.user,
            action="UPDATE",
            module="PAYROLL",
            object_type="EmployeeSalaryAssignment",
            object_id=assignment.id,
            description=(
                f"Salary assignment updated for "
                f"{assignment.employee.employee_code}."
            ),
            old_data=old_data,
            new_data=EmployeeSalaryAssignmentSerializer(assignment).data,
        )

        return self.success(
            "Salary assignment updated.",
            EmployeeSalaryAssignmentSerializer(assignment).data,
        )


class SalaryAssignmentBulkAssignAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        employee_ids = request.data.get("employee_ids")
        if not isinstance(employee_ids, list) or not employee_ids:
            return self.failure("employee_ids must be a non-empty list.")

        try:
            structure_id = self.parse_int(
                request.data.get("salary_structure_id"),
                "salary_structure_id",
            )
            effective_from = self.parse_date(
                request.data.get("effective_from"), "effective_from",
            )
            if effective_from is None:
                return self.failure("effective_from is required.")

            effective_to_raw = request.data.get("effective_to")
            effective_to = (
                self.parse_date(effective_to_raw, "effective_to")
                if effective_to_raw else None
            )

            # Batch 3: one agreed package for every selected employee (optional).
            raw_ctc = request.data.get("annual_ctc")
            raw_gross = request.data.get("monthly_gross")
            annual_ctc = self.parse_decimal(raw_ctc, "annual_ctc") if raw_ctc not in (None, "") else None
            monthly_gross = self.parse_decimal(raw_gross, "monthly_gross") if raw_gross not in (None, "") else None
        except ValueError as exc:
            return self.failure(str(exc))

        try:
            created = bulk_assign_salary(
                annual_ctc=annual_ctc,
                monthly_gross=monthly_gross,
                organization=organization,
                employee_ids=employee_ids,
                salary_structure_id=structure_id,
                effective_from=effective_from,
                effective_to=effective_to,
                reason=request.data.get("reason"),
                assigned_by=request.user,
            )
        except ValueError as exc:
            return self.failure(str(exc))
        except Exception:
            return self.failure(
                "Unable to bulk assign salary.",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return self.success(
            f"Salary assigned to {len(created)} employee(s).",
            {
                "created_count": len(created),
                "assignments": EmployeeSalaryAssignmentSerializer(
                    created, many=True,
                ).data,
            },
            status.HTTP_201_CREATED,
        )


class SalaryAssignmentBulkCloseAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        assignment_ids = request.data.get("assignment_ids")
        if not isinstance(assignment_ids, list) or not assignment_ids:
            return self.failure("assignment_ids must be a non-empty list.")

        try:
            effective_to = self.parse_date(
                request.data.get("effective_to"), "effective_to",
            )
            if effective_to is None:
                return self.failure("effective_to is required.")
        except ValueError as exc:
            return self.failure(str(exc))

        try:
            closed = bulk_close_salary_assignments(
                organization=organization,
                assignment_ids=assignment_ids,
                effective_to=effective_to,
                closed_by=request.user,
            )
        except ValueError as exc:
            return self.failure(str(exc))
        except Exception:
            return self.failure(
                "Unable to bulk close assignments.",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        return self.success(
            f"{len(closed)} salary assignment(s) closed.",
            {
                "closed_count": len(closed),
                "assignments": EmployeeSalaryAssignmentSerializer(
                    closed, many=True,
                ).data,
            },
        )


# =========================================================
# =========================================================
# ORG ADMIN — PAYROLL RUNS (6 endpoints)
# =========================================================
# =========================================================

class PayrollRunPreviewAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.generate",)

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        period_start_raw = request.data.get("period_start")
        period_end_raw = request.data.get("period_end")
        reference_month = request.data.get("reference_month")
        use_current_cycle = request.data.get("use_current_cycle", False)

        has_start = bool(period_start_raw)
        has_end = bool(period_end_raw)

        # ---- Strict mode detection ----
        if has_start and has_end:
            # Explicit dates
            try:
                period_start = self.parse_date(period_start_raw, "period_start")
                period_end = self.parse_date(period_end_raw, "period_end")
            except ValueError as exc:
                return self.failure(str(exc))
            if period_start is None or period_end is None:
                return self.failure("Invalid dates.")
            if period_end < period_start:
                return self.failure(
                    "period_end cannot be before period_start.",
                )

        elif has_start or has_end:
            # Only one date supplied — reject
            return self.failure(
                "Provide both period_start and period_end, "
                "or neither (for auto-cycle).",
            )

        else:
            # Auto-cycle: reference_month OR use_current_cycle
            settings_obj = PayrollSettings.objects.filter(
                organization=organization,
            ).first()
            if not settings_obj:
                return self.failure(
                    "Payroll settings not configured. Set "
                    "cycle_start_day before using auto-period.",
                )

            reference = reference_month if reference_month else None
            if not use_current_cycle and not reference:
                return self.failure(
                    "Provide period_start + period_end, "
                    "or reference_month, or use_current_cycle=true.",
                )

            try:
                period_start, period_end = compute_cycle_period(
                    cycle_start_day=settings_obj.cycle_start_day,
                    reference=reference,
                )
            except ValueError as exc:
                return self.failure(str(exc))

        # ---- Rest of the preview logic unchanged ----
        employees = Employee.objects.filter(
            organization=organization,
            is_active=True,
            employment_status__in=["ACTIVE", "ON_LEAVE"],
        ).select_related("work_state").order_by("id")

        previews = []
        errors = []
        total_gross = Decimal("0.00")
        total_deductions = Decimal("0.00")
        total_net = Decimal("0.00")
        review_count = 0

        for employee in employees.iterator():
            try:
                data = compute_payslip_data(
                    employee=employee,
                    organization=organization,
                    period_start=period_start,
                    period_end=period_end,
                )
            except ValueError as exc:
                errors.append({
                    "employee_id": employee.id,
                    "employee_code": employee.employee_code,
                    "employee_name": (
                        f"{employee.first_name} {employee.last_name}".strip()
                    ),
                    "message": str(exc),
                })
                continue

            if data["requires_review"]:
                review_count += 1

            total_gross += data["gross_earnings"]
            total_deductions += data["total_deductions"]
            total_net += data["net"]

            previews.append({
                "employee_id": employee.id,
                "employee_code": employee.employee_code,
                "employee_name": (
                    f"{employee.first_name} {employee.last_name}".strip()
                ),
                "present_days": str(data["present_days"]),
                "half_days": str(data["half_days"]),
                "absent_days": str(data["absent_days"]),
                "paid_leave_days": str(data["paid_leave_days"]),
                "unpaid_leave_days": str(data["unpaid_leave_days"]),
                "holiday_days": str(data["holiday_days"]),
                "weekly_off_days": str(data["weekly_off_days"]),
                "overtime_hours": str(data["overtime_hours"]),
                "late_minutes": data.get("late_minutes", 0),
                "gross_earnings": str(data["gross_earnings"]),
                "total_deductions": str(data["total_deductions"]),
                "net": str(data["net"]),
                "requires_review": data["requires_review"],
                "line_items": data["line_items"],
            })

        return self.success(
            "Payroll preview generated.",
            {
                "period_start": str(period_start),
                "period_end": str(period_end),
                "total_employees": len(previews),
                "employees_requiring_review": review_count,
                "total_gross": str(total_gross),
                "total_deductions": str(total_deductions),
                "total_net": str(total_net),
                "errors": errors,
                "employees": previews,
            },
        )


class PayrollRunCreateAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.generate",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        data = request.data.copy()
        data.pop("organization_id", None)

        serializer = PayrollRunSerializer(
            data=data,
            context={"organization": organization, "request": request},
        )
        if not serializer.is_valid():
            return self.failure(
                "Invalid payroll run.", errors=serializer.errors,
            )

        run = PayrollRun.objects.create(
            organization=organization,
            period_start=serializer.validated_data["period_start"],
            period_end=serializer.validated_data["period_end"],
            status="DRAFT",
            created_by=request.user,
        )

        self.audit(
            request=request,
            user=request.user,
            action="CREATE",
            module="PAYROLL",
            object_type="PayrollRun",
            object_id=run.id,
            description=(
                f"Payroll run created (DRAFT) for "
                f"{run.period_start} to {run.period_end}."
            ),
            new_data={
                "period_start": str(run.period_start),
                "period_end": str(run.period_end),
                "status": run.status,
            },
        )

        return self.success(
            "Payroll run created.",
            PayrollRunSerializer(run).data,
            status.HTTP_201_CREATED,
        )


class PayrollRunListAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.view_all", "payroll.generate", "payroll.finalize")

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        queryset = PayrollRun.objects.filter(organization=organization)

        run_status = request.data.get("status")
        if run_status:
            queryset = queryset.filter(status=run_status)

        queryset = queryset.order_by("-period_start")

        _rows, _pagination = page_or_cap(request, queryset)  # batch 52: page / safety cap
        serializer = PayrollRunSerializer(_rows, many=True)
        _resp = self.success("Payroll runs fetched.", serializer.data)
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp


class PayrollRunDetailAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.view_all", "payroll.generate", "payroll.finalize")

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        try:
            run_id = self.parse_int(
                request.data.get("payroll_run_id"), "payroll_run_id",
            )
        except ValueError as exc:
            return self.failure(str(exc))

        run = PayrollRun.objects.filter(
            id=run_id, organization=organization,
        ).prefetch_related(
            "records__line_items",
            "records__payments",
            "records__employee",
        ).first()

        if not run:
            return self.failure(
                "Payroll run not found.", status.HTTP_404_NOT_FOUND,
            )

        # Attach records to the run data
        run_data = PayrollRunSerializer(run).data
        records = run.records.select_related("employee").prefetch_related(
            "line_items", "payments",
        ).order_by(Length("employee__employee_code"), "employee__employee_code")
        run_data["records"] = PayrollRecordSerializer(records, many=True).data

        return self.success("Payroll run fetched.", run_data)


class PayrollRunGenerateAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.generate",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        try:
            run_id = self.parse_int(
                request.data.get("payroll_run_id"), "payroll_run_id",
            )
        except ValueError as exc:
            return self.failure(str(exc))

        run = PayrollRun.objects.filter(
            id=run_id, organization=organization,
        ).first()

        if not run:
            return self.failure(
                "Payroll run not found.", status.HTTP_404_NOT_FOUND,
            )

        try:
            result = generate_payroll(
                payroll_run=run,
                generated_by=request.user,
            )
        except ValueError as exc:
            return self.failure(str(exc))
        except Exception:
            return self.failure(
                "Unable to generate payroll.",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        run = result["payroll_run"]

        return self.success(
            (
                f"Payroll generated. "
                f"{result['generated_count']} generated, "
                f"{result['skipped_count']} skipped, "
                f"{result['error_count']} errors."
            ),
            {
                "payroll_run_id": run.id,
                "status": run.status,
                "generated_count": result["generated_count"],
                "skipped_count": result["skipped_count"],
                "error_count": result["error_count"],
                "errors": result["errors"],
                "totals": {
                    "total_employees": run.total_employees,
                    "total_gross": str(run.total_gross),
                    "total_deductions": str(run.total_deductions),
                    "total_net": str(run.total_net),
                },
            },
        )

def _payroll_snapshot(run):
    """What the maker asked to finalise; the checker must see the same numbers."""
    from django.db.models import Count, Max, Sum
    agg = PayrollRecord.objects.filter(payroll_run=run).aggregate(
        n=Count("id"), net=Sum("net"), changed=Max("updated_at"))
    return {"records": agg["n"] or 0, "net_total": str(agg["net"] or 0),
            "changed": agg["changed"].isoformat() if agg["changed"] else None, "status": run.status}


def notify_payroll_finalized(run):
    """Payslip notifications after a run is finalised."""
    # Only GENERATED records correspond to actual payslips.
    # SKIPPED and ERROR records are not payslips and should not notify.
    finalized_records = (
        PayrollRecord.objects
        .filter(payroll_run=run, generation_status="GENERATED")
        .select_related("employee__user", "payroll_run")
    )
    for record in finalized_records:
        emp = record.employee
        if not emp.user_id or not emp.user or not emp.user.is_active:
            continue
        period_label = record.payroll_run.period_start.strftime("%B %Y")
        # Defensive closure capture — bind values to locals.
        _user, _record_id, _period_label, _net_amount = emp.user, record.id, period_label, record.net
        transaction.on_commit(lambda u=_user, rid=_record_id, pl=_period_label, na=_net_amount: notify(
            users=u,
            event_code="PAYSLIP_FINALIZED",
            title="Your payslip is ready",
            body=f"Your payslip for {pl} is available. Net pay: ₹{na}.",
            reference_type="payroll_record",
            reference_id=rid,
            priority="HIGH",
        ))


def confirm_payroll_finalize(request, organization, run, req):
    """
    Batch 28 maker-checker: the checker confirms the maker's request.
    Raises ApprovalError / ValueError. Returns the finalised run.
    """
    from app.approvals import engine as approvals
    approvals.checker_allowed(request, organization, req)
    if req.payload != _payroll_snapshot(run):
        approvals.cancel_open(organization, "PAYROLL_FINALIZE", run.id, request.user,
                              "The run changed after finalisation was requested.")
        raise ValueError("The payroll run changed after finalisation was requested; ask again.")
    run = finalize_payroll(run, finalized_by=request.user)
    approvals.checker_decide(request, req, True)
    return run


class PayrollRunFinalizeAPIView(PayrollBaseAPIView):
    """
    perm payroll.finalize. Batch 28: with the PAYROLL_FINALIZE workflow at 2
    levels the first call only asks for finalisation (maker); a different
    person with payroll.finalize calls it again (or approvals/review/) to
    confirm (checker).
    """
    required_perms = ("payroll.finalize",)

    @transaction.atomic
    def post(self, request):
        from app.approvals import engine as approvals

        organization, err = self.get_organization(request)
        if err:
            return err

        try:
            run_id = self.parse_int(
                request.data.get("payroll_run_id"), "payroll_run_id",
            )
        except ValueError as exc:
            return self.failure(str(exc))

        run = PayrollRun.objects.filter(
            id=run_id, organization=organization,
        ).first()

        if not run:
            return self.failure(
                "Payroll run not found.", status.HTTP_404_NOT_FOUND,
            )

        req = approvals.open_request(organization, "PAYROLL_FINALIZE", run.id, lock=True)
        sid = transaction.savepoint()
        try:
            if req is not None:
                run = confirm_payroll_finalize(request, organization, run, req)
            elif approvals.levels_for(organization, "PAYROLL_FINALIZE") >= 2:
                # Maker: prove the run can be finalised, then roll that back and ask.
                check = transaction.savepoint()
                finalize_payroll(run, finalized_by=request.user)
                transaction.savepoint_rollback(check)
                run.refresh_from_db()
                req, _ = approvals.maker_request(
                    request, organization, "PAYROLL_FINALIZE", run.id,
                    summary=f"Payroll {run.period_start:%b %Y} ({run.period_start} to {run.period_end})",
                    payload=_payroll_snapshot(run),
                )
                approvals.notify_final_approvers(organization, req)
                return self.success(
                    "Finalisation requested. Another person with payroll.finalize must confirm it.",
                    PayrollRunSerializer(run).data,
                )
            else:
                run = finalize_payroll(run, finalized_by=request.user)
        except approvals.ApprovalError as exc:
            transaction.savepoint_rollback(sid)
            return self.failure(str(exc), exc.http_status)
        except ValueError as exc:
            if "changed after finalisation" in str(exc):
                transaction.savepoint_commit(sid)   # keep the cancelled stale request
            else:
                transaction.savepoint_rollback(sid)
            return self.failure(str(exc))
        except Exception:
            transaction.savepoint_rollback(sid)
            return self.failure(
                "Unable to finalize payroll.",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        notify_payroll_finalized(run)
        return self.success(
            "Payroll finalized.",
            PayrollRunSerializer(run).data,
        )


# =========================================================
# =========================================================
# ORG ADMIN — PAYROLL RECORDS (2 endpoints)
# =========================================================
# =========================================================

class PayrollRecordListAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.view_all", "payroll.generate", "payroll.finalize")

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        queryset = PayrollRecord.objects.filter(
            organization=organization,
        ).select_related(
            "employee", "payroll_run",
        ).prefetch_related("line_items", "payments")

        payroll_run_id = request.data.get("payroll_run_id")
        if payroll_run_id:
            queryset = queryset.filter(payroll_run_id=payroll_run_id)

        employee_id = request.data.get("employee_id")
        if employee_id:
            queryset = queryset.filter(employee_id=employee_id)

        payment_status = request.data.get("payment_status")
        if payment_status:
            queryset = queryset.filter(payment_status=payment_status)

        generation_status = request.data.get("generation_status")
        if generation_status:
            queryset = queryset.filter(generation_status=generation_status)

        queryset = queryset.order_by(
            "-payroll_run__period_start", "employee__employee_code",
        )

        _rows, _pagination = page_or_cap(request, queryset)  # batch 52: page / safety cap
        serializer = PayrollRecordSerializer(_rows, many=True)
        _resp = self.success("Payroll records fetched.", serializer.data)
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp


class PayrollRecordUpdateDeductionsAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.generate",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        try:
            record_id = self.parse_int(
                request.data.get("payroll_record_id"), "payroll_record_id",
            )
        except ValueError as exc:
            return self.failure(str(exc))

        record = PayrollRecord.objects.filter(
            id=record_id, organization=organization,
        ).first()

        if not record:
            return self.failure(
                "Payroll record not found.", status.HTTP_404_NOT_FOUND,
            )

        tds_raw = request.data.get("tds")
        other_deductions_raw = request.data.get("other_deductions")
        review_notes = request.data.get("review_notes")
        recompute_raw = request.data.get("recompute", False)

        tds = None
        if tds_raw is not None:
            try:
                tds = self.parse_decimal(tds_raw, "tds")
            except ValueError as exc:
                return self.failure(str(exc))

        other_deductions = None
        if other_deductions_raw is not None:
            try:
                other_deductions = self.parse_decimal(
                    other_deductions_raw, "other_deductions",
                )
            except ValueError as exc:
                return self.failure(str(exc))

        try:
            recompute = self.parse_bool(recompute_raw, "recompute")
        except ValueError as exc:
            return self.failure(str(exc))

        if (
            tds is None
            and other_deductions is None
            and not review_notes
            and not recompute
        ):
            return self.failure(
                "Provide at least one of tds, other_deductions, "
                "review_notes, or recompute=true."
            )

        try:
            if recompute:
                record = recompute_payroll_record(
                    record=record,
                    recomputed_by=request.user,
                )

            if (
                tds is not None
                or other_deductions is not None
                or review_notes is not None
            ):
                record = update_payroll_record_deductions(
                    record=record,
                    tds=tds,
                    other_deductions=other_deductions,
                    review_notes=review_notes,
                    updated_by=request.user,
                )
        except ValueError as exc:
            return self.failure(str(exc))
        except Exception:
            return self.failure(
                "Unable to update payroll record.",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        record.refresh_from_db()

        return self.success(
            "Payroll record updated.",
            PayrollRecordSerializer(record).data,
        )


# =========================================================
# =========================================================
# ORG ADMIN — PAYMENTS (3 endpoints)
# =========================================================
# =========================================================

class PaymentRecordAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.finalize",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        try:
            record_id = self.parse_int(
                request.data.get("payroll_record_id"), "payroll_record_id",
            )
            amount = self.parse_decimal(request.data.get("amount"), "amount")
            payment_date = self.parse_date(
                request.data.get("payment_date"), "payment_date",
            )
            if payment_date is None:
                return self.failure("payment_date is required.")
        except ValueError as exc:
            return self.failure(str(exc))

        record = PayrollRecord.objects.filter(
            id=record_id, organization=organization,
        ).first()

        if not record:
            return self.failure(
                "Payroll record not found.", status.HTTP_404_NOT_FOUND,
            )

        payment_mode = request.data.get("payment_mode", "BANK_TRANSFER")

        from app.disbursements.services import PayoutConflict

        try:
            payment = record_payment(
                payroll_record=record,
                amount=amount,
                payment_date=payment_date,
                payment_mode=payment_mode,
                transaction_reference=request.data.get("transaction_reference"),
                notes=request.data.get("notes"),
                recorded_by=request.user,
            )
        except PayoutConflict as exc:
            return self.failure(str(exc.detail), status.HTTP_409_CONFLICT)
        except ValueError as exc:
            return self.failure(str(exc))
        except Exception:
            return self.failure(
                "Unable to record payment.",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        record.refresh_from_db()

        # ---- Notify employee that payment was recorded ----
        emp = record.employee
        if emp.user_id and emp.user and emp.user.is_active:
            payment_mode_display = dict(
                PayrollPayment.PAYMENT_MODE_CHOICES
            ).get(payment.payment_mode, payment.payment_mode)

            period_label = record.payroll_run.period_start.strftime("%B %Y")

            _user = emp.user
            _record_id = record.id
            _amount = amount
            _period_label = period_label
            _payment_mode = payment_mode_display
            _remaining = record.net - record.paid_amount

            transaction.on_commit(lambda u=_user, rid=_record_id, amt=_amount, pl=_period_label, pm=_payment_mode, rem=_remaining: notify(
                users=u,
                event_code="PAYMENT_RECORDED",
                title="Payment received",
                body=(
                    f"₹{amt} has been paid to you for {pl} via {pm}. "
                    f"Remaining balance: ₹{rem}."
                ),
                reference_type="payroll_record",
                reference_id=rid,
                priority="HIGH",
            ))

        return self.success(
            "Payment recorded.",
            {
                "payment": PayrollPaymentSerializer(payment).data,
                "record_status": {
                    "payroll_record_id": record.id,
                    "net": str(record.net),
                    "paid_amount": str(record.paid_amount),
                    "remaining": str(record.net - record.paid_amount),
                    "payment_status": record.payment_status,
                },
            },
            status.HTTP_201_CREATED,
        )


class PaymentBulkRecordForRunAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.finalize",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        try:
            run_id = self.parse_int(
                request.data.get("payroll_run_id"), "payroll_run_id",
            )
            payment_date = self.parse_date(
                request.data.get("payment_date"), "payment_date",
            )
            if payment_date is None:
                return self.failure("payment_date is required.")
        except ValueError as exc:
            return self.failure(str(exc))

        run = PayrollRun.objects.filter(
            id=run_id, organization=organization,
        ).first()

        if not run:
            return self.failure(
                "Payroll run not found.", status.HTTP_404_NOT_FOUND,
            )

        employee_ids = request.data.get("employee_ids")
        if employee_ids is not None:
            if not isinstance(employee_ids, list) or not employee_ids:
                return self.failure(
                    "employee_ids must be a non-empty list when provided."
                )

        try:
            result = bulk_record_payment_for_run(
                payroll_run=run,
                payment_date=payment_date,
                payment_mode=request.data.get("payment_mode", "BANK_TRANSFER"),
                transaction_reference=request.data.get("transaction_reference"),
                notes=request.data.get("notes"),
                recorded_by=request.user,
                employee_ids=employee_ids,
            )
        except ValueError as exc:
            return self.failure(str(exc))
        except Exception:
            return self.failure(
                "Unable to record bulk payment.",
                status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # ---- Notify each employee whose payment was recorded ----
        for payment in result["payments"]:
            record = payment.payroll_record
            emp = record.employee

            if not emp.user_id or not emp.user or not emp.user.is_active:
                continue

            payment_mode_display = dict(
                PayrollPayment.PAYMENT_MODE_CHOICES
            ).get(payment.payment_mode, payment.payment_mode)

            period_label = record.payroll_run.period_start.strftime("%B %Y")

            _user = emp.user
            _record_id = record.id
            _amount = payment.amount
            _period_label = period_label
            _payment_mode = payment_mode_display

            # Refresh record to get the latest paid_amount after this payment
            # (record_payment already updated it inside the service)
            _remaining = record.net - record.paid_amount

            transaction.on_commit(lambda u=_user, rid=_record_id, amt=_amount, pl=_period_label, pm=_payment_mode, rem=_remaining: notify(
                users=u,
                event_code="PAYMENT_RECORDED",
                title="Payment received",
                body=(
                    f"₹{amt} has been paid to you for {pl} via {pm}. "
                    f"Remaining balance: ₹{rem}."
                ),
                reference_type="payroll_record",
                reference_id=rid,
                priority="HIGH",
            ))

        return self.success(
            (
                f"{result['payments_recorded']} payment(s) recorded, "
                f"{len(result['errors'])} failed."
            ),
            {
                "payroll_run_id": run.id,
                "payments_recorded": result["payments_recorded"],
                "failed_count": len(result["errors"]),
                "errors": result["errors"],
                "payments": PayrollPaymentSerializer(
                    result["payments"], many=True,
                ).data,
            },
            status.HTTP_201_CREATED,
        )


class PaymentListAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.view_all", "payroll.generate", "payroll.finalize")

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        queryset = PayrollPayment.objects.filter(
            organization=organization,
        ).select_related(
            "payroll_record__employee", "recorded_by",
        )

        payroll_record_id = request.data.get("payroll_record_id")
        if payroll_record_id:
            queryset = queryset.filter(payroll_record_id=payroll_record_id)

        payroll_run_id = request.data.get("payroll_run_id")
        if payroll_run_id:
            queryset = queryset.filter(
                payroll_record__payroll_run_id=payroll_run_id,
            )

        employee_id = request.data.get("employee_id")
        if employee_id:
            queryset = queryset.filter(payroll_record__employee_id=employee_id)

        queryset = queryset.order_by("-payment_date", "-created_at")

        _rows, _pagination = page_or_cap(request, queryset)  # batch 52: page / safety cap
        serializer = PayrollPaymentSerializer(_rows, many=True)
        _resp = self.success("Payments fetched.", serializer.data)
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp



# =========================================================
# ADMIN — DOWNLOAD PAYSLIP
# =========================================================

class PayrollPayslipDownloadAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.view_all", "payroll.generate", "payroll.finalize")

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        try:
            record_id = self.parse_int(
                request.data.get("payroll_record_id"),
                "payroll_record_id",
            )
        except ValueError as exc:
            return self.failure(str(exc))

        payroll_record = PayrollRecord.objects.filter(
            id=record_id,
            organization=organization,
            payroll_run__status="FINALIZED",
            generation_status="GENERATED",
        ).select_related(
            "employee",
            "organization",
            "payroll_run",
        ).prefetch_related(
            "line_items",
            "payments",
        ).first()

        if not payroll_record:
            return self.failure(
                "Payslip not found.",
                status.HTTP_404_NOT_FOUND,
            )

        return download_payslip_response(
            self,
            payroll_record,
        )


# =========================================================
# =========================================================
# EMPLOYEE — SELF-SERVICE (3 endpoints)
# =========================================================
# =========================================================

class MyPayslipListAPIView(PayrollBaseAPIView):

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        employee = self.get_employee(request, organization)
        if not employee:
            return self.failure(
                "No active employee profile is linked to this user.",
                status.HTTP_404_NOT_FOUND,
            )

        # Only FINALIZED runs are visible to employees
        queryset = PayrollRecord.objects.filter(
            organization=organization,
            employee=employee,
            payroll_run__status="FINALIZED",
            generation_status="GENERATED",
        ).select_related(
            "payroll_run", "employee",
        ).prefetch_related(
            "line_items", "payments",
        ).order_by("-payroll_run__period_start")
        if request.data.get("financial_year") not in (None, ""):        # batch 65: April - March
            from .services.salary_statement import StatementError, fy_range, parse_fy
            try:
                _fy = parse_fy(request.data.get("financial_year"))
            except StatementError as exc:
                return self.failure(str(exc))
            queryset = queryset.filter(payroll_run__period_start__range=fy_range(_fy))

        _rows, _pagination = page_or_cap(request, queryset)  # batch 52: page / safety cap
        serializer = PayrollRecordSerializer(_rows, many=True)
        _resp = self.success("Your payslips fetched.", serializer.data)
        if _pagination:
            _resp.data["pagination"] = _pagination
        return _resp


class MyPayslipDetailAPIView(PayrollBaseAPIView):

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        employee = self.get_employee(request, organization)
        if not employee:
            return self.failure(
                "No active employee profile is linked to this user.",
                status.HTTP_404_NOT_FOUND,
            )

        try:
            record_id = self.parse_int(
                request.data.get("payroll_record_id"), "payroll_record_id",
            )
        except ValueError as exc:
            return self.failure(str(exc))

        record = PayrollRecord.objects.filter(
            id=record_id,
            organization=organization,
            employee=employee,
            payroll_run__status="FINALIZED",
            generation_status="GENERATED",
        ).select_related(
            "payroll_run", "employee",
        ).prefetch_related(
            "line_items", "payments",
        ).first()

        if not record:
            return self.failure(
                "Payslip not found.", status.HTTP_404_NOT_FOUND,
            )

        return self.success(
            "Payslip fetched.",
            PayrollRecordSerializer(record).data,
        )


class MySalaryAssignmentAPIView(PayrollBaseAPIView):

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        employee = self.get_employee(request, organization)
        if not employee:
            return self.failure(
                "No active employee profile is linked to this user.",
                status.HTTP_404_NOT_FOUND,
            )

        today = timezone.localdate()

        assignment = EmployeeSalaryAssignment.objects.filter(
            organization=organization,
            employee=employee,
            effective_from__lte=today,
        ).filter(
            Q(effective_to__isnull=True) | Q(effective_to__gte=today)
        ).select_related("salary_structure").order_by("-effective_from").first()

        if not assignment:
            return self.failure(
                "No active salary assignment found.",
                status.HTTP_404_NOT_FOUND,
            )

        return self.success(
            "Your salary assignment fetched.",
            EmployeeSalaryAssignmentSerializer(assignment).data,
        )


# =========================================================
# EMPLOYEE — DOWNLOAD OWN PAYSLIP
# =========================================================

class MyPayslipDownloadAPIView(PayrollBaseAPIView):

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        employee = self.get_employee(request, organization)

        if not employee:
            return self.failure(
                "No active employee profile is linked to this user.",
                status.HTTP_404_NOT_FOUND,
            )

        try:
            record_id = self.parse_int(
                request.data.get("payroll_record_id"),
                "payroll_record_id",
            )
        except ValueError as exc:
            return self.failure(str(exc))

        payroll_record = PayrollRecord.objects.filter(
            id=record_id,
            organization=organization,
            employee=employee,
            payroll_run__status="FINALIZED",
            generation_status="GENERATED",
        ).select_related(
            "employee",
            "organization",
            "payroll_run",
        ).prefetch_related(
            "line_items",
            "payments",
        ).first()

        if not payroll_record:
            return self.failure(
                "Payslip not found.",
                status.HTTP_404_NOT_FOUND,
            )

        return download_payslip_response(
            self,
            payroll_record,
        )


# =========================================================
# PAYROLL CALCULATOR  (read-only what-if, nothing is saved)
#
# 1) payroll/services/__init__.py  - export the new function. Add this line
#    AFTER the existing `from .computation import ...` line (it uses
#    computation and common, so it must come after them):
#
#        from .calculator import simulate_payslip
#
#    and, only if that file has an __all__ list, add "simulate_payslip" to it.
#
# 2) payroll/views.py - add simulate_payslip to the EXISTING import block:
#
#        from .services import (
#            compute_cycle_period,
#            compute_payslip_data,
#            ...
#            simulate_payslip,      # <- add
#        )
#
#    then paste the class below anywhere in the file. It uses the same
#    PayrollBaseAPIView helpers as the other views (get_organization,
#    parse_date / parse_int / parse_decimal, success, failure) and the models
#    already imported there (Employee, SalaryStructure, Decimal, status).
#
# 3) payroll/urls.py:
#        from .views import PayrollCalculatorAPIView
#        path("calculator/", PayrollCalculatorAPIView.as_view(), name="payroll-calculator"),
# =========================================================

class PayrollCalculatorAPIView(PayrollBaseAPIView):
    """
    POST /api/payroll/calculator/

    Works out a payslip from day counts typed by the admin, using the same
    rules as a real payroll run. Reads settings; writes nothing.

    Body:
      period_start, period_end          required, YYYY-MM-DD
      employee_id                       optional; required for payslip_mode FULL
      salary_structure_id               optional; if missing, the employee's
                                        assignment for the period is used
      payslip_mode                      optional SIMPLE | FULL (what-if override)
      salary_basis                      optional CALENDAR_DAYS | FIXED_30 |
                                        WORKING_DAYS (what-if override)
      present_days, half_days, absent_days, paid_leave_days,
      unpaid_leave_days, holiday_days, weekly_off_days,
      not_employed_days                 optional numbers, default 0
      working_days                      optional; default = present + half +
                                        absent + paid leave + unpaid leave
      overtime_hours                    optional number, default 0
      late_minutes                      optional whole number, default 0
                                        (deducted only when late deduction is on)
      monthly_gross | annual_ctc        optional (batch 3): use the structure
                                        as a template for this package
    Response data also has "ctc_breakup".
    """

    required_perms = ("salary.assign", "payroll.generate")

    COUNT_KEYS = (
        "present_days",
        "half_days",
        "absent_days",
        "paid_leave_days",
        "unpaid_leave_days",
        "holiday_days",
        "weekly_off_days",
        "not_employed_days",
    )

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err

        data = request.data

        try:
            period_start = self.parse_date(data.get("period_start"), "period_start")
            period_end = self.parse_date(data.get("period_end"), "period_end")
            if period_start is None or period_end is None:
                return self.failure("period_start and period_end are required.")
            if period_end < period_start:
                return self.failure("period_end cannot be before period_start.")

            counts_in = {}
            for key in self.COUNT_KEYS:
                raw = data.get(key)
                counts_in[key] = (
                    self.parse_decimal(raw, key) if raw not in (None, "") else Decimal("0")
                )
            raw_wd = data.get("working_days")
            counts_in["working_days"] = (
                self.parse_decimal(raw_wd, "working_days") if raw_wd not in (None, "") else None
            )

            raw_ot = data.get("overtime_hours")
            overtime_hours = (
                self.parse_decimal(raw_ot, "overtime_hours") if raw_ot not in (None, "") else Decimal("0")
            )
            raw_late = data.get("late_minutes")
            late_minutes = (
                self.parse_int(raw_late, "late_minutes") if raw_late not in (None, "") else 0
            )
            if late_minutes < 0:
                raise ValueError("late_minutes cannot be negative.")

            employee = None
            if data.get("employee_id") not in (None, ""):
                employee_id = self.parse_int(data.get("employee_id"), "employee_id")
                employee = Employee.objects.filter(
                    id=employee_id, organization=organization,
                ).first()
                if employee is None:
                    return self.failure("Employee not found.", status.HTTP_404_NOT_FOUND)

            structure = None
            if data.get("salary_structure_id") not in (None, ""):
                structure_id = self.parse_int(data.get("salary_structure_id"), "salary_structure_id")
                structure = SalaryStructure.objects.filter(
                    id=structure_id, organization=organization,
                ).first()
                if structure is None:
                    return self.failure("Salary structure not found.", status.HTTP_404_NOT_FOUND)

            payslip_mode = str(data.get("payslip_mode") or "").strip().upper() or None
            salary_basis = str(data.get("salary_basis") or "").strip().upper() or None

            raw_gross = data.get("monthly_gross")
            raw_ctc = data.get("annual_ctc")
            monthly_gross = self.parse_decimal(raw_gross, "monthly_gross") if raw_gross not in (None, "") else None
            annual_ctc = self.parse_decimal(raw_ctc, "annual_ctc") if raw_ctc not in (None, "") else None
        except ValueError as exc:
            return self.failure(str(exc))

        try:
            result = simulate_payslip(
                organization=organization,
                period_start=period_start,
                period_end=period_end,
                counts_in=counts_in,
                overtime_hours=overtime_hours,
                late_minutes=late_minutes,
                employee=employee,
                salary_structure=structure,
                payslip_mode=payslip_mode,
                salary_basis=salary_basis,
                monthly_gross=monthly_gross,
                annual_ctc=annual_ctc,
            )
        except ValueError as exc:
            return self.failure(str(exc))

        return self.success("Calculation complete.", result)


# =========================================================
# =========================================================
# ORG ADMIN — SALARY COMPONENTS: detail / update / deactivate (batch 13)
# Only the organization's own components; global ones are read-only.
# =========================================================
# =========================================================

# Fields that decide how a component is calculated. Locked once any salary
# structure uses the component (changing them would break saved amounts).
COMPONENT_LOCKED_FIELDS = (
    "code", "component_type", "calculation_type", "component_role", "percentage_of_component",
)
COMPONENT_EDITABLE_FIELDS = (
    "name", "description", "display_order", "is_taxable", "is_pf_eligible", "is_esi_eligible",
)


class SalaryComponentBaseAPIView(PayrollBaseAPIView):
    required_perms = ("salary.assign", "payroll.generate")

    def get_component(self, request, organization, own_only=True):
        try:
            component_id = self.parse_int(request.data.get("component_id"), "component_id")
        except ValueError as exc:
            return None, self.failure(str(exc))
        component = (
            SalaryComponent.objects.filter(
                Q(organization__isnull=True) | Q(organization=organization), id=component_id,
            ).select_related("organization", "percentage_of_component").first()
        )
        if component is None:
            return None, self.failure("Salary component not found.", status.HTTP_404_NOT_FOUND)
        if own_only and component.organization_id is None:
            return None, self.failure(
                "Global components are managed by the platform and cannot be changed here.",
                status.HTTP_403_FORBIDDEN,
            )
        return component, None

    def usage(self, component, organization):
        structures = (
            SalaryStructure.objects.filter(organization=organization, components__salary_component=component)
            .distinct().order_by("name")
        )
        dependents = SalaryComponent.objects.filter(
            Q(organization__isnull=True) | Q(organization=organization),
            percentage_of_component=component, is_active=True,
        ).order_by("name")
        return {
            "used_in_structures": [
                {"id": s.id, "name": s.name, "code": s.code, "is_active": s.is_active} for s in structures
            ],
            "percentage_dependents": [{"id": c.id, "name": c.name, "code": c.code} for c in dependents],
        }

    def payload(self, component, organization):
        data = SalaryComponentSerializer(component, context={"organization": organization}).data
        usage = self.usage(component, organization)
        data.update(usage)
        data["is_global"] = component.organization_id is None
        data["is_locked"] = bool(usage["used_in_structures"])
        data["locked_fields"] = list(COMPONENT_LOCKED_FIELDS) if data["is_locked"] else []
        return data


class SalaryComponentDetailAPIView(SalaryComponentBaseAPIView):

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err
        component, err = self.get_component(request, organization, own_only=False)
        if err:
            return err
        return self.success("Salary component fetched.", self.payload(component, organization))


class SalaryComponentUpdateAPIView(SalaryComponentBaseAPIView):

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err
        component, err = self.get_component(request, organization)
        if err:
            return err

        data = request.data
        used = SalaryStructureComponent.objects.filter(salary_component=component).exists()

        # Locked fields: refuse a real change once the component is in use.
        if used:
            blocked = []
            for field in COMPONENT_LOCKED_FIELDS:
                if field not in data:
                    continue
                new = data.get(field)
                new = None if new in (None, "", "null") else str(new).strip()
                if field == "percentage_of_component":
                    current = component.percentage_of_component_id
                elif field == "code":
                    current, new = component.code, (new or "").upper()
                else:
                    current = getattr(component, field)
                if new != (None if current is None else str(current)):
                    blocked.append(field)
            if blocked:
                return self.failure(
                    "This component is used in a salary structure; these fields cannot change.",
                    errors={f: ["Locked: the component is used in a salary structure."] for f in blocked},
                )

        allowed = set(COMPONENT_EDITABLE_FIELDS) | (set() if used else set(COMPONENT_LOCKED_FIELDS))
        changes = {k: data.get(k) for k in allowed if k in data}

        reactivate = False
        if "is_active" in data:
            try:
                wanted = self.parse_bool(data.get("is_active"), "is_active")
            except ValueError as exc:
                return self.failure(str(exc))
            if wanted is False and component.is_active:
                return self.failure("Use components/deactivate/ to deactivate a component.")
            reactivate = wanted is True and not component.is_active

        if not changes and not reactivate:
            return self.failure("Nothing to update.")

        if "percentage_of_component" in changes and changes["percentage_of_component"] not in (None, "", "null"):
            parent = SalaryComponent.objects.filter(
                Q(organization__isnull=True) | Q(organization=organization),
                id=changes["percentage_of_component"], is_active=True,
            ).first()
            if parent is None:
                return self.failure(
                    "Invalid salary component.",
                    errors={"percentage_of_component": ["Active component of this organization not found."]},
                )
        elif "percentage_of_component" in changes:
            changes["percentage_of_component"] = None

        if reactivate and component.percentage_of_component_id and not component.percentage_of_component.is_active \
                and "percentage_of_component" not in changes:
            return self.failure(
                f"Reactivate '{component.percentage_of_component.name}' first: this component is a percentage of it."
            )

        old = SalaryComponentSerializer(component, context={"organization": organization}).data
        serializer = SalaryComponentSerializer(
            component, data=changes, partial=True, context={"organization": organization, "request": request},
        )
        if not serializer.is_valid():
            return self.failure("Invalid salary component.", errors=serializer.errors)
        extra = {"updated_by": request.user}
        if reactivate:
            extra["is_active"] = True
        component = serializer.save(**extra)

        self.audit(
            request=request, user=request.user, action="UPDATE", module="PAYROLL",
            object_type="SalaryComponent", object_id=component.id,
            description=f"Salary component updated: {component.name} ({component.code})"
                        + (" and reactivated." if reactivate else "."),
            old_data=old,
            new_data=SalaryComponentSerializer(component, context={"organization": organization}).data,
        )
        return self.success("Salary component updated.", self.payload(component, organization))


class SalaryComponentDeactivateAPIView(SalaryComponentBaseAPIView):

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err
        component, err = self.get_component(request, organization)
        if err:
            return err
        if not component.is_active:
            return self.failure("Salary component is already inactive.")

        usage = self.usage(component, organization)
        active_structures = [s for s in usage["used_in_structures"] if s["is_active"]]
        if active_structures:
            names = ", ".join(s["name"] for s in active_structures)
            return self.failure(
                f"Used in active salary structure(s): {names}. Remove it from them or deactivate them first.",
                errors={"used_in_structures": active_structures},
            )
        if usage["percentage_dependents"]:
            names = ", ".join(c["name"] for c in usage["percentage_dependents"])
            return self.failure(
                f"Active component(s) are a percentage of this one: {names}. Deactivate or change them first.",
                errors={"percentage_dependents": usage["percentage_dependents"]},
            )

        component.is_active = False
        component.updated_by = request.user
        component.save(update_fields=["is_active", "updated_by", "updated_at"])
        self.audit(
            request=request, user=request.user, action="UPDATE", module="PAYROLL",
            object_type="SalaryComponent", object_id=component.id,
            description=f"Salary component deactivated: {component.name} ({component.code}).",
            new_data={"is_active": False},
        )
        return self.success("Salary component deactivated.")


# =========================================================
# =========================================================
# BATCH 14 — REOPEN A FINALIZED RUN / VOID A SALARY PAYMENT
# perm: payroll.finalize (same as finalize and payments/record)
# =========================================================
# =========================================================

class PayrollRunReopenAPIView(PayrollBaseAPIView):
    """
    FINALIZED -> GENERATED, only while no payment is recorded on the run.
    Payslips disappear from the employees' app until the run is finalized
    again; deductions can be edited / the run regenerated in between.
    """
    required_perms = ("payroll.finalize",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err
        try:
            run_id = self.parse_int(request.data.get("payroll_run_id"), "payroll_run_id")
        except ValueError as exc:
            return self.failure(str(exc))
        reason = (request.data.get("reason") or "").strip()
        if not reason:
            return self.failure("reason is required.")

        from app.disbursements.models import DisbursementAttempt
        from app.disbursements.services import OPEN, lock_organization

        lock_organization(organization.id)
        run = PayrollRun.objects.select_for_update().filter(id=run_id, organization=organization).first()
        if not run:
            return self.failure("Payroll run not found.", status.HTTP_404_NOT_FOUND)
        if run.status != "FINALIZED":
            return self.failure(f"Only FINALIZED runs can be reopened. This run is {run.status}.")

        if DisbursementAttempt.objects.filter(
            organization=organization, configuration__sandbox=False, source_type="SALARY",
            source_id__in=run.records.values("id"), status__in=OPEN,
        ).exists():
            return self.failure("A direct payout is pending for this run.", status.HTTP_409_CONFLICT)

        payments = PayrollPayment.objects.filter(payroll_record__payroll_run=run)
        payment_count = payments.count()
        if payment_count:
            return self.failure(
                f"Cannot reopen: {payment_count} salary payment(s) are recorded on this run. "
                f"Void them first (payments/void/).",
                errors={"payment_ids": list(payments.values_list("id", flat=True)[:50])},
            )

        old = {"status": run.status, "finalized_by": run.finalized_by_id,
               "finalized_at": run.finalized_at.isoformat() if run.finalized_at else None}
        run.status = "GENERATED"
        # Batch 29: put back arrears this run had paid.
        from .services.arrears import on_run_reopened as _arrears_reopened
        _arrears_reopened(run)
        # Batch 39: one-time lines this run had applied go back to pending.
        from .services.adjustments import on_run_reopened as _adjustments_reopened
        _adjustments_reopened(run)
        run.finalized_by = None
        run.finalized_at = None
        run.save(update_fields=["status", "finalized_by", "finalized_at", "updated_at"])

        self.audit(
            request=request, user=request.user, action="UPDATE", module="PAYROLL",
            object_type="PayrollRun", object_id=run.id,
            description=f"Payroll run {run.period_start} - {run.period_end} reopened. Reason: {reason}",
            old_data=old, new_data={"status": "GENERATED", "reason": reason},
        )
        return self.success(
            "Payroll run reopened. Fix the records, then finalize it again.",
            PayrollRunSerializer(run).data,
        )


class PayrollPaymentVoidAPIView(PayrollBaseAPIView):
    """
    Remove a wrongly recorded salary payment. The record's paid amount and
    payment status are recomputed; the removed payment is kept in the
    activity log (old_data) with the reason.
    """
    required_perms = ("payroll.finalize",)

    @transaction.atomic
    def post(self, request):
        from .services.payments import update_payment_status

        organization, err = self.get_organization(request)
        if err:
            return err
        try:
            payment_id = self.parse_int(request.data.get("payment_id"), "payment_id")
        except ValueError as exc:
            return self.failure(str(exc))
        reason = (request.data.get("reason") or "").strip()
        if not reason:
            return self.failure("reason is required.")

        from app.disbursements.models import DisbursementTransaction
        from app.disbursements.services import lock_organization

        lock_organization(organization.id)
        payment = (
            PayrollPayment.objects.select_for_update()
            .filter(id=payment_id, organization=organization)
            .select_related("payroll_record__employee", "payroll_record__payroll_run")
            .first()
        )
        if not payment:
            return self.failure("Payment not found.", status.HTTP_404_NOT_FOUND)

        if DisbursementTransaction.objects.filter(payroll_payment=payment).exists():
            return self.failure("Provider-backed payments cannot be manually voided.", status.HTTP_409_CONFLICT)

        record = payment.payroll_record
        old = PayrollPaymentSerializer(payment).data
        payment.delete()
        record.refresh_from_db()
        update_payment_status(record)

        self.audit(
            request=request, user=request.user, action="DELETE", module="PAYROLL",
            object_type="PayrollPayment", object_id=payment_id,
            description=(
                f"Salary payment {old.get('amount')} for {record.employee.employee_code} "
                f"({record.payroll_run.period_start} - {record.payroll_run.period_end}) voided. Reason: {reason}"
            ),
            old_data=old, new_data={"voided": True, "reason": reason},
        )
        return self.success("Payment voided.", {
            "voided_payment_id": payment_id,
            "payroll_record_id": record.id,
            "paid_amount": str(record.paid_amount),
            "payment_status": record.payment_status,
        })


# =========================================================
# STATUTORY RATES IN EFFECT (batch 29) — read-only
# =========================================================

class StatutoryEffectiveAPIView(PayrollBaseAPIView):
    """#A PF / ESI / LWF rates and PT slabs that apply to this organization on a date."""
    required_perms = ("payroll.view_all", "payroll.generate", "payroll.finalize", "settings.manage")

    def post(self, request):
        from datetime import date as _date
        from .services.explain import effective_rates
        organization, err = self.get_organization(request)
        if err:
            return err
        raw = request.data.get("as_of_date")
        try:
            as_of = _date.fromisoformat(str(raw)) if raw else timezone.localdate()
        except ValueError:
            return self.failure("as_of_date must use YYYY-MM-DD.")
        return self.success("Statutory rates in effect fetched successfully.", effective_rates(organization, as_of))


# =========================================================
# ARREARS (batch 29)
#   #A arrears/calculate/  perm payroll.generate  (dry_run to preview)
#   #A arrears/list/       perm payroll.view_all | payroll.generate | payroll.finalize
#   #A arrears/cancel/     perm payroll.generate  (PENDING only)
# =========================================================

def _arrear_row(e):
    return {"id": e.id, "employee": {"id": e.employee_id, "employee_code": e.employee.employee_code,
                                     "name": f"{e.employee.first_name} {e.employee.last_name or ''}".strip()},
            "source_run_id": e.source_run_id, "period_start": e.period_start, "period_end": e.period_end,
            "paid_gross": str(e.paid_gross), "revised_gross": str(e.revised_gross), "amount": str(e.amount),
            "reason": e.reason, "status": e.status,
            "paid_in_record_id": e.paid_in_record_id,
            "paid_in_run_id": e.paid_in_record.payroll_run_id if e.paid_in_record_id else None,
            "created_at": e.created_at}


class ArrearCalculateAPIView(PayrollBaseAPIView):
    """#A Compare finalised runs since from_date with what they would pay now."""
    required_perms = ("payroll.generate",)

    @transaction.atomic
    def post(self, request):
        from datetime import date as _date
        from app.employees.models import Employee
        from .services.arrears import calculate
        organization, err = self.get_organization(request)
        if err:
            return err
        employee = Employee.objects.filter(id=request.data.get("employee_id") or 0, organization=organization).first()
        if employee is None:
            return self.failure("Employee not found.", status.HTTP_404_NOT_FOUND)
        try:
            from_date = _date.fromisoformat(str(request.data.get("from_date")))
        except ValueError:
            return self.failure("from_date (YYYY-MM-DD) is required: the date the salary change applies from.")
        dry_run = bool(request.data.get("dry_run"))
        result = calculate(organization, employee, from_date, request.user, dry_run=dry_run,
                           reason=str(request.data.get("reason") or ""))
        if not dry_run and result["created"]:
            log_activity(request=request, action="CREATE", module="PAYROLL", object_type="ArrearEntry",
                         object_id=employee.id,
                         description=f"Arrears for {employee.employee_code} from {from_date}: INR {result['total']}.")
        msg = "Arrears preview." if dry_run else (
            f"{result['created']} arrear entr{'y' if result['created'] == 1 else 'ies'} created; "
            f"they are paid in the next payroll run." if result["created"] else "No arrears to add.")
        return self.success(msg, result)


class ArrearListAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.view_all", "payroll.generate", "payroll.finalize")

    def post(self, request):
        from .models import ArrearEntry
        organization, err = self.get_organization(request)
        if err:
            return err
        qs = ArrearEntry.objects.filter(organization=organization).select_related("employee", "paid_in_record")
        if request.data.get("status"):
            qs = qs.filter(status=request.data.get("status"))
        if request.data.get("employee_id"):
            qs = qs.filter(employee_id=request.data.get("employee_id"))
        return self.success("Arrears fetched successfully.", [_arrear_row(e) for e in qs[:1000]])


class ArrearCancelAPIView(PayrollBaseAPIView):
    required_perms = ("payroll.generate",)

    def post(self, request):
        from .models import ArrearEntry
        from .services.arrears import ArrearError, cancel
        organization, err = self.get_organization(request)
        if err:
            return err
        e = ArrearEntry.objects.filter(id=request.data.get("arrear_id") or 0, organization=organization) \
            .select_related("employee").first()
        if e is None:
            return self.failure("Arrear entry not found.", status.HTTP_404_NOT_FOUND)
        try:
            cancel(e, request.user)
        except ArrearError as exc:
            return self.failure(str(exc))
        return self.success("Arrear entry cancelled.", _arrear_row(e))


# =========================================================
# STATUTORY RETURNS (batch 31)
#   #A statutory/reports/pf-ecr|esi|pt|lwf/  {run_id, format: json | xlsx | txt (pf-ecr)}
# =========================================================

class StatutoryReportAPIView(PayrollBaseAPIView):
    """#A Monthly PF ECR, ESI, PT or LWF data from one generated / finalised payroll run."""
    required_perms = ("payroll.view_all", "payroll.finalize")
    report_key = None

    def post(self, request):
        from django.http import HttpResponse
        from .services.statutory_reports import REPORTS
        organization, err = self.get_organization(request)
        if err:
            return err
        run = PayrollRun.objects.filter(id=request.data.get("run_id") or 0, organization=organization).first()
        if run is None:
            return self.failure("Payroll run not found.", status.HTTP_404_NOT_FOUND)
        if run.status not in ("GENERATED", "FINALIZED"):
            return self.failure("Generate the payroll run first.")
        report = REPORTS[self.report_key](run)
        fmt = str(request.data.get("format") or "json").lower()
        if fmt == "txt" and self.report_key == "pf-ecr":
            body = report["text"].encode("utf-8")
            resp = HttpResponse(body, content_type="text/plain; charset=utf-8")
            resp["Content-Disposition"] = f'attachment; filename="ECR_{run.period_start:%Y_%m}.txt"'
            return resp
        if fmt == "xlsx":
            from common.exports import xlsx_response
            return xlsx_response(report, organization)
        if fmt != "json":
            return self.failure("format must be json or xlsx" + (" or txt." if self.report_key == "pf-ecr" else "."))
        data = {k: v for k, v in report.items() if k not in ("columns",)}
        data["columns"] = report["columns"]
        return self.success(f"{report['title']} fetched successfully.", data)


class PfEcrReportAPIView(StatutoryReportAPIView):
    report_key = "pf-ecr"


class EsiReportAPIView(StatutoryReportAPIView):
    report_key = "esi"


class PtReportAPIView(StatutoryReportAPIView):
    report_key = "pt"


class LwfReportAPIView(StatutoryReportAPIView):
    report_key = "lwf"


# =========================================================
# ONE-TIME LINES (batch 39)
#   #A adjustments/create/  adjustments/list/  adjustments/cancel/
#   Loan EMIs / advance recoveries are created by the loans app (source LOAN) and changed there.
# =========================================================

def _adjustment_row(a):
    e = a.employee
    return {"id": a.id, "employee": {"id": e.id, "employee_code": e.employee_code,
                                     "name": f"{e.first_name} {e.last_name or ''}".strip()},
            "adjustment_type": a.adjustment_type, "code": a.code, "name": a.name, "amount": str(a.amount),
            "due_on": a.due_on, "is_taxable": a.is_taxable, "source_type": a.source_type, "source_id": a.source_id,
            "status": a.status, "applied_via": a.applied_via or None, "applied_at": a.applied_at,
            "applied_in_record_id": a.applied_in_record_id,
            "applied_in_run_id": a.applied_in_record.payroll_run_id if a.applied_in_record_id else None,
            "note": a.note, "can_cancel": a.status == "PENDING" and a.source_type == "MANUAL",
            "created_at": a.created_at}


class AdjustmentCreateAPIView(PayrollBaseAPIView):
    """#A One-time earning or deduction for an employee, paid / recovered in the next payroll run."""
    required_perms = ("payroll.generate",)

    def post(self, request):
        from .services.adjustments import AdjustmentError, create_manual
        organization, err = self.get_organization(request)
        if err:
            return err
        employee = Employee.objects.filter(id=request.data.get("employee_id") or 0, organization=organization).first()
        if employee is None:
            return self.failure("Employee not found.", status.HTTP_404_NOT_FOUND)
        try:
            a = create_manual(organization, employee, request.data, request.user)
        except AdjustmentError as exc:
            return self.failure(str(exc), exc.http_status, exc.errors)
        log_activity(request=request, action="CREATE", module="PAYROLL", object_type="PayrollAdjustment",
                     object_id=a.id, description=f"{a.name} INR {a.amount} for {employee.employee_code}")
        return self.success("One-time line added; it goes into the next payroll run.", _adjustment_row(a),
                            status.HTTP_201_CREATED)


class AdjustmentListAPIView(PayrollBaseAPIView):
    """#A {employee_id, status, source_type, adjustment_type, due_from, due_to, page, page_size}"""
    required_perms = ("payroll.view_all", "payroll.generate", "payroll.finalize")

    def post(self, request):
        from common.pagination import PaginationError, paginate
        from .models import PayrollAdjustment
        organization, err = self.get_organization(request)
        if err:
            return err
        qs = PayrollAdjustment.objects.filter(organization=organization).select_related("employee", "applied_in_record")
        for key, field in (("employee_id", "employee_id"), ("status", "status"), ("source_type", "source_type"),
                           ("adjustment_type", "adjustment_type")):
            if request.data.get(key):
                qs = qs.filter(**{field: str(request.data.get(key)).upper() if key != "employee_id" else request.data.get(key)})
        for key, look in (("due_from", "due_on__gte"), ("due_to", "due_on__lte")):
            if request.data.get(key):
                try:
                    qs = qs.filter(**{look: self.parse_date(request.data.get(key), key)})
                except ValueError as exc:
                    return self.failure(str(exc))
        qs = qs.order_by("-due_on", "-id")
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.failure(str(exc))
        resp = self.success("One-time lines fetched successfully.", [_adjustment_row(a) for a in rows])
        if pagination:
            resp.data["pagination"] = pagination
        return resp


class AdjustmentCancelAPIView(PayrollBaseAPIView):
    """#A Cancel a pending manual line."""
    required_perms = ("payroll.generate",)

    def post(self, request):
        from .models import PayrollAdjustment
        from .services.adjustments import AdjustmentError, cancel
        organization, err = self.get_organization(request)
        if err:
            return err
        a = PayrollAdjustment.objects.filter(id=request.data.get("adjustment_id") or 0, organization=organization) \
            .select_related("employee").first()
        if a is None:
            return self.failure("One-time line not found.", status.HTTP_404_NOT_FOUND)
        try:
            a = cancel(a, request.user)
        except AdjustmentError as exc:
            return self.failure(str(exc), exc.http_status, exc.errors)
        log_activity(request=request, action="UPDATE", module="PAYROLL", object_type="PayrollAdjustment",
                     object_id=a.id, description=f"Cancelled {a.name} INR {a.amount}")
        return self.success("One-time line cancelled.", _adjustment_row(a))


# =========================================================
# BATCH 49: PAYROLL VARIANCE REPORT + ACCOUNTING EXPORT
#   #A reports/variance/            {run_id, compare_run_id?, threshold_percent? (10), only_changes?, format json|xlsx}
#   #A accounting/journal/          {run_id, group_by none|department|branch, format json|xlsx|csv|tally}
#   #A accounting/settings/         {} = get | {ledgers, component_ledgers, voucher_prefix} = save
# =========================================================

def _run_for(organization, run_id, label="run_id"):
    run = PayrollRun.objects.filter(id=run_id or 0, organization=organization).first()
    if run is None:
        return None, f"Payroll run not found ({label})."
    if run.status not in ("GENERATED", "FINALIZED"):
        return None, "Generate the payroll run first."
    return run, None


class PayrollVarianceReportAPIView(PayrollBaseAPIView):
    """#A This run against an earlier one: who changed, by how much and why."""
    required_perms = ("payroll.view_all", "payroll.generate", "payroll.finalize")

    def post(self, request):
        from .services import variance
        organization, err = self.get_organization(request)
        if err:
            return err
        run, msg = _run_for(organization, request.data.get("run_id"))
        if run is None:
            return self.failure(msg, status.HTTP_404_NOT_FOUND if "not found" in msg else status.HTTP_400_BAD_REQUEST)
        if request.data.get("compare_run_id"):
            base, msg = _run_for(organization, request.data.get("compare_run_id"), "compare_run_id")
            if base is None:
                return self.failure(msg, status.HTTP_404_NOT_FOUND if "not found" in msg else status.HTTP_400_BAD_REQUEST)
            if base.id == run.id:
                return self.failure("Validation failed.", errors={"compare_run_id": ["Pick a different run."]})
        else:
            base = variance.previous_run(run)
        try:
            threshold = Decimal(str(request.data.get("threshold_percent") or "10"))
            if not Decimal("0") <= threshold <= Decimal("1000"):
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return self.failure("Validation failed.", errors={"threshold_percent": ["0-1000."]})
        only = str(request.data.get("only_changes") or "").lower() in ("1", "true", "yes")
        report = variance.build(run, base, threshold, only)
        fmt = str(request.data.get("format") or "json").lower()
        if fmt == "xlsx":
            from common.exports import xlsx_response
            return xlsx_response(report, organization)
        if fmt != "json":
            return self.failure("format must be json or xlsx.")
        return self.success("Payroll variance fetched successfully.", report)


class PayrollJournalExportAPIView(PayrollBaseAPIView):
    """#A One journal voucher for a run (salary expense, payables) for the accounts team / Tally."""
    required_perms = ("payroll.view_all", "payroll.finalize")

    def post(self, request):
        from django.http import HttpResponse
        from .services import accounting
        organization, err = self.get_organization(request)
        if err:
            return err
        run, msg = _run_for(organization, request.data.get("run_id"))
        if run is None:
            return self.failure(msg, status.HTTP_404_NOT_FOUND if "not found" in msg else status.HTTP_400_BAD_REQUEST)
        try:
            j = accounting.journal(run, str(request.data.get("group_by") or "none").lower())
        except accounting.AccountingError as exc:
            return self.failure("Validation failed.", errors=exc.args[0])
        fmt = str(request.data.get("format") or "json").lower()
        name = f"payroll_journal_{run.period_end:%Y_%m}"
        if fmt == "xlsx":
            from common.exports import xlsx_response
            return xlsx_response(accounting.as_report(j), organization)
        if fmt == "csv":
            resp = HttpResponse(accounting.as_csv(j).encode("utf-8-sig"), content_type="text/csv; charset=utf-8")
            resp["Content-Disposition"] = f'attachment; filename="{name}.csv"'
            return resp
        if fmt == "tally":
            xml = accounting.as_tally_xml(j, str(request.data.get("tally_company") or ""))
            resp = HttpResponse(xml.encode("utf-8"), content_type="application/xml; charset=utf-8")
            resp["Content-Disposition"] = f'attachment; filename="{name}_tally.xml"'
            return resp
        if fmt != "json":
            return self.failure("format must be json, xlsx, csv or tally.")
        return self.success("Payroll journal fetched successfully.", j)


class PayrollAccountingSettingsAPIView(PayrollBaseAPIView):
    """#A Ledger names for the journal export. {} = get."""
    required_perms = ("payroll.finalize", "settings.manage")

    def post(self, request):
        from .services import accounting
        organization, err = self.get_organization(request)
        if err:
            return err
        st = accounting.get_settings(organization)
        keys = {"ledgers", "component_ledgers", "voucher_prefix"}
        if keys & set(request.data):
            try:
                accounting.save_settings(st, request.data, request.user)
            except accounting.AccountingError as exc:
                return self.failure("Validation failed.", errors=exc.args[0])
            log_activity(request=request, action="UPDATE", module="PAYROLL", object_type="PayrollAccountingSettings",
                         object_id=st.id, description="Accounting export ledgers saved.")
            return self.success("Accounting settings saved.", accounting.settings_row(st, organization))
        return self.success("Accounting settings fetched successfully.", accounting.settings_row(st, organization))



# =========================================================
# BATCH 65: ANNUAL SALARY STATEMENT (financial year April - March)
# =========================================================
import logging as _logging
logger = _logging.getLogger(__name__)

def _b65_statement_response(view, organization, employee, request):
    from django.http import HttpResponse
    from .services import salary_statement as ss
    try:
        fy = ss.parse_fy(request.data.get("financial_year"))
    except ss.StatementError as exc:
        return view.failure(str(exc), errors={"financial_year": [str(exc)]})
    fmt = str(request.data.get("format") or "json").lower()
    if fmt not in ("json", "pdf", "zip"):
        return view.failure("format must be json, pdf or zip.", errors={"format": ["json, pdf or zip"]})
    data = ss.build(organization, employee, fy)
    if fmt == "json":
        return view.success(f"Salary statement {data['label']}.", ss.public(data))
    if not data["payslips"]:
        return view.failure(f"No finalized payslip in financial year {data['label']}.", status.HTTP_404_NOT_FOUND)
    try:
        if fmt == "pdf":
            body, ctype, name = ss.pdf(organization, employee, data), "application/pdf", ss.filename(data, "pdf")
        else:
            body, ctype, name = ss.zip_bytes(organization, employee, data), "application/zip", ss.filename(data, "zip")
    except Exception:
        logger.exception("Salary statement failed for employee %s, year %s.", employee.id, fy)
        return view.failure("Unable to generate the salary statement.", status.HTTP_500_INTERNAL_SERVER_ERROR)
    resp = HttpResponse(body, content_type=ctype)
    resp["Content-Disposition"] = f'attachment; filename="{name}"'
    return resp


class MySalaryStatementAPIView(PayrollBaseAPIView):
    """#E {financial_year? (2026 = Apr 2026 - Mar 2027, default current), format json | pdf | zip}"""

    def post(self, request):
        organization, err = self.get_organization(request)
        if err:
            return err
        employee = self.get_employee(request, organization)
        if not employee:
            return self.failure("No active employee profile is linked to this user.", status.HTTP_404_NOT_FOUND)
        return _b65_statement_response(self, organization, employee, request)


class SalaryStatementAPIView(PayrollBaseAPIView):
    """#A {employee_id, financial_year?, format json | pdf | zip}"""
    required_perms = ("payroll.view_all", "payroll.generate", "payroll.finalize")

    def post(self, request):
        from app.employees.models import Employee
        organization, err = self.get_organization(request)
        if err:
            return err
        employee = Employee.objects.filter(pk=request.data.get("employee_id") or 0, organization=organization).first()
        if employee is None:
            return self.failure("Employee not found.", status.HTTP_404_NOT_FOUND, errors={"employee_id": ["Not found."]})
        return _b65_statement_response(self, organization, employee, request)


class SalaryStatementBulkAPIView(PayrollBaseAPIView):
    """#A {financial_year?, employee_ids? (max 500)} -> ZIP, one statement PDF per employee with a payslip that year."""
    required_perms = ("payroll.view_all", "payroll.generate", "payroll.finalize")

    def post(self, request):
        from django.http import HttpResponse
        from app.employees.models import Employee
        from .services import salary_statement as ss
        organization, err = self.get_organization(request)
        if err:
            return err
        try:
            fy = ss.parse_fy(request.data.get("financial_year"))
        except ss.StatementError as exc:
            return self.failure(str(exc), errors={"financial_year": [str(exc)]})
        ids = request.data.get("employee_ids")
        start, end = ss.fy_range(fy)
        qs = Employee.objects.filter(organization=organization, payroll_records__payroll_run__status="FINALIZED",
                                     payroll_records__payroll_run__period_start__range=(start, end)).distinct()
        if ids not in (None, ""):
            if not isinstance(ids, list) or not ids:
                return self.failure("employee_ids must be a non-empty list.")
            qs = qs.filter(id__in=ids)
        employees = list(qs.order_by("employee_code")[:501])
        if len(employees) > 500:
            return self.failure("More than 500 employees. Send employee_ids in smaller groups.")
        if not employees:
            return self.failure(f"No finalized payslip in financial year {ss.fy_label(fy)}.", status.HTTP_404_NOT_FOUND)
        try:
            body, n = ss.bulk_zip(organization, employees, fy)
        except Exception:
            logger.exception("Bulk salary statements failed, org %s year %s.", organization.id, fy)
            return self.failure("Unable to generate the salary statements.", status.HTTP_500_INTERNAL_SERVER_ERROR)
        resp = HttpResponse(body, content_type="application/zip")
        resp["Content-Disposition"] = f'attachment; filename="salary_statements_{ss.fy_label(fy)}.zip"'
        resp["X-Statement-Count"] = str(n)
        return resp
