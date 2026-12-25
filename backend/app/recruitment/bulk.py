"""
Batch 62: bulk actions on applicants, rejection / message emails, applicant export.

bulk(org, user, ids, action, data):
  SHORTLIST  PENDING -> SHORTLISTED
  REJECT     -> REJECTED (reason required); emails the candidate when send_email (default true) or the company
             setting "always email rejected candidates" is on
  SCHEDULE   one interview each: same round / mode / link / location / interviewer / duration; either one time
             for all (scheduled_at) or slots (start_at + gap_minutes, in the order of applicant_ids); same rules as
             one interview (clash, duplicate round); emails + calendar invites
  EMAIL      subject + message to each candidate (company branded)
Every applicant is handled on its own: the answer lists done and skipped (with the reason).
"""
import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import Applicant, ApplicantInterview, RecruitmentSettings

logger = logging.getLogger(__name__)
ACTIONS = ("SHORTLIST", "REJECT", "SCHEDULE", "EMAIL")
MAX_IDS = 200


class BulkError(Exception):
    def __init__(self, message, errors=None):
        super().__init__(message)
        self.message, self.errors = message, errors or {}


def _email(applicant, subject, body):
    if not applicant.email:
        return False
    try:
        from common.emails import send_branded_email
        send_branded_email(to=applicant.email, subject=subject, template="email/candidate_message.html",
                           organization=applicant.organization, fail_silently=True,
                           context={"name": applicant.first_name, "body": body, "subject": subject},
                           text=f"Dear {applicant.first_name},\n\n{body}\n\n{applicant.organization.organization_name}")
        return True
    except Exception:                                          # noqa: BLE001
        logger.exception("Candidate email failed")
        return False


def rejection_email(applicant):
    org = applicant.organization.organization_name
    role = applicant.position_title or (applicant.designation.name if applicant.designation_id else "the position")
    body = (f"Thank you for your interest in {role} at {org} and for the time you spent with us. After careful "
            f"consideration we have decided not to move forward with your application at this time.\n\n"
            f"We will keep your details and may contact you about future openings. We wish you all the best.")
    return _email(applicant, f"Your application at {org}", body)


def should_email_rejection(org, send_email):
    if send_email is True:
        return True
    st = RecruitmentSettings.objects.filter(organization=org).first()
    return bool(st and st.always_email_rejected) if send_email is None else False


def bulk(org, user, ids, action, data, has_perm, visible_qs=None):
    from .services import RecruitmentError, change_status, update_applicant
    action = str(action or "").upper()
    if action not in ACTIONS:
        raise BulkError("Validation failed.", {"action": [" | ".join(ACTIONS)]})
    try:
        ids = [int(i) for i in ids or []]
    except (TypeError, ValueError):
        raise BulkError("Validation failed.", {"applicant_ids": ["A list of applicant ids."]})
    if not ids or len(ids) > MAX_IDS:
        raise BulkError("Validation failed.", {"applicant_ids": [f"1 to {MAX_IDS} applicants."]})
    need = {"SHORTLIST": "applicant.status_update", "REJECT": "applicant.status_update",
            "SCHEDULE": "applicant.update", "EMAIL": "applicant.update"}[action]
    if not has_perm(need):
        raise BulkError("You do not have permission.", {"permission": [need]})
    base = visible_qs if visible_qs is not None else Applicant.objects.filter(organization=org, is_active=True)
    found = {a.id: a for a in base.filter(organization=org, id__in=ids, is_active=True)
             .select_related("organization", "designation", "job_opening")}
    done, skipped = [], []
    errors = {}
    # common inputs
    send_email = data.get("send_email")
    send_email = None if send_email in (None, "") else (send_email is True or str(send_email).lower() in ("1", "true"))
    if action == "REJECT" and not str(data.get("reason") or "").strip():
        errors["reason"] = ["Give the reason (kept in the history)."]
    if action == "EMAIL":
        if not str(data.get("subject") or "").strip():
            errors["subject"] = ["Required."]
        if not str(data.get("message") or "").strip():
            errors["message"] = ["Required."]
    slots = {}
    if action == "SCHEDULE":
        from django.utils.dateparse import parse_datetime
        round_name = str(data.get("round_name") or "").strip()
        if not round_name:
            errors["round_name"] = ["Required."]
        at = parse_datetime(str(data.get("scheduled_at") or "")) if data.get("scheduled_at") else None
        start = parse_datetime(str(data.get("start_at") or "")) if data.get("start_at") else None
        if at is None and start is None:
            errors["scheduled_at"] = ["Give scheduled_at (one time for all) or start_at + gap_minutes (slots)."]
        try:
            gap = int(data.get("gap_minutes") or data.get("duration_minutes") or 30)
            if not 5 <= gap <= 480:
                raise ValueError
        except (TypeError, ValueError):
            errors["gap_minutes"] = ["5 to 480 minutes."]
            gap = 30
        for i, aid in enumerate(ids):
            t = at or (start + timedelta(minutes=gap * i) if start else None)
            if t is not None and timezone.is_naive(t):
                t = timezone.make_aware(t)
            slots[aid] = t
    if errors:
        raise BulkError("Validation failed.", errors)
    interviewer = None
    if action == "SCHEDULE" and data.get("interviewer_id"):
        from app.employees.models import Employee
        interviewer = Employee.objects.filter(organization=org, id=data.get("interviewer_id"), is_active=True).first()
        if interviewer is None:
            raise BulkError("Validation failed.", {"interviewer_id": ["Not found."]})
    allow_clash = str(data.get("allow_clash") or "").lower() in ("1", "true")

    for aid in ids:
        a = found.get(aid)
        if a is None:
            skipped.append({"applicant_id": aid, "reason": "Not found."})
            continue
        try:
            with transaction.atomic():
                if action == "SHORTLIST":
                    if a.status != "PENDING" or a.stage != "APPLICANT":
                        raise ValueError(f"Status is {a.status}, not PENDING.")
                    change_status(a, "SHORTLISTED", user, data.get("note"))
                elif action == "REJECT":
                    change_status(a, "REJECTED", user, str(data.get("reason")).strip())
                    if should_email_rejection(org, send_email):
                        transaction.on_commit(lambda a=a: rejection_email(a))
                elif action == "SCHEDULE":
                    if a.stage in ("COMPLETED", "CLOSED"):
                        raise ValueError(f"Applicant is {a.stage.lower()}.")
                    row = {"round_name": round_name, "scheduled_at": slots[aid],
                           "mode": str(data.get("mode") or "VIDEO").upper(),
                           "meeting_link": str(data.get("meeting_link") or "")[:500],
                           "location": str(data.get("location") or "")[:255],
                           "instructions": str(data.get("instructions") or "")[:3000],
                           "duration_minutes": int(data.get("duration_minutes") or 60)}
                    if row["mode"] not in dict(ApplicantInterview.MODE_CHOICES):
                        raise ValueError("mode must be IN_PERSON, PHONE or VIDEO.")
                    if interviewer is not None:
                        row["interviewer"] = interviewer
                    update_applicant(a, {}, {}, user, interviews=[row], allow_clash=allow_clash,
                                     send_email=send_email is not False)
                elif action == "EMAIL":
                    transaction.on_commit(lambda a=a: _email(a, str(data.get("subject")).strip()[:150],
                                                             str(data.get("message")).strip()[:5000]))
            item = {"applicant_id": aid, "applicant_code": a.applicant_code}
            if action == "SCHEDULE":
                item["scheduled_at"] = slots[aid]
            done.append(item)
        except RecruitmentError as exc:
            skipped.append({"applicant_id": aid, "applicant_code": a.applicant_code, "reason": str(exc),
                            **({"data": exc.data} if getattr(exc, "data", None) else {})})
        except ValueError as exc:
            skipped.append({"applicant_id": aid, "applicant_code": a.applicant_code, "reason": str(exc)})
    return {"action": action, "done": done, "skipped": skipped}


