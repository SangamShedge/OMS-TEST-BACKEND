from rest_framework import serializers
from app.approvals.engine import ApprovalBlockMixin

from .models import WorkCategory, WorkEntry, WorkEntryHistory, WorkLogSettings


class WorkLogSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = WorkLogSettings
        fields = ["backdate_days", "max_attachments", "max_file_mb", "allow_off_day_entries",
                  "project_head_can_approve", "updated_at"]
        read_only_fields = ["updated_at"]


class WorkCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = WorkCategory
        fields = ["id", "name", "code", "description", "requires_attachment", "requires_location",
                  "requires_project", "is_active", "created_at", "updated_at"]
        read_only_fields = ["id", "is_active", "created_at", "updated_at"]

    def validate_name(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError("This field is required.")
        return value

    def validate_code(self, value):
        value = (value or "").strip().upper()
        if not value:
            raise serializers.ValidationError("This field is required.")
        return value

    def validate(self, attrs):
        org = self.context["organization"]
        qs = WorkCategory.objects.filter(organization=org)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        errors = {}
        if "name" in attrs and qs.filter(name__iexact=attrs["name"]).exists():
            errors["name"] = ["A category with this name already exists."]
        if "code" in attrs and qs.filter(code__iexact=attrs["code"]).exists():
            errors["code"] = ["A category with this code already exists."]
        if errors:
            raise serializers.ValidationError(errors)
        return attrs


def _file_url(field_file):
    from common.s3_utils import get_s3_file_url
    try:
        return get_s3_file_url(field_file.name) if field_file and field_file.name else None
    except Exception:
        return None


def _user_name(u):
    if not u:
        return None
    return (u.get_full_name() or u.username) if hasattr(u, "get_full_name") else str(u)


class WorkEntrySerializer(ApprovalBlockMixin, serializers.ModelSerializer):
    # Batch 28: approval block (levels / current stage / stages).
    approval_module = "WORKLOG"
    approval = serializers.SerializerMethodField()
    """context: viewer_employee_id (employee flags), can_review (bool or callable)."""
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    employee = serializers.SerializerMethodField()
    category = serializers.SerializerMethodField()
    project = serializers.SerializerMethodField()
    task = serializers.SerializerMethodField()
    start_time = serializers.SerializerMethodField()
    end_time = serializers.SerializerMethodField()
    hours = serializers.SerializerMethodField()
    location = serializers.SerializerMethodField()
    attachments = serializers.SerializerMethodField()
    off_day = serializers.BooleanField(read_only=True)
    reviewed_by_name = serializers.SerializerMethodField()
    actions = serializers.SerializerMethodField()

    class Meta:
        model = WorkEntry
        fields = [
            "approval","id", "work_date", "status", "status_display", "employee", "category", "project", "task",
                  "title", "description", "start_time", "end_time", "duration_minutes", "hours", "location",
                  "attachments", "day_type", "attendance_status", "off_day", "submitted_at",
                  "reviewed_by_name", "reviewed_at", "review_comment", "reviewer_role", "actions",
                  "created_at", "updated_at"]

    def get_employee(self, e):
        emp = e.employee
        return {"id": emp.id, "employee_code": emp.employee_code,
                "name": f"{emp.first_name} {emp.last_name or ''}".strip(),
                "department": emp.department_ref.name if emp.department_ref_id else emp.department}

    def get_category(self, e):
        c = e.category
        return {"id": c.id, "name": c.name, "code": c.code} if c else None

    def get_project(self, e):
        p = e.project
        return {"id": p.id, "project_code": p.project_code, "project_name": p.project_name} if p else None

    def get_task(self, e):
        t = e.task
        return {"id": t.id, "title": t.title} if t else None

    def get_start_time(self, e):
        return e.start_time.strftime("%H:%M")

    def get_end_time(self, e):
        return e.end_time.strftime("%H:%M")

    def get_hours(self, e):
        return round(e.duration_minutes / 60, 2)

    def get_location(self, e):
        if e.latitude is None and not e.location_address:
            return None
        return {"latitude": str(e.latitude) if e.latitude is not None else None,
                "longitude": str(e.longitude) if e.longitude is not None else None,
                "address": e.location_address or None}

    def get_attachments(self, e):
        return [{"id": a.id, "name": a.original_name, "size_bytes": a.size_bytes, "content_type": a.content_type,
                 "url": _file_url(a.file)} for a in e.attachments.all()]

    def get_reviewed_by_name(self, e):
        return _user_name(e.reviewed_by)

    def get_actions(self, e):
        mine = self.context.get("viewer_employee_id") == e.employee_id
        can_review = self.context.get("can_review")
        if callable(can_review):
            can_review = can_review(e)
        editable = e.status in WorkEntry.EDITABLE_STATUSES
        return {
            "can_edit": mine and editable,
            "can_delete": mine and editable,
            "can_submit": mine and editable,
            "can_withdraw": mine and e.status == "SUBMITTED",
            "can_review": bool(can_review) and not mine and e.status == "SUBMITTED",
        }


class WorkEntryHistorySerializer(serializers.ModelSerializer):
    by_name = serializers.SerializerMethodField()

    class Meta:
        model = WorkEntryHistory
        fields = ["id", "action", "from_status", "to_status", "comment", "by_name", "at"]

    def get_by_name(self, h):
        return _user_name(h.by)
