from rest_framework import serializers

from common.masking import IgnoreMaskedInputMixin, MaskSensitiveFieldsMixin
from .models import Department, Designation, Employee, EmployeeDocument

EMPLOYEE_MASKED_FIELDS = ("bank_account_number", "upi_id", "pan_number")


class _EmployeeMaskMixin(MaskSensitiveFieldsMixin):
    """Batch 21: full bank / UPI / PAN for the employee and for employee.update; masked otherwise."""
    masked_fields = EMPLOYEE_MASKED_FIELDS

    def full_access(self, instance, request):
        from common.permissions import has_perm

        if instance.user_id and instance.user_id == request.user.id:
            return True
        return has_perm(request, instance.organization, "employee.update")


# =========================================================
# EMPLOYEE DOCUMENT SERIALIZER
# =========================================================
class EmployeeDocumentSerializer(serializers.ModelSerializer):
    class Meta:
        model = EmployeeDocument
        fields = [
            'id',
            'title',
            'file',
            'description',
            'created_at',
            # batch 45
            'document_type',
            'expiry_date',
            'requires_acknowledgement',
            'acknowledged_at',
        ]
        read_only_fields = [
            'id',
            'created_at',
            'acknowledged_at',
        ]



# =========================================================
# BATCH 1: ORGANIZATION LINKS IN EMPLOYEE RESPONSES
# =========================================================
def _ref(obj):
    return {"id": obj.id, "name": obj.name} if obj else None


class EmployeeOrgLinksMixin(serializers.Serializer):
    branch = serializers.SerializerMethodField()
    department_ref = serializers.SerializerMethodField()
    designation_ref = serializers.SerializerMethodField()
    access_role = serializers.SerializerMethodField()
    reports_to = serializers.SerializerMethodField()

    ORG_LINK_FIELDS = ["branch", "department_ref", "designation_ref", "access_role", "reports_to"]

    def get_branch(self, obj):
        return _ref(obj.branch)

    def get_department_ref(self, obj):
        return _ref(obj.department_ref)

    def get_designation_ref(self, obj):
        return _ref(obj.designation_ref)

    def get_access_role(self, obj):
        return _ref(obj.access_role)

    def get_reports_to(self, obj):
        m = obj.reports_to
        if not m:
            return None
        return {"id": m.id, "employee_code": m.employee_code,
                "full_name": " ".join(p for p in [m.first_name, m.middle_name, m.last_name] if p)}