# ---------------------------------------------------------------- export
EXPORT_COLUMNS = [
    ("applicant_code", "Code"), ("name", "Name"), ("email", "Email"), ("mobile", "Mobile"),
    ("position", "Position"), ("opening", "Job opening"), ("source", "Source"), ("referrer", "Referred by"),
    ("stage", "Stage"), ("status", "Status"), ("applied_on", "Applied on"), ("experience", "Experience (years)"),
    ("current_ctc", "Current CTC"), ("expected_ctc", "Expected CTC"), ("notice_period_days", "Notice (days)"),
    ("rounds", "Rounds passed"), ("last_result", "Last result"), ("next_interview", "Next interview"),
    ("assigned_to", "HR owner"),
]


def export_rows(qs):
    from .interviews import list_columns
    apps = list(qs.select_related("designation", "job_opening", "referred_by", "assigned_to")[:5000])
    cols = list_columns([a.id for a in apps])
    rows = []
    for a in apps:
        c = cols.get(a.id, {})
        nxt = c.get("next_interview")
        last = c.get("last_result")
        rows.append({
            "applicant_code": a.applicant_code, "name": f"{a.first_name} {a.last_name or ''}".strip(),
            "email": a.email, "mobile": a.mobile,
            "position": a.position_title or (a.designation.name if a.designation_id else ""),
            "opening": a.job_opening.title if a.job_opening_id else "", "source": a.get_source_display(),
            "referrer": (f"{a.referred_by.first_name} {a.referred_by.last_name or ''}".strip()
                         if a.referred_by_id else ""),
            "stage": a.get_stage_display(), "status": a.get_status_display(),
            "applied_on": a.applied_on.isoformat() if a.applied_on else "",
            "experience": float(a.total_experience_years) if a.total_experience_years is not None else "",
            "current_ctc": float(a.current_ctc) if a.current_ctc is not None else "",
            "expected_ctc": float(a.expected_ctc) if a.expected_ctc is not None else "",
            "notice_period_days": a.notice_period_days if a.notice_period_days is not None else "",
            "rounds": f"{c.get('rounds_done', 0)}/{c.get('rounds_total', 0)}" if c.get("rounds_total") else
            str(c.get("rounds_done", 0)),
            "last_result": f"{last['round_name']}: {last['result']}" if last else "",
            "next_interview": (f"{nxt['round_name']} {timezone.localtime(nxt['scheduled_at']):%d %b %Y %H:%M}"
                               if nxt else ""),
            "assigned_to": (f"{a.assigned_to.first_name} {a.assigned_to.last_name or ''}".strip()
                            if a.assigned_to_id else ""),
        })
    return rows


def export_xlsx(rows):
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Applicants"
    ws.append([label for _k, label in EXPORT_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for r in rows:
        ws.append([r[k] for k, _l in EXPORT_COLUMNS])
    for i, (_k, label) in enumerate(EXPORT_COLUMNS, start=1):
        ws.column_dimensions[ws.cell(row=1, column=i).column_letter].width = max(12, min(40, len(label) + 6))
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
