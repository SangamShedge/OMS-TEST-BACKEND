from rest_framework import serializers

from .models import GatePass, GatePassHistory, GatePassSettings


class GatePassSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = GatePassSettings
        fields = ["approval_levels", "exit_tracking", "max_passes_per_month", "max_minutes_per_pass",
                  "same_day_only", "overdue_grace_minutes", "require_location_on_self_mark", "updated_at"]
        read_only_fields = ["updated_at"]


def _name(u):
    if not u:
        return None
    return (u.get_full_name() or u.username) if hasattr(u, "get_full_name") else str(u)


def _time(t):
    return t.strftime("%H:%M") if t else None


class GatePassSerializer(serializers.ModelSerializer):
    """
    context: settings (GatePassSettings), viewer_employee_id,
             stage_for (callable gp -> stage the caller may review, or None),
             can_revoke (bool or callable), desk (bool: caller is the desk).
    """
    status_display = serializers.CharField(source="get_status_display", read_only=True)
    pass_type_display = serializers.CharField(source="get_pass_type_display", read_only=True)
    employee = serializers.SerializerMethodField()
    out_time = serializers.SerializerMethodField()
    expected_return_time = serializers.SerializerMethodField()
    planned_minutes = serializers.SerializerMethodField()
    approval = serializers.SerializerMethodField()
    issued_by_name = serializers.SerializerMethodField()
    movement = serializers.SerializerMethodField()
    overdue = serializers.SerializerMethodField()
    actions = serializers.SerializerMethodField()

    class Meta:
        model = GatePass
        fields = ["id", "pass_number", "pass_date", "pass_type", "pass_type_display", "status", "status_display",
                  "employee", "out_time", "returning", "expected_return_time", "planned_minutes", "reason",
                  "destination", "approval", "issued_by_name", "movement", "overdue", "cancel_reason",
                  "actions", "created_at", "updated_at"]

    def get_employee(self, gp):
        e = gp.employee
        return {"id": e.id, "employee_code": e.employee_code, "name": f"{e.first_name} {e.last_name or ''}".strip(),
                "department": e.department_ref.name if e.department_ref_id else e.department}

    def get_out_time(self, gp):
        return _time(gp.out_time)

    def get_expected_return_time(self, gp):
        return _time(gp.expected_return_time)

    def get_planned_minutes(self, gp):
        from .services import planned_minutes
        return planned_minutes(gp)

    def get_issued_by_name(self, gp):
        return _name(gp.issued_by)

    def _stage_for(self, gp):
        f = self.context.get("stage_for")
        return f(gp) if callable(f) else None

    def get_approval(self, gp):
        levels = gp.approval_levels
        stages = []
        labels = {1: "Reporting manager", 2: "HR"}
        for n in range(1, levels + 1):
            by, at, note = getattr(gp, f"stage{n}_by"), getattr(gp, f"stage{n}_at"), getattr(gp, f"stage{n}_note")
            if gp.rejected_stage == n:
                state = "REJECTED"
            elif at:
                state = "APPROVED"
            elif gp.status == "PENDING" and gp.current_stage == n:
                state = "PENDING"
            elif gp.status == "PENDING":
                state = "WAITING"
            else:
                state = "NOT_REACHED"
            stages.append({"stage": n, "label": labels[n], "status": state, "by_name": _name(by), "at": at,
                           "note": note or None})
        return {"levels": levels, "current_stage": gp.current_stage if gp.status == "PENDING" else None,
                "stages": stages, "issued": bool(gp.issued_by_id),
                "awaiting_you": self._stage_for(gp) is not None}

    def get_movement(self, gp):
        return {
            "actual_out_at": gp.actual_out_at, "out_method": gp.out_method or None,
            "out_marked_by_name": _name(gp.out_marked_by),
            "actual_in_at": gp.actual_in_at, "in_method": gp.in_method or None,
            "in_marked_by_name": _name(gp.in_marked_by),
            "late_return_minutes": gp.late_return_minutes, "return_not_recorded": gp.return_not_recorded,
        }

    def get_overdue(self, gp):
        from .services import is_overdue
        return is_overdue(gp, self.context.get("settings"))

    def get_actions(self, gp):
        st = self.context.get("settings")
        tracking = st.exit_tracking if st else "NONE"
        mine = self.context.get("viewer_employee_id") == gp.employee_id
        desk = bool(self.context.get("desk"))
        can_revoke = self.context.get("can_revoke")
        if callable(can_revoke):
            can_revoke = can_revoke(gp)
        from django.utils import timezone
        today = gp.pass_date == timezone.localdate()
        return {
            "can_cancel": mine and gp.status in ("PENDING", "APPROVED"),
            "can_review": self._stage_for(gp) is not None,
            "can_revoke": bool(can_revoke) and not mine and gp.status == "APPROVED",
            "can_mark_out": gp.status == "APPROVED" and today and (
                (tracking == "SELF" and mine) or (tracking == "DESK" and desk)),
            "can_mark_in": gp.status == "OUT" and (
                (tracking == "SELF" and mine) or (tracking == "DESK" and desk)),
        }


class GatePassHistorySerializer(serializers.ModelSerializer):
    by_name = serializers.SerializerMethodField()

    class Meta:
        model = GatePassHistory
        fields = ["id", "action", "stage", "from_status", "to_status", "note", "by_name", "at"]

    def get_by_name(self, h):
        return _name(h.by) or ("System" if h.by_id is None else None)