class _OrgUniqueNameMixin:
    def validate_name(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError("Name is required.")
        qs = self.Meta.model.objects.filter(organization=self.context["organization"], name__iexact=value)
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError("This name already exists in your organization.")
        return value


class DepartmentSerializer(serializers.ModelSerializer):
    employee_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Department
        fields = ["id", "name", "code", "is_active", "employee_count", "created_at", "updated_at"]


class DepartmentWriteSerializer(_OrgUniqueNameMixin, serializers.ModelSerializer):
    class Meta:
        model = Department
        fields = ["name", "code"]


class DesignationSerializer(serializers.ModelSerializer):
    employee_count = serializers.IntegerField(read_only=True, default=0)

    class Meta:
        model = Designation
        fields = ["id", "name", "is_active", "employee_count", "created_at", "updated_at"]


class DesignationWriteSerializer(_OrgUniqueNameMixin, serializers.ModelSerializer):
    class Meta:
        model = Designation
        fields = ["name"]


# =========================================================
# EMPLOYEE CREATE SERIALIZER
# =========================================================
class EmployeeCreateSerializer(serializers.ModelSerializer):
    create_user = serializers.BooleanField(
        required=False,
        default=False,
        write_only=True,
    )

    class Meta:
        model = Employee
        fields = [
            "first_name",
            "middle_name",
            "last_name",
            "old_staff_number",
            "date_of_birth",
            "gender",
            "mobile",
            "alternate_mobile",
            "personal_email",
            "work_email",
            "biometric_id",
            "login_email_source",
            "address",
            "state",
            "district",
            "taluka",
            "pincode",
            "designation",
            "department",
            "joining_date",
            "employment_status",
            "employment_type",
            "employment_end_date",
            "probation_end_date",
            "resignation_date",
            "emergency_contact_name",
            "emergency_contact_number",
            "emergency_contact_relation",
            "pf_uan",
            "vpf_percentage",
            "esi_ip_number",
            "pan_number",
            "work_state",
            "attendance_location_exempt",
            "tax_regime",
            "bank_account_number",
            "bank_ifsc",
            "bank_name",
            "bank_branch",
            "upi_id",
            "create_user",
        ]

    def create(self, validated_data):
        validated_data.pop("create_user", False)
        employee = super().create(validated_data)
        _start_probation_if_set(employee, None)
        return employee

    # Batch 51: these checks sat outside the class (inside _start_probation_if_set) and never ran on create.
    def validate(self, attrs):
        # Batch 46: an end date (internship / contract) cannot be before the joining date.
        attrs = super().validate(attrs)
        inst = getattr(self, "instance", None)
        # Batch 63: device ID unique in the company
        if "biometric_id" in attrs:
            bid = (attrs.get("biometric_id") or "").strip() or None
            attrs["biometric_id"] = bid
            if bid:
                org_id = getattr(inst, "organization_id", None) or getattr(
                    (self.context or {}).get("organization"), "id", None)
                if org_id is None and (self.context or {}).get("request") is not None:
                    from common.services import get_user_organization
                    _o, _e = get_user_organization(self.context["request"])
                    org_id = getattr(_o, "id", None)
                if org_id is not None:
                    from .models import Employee as _E
                    clash = _E.objects.filter(organization_id=org_id, biometric_id__iexact=bid)
                    if inst is not None:
                        clash = clash.exclude(pk=inst.pk)
                    if clash.exists():
                        raise serializers.ValidationError({"biometric_id": ["Another employee has this device ID."]})
        # Batch 62: the login can use the work email only when one is set
        if attrs.get("login_email_source", getattr(inst, "login_email_source", "PERSONAL")) == "WORK" and \
                not (attrs.get("work_email", getattr(inst, "work_email", None)) or "").strip():
            raise serializers.ValidationError({"work_email": ["Set the work email to use it for the login."]})
        end = attrs.get("employment_end_date", getattr(inst, "employment_end_date", None))
        joined = attrs.get("joining_date", getattr(inst, "joining_date", None))
        if end and joined and end < joined:
            raise serializers.ValidationError({"employment_end_date": ["Cannot be before the joining date."]})
        # Batch 51: old staff number unique within the company
        old_no = (attrs.get("old_staff_number") or "").strip()
        if "old_staff_number" in attrs:
            attrs["old_staff_number"] = old_no
        org = getattr(inst, "organization", None) or self.context.get("organization")
        if old_no and org is not None:
            dup = Employee.objects.filter(organization=org, old_staff_number__iexact=old_no)
            if inst is not None:
                dup = dup.exclude(pk=inst.pk)
            if dup.exists():
                raise serializers.ValidationError({"old_staff_number": ["Another employee already has this number."]})
        return attrs

    def validate_vpf_percentage(self, value):
        if value is None:
            return 0
        if value < 0 or value > 88:
            raise serializers.ValidationError("VPF must be between 0 and 88 percent.")
        return value


def _start_probation_if_set(employee, old_end, user=None):
    """Batch 29: a probation end date puts a not-yet-confirmed employee on probation."""
    from .models import ProbationEvent
    if employee.probation_end_date and employee.confirmation_status == "NOT_APPLICABLE":
        employee.confirmation_status = "ON_PROBATION"
        employee.save(update_fields=["confirmation_status"])
        ProbationEvent.objects.create(employee=employee, action="STARTED", old_end_date=old_end,
                                      new_end_date=employee.probation_end_date, by=user)


# =========================================================
# EMPLOYEE LIST SERIALIZER
# =========================================================


class EmployeeListSerializer(_EmployeeMaskMixin, EmployeeOrgLinksMixin, serializers.ModelSerializer):
    full_name = serializers.SerializerMethodField()
    work_state_name = serializers.CharField(source="work_state.state_name", read_only=True, allow_null=True)
    documents = EmployeeDocumentSerializer(many=True, read_only=True)
    has_user_account = serializers.SerializerMethodField()

    class Meta:
        model = Employee
        fields = [
            'confirmation_status',
            'probation_end_date',
            'confirmed_on',
            'id',
            'employee_code',
            'old_staff_number',
            'full_name',
            'first_name',
            'middle_name',
            'last_name',
            'date_of_birth',
            'gender',
            'mobile',
            'alternate_mobile',
            'personal_email',
            'work_email',
            'biometric_id',
            'login_email_source',
            'address',
            'state',
            'district',
            'taluka',
            'pincode',
            'designation',
            'department',
            'joining_date',
            'employment_status',
            'employment_type',
            'employment_end_date',
            'resignation_date',
            'emergency_contact_name',
            'emergency_contact_number',
            'emergency_contact_relation',
            'profile_photo',
            "pf_uan",
            "vpf_percentage",
            "esi_ip_number",
            "pan_number",
            "work_state",
            "attendance_location_exempt",
            "work_state_name",       # SerializerMethodField or CharField source
            "tax_regime",
            "bank_account_number",
            "bank_ifsc",
            "bank_name",
            "bank_branch",
            "upi_id",
            'documents',
            'is_active',
            'created_at',
            'has_user_account',
            *EmployeeOrgLinksMixin.ORG_LINK_FIELDS,
        ]

    def get_full_name(self, obj):
        parts = [obj.first_name, obj.middle_name, obj.last_name]
        return " ".join(part.strip() for part in parts if part)

    def get_has_user_account(self, obj):
        return obj.user_id is not None


# =========================================================
# EMPLOYEE DETAIL SERIALIZER
# =========================================================
class EmployeeDetailSerializer(_EmployeeMaskMixin, EmployeeOrgLinksMixin, serializers.ModelSerializer):
    full_name = serializers.SerializerMethodField()
    work_state_name = serializers.CharField(source="work_state.state_name", read_only=True, allow_null=True)
    documents = EmployeeDocumentSerializer(many=True, read_only=True)
    has_user_account = serializers.SerializerMethodField()
    exit = serializers.SerializerMethodField()      # batch 31

    login_status = serializers.SerializerMethodField()   # batch 51

    def get_login_status(self, obj):
        from .services import login_status
        return login_status(obj)

    class Meta:
        model = Employee
        fields = [
            'login_status',
            'exit',
            'confirmation_status',
            'probation_end_date',
            'confirmed_on',
            'id',
            'employee_code',
            'old_staff_number',
            'full_name',
            'first_name',
            'middle_name',
            'last_name',
            'date_of_birth',
            'gender',
            'mobile',
            'alternate_mobile',
            'personal_email',
            'work_email',
            'biometric_id',
            'login_email_source',
            'address',
            'state',
            'district',
            'taluka',
            'pincode',
            'designation',
            'department',
            'joining_date',
            'employment_status',
            'employment_type',
            'employment_end_date',
            'resignation_date',
            'emergency_contact_name',
            'emergency_contact_number',
            'emergency_contact_relation',
            'profile_photo',
            "pf_uan",
            "vpf_percentage",
            "esi_ip_number",
            "pan_number",
            "work_state",
            "attendance_location_exempt",
            "work_state_name",       # SerializerMethodField or CharField source
            "tax_regime",
            "bank_account_number",
            "bank_ifsc",
            "bank_name",
            "bank_branch",
            "upi_id",
            'documents',
            'is_active',
            'created_at',
            'updated_at',
            'has_user_account',
            *EmployeeOrgLinksMixin.ORG_LINK_FIELDS,
        ]

    def get_full_name(self, obj):
        parts = [obj.first_name, obj.middle_name, obj.last_name]
        return " ".join(part.strip() for part in parts if part)

    def get_has_user_account(self, obj):
        return obj.user_id is not None

    def get_exit(self, obj):
        """Batch 31: the latest exit (open or completed), or null."""
        from app.exits.models import ExitRequest
        ex = (ExitRequest.objects.filter(employee=obj).exclude(status__in=("REJECTED", "WITHDRAWN"))
              .select_related("settlement").first())
        if ex is None:
            return None
        s = getattr(ex, "settlement", None)
        return {"id": ex.id, "exit_type": ex.exit_type, "status": ex.status, "submitted_on": ex.submitted_on,
                "last_working_day": ex.last_working_day, "settlement_status": s.status if s else None}


# =========================================================
# EMPLOYEE UPDATE SERIALIZER
# =========================================================
class EmployeeUpdateSerializer(IgnoreMaskedInputMixin, serializers.ModelSerializer):
    masked_fields = EMPLOYEE_MASKED_FIELDS

    class Meta:
        model = Employee
        fields = [
            'first_name',
            'middle_name',
            'last_name',
            'old_staff_number',
            'date_of_birth',
            'gender',
            'mobile',
            'alternate_mobile',
            'personal_email',
            'work_email',
            'biometric_id',
            'login_email_source',
            'address',
            'state',
            'district',
            'taluka',
            'pincode',
            'designation',
            'department',
            'joining_date',
            'employment_status',
            'employment_type',
            'employment_end_date',
            'resignation_date',
            'emergency_contact_name',
            'emergency_contact_number',
            'emergency_contact_relation',
            "pf_uan",
            "vpf_percentage",
            "esi_ip_number",
            "pan_number",
            "work_state",
            "attendance_location_exempt",
            "tax_regime",
            "bank_account_number",
            "bank_ifsc",
            "bank_name",
            "bank_branch",
            "upi_id",
            # Batch 53: was missing, so edits silently dropped it.
            "probation_end_date",
        ]
        extra_kwargs = {
            'first_name': {'required': False},
            'last_name': {'required': False},
        }



# =========================================================
# EMPLOYEE SELF-SERVICE PROFILE SERIALIZER
# =========================================================

    def validate(self, attrs):
        # Batch 46: an end date (internship / contract) cannot be before the joining date.
        attrs = super().validate(attrs)
        inst = getattr(self, "instance", None)
        # Batch 63: device ID unique in the company
        if "biometric_id" in attrs:
            bid = (attrs.get("biometric_id") or "").strip() or None
            attrs["biometric_id"] = bid
            if bid:
                org_id = getattr(inst, "organization_id", None) or getattr(
                    (self.context or {}).get("organization"), "id", None)
                if org_id is None and (self.context or {}).get("request") is not None:
                    from common.services import get_user_organization
                    _o, _e = get_user_organization(self.context["request"])
                    org_id = getattr(_o, "id", None)
                if org_id is not None:
                    from .models import Employee as _E
                    clash = _E.objects.filter(organization_id=org_id, biometric_id__iexact=bid)
                    if inst is not None:
                        clash = clash.exclude(pk=inst.pk)
                    if clash.exists():
                        raise serializers.ValidationError({"biometric_id": ["Another employee has this device ID."]})
        # Batch 62: the login can use the work email only when one is set
        if attrs.get("login_email_source", getattr(inst, "login_email_source", "PERSONAL")) == "WORK" and \
                not (attrs.get("work_email", getattr(inst, "work_email", None)) or "").strip():
            raise serializers.ValidationError({"work_email": ["Set the work email to use it for the login."]})
        end = attrs.get("employment_end_date", getattr(inst, "employment_end_date", None))
        joined = attrs.get("joining_date", getattr(inst, "joining_date", None))
        if end and joined and end < joined:
            raise serializers.ValidationError({"employment_end_date": ["Cannot be before the joining date."]})
        # Batch 53: probation date on edit. Only before probation starts; after that use extend / confirm.
        if "probation_end_date" in attrs and inst is not None and attrs["probation_end_date"] != inst.probation_end_date:
            if inst.confirmation_status == "CONFIRMED":
                raise serializers.ValidationError(
                    {"probation_end_date": ["This employee is already confirmed."]})
            if inst.confirmation_status == "ON_PROBATION":
                raise serializers.ValidationError(
                    {"probation_end_date": ["This employee is on probation. Use Extend or Confirm instead."]})
            pe = attrs["probation_end_date"]
            if pe and joined and pe < joined:
                raise serializers.ValidationError({"probation_end_date": ["Cannot be before the joining date."]})
        # Batch 51: old staff number unique within the company
        old_no = (attrs.get("old_staff_number") or "").strip()
        if "old_staff_number" in attrs:
            attrs["old_staff_number"] = old_no
        org = getattr(inst, "organization", None) or self.context.get("organization")
        if old_no and org is not None:
            dup = Employee.objects.filter(organization=org, old_staff_number__iexact=old_no)
            if inst is not None:
                dup = dup.exclude(pk=inst.pk)
            if dup.exists():
                raise serializers.ValidationError({"old_staff_number": ["Another employee already has this number."]})
        return attrs

    def validate_vpf_percentage(self, value):
        if value is None:
            return 0
        if value < 0 or value > 88:
            raise serializers.ValidationError("VPF must be between 0 and 88 percent.")
        return value

    def update(self, instance, validated_data):
        old_end = instance.probation_end_date
        employee = super().update(instance, validated_data)
        if "probation_end_date" in validated_data and employee.probation_end_date != old_end:
            _start_probation_if_set(employee, old_end)
        return employee


class MyEmployeeProfileSerializer(EmployeeOrgLinksMixin, serializers.ModelSerializer):
    full_name = serializers.SerializerMethodField()
    # Batch 45: show the one-time "add your photo" screen when true.
    can_set_own_photo = serializers.SerializerMethodField()

    def get_can_set_own_photo(self, obj):
        return not obj.profile_photo and obj.photo_self_set_at is None
    work_state_name = serializers.CharField(
        source="work_state.state_name",
        read_only=True,
        allow_null=True,
    )
    documents = EmployeeDocumentSerializer(many=True, read_only=True)
    organization_name = serializers.CharField(
        source="organization.organization_name",
        read_only=True,
        allow_null=True,
    )
    has_user_account = serializers.SerializerMethodField()

    class Meta:
        model = Employee
        fields = [
            "id",
            "employee_code",
            "old_staff_number",
            "full_name",
            "first_name",
            "middle_name",
            "last_name",
            "date_of_birth",
            "gender",
            "mobile",
            "alternate_mobile",
            "personal_email",
            "work_email",
            "biometric_id",
            "login_email_source",
            "address",
            "state",
            "district",
            "taluka",
            "pincode",
            "designation",
            "department",
            "joining_date",
            "employment_status",
            "employment_type",
            "employment_end_date",
            "probation_end_date",
            "resignation_date",
            "emergency_contact_name",
            "emergency_contact_number",
            "emergency_contact_relation",
            "profile_photo",
            "pf_uan",
            "vpf_percentage",
            "esi_ip_number",
            "pan_number",
            "work_state",
            "attendance_location_exempt",
            "work_state_name",
            "tax_regime",
            "bank_account_number",
            "bank_ifsc",
            "bank_name",
            "bank_branch",
            "upi_id",
            "documents",
            "organization",
            "organization_name",
            "has_user_account",
            "is_active",
            "created_at",
            "updated_at",
            *EmployeeOrgLinksMixin.ORG_LINK_FIELDS,
            "can_set_own_photo",
            "photo_self_set_at",
        ]
        read_only_fields = fields   # everything is read-only here

    def get_full_name(self, obj):
        parts = [obj.first_name, obj.middle_name, obj.last_name]
        return " ".join(part.strip() for part in parts if part)

    def get_has_user_account(self, obj):
        return obj.user_id is not None
