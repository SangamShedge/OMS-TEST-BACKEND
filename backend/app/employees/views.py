from datetime import date, timedelta
from django.db import transaction
from django.db.models import Count, Q
from django.contrib.auth import get_user_model

from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.exceptions import ValidationError

from .models import Department, Designation, Employee, EmployeeDocument
from app.accounts.models import Role, OrganizationMembership
from app.accounts.services import is_super_admin

from .serializers import (
    EmployeeCreateSerializer,
    EmployeeListSerializer,
    EmployeeDetailSerializer,
    EmployeeUpdateSerializer,
    MyEmployeeProfileSerializer,
    DepartmentSerializer,
    DepartmentWriteSerializer,
    DesignationSerializer,
    DesignationWriteSerializer,
)

from common.services import get_user_organization, get_current_employee
from common.s3_utils import upload_to_s3, delete_from_s3
from app.audit.services import log_activity
from .services import create_employee_user, resolve_org_assignments, apply_org_assignments, close_open_assignments
from common.permissions import OrgAPIView, require_perm, has_perm, resolve_scope




# =========================================================
# CREATE EMPLOYEE
# =========================================================
class EmployeeCreateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        # -------------------------------------------------
        # GET ORGANIZATION
        # -------------------------------------------------
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        denied = require_perm(request, organization, "employee.update")
        if denied:
            return denied

        # Batch 54: plan employee limit
        limit_msg = _plan_capacity_error(organization)
        if limit_msg:
            return Response({"status": False, "message": limit_msg, "data": {"reason": "EMPLOYEE_LIMIT"}},
                            status=status.HTTP_403_FORBIDDEN)

        # -------------------------------------------------
        # VALIDATE EMPLOYEE DATA
        # -------------------------------------------------
        serializer = EmployeeCreateSerializer(data=request.data, context={"organization": organization})

        if not serializer.is_valid():
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": serializer.errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        create_user = serializer.validated_data.get("create_user", False)

        if create_user and not has_perm(request, organization, "employee.create_user"):
            return Response(
                {
                    "status": False,
                    "message": "You do not have permission to create user accounts.",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        # Batch 1: branch / department / designation / access role / manager
        org_changes, org_errors = resolve_org_assignments(
            request.data,
            organization,
            employee=None,
            can_assign_access=has_perm(request, organization, "access.manage"),
        )

        if org_errors:
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": org_errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # -------------------------------------------------
        # CREATE EMPLOYEE
        # -------------------------------------------------
        # Batch 51: code = company letters + counter (QS001), given before saving
        from common.numbering import employee_code as next_employee_code
        employee = serializer.save(
            organization=organization,
            created_by=request.user,
            updated_by=request.user,
            employee_code=next_employee_code(organization),
        )

        apply_org_assignments(
            employee,
            org_changes,
            text_sent={f for f in ("department", "designation") if f in request.data},
        )

        # -------------------------------------------------
        # CREATE USER ACCOUNT IF REQUESTED
        # -------------------------------------------------
        user = None
        membership = None

        if create_user:
            try:
                user, _generated_password = create_employee_user(employee, base_url=request.build_absolute_uri("/").rstrip("/"))

                # Assign the Employee role to the new user.
                employee_role = Role.objects.filter(
                    name__iexact="Employee",
                    is_active=True,
                ).first()

                if not employee_role:
                    raise ValidationError(
                        {
                            "role": (
                                "An active Employee role must exist "
                                "before creating employee user accounts."
                            )
                        }
                    )

                user.role = employee_role
                user.save(update_fields=["role"])

                # Create organization membership for the new user.
                membership, _created = (
                    OrganizationMembership.objects.update_or_create(
                        organization=organization,
                        user=user,
                        defaults={"is_active": True},
                    )
                )

            except ValidationError as exc:
                transaction.set_rollback(True)

                return Response(
                    {
                        "status": False,
                        "message": "Unable to create employee user account.",
                        "errors": exc.detail,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # -------------------------------------------------
        # UPLOAD PROFILE PHOTO
        # -------------------------------------------------
        profile_photo = request.FILES.get("profile_photo")
        profile_photo_path = None

        if profile_photo:
            profile_photo_path = upload_to_s3(
                file=profile_photo,
                folder="employees/profile",
            )

            employee.profile_photo = profile_photo_path
            employee.save(update_fields=["profile_photo"])

        # -------------------------------------------------
        # UPLOAD EMPLOYEE DOCUMENTS
        # -------------------------------------------------
        files = request.FILES.getlist("documents")
        uploaded_documents = []

        for file in files:
            file_path = upload_to_s3(
                file=file,
                folder="employees/documents",
            )

            document = EmployeeDocument.objects.create(
                employee=employee,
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

        # -------------------------------------------------
        # AUDIT LOG
        # -------------------------------------------------
        log_activity(
            request=request,
            action="CREATE",
            module="EMPLOYEE",
            object_type="Employee",
            object_id=employee.id,
            description=f"Employee {employee.employee_code} created.",
            new_data={
                "employee_code": employee.employee_code,
                "first_name": employee.first_name,
                "middle_name": employee.middle_name,
                "last_name": employee.last_name,
                "date_of_birth": employee.date_of_birth,
                "gender": employee.gender,
                "mobile": employee.mobile,
                "alternate_mobile": employee.alternate_mobile,
                "personal_email": employee.personal_email,
                "address": employee.address,
                "state": employee.state,
                "district": employee.district,
                "taluka": employee.taluka,
                "pincode": employee.pincode,
                "designation": employee.designation,
                "department": employee.department,
                "joining_date": employee.joining_date,
                "employment_status": employee.employment_status,
                "resignation_date": employee.resignation_date,
                "emergency_contact_name": employee.emergency_contact_name,
                "emergency_contact_number": employee.emergency_contact_number,
                "emergency_contact_relation": employee.emergency_contact_relation,
                "profile_photo": profile_photo_path,
                "documents": uploaded_documents,
                "user_id": user.id if user else None,
                "username": user.username if user else None,
                "user_account_created": bool(user),
                "role": user.role.name if user and user.role else None,
                "membership_id": membership.id if membership else None,
            },
        )

        # -------------------------------------------------
        # RESPONSE
        # -------------------------------------------------
        return Response(
            {
                "status": True,
                "message": (
                    "Employee and user account created successfully. "
                    "Account credentials will be sent by email."
                    if user
                    else "Employee created successfully."
                ),
                "data": EmployeeDetailSerializer(
                    employee,
                    context={"request": request},
                ).data,
                "user_account": {
                    "created": bool(user),
                    "user_id": user.id if user else None,
                    "username": user.username if user else None,
                    "email": user.email if user else None,
                    "role": user.role.name if user and user.role else None,
                    "membership_id": (
                        membership.id if membership else None
                    ),
                },
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# CREATE USER FOR EXISTING EMPLOYEE
# =========================================================
class EmployeeUserCreateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        # -------------------------------------------------
        # GET ORGANIZATION
        # -------------------------------------------------
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        denied = require_perm(request, organization, "employee.create_user")
        if denied:
            return denied

        # -------------------------------------------------
        # VALIDATE EMPLOYEE ID
        # -------------------------------------------------
        employee_id = request.data.get("employee_id")

        if not employee_id:
            return Response(
                {
                    "status": False,
                    "message": "employee_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # -------------------------------------------------
        # GET EMPLOYEE IN CURRENT ORGANIZATION
        # -------------------------------------------------
        employee = Employee.objects.filter(
            id=employee_id,
            organization=organization,
            is_active=True,
        ).first()

        if not employee:
            return Response(
                {
                    "status": False,
                    "message": "Active employee not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # -------------------------------------------------
        # CREATE USER ACCOUNT + ROLE + MEMBERSHIP
        # -------------------------------------------------
        user = None
        membership = None

        try:
            user, _generated_password = create_employee_user(employee, base_url=request.build_absolute_uri("/").rstrip("/"))

            # Assign the Employee role to the new user.
            employee_role = Role.objects.filter(
                name__iexact="Employee",
                is_active=True,
            ).first()

            if not employee_role:
                raise ValidationError(
                    {
                        "role": (
                            "An active Employee role must exist "
                            "before creating employee user accounts."
                        )
                    }
                )

            user.role = employee_role
            user.save(update_fields=["role"])

            # Create organization membership for the new user.
            membership, _created = (
                OrganizationMembership.objects.update_or_create(
                    organization=organization,
                    user=user,
                    defaults={"is_active": True},
                )
            )

        except ValidationError as exc:
            transaction.set_rollback(True)

            return Response(
                {
                    "status": False,
                    "message": "Unable to create employee user account.",
                    "errors": exc.detail,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # -------------------------------------------------
        # AUDIT LOG
        # -------------------------------------------------
        log_activity(
            request=request,
            action="CREATE",
            module="EMPLOYEE",
            object_type="Employee",
            object_id=employee.id,
            description=(
                f"User account created for employee "
                f"{employee.employee_code}."
            ),
            new_data={
                "employee_id": employee.id,
                "employee_code": employee.employee_code,
                "user_id": user.id,
                "username": user.username,
                "email": user.email,
                "role": user.role.name if user.role else None,
                "membership_id": membership.id if membership else None,
            },
        )

        # -------------------------------------------------
        # RESPONSE
        # -------------------------------------------------
        return Response(
            {
                "status": True,
                "message": (
                    "Employee user account created successfully. "
                    "Account credentials will be sent by email."
                ),
                "data": {
                    "employee_id": employee.id,
                    "employee_code": employee.employee_code,
                    "user_id": user.id,
                    "username": user.username,
                    "email": user.email,
                    "role": user.role.name if user.role else None,
                    "membership_id": (
                        membership.id if membership else None
                    ),
                    "account_active": user.is_active,
                },
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# EMPLOYEE LIST
# =========================================================
class EmployeeListAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        # inactive_only=true lists people who left (to reactivate them).
        inactive_only = str(request.data.get("inactive_only", "")).strip().lower() in ("true", "1", "yes")

        employees = Employee.objects.filter(
            organization=organization,
            is_active=not inactive_only,
        ).select_related(
            "work_state", "branch", "department_ref", "designation_ref",
            "access_role", "reports_to",
        ).prefetch_related("documents")

        # Scope (batch 2): all (employee.view_all) | team (employee.view_team)
        # | self (own row).
        scope, scope_error = resolve_scope(
            request, organization, request.data.get("scope"),
            team_code="employee.view_team", all_code="employee.view_all",
        )

        if scope_error:
            return scope_error

        employees = scope.filter(employees, "id")

        # -------------------------------------------------
        # FILTERS (batch 1)
        # -------------------------------------------------
        for key, lookup in (
            ("branch_id", "branch_id"),
            ("department_id", "department_ref_id"),
            ("designation_id", "designation_ref_id"),
            ("access_role_id", "access_role_id"),
            ("reports_to_id", "reports_to_id"),
        ):
            value = request.data.get(key)
            if value not in (None, ""):
                try:
                    employees = employees.filter(**{lookup: int(value)})
                except (TypeError, ValueError):
                    return Response(
                        {"status": False, "message": f"{key} must be a number."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        # -------------------------------------------------
        # SEARCH
        # -------------------------------------------------

        search = request.data.get("search")

        if search:

            search = search.strip()

            employees = employees.filter(
                Q(employee_code__codecontains=search)
                | Q(old_staff_number__codecontains=search)          # batch 51
                | Q(first_name__icontains=search)
                | Q(middle_name__icontains=search)
                | Q(last_name__icontains=search)
                | Q(mobile__icontains=search)
                | Q(personal_email__icontains=search)
                | Q(department__icontains=search)
                | Q(designation__icontains=search)
            )

        # -------------------------------------------------
        # ORDERING
        # -------------------------------------------------

        # Batch 46: employment type filter
        if request.data.get("employment_type"):
            employees = employees.filter(employment_type=str(request.data.get("employment_type")).upper())

        employees = employees.order_by("-created_at")

        # Batch 29: optional pagination (only when "page" is sent).
        from common.pagination import PaginationError, paginate
        try:
            employees, pagination = paginate(request, employees)
        except PaginationError as exc:
            return Response({"status": False, "message": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # -------------------------------------------------
        # SERIALIZE
        # -------------------------------------------------

        serializer = EmployeeListSerializer(
            employees,
            many=True,
            context={"request": request},
        )

        # -------------------------------------------------
        # RESPONSE
        # -------------------------------------------------

        body = {
            "status": True,
            "message": "Employees fetched successfully.",
            "data": serializer.data,
            "scope_applied": scope.scope,
        }
        if pagination:
            body["pagination"] = pagination
        return Response(body, status=status.HTTP_200_OK)


# =========================================================
# EMPLOYEE DETAIL
# =========================================================
class EmployeeDetailAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        employee_id = request.data.get("employee_id")

        if not employee_id:
            return Response(
                {
                    "status": False,
                    "message": "employee_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # -------------------------------------------------
        # GET EMPLOYEE
        # -------------------------------------------------

        employee = Employee.objects.filter(
            id=employee_id,
            organization=organization,
            is_active=True,
        ).first()

        if not employee:
            return Response(
                {
                    "status": False,
                    "message": "Employee not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        scope, _scope_error = resolve_scope(
            request, organization,
            team_code="employee.view_team", all_code="employee.view_all",
        )

        if scope is None or not scope.allows(employee.id):
            return Response(
                {
                    "status": False,
                    "message": "You do not have permission to view this employee.",
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        # -------------------------------------------------
        # SERIALIZE
        # -------------------------------------------------

        serializer = EmployeeDetailSerializer(
            employee,
            context={"request": request},
        )

        # -------------------------------------------------
        # RESPONSE
        # -------------------------------------------------

        return Response(
            {
                "status": True,
                "message": "Employee details fetched successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# UPDATE EMPLOYEE
# =========================================================
def _quiet_delete(path):
    """Batch 61b: delete a stored photo; a storage error is logged, never fails the request (the change is saved)."""
    try:
        delete_from_s3(path)
    except Exception:                                          # noqa: BLE001 - delete_from_s3 logs it
        pass


class EmployeeUpdateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        denied = require_perm(request, organization, "employee.update")
        if denied:
            return denied

        employee_id = request.data.get("employee_id")

        if not employee_id:
            return Response(
                {
                    "status": False,
                    "message": "employee_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # -------------------------------------------------
        # GET EMPLOYEE
        # -------------------------------------------------

        employee = Employee.objects.filter(
            id=employee_id,
            organization=organization,
            is_active=True,
        ).first()

        if not employee:
            return Response(
                {
                    "status": False,
                    "message": "Employee not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # Batch 46: job history snapshot (designation / department / branch / manager / type / end date)
        from .lifecycle import snapshot as _job_snapshot
        job_before = _job_snapshot(employee)

        # -------------------------------------------------
        # OLD DATA FOR AUDIT
        # -------------------------------------------------

        old_data = {
            "first_name": employee.first_name,
            "middle_name": employee.middle_name,
            "last_name": employee.last_name,
            "date_of_birth": employee.date_of_birth,
            "gender": employee.gender,
            "mobile": employee.mobile,
            "alternate_mobile": employee.alternate_mobile,
            "personal_email": employee.personal_email,
            "address": employee.address,
            "state": employee.state,
            "district": employee.district,
            "taluka": employee.taluka,
            "pincode": employee.pincode,
            "designation": employee.designation,
            "department": employee.department,
            "joining_date": employee.joining_date,
            "employment_status": employee.employment_status,
            "resignation_date": employee.resignation_date,
            "emergency_contact_name": employee.emergency_contact_name,
            "emergency_contact_number": employee.emergency_contact_number,
            "emergency_contact_relation": employee.emergency_contact_relation,
            "profile_photo": (
                employee.profile_photo.name
                if employee.profile_photo
                else None
            ),
        }

        # -------------------------------------------------
        # VALIDATE EMPLOYEE DATA
        # -------------------------------------------------

        serializer = EmployeeUpdateSerializer(
            employee,
            data=request.data,
            partial=True,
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

        # Batch 1: branch / department / designation / access role / manager
        org_changes, org_errors = resolve_org_assignments(
            request.data,
            organization,
            employee=employee,
            can_assign_access=has_perm(request, organization, "access.manage"),
        )

        if org_errors:
            return Response(
                {
                    "status": False,
                    "message": "Validation failed.",
                    "errors": org_errors,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_data["org_links"] = {
            "branch_id": employee.branch_id,
            "department_id": employee.department_ref_id,
            "designation_id": employee.designation_ref_id,
            "access_role_id": employee.access_role_id,
            "reports_to_id": employee.reports_to_id,
        }

        validated_data = serializer.validated_data
        User = get_user_model()

        # -------------------------------------------------
        # VALIDATE LINKED USER ACCOUNT
        # Only validate fields included in this request.
        # Employees without a linked User need no validation.
        # -------------------------------------------------

        linked_user = employee.user

        if linked_user:
            account_errors = {}

            # Validate the login email only when it changes (batch 62: personal or work email).
            _src = validated_data.get("login_email_source", employee.login_email_source)
            login_field = "work_email" if _src == "WORK" else "personal_email"
            if login_field in validated_data or "login_email_source" in validated_data:
                new_email = validated_data.get(login_field, getattr(employee, login_field))

                if not new_email:
                    account_errors[login_field] = [
                        "Email cannot be empty for an employee with a linked User account."
                    ]

                elif User.objects.filter(
                    email__iexact=new_email
                ).exclude(
                    pk=linked_user.pk
                ).exists():
                    account_errors[login_field] = [
                        "This email is already associated with another User account."
                    ]

            # Validate mobile only when mobile is sent.
            if "mobile" in validated_data:
                new_mobile = validated_data["mobile"]

                if not new_mobile:
                    account_errors["mobile"] = [
                        "Mobile number cannot be empty for an employee with a linked User account."
                    ]

                elif len(new_mobile) > 15:
                    account_errors["mobile"] = [
                        "Mobile number cannot exceed 15 characters for a linked User account."
                    ]

                elif User.objects.filter(
                    mobile=new_mobile
                ).exclude(
                    pk=linked_user.pk
                ).exists():
                    account_errors["mobile"] = [
                        "This mobile number is already associated with another User account."
                    ]

            if account_errors:
                return Response(
                    {
                        "status": False,
                        "message": "Linked User account validation failed.",
                        "errors": account_errors,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # -------------------------------------------------
        # UPDATE EMPLOYEE
        # -------------------------------------------------

        employee = serializer.save(
            updated_by=request.user,
        )

        apply_org_assignments(
            employee,
            org_changes,
            text_sent={f for f in ("department", "designation") if f in request.data},
        )

        # Batch 46: one history row when a job field changed
        from .lifecycle import record_update as _job_record
        employee.refresh_from_db()
        _job_record(job_before, employee, request.user)

        # -------------------------------------------------
        # SYNCHRONIZE LINKED USER
        # Update only fields included in the request.
        # -------------------------------------------------

        linked_user = employee.user

        if linked_user:
            user_fields_to_update = []

            if "first_name" in validated_data:
                linked_user.first_name = employee.first_name
                user_fields_to_update.append("first_name")

            if "last_name" in validated_data:
                linked_user.last_name = employee.last_name
                user_fields_to_update.append("last_name")

            if "mobile" in validated_data:
                linked_user.mobile = employee.mobile
                user_fields_to_update.append("mobile")

            if login_field in validated_data or "login_email_source" in validated_data:     # batch 62
                from .services import login_email_of
                linked_user.email = login_email_of(employee)
                user_fields_to_update.append("email")

            if user_fields_to_update:
                linked_user.save(
                    update_fields=user_fields_to_update
                )

        # -------------------------------------------------
        # PROFILE PHOTO REPLACEMENT
        # -------------------------------------------------

        old_profile_photo = (
            employee.profile_photo.name
            if employee.profile_photo
            else None
        )

        new_profile_photo = request.FILES.get("profile_photo")
        profile_photo_changed = False

        if new_profile_photo:

            # Delete old profile photo from S3.
            if employee.profile_photo:
                delete_from_s3(employee.profile_photo)

            # Upload replacement profile photo.
            profile_photo_path = upload_to_s3(
                file=new_profile_photo,
                folder="employees/profile",
            )

            employee.profile_photo = profile_photo_path

            employee.save(
                update_fields=[
                    "profile_photo",
                    "updated_by",
                    "updated_at",
                ]
            )

            profile_photo_changed = True

        elif employee.profile_photo and str(request.data.get("remove_profile_photo") or "").strip().lower() in (
                "1", "true", "yes"):
            # Batch 61b: remove the photo (no new file sent). Unlike photo/reset/, the employee does not get the
            # one-time "set my own photo" again.
            old_photo = employee.profile_photo.name
            employee.profile_photo = None
            employee.save(update_fields=["profile_photo", "updated_by", "updated_at"])
            transaction.on_commit(lambda: _quiet_delete(old_photo))
            profile_photo_changed = True

        # -------------------------------------------------
        # REMOVE OLD DOCUMENTS
        # -------------------------------------------------

        # Works for multipart (repeated keys) and JSON (a list).
        if hasattr(request.data, "getlist"):
            remove_document_ids = request.data.getlist("remove_document_ids")
        else:
            remove_document_ids = request.data.get("remove_document_ids") or []
            if not isinstance(remove_document_ids, list):
                remove_document_ids = [remove_document_ids]

        removed_documents = []

        for document_id in remove_document_ids:
            document = EmployeeDocument.objects.filter(
                id=document_id,
                employee=employee,
            ).first()

            if not document:
                continue

            removed_documents.append(
                {
                    "id": document.id,
                    "title": document.title,
                    "file": (
                        document.file.name
                        if document.file
                        else None
                    ),
                }
            )

            # Delete document from S3.
            if document.file:
                delete_from_s3(document.file)

            # Delete database record.
            document.delete()

        # -------------------------------------------------
        # ADD NEW DOCUMENTS
        # -------------------------------------------------

        files = request.FILES.getlist("documents")
        added_documents = []

        for file in files:
            file_path = upload_to_s3(
                file=file,
                folder="employees/documents",
            )

            document = EmployeeDocument.objects.create(
                employee=employee,
                title=file.name,
                file=file_path,
                uploaded_by=request.user,
            )

            added_documents.append(
                {
                    "id": document.id,
                    "title": document.title,
                    "file": document.file.name,
                }
            )

        # -------------------------------------------------
        # NEW DATA FOR AUDIT
        # -------------------------------------------------

        new_data = {
            "first_name": employee.first_name,
            "middle_name": employee.middle_name,
            "last_name": employee.last_name,
            "date_of_birth": employee.date_of_birth,
            "gender": employee.gender,
            "mobile": employee.mobile,
            "alternate_mobile": employee.alternate_mobile,
            "personal_email": employee.personal_email,
            "address": employee.address,
            "state": employee.state,
            "district": employee.district,
            "taluka": employee.taluka,
            "pincode": employee.pincode,
            "designation": employee.designation,
            "department": employee.department,
            "joining_date": employee.joining_date,
            "employment_status": employee.employment_status,
            "resignation_date": employee.resignation_date,
            "emergency_contact_name": employee.emergency_contact_name,
            "emergency_contact_number": employee.emergency_contact_number,
            "emergency_contact_relation": employee.emergency_contact_relation,
            "profile_photo": (
                employee.profile_photo.name
                if employee.profile_photo
                else None
            ),
        }

        new_data["org_links"] = {
            "branch_id": employee.branch_id,
            "department_id": employee.department_ref_id,
            "designation_id": employee.designation_ref_id,
            "access_role_id": employee.access_role_id,
            "reports_to_id": employee.reports_to_id,
        }

        if profile_photo_changed:
            new_data["profile_photo_changed"] = True
            new_data["old_profile_photo"] = old_profile_photo

        if added_documents:
            new_data["documents_added"] = added_documents

        if removed_documents:
            new_data["documents_removed"] = removed_documents

        # -------------------------------------------------
        # AUDIT LOG
        # -------------------------------------------------

        log_activity(
            request=request,
            action="UPDATE",
            module="EMPLOYEE",
            object_type="Employee",
            object_id=employee.id,
            description=f"Employee {employee.employee_code} updated.",
            old_data=old_data,
            new_data=new_data,
        )

        # -------------------------------------------------
        # RESPONSE
        # Existing response structure preserved.
        # -------------------------------------------------

        return Response(
            {
                "status": True,
                "message": "Employee updated successfully.",
                "data": EmployeeDetailSerializer(
                    employee,
                    context={"request": request},
                ).data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# DEACTIVATE EMPLOYEE / SOFT DELETE
# =========================================================
class EmployeeDeactivateAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        denied = require_perm(request, organization, "employee.update")
        if denied:
            return denied

        employee_id = request.data.get("employee_id")

        if not employee_id:
            return Response(
                {
                    "status": False,
                    "message": "employee_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # -------------------------------------------------
        # GET EMPLOYEE
        # -------------------------------------------------

        employee = Employee.objects.filter(
            id=employee_id,
            organization=organization,
            is_active=True,
        ).first()

        if not employee:
            return Response(
                {
                    "status": False,
                    "message": "Employee not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # -------------------------------------------------
        # OLD DATA
        # -------------------------------------------------

        old_data = {
            "is_active": employee.is_active,
            "employment_status": employee.employment_status,
        }

        # -------------------------------------------------
        # SOFT DELETE
        # -------------------------------------------------

        # Batch 4: last working day closes open shift / salary assignments.
        from datetime import date as _date
        from django.utils import timezone as _tz

        raw_lwd = request.data.get("last_working_day")
        try:
            last_working_day = (
                _date.fromisoformat(str(raw_lwd)) if raw_lwd
                else (employee.resignation_date or _tz.localdate())
            )
        except ValueError:
            return Response(
                {"status": False, "message": "last_working_day must use YYYY-MM-DD format."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        closed = close_open_assignments(employee, last_working_day)

        employee.is_active = False
        employee.employment_status = "INACTIVE"
        employee.updated_by = request.user

        employee.save(
            update_fields=[
                "is_active",
                "employment_status",
                "updated_by",
                "updated_at",
            ]
        )

        # -------------------------------------------------
        # LOGIN: organization membership off; the user account is
        # deactivated when no other active organization is left
        # (owners and super admins are never touched).
        # -------------------------------------------------
        login_disabled = False
        user = employee.user
        if user is not None and organization.owner_id != user.id and not is_super_admin(user):
            OrganizationMembership.objects.filter(
                organization=organization, user=user, is_active=True,
            ).update(is_active=False)
            still_member = OrganizationMembership.objects.filter(
                user=user, is_active=True, organization__is_active=True,
            ).exists()
            if not still_member and user.is_active:
                user.is_active = False
                user.save(update_fields=["is_active"])
                login_disabled = True

        # Assets still with the employee (information only; exit is not blocked).
        from app.assets.models import Asset

        assets_held = [
            {"id": a.id, "asset_code": a.asset_code, "name": a.name}
            for a in Asset.objects.filter(
                organization=organization, current_holder=employee, status="ASSIGNED", is_active=True,
            ).order_by("name")
        ]

        # -------------------------------------------------
        # AUDIT LOG
        # -------------------------------------------------

        log_activity(
            request=request,
            action="DELETE",
            module="EMPLOYEE",
            object_type="Employee",
            object_id=employee.id,
            description=f"Employee {employee.employee_code} deactivated.",
            old_data=old_data,
            new_data={
                "is_active": False,
                "employment_status": "INACTIVE",
                "last_working_day": str(last_working_day),
                **closed,
            },
        )

        # -------------------------------------------------
        # RESPONSE
        # -------------------------------------------------

        # Batch 53: people still reporting to this employee (move them with employees/manager-handover/).
        from .services import direct_reports_info
        reports = direct_reports_info(employee)
        return Response(
            {
                "status": True,
                "message": "Employee deactivated successfully." + (
                    f" {reports['count']} people still report to this employee; move them with Manager handover."
                    if reports["count"] else ""),
                "data": {
                    "last_working_day": str(last_working_day),
                    **closed,
                    "login_disabled": login_disabled,
                    "assets_held": assets_held,
                    "direct_reports": reports,
                },
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# UPLOAD EMPLOYEE DOCUMENT
# =========================================================
class EmployeeDocumentUploadAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        denied = require_perm(request, organization, "employee.update")
        if denied:
            return denied

        employee_id = request.data.get("employee_id")

        if not employee_id:
            return Response(
                {
                    "status": False,
                    "message": "employee_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # -------------------------------------------------
        # GET EMPLOYEE
        # -------------------------------------------------

        employee = Employee.objects.filter(
            id=employee_id,
            organization=organization,
            is_active=True,
        ).first()

        if not employee:
            return Response(
                {
                    "status": False,
                    "message": "Employee not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # -------------------------------------------------
        # GET FILE
        # -------------------------------------------------

        file = request.FILES.get("file")

        if not file:
            return Response(
                {
                    "status": False,
                    "message": "file is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # -------------------------------------------------
        # TITLE / DESCRIPTION
        # -------------------------------------------------

        title = request.data.get("title")

        if not title:
            title = file.name

        description = request.data.get("description")

        # Batch 45: optional type / expiry / acknowledgement (checked before the file is stored).
        document_type = request.data.get("document_type") or "OTHER"
        from common.document_types import DOCUMENT_TYPE_CODES as _TYPES
        b45_errors = {}
        if document_type not in _TYPES:
            b45_errors["document_type"] = ["Unknown document type."]
        expiry_date = None
        if request.data.get("expiry_date"):
            try:
                expiry_date = date.fromisoformat(str(request.data.get("expiry_date")))
            except ValueError:
                b45_errors["expiry_date"] = ["Use YYYY-MM-DD."]
        requires_ack = str(request.data.get("requires_acknowledgement") or "").strip().lower() in ("1", "true", "yes")
        if b45_errors:
            return Response({"status": False, "message": "Validation failed.", "errors": b45_errors},
                            status=status.HTTP_400_BAD_REQUEST)

        # -------------------------------------------------
        # UPLOAD TO S3
        # -------------------------------------------------

        file_path = upload_to_s3(
            file=file,
            folder="employees/documents",
        )

        # -------------------------------------------------
        # CREATE DOCUMENT
        # -------------------------------------------------

        document = EmployeeDocument.objects.create(
            employee=employee,
            title=title,
            file=file_path,
            description=description,
            uploaded_by=request.user,
            document_type=document_type,
            expiry_date=expiry_date,
            requires_acknowledgement=requires_ack,
        )
        if requires_ack and employee.user_id:
            from app.communications.notification_service import notify as _n
            transaction.on_commit(lambda: _n(
                users=[employee.user], event_code="DOCUMENT_ACK_REQUIRED", title="Please read and acknowledge",
                body=f"Open '{document.title}' in My documents and acknowledge it.",
                reference_type="employee_document", reference_id=document.id))

        # -------------------------------------------------
        # AUDIT LOG
        # -------------------------------------------------

        log_activity(
            request=request,
            action="UPLOAD",
            module="EMPLOYEE",
            object_type="EmployeeDocument",
            object_id=document.id,
            description=(
                f"Document uploaded for employee "
                f"{employee.employee_code}."
            ),
            new_data={
                "employee_id": employee.id,
                "employee_code": employee.employee_code,
                "document_id": document.id,
                "title": document.title,
                "file": document.file.name
                if document.file
                else None,
                "description": document.description,
            },
        )

        # -------------------------------------------------
        # RESPONSE
        # -------------------------------------------------

        return Response(
            {
                "status": True,
                "message": "Employee document uploaded successfully.",
                "data": {
                    "id": document.id,
                    "title": document.title,
                    "file": document.file.name
                    if document.file
                    else None,
                    "description": document.description,
                    "created_at": document.created_at,
                    # batch 45
                    "document_type": document.document_type,
                    "expiry_date": document.expiry_date,
                    "requires_acknowledgement": document.requires_acknowledgement,
                    "acknowledged_at": document.acknowledged_at,
                },
            },
            status=status.HTTP_201_CREATED,
        )


# =========================================================
# DELETE EMPLOYEE DOCUMENT
# =========================================================
class EmployeeDocumentDeleteAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        denied = require_perm(request, organization, "employee.update")
        if denied:
            return denied

        document_id = request.data.get("document_id")

        if not document_id:
            return Response(
                {
                    "status": False,
                    "message": "document_id is required.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # -------------------------------------------------
        # GET DOCUMENT
        # -------------------------------------------------

        document = EmployeeDocument.objects.filter(
            id=document_id,
            employee__organization=organization,
            employee__is_active=True,
        ).select_related("employee").first()

        if not document:
            return Response(
                {
                    "status": False,
                    "message": "Employee document not found.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        # -------------------------------------------------
        # OLD DATA FOR AUDIT
        # -------------------------------------------------

        old_data = {
            "employee_id": document.employee.id,
            "employee_code": document.employee.employee_code,
            "document_id": document.id,
            "title": document.title,
            "file": document.file.name
            if document.file
            else None,
            "description": document.description,
        }

        employee_code = document.employee.employee_code

        # -------------------------------------------------
        # DELETE FROM S3
        # -------------------------------------------------

        if document.file:
            delete_from_s3(document.file)

        # -------------------------------------------------
        # DELETE DATABASE RECORD
        # -------------------------------------------------

        document.delete()

        # -------------------------------------------------
        # AUDIT LOG
        # -------------------------------------------------

        log_activity(
            request=request,
            action="DELETE",
            module="EMPLOYEE",
            object_type="EmployeeDocument",
            object_id=document_id,
            description=(
                f"Document deleted from employee "
                f"{employee_code}."
            ),
            old_data=old_data,
            new_data=None,
        )

        # -------------------------------------------------
        # RESPONSE
        # -------------------------------------------------

        return Response(
            {
                "status": True,
                "message": "Employee document deleted successfully.",
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# MY EMPLOYEE PROFILE (employee self-service)
# =========================================================
class MyEmployeeProfileAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        employee, error_response = get_current_employee(request)
        if error_response:
            return error_response

        # Refresh from DB to include prefetched relations cleanly.
        employee = (
            Employee.objects
            .filter(id=employee.id, is_active=True)
            .select_related("work_state", "organization")
            .prefetch_related("documents")
            .first()
        )

        if not employee:
            return Response(
                {
                    "status": False,
                    "message": "Your employee profile is no longer active.",
                },
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = MyEmployeeProfileSerializer(
            employee,
            context={"request": request},
        )

        log_activity(
            request=request,
            action="VIEW",
            module="EMPLOYEE",
            object_type="Employee",
            object_id=employee.id,
            description=(
                f"Employee {employee.employee_code} viewed their own profile."
            ),
        )

        return Response(
            {
                "status": True,
                "message": "Your profile fetched successfully.",
                "data": serializer.data,
            },
            status=status.HTTP_200_OK,
        )


# =========================================================
# =========================================================
# DEPARTMENT / DESIGNATION MASTERS (per organization)
# list = any member; create / update / deactivate = org.manage
# =========================================================
# =========================================================
class _MasterBase(OrgAPIView):
    model = None
    read_serializer = None
    write_serializer = None
    id_field = None       # "department_id"
    label = None          # "Department"
    module = None         # "DEPARTMENT"
    search_fields = ("name",)

    def queryset(self, organization):
        return self.model.objects.filter(organization=organization).annotate(
            employee_count=Count("employees", filter=Q(employees__is_active=True), distinct=True)
        )

    def serialize(self, organization, pk):
        return self.read_serializer(self.queryset(organization).get(pk=pk)).data


class _MasterList(_MasterBase):
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        qs = self.queryset(organization)
        search = (request.data.get("search") or "").strip()
        if search:
            q = Q()
            for f in self.search_fields:
                q |= Q(**{f"{f}__icontains": search})
            qs = qs.filter(q)
        is_active = self.parse_bool(request.data.get("is_active"))
        if is_active is not None:
            qs = qs.filter(is_active=is_active)
        return self.ok(f"{self.label}s fetched successfully.",
                       self.read_serializer(qs.order_by("name"), many=True).data)


class _MasterCreate(_MasterBase):
    @transaction.atomic
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        denied = require_perm(request, organization, "org.manage")
        if denied:
            return denied
        serializer = self.write_serializer(data=request.data, context={"organization": organization})
        if not serializer.is_valid():
            return self.fail("Validation failed.", serializer.errors)
        obj = serializer.save(organization=organization, created_by=request.user, updated_by=request.user)
        data = self.serialize(organization, obj.pk)
        log_activity(request=request, action="CREATE", module=self.module, object_type=self.model.__name__,
                     object_id=obj.id, description=f"{self.label} '{obj.name}' created.", new_data=data)
        return self.ok(f"{self.label} created successfully.", data, status.HTTP_201_CREATED)


class _MasterUpdate(_MasterBase):
    @transaction.atomic
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        denied = require_perm(request, organization, "org.manage")
        if denied:
            return denied
        pk = request.data.get(self.id_field)
        if not pk:
            return self.fail(f"{self.id_field} is required.")
        obj = self.model.objects.filter(pk=pk, organization=organization).first()
        if not obj:
            return self.fail(f"{self.label} not found.", http_status=status.HTTP_404_NOT_FOUND)

        old = self.serialize(organization, obj.pk)
        serializer = self.write_serializer(obj, data=request.data, partial=True,
                                           context={"organization": organization})
        if not serializer.is_valid():
            return self.fail("Validation failed.", serializer.errors)
        obj = serializer.save(updated_by=request.user)

        # Keep the legacy text field on linked employees in step with a rename.
        if "name" in serializer.validated_data and old["name"] != obj.name:
            text_field = "department" if self.model is Department else "designation"
            obj.employees.update(**{text_field: obj.name})

        data = self.serialize(organization, obj.pk)
        log_activity(request=request, action="UPDATE", module=self.module, object_type=self.model.__name__,
                     object_id=obj.id, description=f"{self.label} '{obj.name}' updated.",
                     old_data=old, new_data=data)
        return self.ok(f"{self.label} updated successfully.", data)


class _MasterDeactivate(_MasterBase):
    @transaction.atomic
    def post(self, request):
        organization, error = get_user_organization(request)
        if error:
            return error
        denied = require_perm(request, organization, "org.manage")
        if denied:
            return denied
        pk = request.data.get(self.id_field)
        if not pk:
            return self.fail(f"{self.id_field} is required.")
        obj = self.model.objects.filter(pk=pk, organization=organization, is_active=True).first()
        if not obj:
            return self.fail(f"Active {self.label.lower()} not found.", http_status=status.HTTP_404_NOT_FOUND)
        in_use = obj.employees.filter(is_active=True).count()
        if in_use:
            return self.fail(f"This {self.label.lower()} is assigned to {in_use} active employee(s). Reassign them first.")
        obj.is_active = False
        obj.updated_by = request.user
        obj.save(update_fields=["is_active", "updated_by", "updated_at"])
        log_activity(request=request, action="DELETE", module=self.module, object_type=self.model.__name__,
                     object_id=obj.id, description=f"{self.label} '{obj.name}' deactivated.",
                     old_data={"is_active": True}, new_data={"is_active": False})
        return self.ok(f"{self.label} deactivated successfully.", {"id": obj.id, "is_active": False})


_DEPT = dict(model=Department, read_serializer=DepartmentSerializer, write_serializer=DepartmentWriteSerializer,
             id_field="department_id", label="Department", module="DEPARTMENT", search_fields=("name", "code"))
_DESIG = dict(model=Designation, read_serializer=DesignationSerializer, write_serializer=DesignationWriteSerializer,
              id_field="designation_id", label="Designation", module="DESIGNATION")

DepartmentListAPIView = type("DepartmentListAPIView", (_MasterList,), _DEPT)
DepartmentCreateAPIView = type("DepartmentCreateAPIView", (_MasterCreate,), _DEPT)
DepartmentUpdateAPIView = type("DepartmentUpdateAPIView", (_MasterUpdate,), _DEPT)
DepartmentDeactivateAPIView = type("DepartmentDeactivateAPIView", (_MasterDeactivate,), _DEPT)

DesignationListAPIView = type("DesignationListAPIView", (_MasterList,), _DESIG)
DesignationCreateAPIView = type("DesignationCreateAPIView", (_MasterCreate,), _DESIG)
DesignationUpdateAPIView = type("DesignationUpdateAPIView", (_MasterUpdate,), _DESIG)
DesignationDeactivateAPIView = type("DesignationDeactivateAPIView", (_MasterDeactivate,), _DESIG)


# =========================================================
# EMPLOYEE REACTIVATE (rehire) — mirror of deactivate
# =========================================================
class EmployeeReactivateAPIView(APIView):
    """
    Brings a deactivated employee back: same record, same history, same login.
    Shift and salary are not restored; assign them again like for a joiner.
    """
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        from datetime import date as _date

        organization, error_response = get_user_organization(request)

        if error_response:
            return error_response

        denied = require_perm(request, organization, "employee.update")
        if denied:
            return denied

        employee_id = request.data.get("employee_id")

        if not employee_id:
            return Response(
                {"status": False, "message": "employee_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        employee = Employee.objects.filter(
            id=employee_id,
            organization=organization,
            is_active=False,
        ).select_related("user").first()

        if not employee:
            return Response(
                {"status": False, "message": "Inactive employee not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Batch 54: plan employee limit
        limit_msg = _plan_capacity_error(organization)
        if limit_msg:
            return Response({"status": False, "message": limit_msg, "data": {"reason": "EMPLOYEE_LIMIT"}},
                            status=status.HTTP_403_FORBIDDEN)

        raw_joining = request.data.get("joining_date")
        try:
            joining_date = _date.fromisoformat(str(raw_joining)) if raw_joining else None
        except ValueError:
            return Response(
                {"status": False, "message": "joining_date must use YYYY-MM-DD format."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_data = {
            "is_active": employee.is_active,
            "employment_status": employee.employment_status,
            "joining_date": str(employee.joining_date) if employee.joining_date else None,
            "resignation_date": str(employee.resignation_date) if employee.resignation_date else None,
        }

        # -------------------------------------------------
        # EMPLOYEE BACK TO ACTIVE
        # -------------------------------------------------
        employee.is_active = True
        employee.employment_status = "ACTIVE"
        employee.resignation_date = None
        fields = ["is_active", "employment_status", "resignation_date", "updated_by", "updated_at"]
        if joining_date:
            employee.joining_date = joining_date
            fields.append("joining_date")
        employee.updated_by = request.user
        employee.save(update_fields=fields)

        # -------------------------------------------------
        # LOGIN BACK ON (membership + user account)
        # -------------------------------------------------
        login_enabled = False
        user = employee.user
        if user is not None:
            OrganizationMembership.objects.update_or_create(
                organization=organization,
                user=user,
                defaults={"is_active": True},
            )
            if not user.is_active:
                user.is_active = True
                user.save(update_fields=["is_active"])
            login_enabled = True

        log_activity(
            request=request,
            action="UPDATE",
            module="EMPLOYEE",
            object_type="Employee",
            object_id=employee.id,
            description=f"Employee {employee.employee_code} reactivated.",
            old_data=old_data,
            new_data={
                "is_active": True,
                "employment_status": "ACTIVE",
                "joining_date": str(employee.joining_date) if employee.joining_date else None,
            },
        )

        return Response(
            {
                "status": True,
                "message": "Employee reactivated successfully.",
                "data": {
                    "employee_id": employee.id,
                    "employee_code": employee.employee_code,
                    "joining_date": str(employee.joining_date) if employee.joining_date else None,
                    "login_enabled": login_enabled,
                    "has_login": user is not None,
                    "next_steps": [
                        "Assign a shift (attendance).",
                        "Assign a salary structure (payroll).",
                    ],
                },
            },
            status=status.HTTP_200_OK,
        )



# =========================================================
# =========================================================
# PROBATION (batch 29)
#   #A probation/list/     scope employee.view_team | view_all
#   #A probation/confirm/  perm employee.update (+ scope, not own)
#   #A probation/extend/   perm employee.update (+ scope, not own)
# =========================================================
# =========================================================

def _probation_row(e, today):
    days_left = (e.probation_end_date - today).days if e.probation_end_date else None
    return {
        "employee_id": e.id, "employee_code": e.employee_code,
        "name": f"{e.first_name} {e.last_name or ''}".strip(),
        "department": e.department_ref.name if e.department_ref_id else e.department,
        "reports_to_id": e.reports_to_id, "joining_date": e.joining_date,
        "confirmation_status": e.confirmation_status, "probation_end_date": e.probation_end_date,
        "days_left": days_left, "overdue": days_left is not None and days_left < 0,
        "confirmed_on": e.confirmed_on,
        "history": [{"action": ev.action, "old_end_date": ev.old_end_date, "new_end_date": ev.new_end_date,
                     "note": ev.note, "by_name": (ev.by.get_full_name() or ev.by.username) if ev.by else None,
                     "at": ev.at} for ev in e.probation_events.all()],
    }


class _ProbationBase(OrgAPIView):
    def target(self, request, organization):
        from django.utils import timezone as tz  # noqa: F401
        employee = Employee.objects.filter(id=request.data.get("employee_id") or 0, organization=organization,
                                           is_active=True).first()
        if employee is None:
            return None, self.fail("Employee not found.", http_status=status.HTTP_404_NOT_FOUND)
        denied = require_perm(request, organization, "employee.update")
        if denied:
            return None, denied
        scope, err = resolve_scope(request, organization, None, team_code="employee.view_team",
                                   all_code="employee.view_all")
        if err:
            return None, err
        if scope.employee and scope.employee.id == employee.id:
            return None, self.fail("You cannot change your own probation.", http_status=status.HTTP_403_FORBIDDEN)
        if not scope.allows(employee.id):
            return None, self.fail("This employee is outside your scope.", http_status=status.HTTP_403_FORBIDDEN)
        return employee, None


class ProbationListAPIView(_ProbationBase):
    """#A Employees on probation (soonest end first); due_within_days filter."""

    def post(self, request):
        from django.utils import timezone as tz
        organization, err = get_user_organization(request)
        if err:
            return err
        scope, err = resolve_scope(request, organization, request.data.get("scope"),
                                   team_code="employee.view_team", all_code="employee.view_all")
        if err:
            return err
        status_value = request.data.get("confirmation_status") or "ON_PROBATION"
        qs = scope.filter(Employee.objects.filter(organization=organization, is_active=True,
                                                  confirmation_status=status_value), "id") \
            .select_related("department_ref").prefetch_related("probation_events__by")
        today = tz.localdate()
        if request.data.get("due_within_days") not in (None, ""):
            try:
                qs = qs.filter(probation_end_date__lte=today + timedelta(days=int(request.data["due_within_days"])))
            except (TypeError, ValueError):
                return self.fail("due_within_days must be a number.")
        qs = qs.order_by("probation_end_date", "id")
        from common.pagination import PaginationError, paginate
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        body = self.ok("Probation list fetched successfully.", [_probation_row(e, today) for e in rows])
        body.data["scope_applied"] = scope.scope
        if pagination:
            body.data["pagination"] = pagination
        return body


class ProbationConfirmAPIView(_ProbationBase):
    """#A Confirm an employee on probation."""

    @transaction.atomic
    def post(self, request):
        from django.utils import timezone as tz
        from .models import ProbationEvent
        organization, err = get_user_organization(request)
        if err:
            return err
        employee, err = self.target(request, organization)
        if err:
            return err
        if employee.confirmation_status != "ON_PROBATION":
            return self.fail("This employee is not on probation.")
        try:
            confirmed_on = date.fromisoformat(str(request.data.get("confirmed_on"))) \
                if request.data.get("confirmed_on") else tz.localdate()
        except ValueError:
            return self.fail("Validation failed.", {"confirmed_on": ["Use YYYY-MM-DD."]})
        employee.confirmation_status, employee.confirmed_on = "CONFIRMED", confirmed_on
        employee.save(update_fields=["confirmation_status", "confirmed_on"])
        ProbationEvent.objects.create(employee=employee, action="CONFIRMED", old_end_date=employee.probation_end_date,
                                      new_end_date=None, note=(request.data.get("note") or "").strip(),
                                      by=request.user)
        log_activity(request=request, action="UPDATE", module="EMPLOYEE", object_type="Employee",
                     object_id=employee.id, description=f"{employee.employee_code} confirmed on {confirmed_on}.")
        if employee.user_id:
            from app.communications.notification_service import notify
            transaction.on_commit(lambda: notify(users=employee.user, event_code="PROBATION_CONFIRMED",
                                                 title="Confirmation", body=f"You are confirmed from {confirmed_on}.",
                                                 reference_type="employee", reference_id=employee.id))
        employee.refresh_from_db()
        return self.ok("Employee confirmed.", _probation_row(employee, tz.localdate()))


class ProbationExtendAPIView(_ProbationBase):
    """#A Extend probation to a new end date."""

    @transaction.atomic
    def post(self, request):
        from django.utils import timezone as tz
        from .models import ProbationEvent
        organization, err = get_user_organization(request)
        if err:
            return err
        employee, err = self.target(request, organization)
        if err:
            return err
        if employee.confirmation_status != "ON_PROBATION":
            return self.fail("This employee is not on probation.")
        try:
            new_end = date.fromisoformat(str(request.data.get("new_end_date")))
        except ValueError:
            return self.fail("Validation failed.", {"new_end_date": ["Use YYYY-MM-DD."]})
        if employee.probation_end_date and new_end <= employee.probation_end_date:
            return self.fail("Validation failed.", {"new_end_date": ["Must be after the current end date."]})
        note = (request.data.get("note") or "").strip()
        if not note:
            return self.fail("Validation failed.", {"note": ["Give the reason for the extension."]})
        old = employee.probation_end_date
        employee.probation_end_date, employee.probation_reminder_sent_for = new_end, None
        employee.save(update_fields=["probation_end_date", "probation_reminder_sent_for"])
        ProbationEvent.objects.create(employee=employee, action="EXTENDED", old_end_date=old, new_end_date=new_end,
                                      note=note, by=request.user)
        log_activity(request=request, action="UPDATE", module="EMPLOYEE", object_type="Employee",
                     object_id=employee.id, description=f"{employee.employee_code} probation extended to {new_end}.")
        if employee.user_id:
            from app.communications.notification_service import notify
            transaction.on_commit(lambda: notify(users=employee.user, event_code="PROBATION_EXTENDED",
                                                 title="Probation extended",
                                                 body=f"Your probation now ends on {new_end}.",
                                                 reference_type="employee", reference_id=employee.id))
        employee.refresh_from_db()
        return self.ok("Probation extended.", _probation_row(employee, tz.localdate()))


# =========================================================
# MY TEAM (batch 32)  #E #RM  the people I manage (reporting line)
# =========================================================
class MyTeamAPIView(OrgAPIView):
    """
    #E #RM People reporting to me (direct, or everyone below when the reach is ALL_LEVELS),
    basic details only, with today's attendance / leave. Empty list when I manage nobody
    or reporting-manager rights are switched off.
    """

    def post(self, request):
        from common.permissions import reporting_manager
        from django.utils import timezone as tz
        organization, err = get_user_organization(request)
        if err:
            return err
        info = reporting_manager(request, organization)
        me = info["employee"]
        if me is None:
            return self.fail("No active employee profile is linked to this user.", http_status=status.HTTP_404_NOT_FOUND)
        body = self.ok("Your team fetched successfully.", [])
        body.data.update({"count": 0, "enabled": info["enabled"], "reach": info["reach"]})
        if not info["active"]:
            return body
        ids = [i for i in info["team_ids"] if i != me.id]
        today = tz.localdate()
        team = (Employee.objects.filter(id__in=ids, organization=organization, is_active=True)
                .select_related("designation_ref", "department_ref").order_by("first_name", "last_name"))
        from app.attendance.models import AttendanceRecord
        from app.leave.models import LeaveApplication
        att = {r.employee_id: r.status for r in AttendanceRecord.objects.filter(
            organization=organization, employee_id__in=ids, work_date=today)}
        on_leave = set(LeaveApplication.objects.filter(organization=organization, employee_id__in=ids, status="APPROVED",
                                                       start_date__lte=today, end_date__gte=today)
                       .values_list("employee_id", flat=True))
        rows = []
        for e in team:
            photo = None
            if e.profile_photo:
                try:
                    from common.s3_utils import get_s3_file_url
                    photo = get_s3_file_url(e.profile_photo.name)
                except Exception:
                    photo = None
            rows.append({
                "id": e.id, "employee_code": e.employee_code,
                "name": " ".join(p for p in (e.first_name, e.middle_name, e.last_name) if p),
                "designation": e.designation_ref.name if e.designation_ref_id else e.designation,
                "department": e.department_ref.name if e.department_ref_id else e.department,
                "profile_photo": photo, "is_direct": e.reports_to_id == me.id,
                "today": {"attendance_status": att.get(e.id), "on_leave": e.id in on_leave},
            })
        body.data["data"], body.data["count"] = rows, len(rows)
        return body


# =========================================================
# BATCH 45: ONE-TIME OWN PHOTO, PROFILE CORRECTION REQUESTS, DOCUMENT TYPES / EXPIRY / ACKNOWLEDGEMENT
# =========================================================
import json as _json  # noqa: E402

from django.utils import timezone as _tz  # noqa: E402
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser  # noqa: E402

from app.communications.notification_service import notify as _notify  # noqa: E402
from common.document_types import DOCUMENT_TYPE_CODES, DOCUMENT_TYPE_LABELS  # noqa: E402
from common.permissions import RequiredPermsMixin, get_approver_users, has_any_perm  # noqa: E402

from . import profile_changes as pc  # noqa: E402
from .models import ProfileChangeRequest  # noqa: E402


def _emp_brief(e):
    return {"id": e.id, "employee_code": e.employee_code, "name": f"{e.first_name} {e.last_name or ''}".strip()}


def _tell(users, event, title, body, ref_type, ref_id):
    users = [u for u in (users or []) if u]
    if users:
        transaction.on_commit(lambda: _notify(users=users, event_code=event, title=title, body=body,
                                              reference_type=ref_type, reference_id=ref_id))


def _hr_users(organization, exclude_user_id=None):
    from app.approvals.engine import _users_with_code
    return [u for u in _users_with_code(organization, "employee.update") if u.id != exclude_user_id]


def document_row(d):
    return {
        "id": d.id, "employee_id": d.employee_id, "title": d.title,
        "file": d.file.name if d.file else None, "description": d.description,
        "document_type": d.document_type, "document_type_label": DOCUMENT_TYPE_LABELS.get(d.document_type),
        "expiry_date": d.expiry_date,
        "is_expired": bool(d.expiry_date and d.expiry_date < _tz.localdate()),
        "requires_acknowledgement": d.requires_acknowledgement, "acknowledged_at": d.acknowledged_at,
        "created_at": d.created_at,
    }


def _parse_date(value, field, errors):
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        errors[field] = ["Use YYYY-MM-DD."]
        return None


class _B45(RequiredPermsMixin, OrgAPIView):
    def org(self, request):
        return get_user_organization(request)

    def me(self, request, organization):
        from app.attendance.services import get_employee_for_user
        employee = get_employee_for_user(request.user, organization)
        if not employee:
            return None, self.fail("No active employee profile is linked to this user.",
                                   http_status=status.HTTP_404_NOT_FOUND)
        return employee, None

    def scope(self, request, organization):
        scope, err = resolve_scope(request, organization, None, self_code=None, team_code="employee.view_team",
                                   all_code="employee.view_all")
        if err is not None:
            return None, err
        return scope, None

    def audit(self, request, action, object_type, object_id, description, old=None, new=None):
        try:
            log_activity(request=request, action=action, module="EMPLOYEE", object_type=object_type,
                         object_id=object_id, description=description, old_data=old, new_data=new)
        except Exception:
            pass


# ---------------------------------------------------------------- one-time photo
class MyPhotoSetAPIView(_B45):
    """#E multipart {photo}. Only when no face photo is set yet, once; exactly one clear face."""
    parser_classes = [MultiPartParser, FormParser]

    @transaction.atomic
    def post(self, request):
        from app.attendance.face_recognition_service import FaceVerificationError, validate_profile_photo
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        employee = Employee.objects.select_for_update().get(pk=employee.pk)
        if employee.profile_photo:
            return self.fail("Your photo is already set. Contact HR / admin to change it.")
        if employee.photo_self_set_at:
            return self.fail("You have already used your one-time photo upload. Contact HR / admin.")
        photo = request.FILES.get("photo")
        if not photo:
            return self.fail("Validation failed.", {"photo": ["Upload a photo of your face."]})
        try:
            validate_profile_photo(photo)
        except FaceVerificationError as exc:
            return self.fail(str(exc), {"photo": [str(exc)]})
        path = upload_to_s3(file=photo, folder="employees/profile")
        employee.profile_photo = path
        employee.photo_self_set_at = _tz.now()
        employee.save(update_fields=["profile_photo", "photo_self_set_at", "updated_at"])
        self.audit(request, "UPLOAD", "Employee", employee.id,
                   f"Employee {employee.employee_code} set their own photo (one time).", new={"profile_photo": path})
        _tell(_hr_users(organization, request.user.id), "EMPLOYEE_PHOTO_SET", "Employee photo added",
              f"{employee.first_name} {employee.last_name or ''} ({employee.employee_code}) added their photo. "
              f"Please check it; you can reset it if it is wrong.", "employee", employee.id)
        return self.ok("Photo saved. You can now mark attendance with your face.",
                       {"profile_photo": path, "photo_self_set_at": employee.photo_self_set_at})


class EmployeePhotoResetAPIView(_B45):
    """#A {employee_id} perm employee.update: remove the photo and allow the employee to set it once again."""
    required_perms = ("employee.update",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee = Employee.objects.filter(id=request.data.get("employee_id") or 0, organization=organization,
                                           is_active=True).select_related("user").first()
        if employee is None:
            return self.fail("Employee not found.", http_status=status.HTTP_404_NOT_FOUND)
        old = employee.profile_photo.name if employee.profile_photo else None
        employee.profile_photo = None
        employee.photo_self_set_at = None
        employee.updated_by = request.user
        employee.save(update_fields=["profile_photo", "photo_self_set_at", "updated_by", "updated_at"])
        if old:                                                # batch 61b: the old file is deleted from storage
            transaction.on_commit(lambda: _quiet_delete(old))
        self.audit(request, "UPDATE", "Employee", employee.id,
                   f"Photo of {employee.employee_code} reset; the employee may set it once again.",
                   old={"profile_photo": old}, new={"profile_photo": None})
        if employee.user_id:
            _tell([employee.user], "EMPLOYEE_PHOTO_RESET", "Please add your photo again",
                  "HR has reset your photo. Open the app and add a clear photo of your face (one time).",
                  "employee", employee.id)
        return self.ok("Photo reset. The employee can add a new photo once.",
                       {"employee_id": employee.id, "can_set_own_photo": True})


# ---------------------------------------------------------------- profile correction requests
class ChangeFieldsAPIView(_B45):
    """#E fields an employee may ask to correct, with current values."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        return self.ok("Fields fetched successfully.", pc.fields_for(employee))


class ChangeCreateAPIView(_B45):
    """#E {changes: {field: new value}, reason, proof? (file)} JSON or multipart (changes as JSON text)."""
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        raw = request.data.get("changes")
        if isinstance(raw, str):
            try:
                raw = _json.loads(raw)
            except ValueError:
                return self.fail("Validation failed.", {"changes": ["Send changes as JSON."]})
        reason = (request.data.get("reason") or "").strip()
        if not reason:
            return self.fail("Validation failed.", {"reason": ["Tell HR why the details are wrong."]})
        try:
            changes = pc.build_changes(employee, raw)
        except pc.ChangeError as exc:
            return self.fail(str(exc), exc.errors)
        proof = request.FILES.get("proof")
        need = pc.needs_proof(changes)
        if need and not proof:
            return self.fail("Validation failed.", {"proof": [
                "Attach a proof document for: " + ", ".join(pc.FIELDS[f][0] for f in need) + "."]})
        req = ProfileChangeRequest.objects.create(
            organization=organization, employee=employee, changes=changes, reason=reason,
            proof=upload_to_s3(file=proof, folder="employees/change_proofs") if proof else None)
        users = get_approver_users(organization, employee, "employee.approve_change", team_code="employee.view_team",
                                   all_code="employee.view_all")
        _tell(users, "PROFILE_CHANGE_REQUESTED", "Profile correction request",
              f"{employee.first_name} {employee.last_name or ''} ({employee.employee_code}) asks to correct: "
              + ", ".join(pc.FIELDS[f][0] for f in changes) + ".", "profile_change_request", req.id)
        self.audit(request, "CREATE", "ProfileChangeRequest", req.id,
                   f"{employee.employee_code} asked to correct {', '.join(changes)}.")
        return self.ok("Correction request sent to HR.", pc.row(req), http_status=status.HTTP_201_CREATED)


class MyChangeListAPIView(_B45):
    """#E my requests (newest first)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        qs = ProfileChangeRequest.objects.filter(organization=organization, employee=employee) \
            .select_related("employee", "reviewed_by", "organization")[:100]
        return self.ok("Your correction requests fetched successfully.", [pc.row(r) for r in qs])


class MyChangeCancelAPIView(_B45):
    """#E {request_id} PENDING only."""

    @transaction.atomic
    def post(self, request):
        from app.approvals.engine import cancel_open
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        req = ProfileChangeRequest.objects.filter(id=request.data.get("request_id") or 0, organization=organization,
                                                  employee=employee).select_related("employee", "organization").first()
        if req is None:
            return self.fail("Request not found.", http_status=status.HTTP_404_NOT_FOUND)
        if req.status != "PENDING":
            return self.fail("Only pending requests can be cancelled.")
        req.status = "CANCELLED"
        req.save(update_fields=["status", "updated_at"])
        cancel_open(organization, "PROFILE_CHANGE", req.id, request.user, "Cancelled by the employee.")
        return self.ok("Request cancelled.", pc.row(req))


class ChangeListAPIView(_B45):
    """#A {status?, employee_id?, page?, page_size?} requests in my employee scope."""
    required_perms = ("employee.approve_change", "employee.approve_change_final", "employee.update")

    def post(self, request):
        from common.pagination import PaginationError, paginate
        organization, err = self.org(request)
        if err:
            return err
        scope, err = self.scope(request, organization)
        if err:
            return err
        qs = ProfileChangeRequest.objects.filter(organization=organization) \
            .select_related("employee", "reviewed_by", "organization")
        qs = scope.filter(qs, "employee_id")
        if request.data.get("status"):
            qs = qs.filter(status=request.data.get("status"))
        if request.data.get("employee_id"):
            qs = qs.filter(employee_id=request.data.get("employee_id"))
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        resp = self.ok("Correction requests fetched successfully.", [pc.row(r) for r in rows])
        if pagination:
            resp.data["pagination"] = pagination
        return resp


class ChangeReviewAPIView(_B45):
    """#A {request_id, approve, review_note} (engine PROFILE_CHANGE, 1 or 2 levels); approve applies the values."""
    required_perms = ("employee.approve_change", "employee.approve_change_final")

    @transaction.atomic
    def post(self, request):
        from app.approvals import engine as approvals
        from common.permissions import get_user_employee
        organization, err = self.org(request)
        if err:
            return err
        approve = request.data.get("approve")
        if not isinstance(approve, bool):
            return self.fail("approve must be true or false.")
        req = ProfileChangeRequest.objects.filter(id=request.data.get("request_id") or 0, organization=organization) \
            .select_related("employee", "employee__user", "organization").first()
        if req is None:
            return self.fail("Request not found.", http_status=status.HTTP_404_NOT_FOUND)
        me = get_user_employee(request.user, organization)
        if me is not None and me.id == req.employee_id:
            return self.fail("You cannot review your own request.", http_status=status.HTTP_403_FORBIDDEN)
        if organization.owner_id != request.user.id:
            scope, err = self.scope(request, organization)
            if err:
                return err
            if not scope.allows(req.employee_id):
                return self.fail("This employee is outside your scope.", http_status=status.HTTP_403_FORBIDDEN)
        if req.status != "PENDING":
            return self.fail(f"This request is already {req.status.lower()}.")
        note = (request.data.get("review_note") or "").strip()
        try:
            gate = approvals.review_gate(request, organization, "PROFILE_CHANGE", req.id, employee=req.employee,
                                         approve=approve, note=note,
                                         summary=f"{req.employee.employee_code}: correct {', '.join(req.changes)}")
        except approvals.ApprovalError as exc:
            return self.fail(str(exc), http_status=exc.http_status)
        if not gate.final:
            approvals.notify_final_approvers(organization, gate.request, req.employee)
            return self.ok(gate.message, pc.row(req))
        old = {f: c.get("old") for f, c in req.changes.items()}
        if approve:
            try:
                pc.apply_changes(req, request.user)
            except pc.ChangeError as exc:
                transaction.set_rollback(True)
                return self.fail(str(exc), exc.errors)
        req.status = "APPROVED" if approve else "REJECTED"
        req.reviewed_by, req.reviewed_at, req.review_note = request.user, _tz.now(), note
        req.save()
        gate.close()
        self.audit(request, "UPDATE", "Employee" if approve else "ProfileChangeRequest",
                   req.employee_id if approve else req.id,
                   f"Profile correction {req.id} for {req.employee.employee_code} "
                   f"{'approved and applied' if approve else 'rejected'}.",
                   old=old if approve else None,
                   new={f: c.get("new") for f, c in req.changes.items()} if approve else None)
        if req.employee.user_id:
            _tell([req.employee.user], "PROFILE_CHANGE_APPROVED" if approve else "PROFILE_CHANGE_REJECTED",
                  "Your details were corrected" if approve else "Correction request rejected",
                  ("Updated: " + ", ".join(pc.FIELDS[f][0] for f in req.changes) + ".") if approve
                  else (note or "Please speak to HR."), "profile_change_request", req.id)
        return self.ok("Approved and applied." if approve else "Request rejected.", pc.row(req))


# ---------------------------------------------------------------- documents
class EmployeeDocumentUpdateAPIView(_B45):
    """#A {document_id, title?, description?, document_type?, expiry_date? (null clears),
    requires_acknowledgement?} perm employee.update."""
    required_perms = ("employee.update",)

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        d = request.data
        doc = EmployeeDocument.objects.filter(id=d.get("document_id") or 0,
                                              employee__organization=organization).first()
        if doc is None:
            return self.fail("Document not found.", http_status=status.HTTP_404_NOT_FOUND)
        errors, old = {}, document_row(doc)
        if "document_type" in d:
            if d.get("document_type") not in DOCUMENT_TYPE_CODES:
                errors["document_type"] = ["Unknown document type."]
            else:
                doc.document_type = d.get("document_type")
        if "expiry_date" in d:
            doc.expiry_date = _parse_date(d.get("expiry_date"), "expiry_date", errors)
        if "requires_acknowledgement" in d:
            v = d.get("requires_acknowledgement")
            if not isinstance(v, bool):
                errors["requires_acknowledgement"] = ["true or false."]
            else:
                if v and not doc.requires_acknowledgement:
                    doc.acknowledged_at = None
                doc.requires_acknowledgement = v
        for f, n in (("title", 200), ("description", 5000)):
            if f in d:
                v = (d.get(f) or "").strip()
                if len(v) > n:
                    errors[f] = [f"At most {n} characters."]
                setattr(doc, f, v or None)
        if errors:
            return self.fail("Validation failed.", errors)
        doc.save()
        self.audit(request, "UPDATE", "EmployeeDocument", doc.id, f"Document {doc.id} updated.", old=old,
                   new=document_row(doc))
        if doc.requires_acknowledgement and not doc.acknowledged_at and doc.employee.user_id \
                and not old["requires_acknowledgement"]:
            _tell([doc.employee.user], "DOCUMENT_ACK_REQUIRED", "Please read and acknowledge",
                  f"Open '{doc.title or 'document'}' in My documents and acknowledge it.", "employee_document", doc.id)
        return self.ok("Document updated.", document_row(doc))


class DocumentTypesAPIView(_B45):
    """#E #A the document type list (same for applicants and employees)."""

    def post(self, request):
        from common.document_types import DOCUMENT_TYPE_CHOICES
        return self.ok("Document types.", [{"code": c, "label": lab} for c, lab in DOCUMENT_TYPE_CHOICES])


class MyDocumentListAPIView(_B45):
    """#E my documents (types, expiry, acknowledgement)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        docs = EmployeeDocument.objects.filter(employee=employee)
        rows = [document_row(x) for x in docs]
        return self.ok("Your documents fetched successfully.",
                       {"documents": rows,
                        "to_acknowledge": sum(1 for r in rows if r["requires_acknowledgement"]
                                              and not r["acknowledged_at"])})


class MyDocumentAcknowledgeAPIView(_B45):
    """#E {document_id}: I have read it."""

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        doc = EmployeeDocument.objects.filter(id=request.data.get("document_id") or 0, employee=employee).first()
        if doc is None:
            return self.fail("Document not found.", http_status=status.HTTP_404_NOT_FOUND)
        if not doc.requires_acknowledgement:
            return self.fail("This document does not need acknowledgement.")
        if doc.acknowledged_at:
            return self.ok("Already acknowledged.", document_row(doc))
        doc.acknowledged_at = _tz.now()
        doc.save(update_fields=["acknowledged_at"])
        self.audit(request, "UPDATE", "EmployeeDocument", doc.id,
                   f"{employee.employee_code} acknowledged document {doc.id}.")
        return self.ok("Acknowledged. Thank you.", document_row(doc))


class DocumentExpiringAPIView(_B45):
    """#A {within_days? (30, max 365), include_expired? (true), document_type?, page?} in my employee scope."""
    required_perms = ("employee.update", "employee.view_all", "employee.view_team")

    def post(self, request):
        from common.pagination import PaginationError, paginate
        organization, err = self.org(request)
        if err:
            return err
        scope, err = self.scope(request, organization)
        if err:
            return err
        try:
            days = int(request.data.get("within_days") or 30)
        except (TypeError, ValueError):
            return self.fail("Validation failed.", {"within_days": ["A number of days."]})
        days = max(0, min(days, 365))
        today = _tz.localdate()
        qs = EmployeeDocument.objects.filter(employee__organization=organization, employee__is_active=True,
                                             expiry_date__isnull=False, expiry_date__lte=today + timedelta(days=days))
        if request.data.get("include_expired") is False:
            qs = qs.filter(expiry_date__gte=today)
        if request.data.get("document_type"):
            qs = qs.filter(document_type=request.data.get("document_type"))
        qs = scope.filter(qs, "employee_id").select_related("employee").order_by("expiry_date", "id")
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        data = [{**document_row(x), "employee": _emp_brief(x.employee),
                 "days_left": (x.expiry_date - today).days} for x in rows]
        resp = self.ok("Expiring documents fetched successfully.", data)
        if pagination:
            resp.data["pagination"] = pagination
        return resp


# =========================================================
# BATCH 46: EMPLOYMENT TYPE, JOB HISTORY (PROMOTION / TRANSFER / CONVERSION), END DATES, CERTIFICATES
# =========================================================
from . import lifecycle as _lc  # noqa: E402


class JobChangeAPIView(_B45):
    """#A {employee_id, event_type? PROMOTION|TRANSFER|ROLE_CHANGE|MANAGER_CHANGE|TYPE_CHANGE|CONVERSION|OTHER,
    effective_date?, designation_id?, department_id?, branch_id?, reports_to_id?, employment_type?,
    employment_end_date?, note?, letter? (file)} perm employee.update. Applied now, one history row."""
    required_perms = ("employee.update",)
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee = Employee.objects.filter(id=request.data.get("employee_id") or 0, organization=organization,
                                           is_active=True).select_related("user").first()
        if employee is None:
            return self.fail("Employee not found.", http_status=status.HTTP_404_NOT_FOUND)
        letter = request.FILES.get("letter")
        data = {k: request.data.get(k) for k in request.data.keys() if k != "letter"}
        try:
            employee, event = _lc.job_change(
                employee, data, request.user,
                letter=upload_to_s3(file=letter, folder="employees/letters") if letter else None)
        except _lc.LifecycleError as exc:
            return self.fail(str(exc), exc.errors)
        self.audit(request, "UPDATE", "Employee", employee.id,
                   f"{event.get_event_type_display()} for {employee.employee_code}.", new=event.changes)
        if employee.user_id:
            _tell([employee.user], "JOB_CHANGE", event.get_event_type_display(),
                  "Your job details were updated: " + ", ".join(
                      f"{_lc.LABELS.get(f, f)} {c.get('new') or '-'}" for f, c in event.changes.items()) + ".",
                  "employee", employee.id)
        return self.ok("Saved.", {"employee_id": employee.id, "employment_type": employee.employment_type,
                                  "employment_end_date": employee.employment_end_date,
                                  "event": _lc.event_row(event)})


class JobHistoryAPIView(_B45):
    """#A {employee_id} in my employee scope."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        scope, err = self.scope(request, organization)
        if err:
            return err
        employee = Employee.objects.filter(id=request.data.get("employee_id") or 0,
                                           organization=organization).first()
        if employee is None or not scope.allows(employee.id):
            return self.fail("Employee not found.", http_status=status.HTTP_404_NOT_FOUND)
        return self.ok("History fetched successfully.", _lc.history(employee))


class MyJobHistoryAPIView(_B45):
    """#E my job history."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        employee, err = self.me(request, organization)
        if err:
            return err
        return self.ok("Your history fetched successfully.", _lc.history(employee))


class EndingSoonAPIView(_B45):
    """#A {within_days? (30, max 365), employment_type?} interns / contract staff whose end date is near or past."""
    required_perms = ("employee.update", "employee.view_all", "employee.view_team")

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        scope, err = self.scope(request, organization)
        if err:
            return err
        try:
            days = max(0, min(int(request.data.get("within_days") or 30), 365))
        except (TypeError, ValueError):
            return self.fail("Validation failed.", {"within_days": ["A number of days."]})
        today = _tz.localdate()
        qs = Employee.objects.filter(organization=organization, is_active=True, employment_status="ACTIVE",
                                     employment_end_date__isnull=False,
                                     employment_end_date__lte=today + timedelta(days=days))
        if request.data.get("employment_type"):
            qs = qs.filter(employment_type=str(request.data.get("employment_type")).upper())
        qs = scope.filter(qs, "id").order_by("employment_end_date", "id")
        return self.ok("Ending soon.", [{**_emp_brief(e), "employment_type": e.employment_type,
                                         "employment_end_date": e.employment_end_date,
                                         "days_left": (e.employment_end_date - today).days} for e in qs])


class CertificateAPIView(_B45):
    """#A {employee_id, kind INTERNSHIP|EXPERIENCE, from_date?, to_date?, issue_date?, save? (true)} perm
    employee.update -> the PDF (file response). save: also kept in the employee's documents (type CERTIFICATE)."""
    required_perms = ("employee.update",)

    def post(self, request):
        from django.core.files.base import ContentFile
        from django.http import HttpResponse
        organization, err = self.org(request)
        if err:
            return err
        employee = Employee.objects.filter(id=request.data.get("employee_id") or 0, organization=organization) \
            .select_related("designation_ref", "department_ref", "organization").first()
        if employee is None:
            return self.fail("Employee not found.", http_status=status.HTTP_404_NOT_FOUND)
        kind = str(request.data.get("kind") or "").upper()
        errors = {}
        if kind not in _lc.CERT_KINDS:
            errors["kind"] = ["Use INTERNSHIP or EXPERIENCE."]
        elif kind == "INTERNSHIP" and not _lc.was_intern(employee):
            errors["kind"] = ["This employee was never an intern."]
        dates = {f: _parse_date(request.data.get(f), f, errors) for f in ("from_date", "to_date", "issue_date")}
        if dates["from_date"] and dates["to_date"] and dates["to_date"] < dates["from_date"]:
            errors["to_date"] = ["Cannot be before from_date."]
        if errors:
            return self.fail("Validation failed.", errors)
        ctx = _lc.certificate_context(employee, kind, dates["from_date"], dates["to_date"], dates["issue_date"])
        pdf = _lc.render_certificate(ctx)
        name = _lc.certificate_filename(employee, kind)
        if request.data.get("save", True) is not False:
            with transaction.atomic():
                path = upload_to_s3(file=ContentFile(pdf, name=name), folder="employees/documents")
                doc = EmployeeDocument.objects.create(
                    employee=employee, title=ctx["title"], file=path, uploaded_by=request.user,
                    document_type="CERTIFICATE",
                    description=f"Issued {ctx['issue_date']:%d %b %Y}, ref {ctx['reference']}")
            self.audit(request, "CREATE", "EmployeeDocument", doc.id,
                       f"{ctx['title']} issued to {employee.employee_code}.")
            if employee.user_id:
                _tell([employee.user], "CERTIFICATE_ISSUED", ctx["title"],
                      f"Your {ctx['title'].lower()} is in My documents.", "employee_document", doc.id)
        resp = HttpResponse(pdf, content_type="application/pdf")
        resp["Content-Disposition"] = f'attachment; filename="{name}"'
        return resp


# =========================================================
# BATCH 51: RESEND LOGIN EMAIL
#   #A employees/resend-login/  {employee_id}  perm employee.create_user
#      new temporary password + new set-password link; the old ones stop working
# =========================================================
class EmployeeResendLoginAPIView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        from .services import login_status, resend_employee_login
        organization, error_response = get_user_organization(request)
        if error_response:
            return error_response
        denied = require_perm(request, organization, "employee.create_user")
        if denied:
            return denied
        employee = Employee.objects.select_related("user").filter(
            id=request.data.get("employee_id") or 0, organization=organization).first()
        if employee is None:
            return Response({"status": False, "message": "Employee not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            resend_employee_login(employee, base_url=request.build_absolute_uri("/").rstrip("/"))
        except ValidationError as exc:
            transaction.set_rollback(True)
            return Response({"status": False, "message": "Could not resend.", "errors": exc.detail},
                            status=status.HTTP_400_BAD_REQUEST)
        log_activity(request=request, action="UPDATE", module="EMPLOYEE", object_type="Employee", object_id=employee.id,
                     description=f"Sign-in details resent to {employee.employee_code}.")
        return Response({"status": True, "message": "New sign-in details emailed.",
                         "data": {"employee_id": employee.id, "employee_code": employee.employee_code,
                                  "login_status": login_status(employee)}})


# =========================================================
# Batch 52: colleague search (kudos picker and any "pick a person" box)
# =========================================================
class ColleagueSearchAPIView(OrgAPIView):
    """
    #E Active colleagues of my own company: name, code, designation, department, photo only.
    {search? (2+ letters: name, employee code or old staff number, hyphens ignored), department_id?, page?, page_size? (max 20)}
    Without search, department_id is needed (browse one department). I am left out.
    """
    MAX_PAGE = 20

    def post(self, request):
        from django.db.models import Value
        from django.db.models.functions import Concat
        organization, err = get_user_organization(request)
        if err:
            return err
        search = str(request.data.get("search") or "").strip()
        dept = request.data.get("department_id")
        if search and len(search) < 2:
            return self.fail("Type at least 2 letters.", {"search": ["Type at least 2 letters."]})
        if not search and not dept:
            return self.fail("Send search (2+ letters) or department_id.",
                             {"search": ["Send search (2+ letters) or department_id."]})
        qs = (Employee.objects.filter(organization=organization, is_active=True)
              .exclude(user=request.user)
              .select_related("designation_ref", "department_ref"))
        if dept:
            try:
                qs = qs.filter(department_ref_id=int(dept))
            except (TypeError, ValueError):
                return self.fail("department_id must be a number.", {"department_id": ["Must be a number."]})
        if search:
            qs = qs.annotate(_full=Concat("first_name", Value(" "), "last_name"))
            q = Q(first_name__icontains=search) | Q(last_name__icontains=search) | Q(_full__icontains=search) \
                | Q(employee_code__codecontains=search) | Q(old_staff_number__codecontains=search)
            qs = qs.filter(q)
        qs = qs.order_by("first_name", "last_name", "id")
        try:
            page = max(int(request.data.get("page") or 1), 1)
            size = min(max(int(request.data.get("page_size") or self.MAX_PAGE), 1), self.MAX_PAGE)
        except (TypeError, ValueError):
            return self.fail("page and page_size must be numbers.")
        total = qs.count()
        rows = []
        for e in qs[(page - 1) * size: page * size]:
            photo = None
            if e.profile_photo:
                try:
                    from common.s3_utils import get_s3_file_url
                    photo = get_s3_file_url(e.profile_photo.name)
                except Exception:
                    photo = None
            rows.append({
                "id": e.id, "employee_code": e.employee_code,
                "name": " ".join(p for p in (e.first_name, e.middle_name, e.last_name) if p),
                "designation": e.designation_ref.name if e.designation_ref_id else e.designation,
                "department": e.department_ref.name if e.department_ref_id else e.department,
                "profile_photo": photo,
            })
        body = self.ok("Colleagues fetched.", rows)
        body.data["pagination"] = {"page": page, "page_size": size, "total": total,
                                   "total_pages": (total + size - 1) // size if total else 0}
        return body


# =========================================================
# BATCH 53: BULK TRANSFER / MANAGER HANDOVER / BULK LOGINS / MASTER EXPORT
# =========================================================
from common.services import data_list as _data_list, would_create_reporting_cycle as _cycle  # noqa: E402

BULK_MAX = 500
BULK_LOGIN_MAX = 200
JOB_KEYS = ("designation_id", "department_id", "branch_id", "reports_to_id")


def _bulk_ids(request, key="employee_ids", limit=BULK_MAX):
    ids = _data_list(request.data, key, ints=True)
    if not ids:
        return None, {key: ["Pick at least one employee."]}
    if len(ids) > limit:
        return None, {key: [f"At most {limit} at a time."]}
    return list(dict.fromkeys(ids)), None


def _job_summary(changes):
    return [{"field": f, "label": _lc.LABELS.get(f, f), "old": c.get("old"), "new": c.get("new")}
            for f, c in (changes or {}).items()]


def _change_one(employee, data, user, access_role=None, can_assign_access=False):
    """Apply job keys (one history row) and access role to one employee. Returns (status, changes, errors)."""
    changes, errors = [], {}
    job = {k: data[k] for k in JOB_KEYS if k in data}
    mgr_id = job.get("reports_to_id")
    if mgr_id not in (None, ""):
        mgr = Employee.objects.filter(id=mgr_id, organization=employee.organization, is_active=True).first()
        if mgr is not None and mgr.id != employee.id and _cycle(employee, mgr):
            return "ERROR", [], {"reports_to_id": ["This reporting manager would create a reporting loop."]}
    if job:
        for k in ("event_type", "effective_date", "note"):
            if data.get(k):
                job[k] = data[k]
        try:
            employee, event = _lc.job_change(employee, job, user)
            changes += _job_summary(event.changes)
        except _lc.LifecycleError as exc:
            if str(exc) != "Nothing changes.":
                return "ERROR", [], exc.errors or {"detail": [str(exc)]}
    if "access_role_id" in data:
        found, errs = resolve_org_assignments({"access_role_id": data["access_role_id"]}, employee.organization,
                                              employee, can_assign_access=can_assign_access)
        if errs:
            return "ERROR", [], errs
        new = found.get("access_role")
        if (new.id if new else None) != employee.access_role_id:
            old_name = employee.access_role.name if employee.access_role_id else None
            apply_org_assignments(employee, found)
            changes.append({"field": "access_role", "label": "Access role", "old": old_name,
                            "new": new.name if new else None})
    return ("CHANGED" if changes else "NO_CHANGE"), changes, {}


class EmployeeBulkTransferAPIView(_B45):
    """#A {employee_ids, designation_id?, department_id?, branch_id?, reports_to_id?, access_role_id?,
    event_type?, effective_date?, note?, apply? (false = preview)} perm employee.update (+ access.manage for
    access_role_id). One job-history row per person; rows that fail are skipped and listed."""
    required_perms = ("employee.update",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        ids, errors = _bulk_ids(request)
        if errors:
            return self.fail("Validation failed.", errors)
        sent = [k for k in JOB_KEYS + ("access_role_id",) if k in request.data]
        if not sent:
            return self.fail("Validation failed.", {"detail": ["Send at least one of " + ", ".join(
                JOB_KEYS + ("access_role_id",)) + "."]})
        can_access = has_perm(request, organization, "access.manage")
        if "access_role_id" in sent and not can_access:
            return self.fail("Validation failed.", {"access_role_id": [
                "You do not have permission to assign access roles."]})
        apply = self.parse_bool(request.data.get("apply"))
        data = {k: request.data.get(k) for k in sent + ["event_type", "effective_date", "note"]
                if k in request.data}
        found = {e.id: e for e in Employee.objects.filter(id__in=ids, organization=organization, is_active=True)
                 .select_related("user", "access_role")}
        rows, done = [], []
        with transaction.atomic():
            for eid in ids:
                emp = found.get(eid)
                if emp is None:
                    rows.append({"employee_id": eid, "status": "ERROR", "errors": {"employee_id": [
                        "Active employee not found."]}})
                    continue
                sid = transaction.savepoint()
                state, changes, errs = _change_one(emp, data, request.user, can_assign_access=can_access)
                if state == "ERROR" or not apply:
                    transaction.savepoint_rollback(sid)
                else:
                    transaction.savepoint_commit(sid)
                    if state == "CHANGED":
                        done.append((emp, changes))
                if state == "CHANGED" and not apply:
                    state = "READY"                    # preview: would change
                rows.append({**_emp_brief(emp), "employee_id": emp.id, "status": state, "changes": changes,
                             "errors": errs})
            if apply:
                for emp, changes in done:
                    self.audit(request, "UPDATE", "Employee", emp.id, f"Bulk transfer for {emp.employee_code}.",
                               new={c["field"]: c["new"] for c in changes})
                    if emp.user_id:
                        _tell([emp.user], "JOB_CHANGE", "Job details updated", "Your job details were updated: "
                              + ", ".join(f"{c['label']} {c['new'] or '-'}" for c in changes) + ".",
                              "employee", emp.id)
        keys = ("CHANGED" if apply else "READY", "NO_CHANGE", "ERROR")
        summary = {k: sum(1 for r in rows if r["status"] == k) for k in keys}
        return self.ok(("Applied." if apply else "Preview: nothing saved yet."),
                       {"applied": bool(apply), "summary": summary, "rows": rows})


class ManagerHandoverAPIView(_B45):
    """#A {from_employee_id, to_employee_id, employee_ids? (default: all active direct reports), note?,
    apply? (false = preview)} perm employee.update. Moves the people who report to one manager to another
    (one MANAGER_CHANGE history row each). Their waiting requests go to the new manager."""
    required_perms = ("employee.update",)

    def post(self, request):
        from .services import pending_requests_for
        organization, err = self.org(request)
        if err:
            return err
        old = Employee.objects.filter(id=request.data.get("from_employee_id") or 0, organization=organization).first()
        if old is None:
            return self.fail("Validation failed.", {"from_employee_id": ["Employee not found."]})
        new = Employee.objects.filter(id=request.data.get("to_employee_id") or 0, organization=organization,
                                      is_active=True).first()
        if new is None:
            return self.fail("Validation failed.", {"to_employee_id": ["Pick an active employee."]})
        if new.id == old.id:
            return self.fail("Validation failed.", {"to_employee_id": ["Pick a different manager."]})
        reports = Employee.objects.filter(reports_to=old, is_active=True, organization=organization) \
            .select_related("user").order_by("first_name", "last_name", "id")
        if "employee_ids" in request.data:
            ids, errors = _bulk_ids(request)
            if errors:
                return self.fail("Validation failed.", errors)
            reports = reports.filter(id__in=ids)
        reports = list(reports)
        if not reports:
            return self.fail("Nobody (from the ones picked) reports to this employee.")
        apply = self.parse_bool(request.data.get("apply"))
        note = str(request.data.get("note") or "").strip() or f"Handover from {old.employee_code}."
        pending, pending_total = pending_requests_for([r.id for r in reports])
        rows, moved = [], []
        with transaction.atomic():
            for emp in reports:
                if emp.id == new.id:
                    rows.append({**_emp_brief(emp), "status": "ERROR",
                                 "errors": {"to_employee_id": ["Cannot report to themselves."]}})
                    continue
                sid = transaction.savepoint()
                state, changes, errs = _change_one(emp, {"reports_to_id": new.id, "event_type": "MANAGER_CHANGE",
                                                         "note": note}, request.user)
                if state == "ERROR" or not apply:
                    transaction.savepoint_rollback(sid)
                else:
                    transaction.savepoint_commit(sid)
                    moved.append(emp)
                rows.append({**_emp_brief(emp), "status": ("MOVED" if apply else "READY") if state == "CHANGED"
                             else state, "errors": errs})
            if apply and moved:
                self.audit(request, "UPDATE", "Employee", old.id,
                           f"Manager handover {old.employee_code} -> {new.employee_code}: {len(moved)} people.",
                           new={"employee_ids": [e.id for e in moved], "to": new.id})
                _tell([e.user for e in moved if e.user_id], "JOB_CHANGE", "New reporting manager",
                      f"You now report to {_emp_brief(new)['name']}.", "employee", new.id)
                if new.user_id:
                    _tell([new.user], "JOB_CHANGE", "New team members",
                          f"{len(moved)} people now report to you (from {_emp_brief(old)['name']}).",
                          "employee", new.id)
        summary = {"moved": sum(1 for r in rows if r["status"] == "MOVED"),
                   "ready": sum(1 for r in rows if r["status"] == "READY"),
                   "errors": sum(1 for r in rows if r["status"] == "ERROR")}
        return self.ok("Handover done." if apply else "Preview: nothing saved yet.",
                       {"applied": bool(apply), "from": _emp_brief(old), "to": _emp_brief(new), "summary": summary,
                        "pending_requests": pending, "pending_total": pending_total, "rows": rows})


class EmployeeBulkCreateLoginsAPIView(_B45):
    """#A {employee_ids? | all_without_login? (true), apply? (false = preview)} perm employee.create_user.
    Creates logins for active employees without one (max 200 per call); failures are listed."""
    required_perms = ("employee.create_user",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        qs = Employee.objects.filter(organization=organization, is_active=True)
        if self.parse_bool(request.data.get("all_without_login")):
            qs = qs.filter(user__isnull=True).order_by("id")
            if qs.count() > BULK_LOGIN_MAX:
                return self.fail(f"{qs.count()} employees have no login. Do at most {BULK_LOGIN_MAX} at a time "
                                 f"(send employee_ids).")
        else:
            ids, errors = _bulk_ids(request, limit=BULK_LOGIN_MAX)
            if errors:
                return self.fail("Validation failed.", errors)
            qs = qs.filter(id__in=ids).order_by("id")
        apply = self.parse_bool(request.data.get("apply"))
        base = request.build_absolute_uri("/").rstrip("/")
        rows = []
        with transaction.atomic():
            for emp in qs:
                if emp.user_id:
                    rows.append({**_emp_brief(emp), "status": "SKIPPED", "errors": {"employee_id": [
                        "Already has a login."]}})
                    continue
                sid = transaction.savepoint()
                try:
                    user, _p = create_employee_user(emp, base_url=base)
                    OrganizationMembership.objects.update_or_create(organization=organization, user=user,
                                                                    defaults={"is_active": True})
                except ValidationError as exc:
                    transaction.savepoint_rollback(sid)
                    rows.append({**_emp_brief(emp), "status": "ERROR",
                                 "errors": {k: v if isinstance(v, list) else [str(v)] for k, v in exc.detail.items()}})
                    continue
                if apply:
                    transaction.savepoint_commit(sid)
                    self.audit(request, "CREATE", "Employee", emp.id, f"Login created for {emp.employee_code} (bulk).")
                    rows.append({**_emp_brief(emp), "status": "CREATED", "username": user.username})
                else:
                    transaction.savepoint_rollback(sid)
                    rows.append({**_emp_brief(emp), "status": "READY", "username": emp.employee_code})
        summary = {s: sum(1 for r in rows if r["status"] == s) for s in ("CREATED", "READY", "SKIPPED", "ERROR")}
        return self.ok("Logins created; sign-in details are being emailed." if apply else "Preview: nothing saved yet.",
                       {"applied": bool(apply), "summary": summary, "rows": rows})


class EmployeeBulkResendLoginAPIView(_B45):
    """#A {employee_ids? | not_signed_in? (true: everyone with a login who never signed in)} perm
    employee.create_user. New temporary password + link for each (max 200)."""
    required_perms = ("employee.create_user",)

    @transaction.atomic
    def post(self, request):
        from .services import resend_employee_login
        organization, err = self.org(request)
        if err:
            return err
        qs = Employee.objects.filter(organization=organization, is_active=True).select_related("user")
        if self.parse_bool(request.data.get("not_signed_in")):
            qs = qs.filter(user__isnull=False, user__is_active=True, user__last_login__isnull=True)
            if qs.count() > BULK_LOGIN_MAX:
                return self.fail(f"{qs.count()} people never signed in. Do at most {BULK_LOGIN_MAX} at a time "
                                 f"(send employee_ids).")
        else:
            ids, errors = _bulk_ids(request, limit=BULK_LOGIN_MAX)
            if errors:
                return self.fail("Validation failed.", errors)
            qs = qs.filter(id__in=ids)
        base = request.build_absolute_uri("/").rstrip("/")
        rows = []
        for emp in qs.order_by("id"):
            sid = transaction.savepoint()
            try:
                if emp.user_id and not emp.user.is_active:
                    raise ValidationError({"employee_id": "The login is deactivated."})
                resend_employee_login(emp, base_url=base)
            except ValidationError as exc:
                transaction.savepoint_rollback(sid)
                rows.append({**_emp_brief(emp), "status": "ERROR",
                             "errors": {k: v if isinstance(v, list) else [str(v)] for k, v in exc.detail.items()}})
                continue
            transaction.savepoint_commit(sid)
            rows.append({**_emp_brief(emp), "status": "SENT"})
        if any(r["status"] == "SENT" for r in rows):
            self.audit(request, "UPDATE", "Employee", None,
                       f"Sign-in details resent to {sum(1 for r in rows if r['status'] == 'SENT')} people (bulk).")
        summary = {s: sum(1 for r in rows if r["status"] == s) for s in ("SENT", "ERROR")}
        return self.ok("Sign-in details are being emailed.", {"summary": summary, "rows": rows})


class EmployeeExportAPIView(_B45):
    """#A {status? ACTIVE (default) | INACTIVE | ALL, department_id?, branch_id?, designation_id?} -> xlsx of
    the full employee master in my employee scope. Bank / UPI / PAN in full only with employee.update."""
    required_perms = ("employee.update", "employee.view_all", "employee.view_team")

    def post(self, request):
        from django.db.models.functions import Length
        from common.exports import xlsx_response
        from common.masking import mask_value
        organization, err = self.org(request)
        if err:
            return err
        scope, err = self.scope(request, organization)
        if err:
            return err
        st = str(request.data.get("status") or "ACTIVE").upper()
        if st not in ("ACTIVE", "INACTIVE", "ALL"):
            return self.fail("Validation failed.", {"status": ["Use ACTIVE, INACTIVE or ALL."]})
        qs = Employee.objects.filter(organization=organization)
        if st != "ALL":
            qs = qs.filter(is_active=(st == "ACTIVE"))
        for key, field in (("department_id", "department_ref_id"), ("branch_id", "branch_id"),
                           ("designation_id", "designation_ref_id")):
            if request.data.get(key):
                try:
                    qs = qs.filter(**{field: int(request.data.get(key))})
                except (TypeError, ValueError):
                    return self.fail("Validation failed.", {key: ["Must be a number."]})
        qs = scope.filter(qs, "id").select_related(
            "department_ref", "designation_ref", "branch", "reports_to", "access_role", "work_state", "user") \
            .order_by(Length("employee_code"), "employee_code")
        full = has_perm(request, organization, "employee.update")

        def sens(field, value):
            return value if full else mask_value(field, value)

        def d(v):
            return str(v) if v else None

        columns = [
            ("employee_code", "Code"), ("old_staff_number", "Old staff number"), ("first_name", "First name"),
            ("middle_name", "Middle name"), ("last_name", "Last name"), ("gender", "Gender"),
            ("date_of_birth", "Date of birth"), ("mobile", "Mobile"), ("alternate_mobile", "Alternate mobile"),
            ("personal_email", "Email"), ("address", "Address"), ("pincode", "Pincode"), ("taluka", "Taluka"),
            ("district", "District"), ("state", "State"), ("department", "Department"),
            ("designation", "Designation"), ("branch", "Branch"), ("reports_to", "Reports to"),
            ("access_role", "Access role"), ("employment_type", "Employment type"),
            ("employment_status", "Status"), ("joining_date", "Joining date"),
            ("confirmation_status", "Confirmation"), ("probation_end_date", "Probation ends"),
            ("employment_end_date", "End date"), ("resignation_date", "Exit date"), ("work_state", "Work state"),
            ("remote", "Remote attendance"), ("pf_uan", "UAN"), ("vpf_percentage", "VPF %"),
            ("esi_ip_number", "ESI IP number"), ("pan_number", "PAN"), ("tax_regime", "Tax regime"),
            ("bank_name", "Bank"), ("bank_branch", "Bank branch"), ("bank_account_number", "Account number"),
            ("bank_ifsc", "IFSC"), ("upi_id", "UPI ID"), ("emergency_contact_name", "Emergency contact"),
            ("emergency_contact_number", "Emergency number"), ("emergency_contact_relation", "Relation"),
            ("has_login", "Has login"), ("last_login", "Last sign-in"), ("active", "Active"),
        ]
        rows = []
        for e in qs:
            rows.append({
                "employee_code": e.employee_code, "old_staff_number": e.old_staff_number or None,
                "first_name": e.first_name, "middle_name": e.middle_name, "last_name": e.last_name,
                "gender": e.get_gender_display() if e.gender else None, "date_of_birth": d(e.date_of_birth),
                "mobile": e.mobile, "alternate_mobile": e.alternate_mobile, "personal_email": e.personal_email,
                "address": e.address, "pincode": e.pincode, "taluka": e.taluka, "district": e.district,
                "state": e.state,
                "department": e.department_ref.name if e.department_ref_id else e.department,
                "designation": e.designation_ref.name if e.designation_ref_id else e.designation,
                "branch": e.branch.name if e.branch_id else None,
                "reports_to": (f"{e.reports_to.first_name} {e.reports_to.last_name or ''} "
                               f"({e.reports_to.employee_code})".replace("  ", " ") if e.reports_to_id else None),
                "access_role": e.access_role.name if e.access_role_id else None,
                "employment_type": e.get_employment_type_display() if e.employment_type else None,
                "employment_status": e.get_employment_status_display(),
                "joining_date": d(e.joining_date), "confirmation_status": e.get_confirmation_status_display(),
                "probation_end_date": d(e.probation_end_date), "employment_end_date": d(e.employment_end_date),
                "resignation_date": d(e.resignation_date),
                "work_state": e.work_state.state_name if e.work_state_id else None,
                "remote": bool(e.attendance_location_exempt), "pf_uan": e.pf_uan,
                "vpf_percentage": float(e.vpf_percentage or 0), "esi_ip_number": e.esi_ip_number,
                "pan_number": sens("pan_number", e.pan_number), "tax_regime": e.tax_regime,
                "bank_name": e.bank_name, "bank_branch": e.bank_branch,
                "bank_account_number": sens("bank_account_number", e.bank_account_number),
                "bank_ifsc": e.bank_ifsc, "upi_id": sens("upi_id", e.upi_id),
                "emergency_contact_name": e.emergency_contact_name,
                "emergency_contact_number": e.emergency_contact_number,
                "emergency_contact_relation": e.emergency_contact_relation,
                "has_login": bool(e.user_id),
                "last_login": (_tz.localtime(e.user.last_login).strftime("%d %b %Y %H:%M")
                               if e.user_id and e.user.last_login else None),
                "active": e.is_active,
            })
        report = {"report": "employee_master", "title": "Employee master",
                  "filters": {"status": st, "scope": scope.scope,
                              **{k: request.data.get(k) for k in ("department_id", "branch_id", "designation_id")
                                 if request.data.get(k)}},
                  "columns": [{"key": k, "label": label, "type": "text"} for k, label in columns],
                  "rows": rows, "totals": {}}
        self.audit(request, "DOWNLOAD", "Employee", None, f"Employee master exported ({len(rows)} rows).")
        return xlsx_response(report, organization)



def _plan_capacity_error(organization, adding=1):
    """Batch 54: message when the plan's employee limit is reached (None when fine / no plan)."""
    from django.apps import apps as _apps
    if not _apps.is_installed("app.subscriptions"):
        return None
    from app.subscriptions.services import capacity_error
    return capacity_error(organization, adding)


# =========================================================
# Batch 62: org chart, employee card, reporting chain
#   scope: employee.view_all -> whole company; employee.view_team / reporting manager -> me and below;
#   anyone else -> me and the people above me. Cards never carry salary, bank, PAN or documents.
# =========================================================
from . import org_chart as _oc  # noqa: E402


class _OrgChartBase(_B45):
    """Batch 63d: who sees what.
    employee.view_all / owner: everyone, full cards, cleanup lists (unassigned, loops).
    Others: what the company setting allows (approvals manager-settings org_chart_employee_view) plus their own line
    up, themselves, everyone below them, and their team from a role / reporting manager. Full cards only for
    themselves and that team; public cards for the rest."""
    rm_codes = ("employee.view_team",)          # #RM: managers see their team without a role

    def visible(self, request, organization):
        """-> dict(scope, allowed (None = all), full (None = all), me, view, parent, kids, inactive) or error."""
        scope, err = self.scope(request, organization)
        me = None
        team = set()
        if err is not None:
            from common.permissions import get_user_employee
            emp = get_user_employee(request.user, organization)
            if emp is None:
                return None, err
            me = emp.id
        else:
            me = scope.employee.id if scope.employee is not None else None
            if scope.scope == "team":
                team = set(scope.employee_ids or [])
        parent, inactive = _oc.load_map(organization)
        kids = _oc.children_map(parent)
        view = _oc.employee_view(organization)
        if err is None and scope.scope == "all":
            return {"scope": "all", "allowed": None, "full": None, "me": me, "view": view, "parent": parent,
                    "kids": kids, "inactive": inactive}, None
        allowed = _oc.visible_ids(organization, me, view, parent, kids, team)
        return {"scope": view, "allowed": allowed, "full": team | ({me} if me else set()), "me": me, "view": view,
                "parent": parent, "kids": kids, "inactive": inactive, "team": team}, None

    def target(self, request, organization, allowed, me, key="employee_id"):
        raw = request.data.get(key)
        if raw in (None, ""):
            if me is None:
                return None, self.fail("Validation failed.", {key: ["Required."]})
            return me, None
        try:
            eid = int(raw)
        except (TypeError, ValueError):
            return None, self.fail("Validation failed.", {key: ["Must be a number."]})
        if not Employee.objects.filter(id=eid, organization=organization, is_active=True).exists():
            return None, self.fail("Employee not found.", http_status=status.HTTP_404_NOT_FOUND)
        if allowed is not None and eid not in allowed:
            return None, self.fail("This employee is outside what you can see.", http_status=status.HTTP_403_FORBIDDEN)
        return eid, None

    def filters(self, request):
        out = {}
        for k in ("branch_id", "department_id"):
            v = request.data.get(k)
            if v not in (None, ""):
                try:
                    out[k] = int(v)
                except (TypeError, ValueError):
                    return None, self.fail("Validation failed.", {k: ["Must be a number."]})
        if str(request.data.get("search") or "").strip():
            out["search"] = str(request.data.get("search")).strip()
        return out, None

    @staticmethod
    def depth(request, default):
        try:
            return int(request.data.get("depth") or default)
        except (TypeError, ValueError):
            return default


class OrgChartAPIView(_OrgChartBase):
    """#A #E #RM {depth? (2, max 6), branch_id?, department_id?, search?} -> {scope, view, me, roots, unassigned,
    loops, total, filtered}. With a filter: matches + their managers (in_filter false) so the tree stays joined."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        v, err = self.visible(request, organization)
        if err:
            return err
        flt, err = self.filters(request)
        if err:
            return err
        parent, kids, me = v["parent"], v["kids"], v["me"]
        depth = self.depth(request, 2)
        matched, show = _oc.filtered(organization, v["allowed"], **flt)
        if v["scope"] == "all" and not flt:
            data = _oc.whole(organization, depth=depth, with_pending=True)
        else:
            ids = show if show is not None else (v["allowed"] if v["allowed"] is not None else set(parent))
            loops = _oc.find_loops(parent)
            roots = _oc.forest_roots(parent, kids, ids, me, loops)
            if show is not None or len(ids) <= 300:          # filtered or small views come fully opened
                depth = _oc.MAX_DEPTH
            tree, *_ = _oc.build(organization, root_ids=roots, depth=depth, allowed=ids, with_pending=True,
                                 full=v["full"], matched=matched)
            data = {"roots": tree, "unassigned": [], "loops": [], "total": len(ids)}
            if v["scope"] == "all":                    # admins keep the cleanup lists with filters too
                whole = _oc.whole(organization, depth=1, with_pending=False)
                data["unassigned"] = [n for n in whole["unassigned"] if show is None or n["id"] in show]
                data["loops"] = whole["loops"] if show is None else [
                    lp for lp in whole["loops"] if any(n["id"] in show for n in lp)]
        data.update({"scope": v["scope"], "view": v["view"], "me": me, "filtered": bool(flt),
                     "matched": len(matched) if matched is not None else None})
        return self.ok("Org chart fetched.", data)


class OrgChartChildrenAPIView(_OrgChartBase):
    """#A #E #RM {employee_id, depth? (1), branch_id?, department_id?, search?} -> the people below one person."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        v, err = self.visible(request, organization)
        if err:
            return err
        flt, err = self.filters(request)
        if err:
            return err
        matched, show = _oc.filtered(organization, v["allowed"], **flt)
        ids = show if show is not None else v["allowed"]
        eid, err = self.target(request, organization, ids, v["me"])
        if err:
            return err
        tree, *_ = _oc.build(organization, root_ids=[eid], depth=self.depth(request, 1) + 1, allowed=ids,
                             with_pending=True, full=v["full"], matched=matched)
        node = tree[0] if tree else None
        return self.ok("Team fetched.", {"employee_id": eid, "children": node["children"] if node else [],
                                         "direct_count": node["direct_count"] if node else 0})


class OrgChartCardAPIView(_OrgChartBase):
    """#A #E #RM {employee_id} -> short card. Full details (mobile, personal email, waiting requests, open profile)
    for view_all, the caller's own team and the caller; public fields for everyone else they may see."""

    def post(self, request):
        from .services import login_email_of, pending_requests_for
        organization, err = self.org(request)
        if err:
            return err
        v, err = self.visible(request, organization)
        if err:
            return err
        me = v["me"]
        eid, err = self.target(request, organization, v["allowed"], me)
        if err:
            return err
        parent, kids, inactive = v["parent"], v["kids"], v["inactive"]
        node = _oc.dress(organization, [eid], kids, parent, inactive, allowed=None)[eid]
        e = Employee.objects.select_related("reports_to").get(pk=eid)
        mgr = e.reports_to if e.reports_to_id and e.reports_to.is_active else None
        chain = _oc.chain_up(parent, eid)
        names = {x.id: x for x in Employee.objects.filter(id__in=chain)}
        full = v["full"] is None or eid in v["full"]
        node.update({
            "work_email": e.work_email, "joining_date": e.joining_date, "employment_type": e.employment_type,
            "manager": {"id": mgr.id, "employee_code": mgr.employee_code,
                        "name": f"{mgr.first_name} {mgr.last_name or ''}".strip()} if mgr else None,
            "reporting_chain": [{"id": i, "name": f"{names[i].first_name} {names[i].last_name or ''}".strip()}
                                for i in chain if i in names],
            "is_me": eid == me,
            "can_open_profile": full and eid != me,
        })
        if full:
            node["mobile"] = e.mobile
            node["personal_email"] = e.personal_email
            node["login_email"] = login_email_of(e) if e.user_id else None
            if eid != me:
                pend, total = pending_requests_for([eid])
                node["pending_requests"], node["pending_total"] = pend, total
        return self.ok("Employee card fetched.", node)


class ReportingChainAPIView(_OrgChartBase):
    """#A #E #RM {employee_id? (me)} -> the people above, nearest first."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        v, err = self.visible(request, organization)
        if err:
            return err
        eid, err = self.target(request, organization, v["allowed"], v["me"])
        if err:
            return err
        parent, inactive = v["parent"], v["inactive"]
        chain = _oc.chain_up(parent, eid)
        nodes = _oc.dress(organization, chain, v["kids"], parent, inactive)
        rows = [dict(nodes[i], level=n) for n, i in enumerate(chain, start=1) if i in nodes]
        return self.ok("Reporting chain fetched.", {"employee_id": eid, "chain": rows,
                                                    "manager_inactive": eid in inactive})
