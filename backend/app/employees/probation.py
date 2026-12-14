"""Probation reminders (batch 29): 7 days before the end date, once per end date."""
from datetime import timedelta

from django.utils import timezone

REMIND_DAYS_BEFORE = 7


def send_probation_reminders(today=None):
    from common.permissions import get_approver_users
    from app.communications.notification_service import notify
    from .models import Employee

    today = today or timezone.localdate()
    due = Employee.objects.filter(
        is_active=True, confirmation_status="ON_PROBATION", probation_end_date__isnull=False,
        organization__is_active=True,                                  # batch 50: skip stopped companies
        probation_end_date__lte=today + timedelta(days=REMIND_DAYS_BEFORE),
    ).select_related("organization", "reports_to__user")
    sent = 0
    for e in due:
        if e.probation_reminder_sent_for == e.probation_end_date:
            continue
        users = {u.id: u for u in get_approver_users(e.organization, e, "employee.update",
                                                     team_code="employee.view_team", all_code="employee.view_all")}
        if e.reports_to_id and e.reports_to.user_id:
            users[e.reports_to.user_id] = e.reports_to.user
        if users:
            when = "ended" if e.probation_end_date < today else "ends"
            notify(users=list(users.values()), event_code="PROBATION_DUE", title="Probation review due",
                   body=f"{e.employee_code} {e.first_name}: probation {when} on {e.probation_end_date}. "
                        f"Confirm or extend.", reference_type="employee", reference_id=e.id, priority="HIGH")
        e.probation_reminder_sent_for = e.probation_end_date
        e.save(update_fields=["probation_reminder_sent_for"])
        sent += 1
    return sent
