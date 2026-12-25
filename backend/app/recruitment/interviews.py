"""
Batch 62: interview scheduling rules, emails (with a calendar invite) and reminders.

Checks when an interview is saved (new, or time / interviewer changed):
  - a round with the same name still SCHEDULED for this applicant          -> refused ("edit it instead")
  - the applicant already has another SCHEDULED interview at that time      -> refused
  - the interviewer already has another SCHEDULED interview at that time    -> refused unless allow_clash
  - a time in the past on a new interview                                   -> allowed, with a warning
"Same time" = the two [start, start + duration] windows overlap.
Emails: the applicant and the interviewer get the details + an .ics invite when an interview is scheduled, moved,
given to another interviewer (the old one is told it is off) or cancelled. send_email false = no emails.
Reminder (beat, every 15 minutes): about 1 hour before, to both.
"""
import logging
import re
from datetime import timedelta
from datetime import timezone as _dt_tz

from django.db.models import Q
from django.utils import timezone

from .models import ApplicantInterview

logger = logging.getLogger(__name__)
ACTIVE = "SCHEDULED"


class InterviewRuleError(Exception):
    def __init__(self, message, errors=None, data=None):
        super().__init__(message)
        self.message, self.errors, self.data = message, errors or {}, data or {}


def norm(name):
    return re.sub(r"\s+", " ", str(name or "")).strip().lower()


def window(iv_start, minutes):
    return iv_start, iv_start + timedelta(minutes=minutes or 60)


def _overlaps(qs, start, minutes):
    """Interviews in qs whose window overlaps [start, start + minutes]."""
    s, e = window(start, minutes)
    hits = []
    for other in qs.filter(scheduled_at__lt=e, scheduled_at__gte=s - timedelta(hours=8)):
        os_, oe = window(other.scheduled_at, other.duration_minutes)
        if os_ < e and s < oe:
            hits.append(other)
    return hits


def check(interview, applicant, allow_clash=False, is_new=False, time_or_person_changed=True):
    """Raise InterviewRuleError; return warnings (list of text)."""
    warnings = []
    if interview.result != ACTIVE:
        return warnings
    others = applicant.interviews.filter(result=ACTIVE)
    if interview.pk:
        others = others.exclude(pk=interview.pk)
    if is_new and interview.round_name and any(norm(o.round_name) == norm(interview.round_name) for o in others):
        raise InterviewRuleError(f"{interview.round_name} is already scheduled for this applicant; edit it instead.",
                                 {"interviews": [f"{interview.round_name} is already scheduled."]},
                                 {"reason": "ROUND_ALREADY_SCHEDULED"})
    if not interview.scheduled_at or not time_or_person_changed:
        return warnings
    clash = _overlaps(others, interview.scheduled_at, interview.duration_minutes)
    if clash:
        c = clash[0]
        raise InterviewRuleError(
            f"The applicant already has {c.round_name} at {timezone.localtime(c.scheduled_at):%d %b %I:%M %p}.",
            {"interviews": ["The applicant has another interview at that time."]},
            {"reason": "APPLICANT_BUSY", "interview_id": c.id})
    if interview.interviewer_id:
        busy = ApplicantInterview.objects.filter(interviewer_id=interview.interviewer_id, result=ACTIVE,
                                                 applicant__is_active=True)
        if interview.pk:
            busy = busy.exclude(pk=interview.pk)
        hit = _overlaps(busy.select_related("applicant", "interviewer"), interview.scheduled_at,
                        interview.duration_minutes)
        if hit and not allow_clash:
            h = hit[0]
            who = f"{h.interviewer.first_name} {h.interviewer.last_name or ''}".strip()
            raise InterviewRuleError(
                f"{who} already has an interview at {timezone.localtime(h.scheduled_at):%I:%M %p} with "
                f"{h.applicant.applicant_code}. Send allow_clash true to save anyway.",
                {"interviews": ["Interviewer clash."]},
                {"reason": "INTERVIEWER_CLASH", "interview_id": h.id, "applicant_code": h.applicant.applicant_code,
                 "scheduled_at": h.scheduled_at})
        if hit:
            warnings.append("The interviewer has another interview at that time (saved anyway).")
    if is_new and interview.scheduled_at < timezone.now():
        warnings.append("This interview time is in the past.")
    return warnings


# ---------------------------------------------------------------- emails
def _ics(iv, applicant, method="REQUEST"):
    start = iv.scheduled_at.astimezone(_dt_tz.utc)
    end = start + timedelta(minutes=iv.duration_minutes or 60)
    org = applicant.organization

    def esc(t):
        return str(t or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    where = iv.meeting_link or iv.location or ""
    desc = f"{iv.round_name} — {applicant.first_name} {applicant.last_name or ''}".strip()
    if iv.instructions:
        desc += "\n" + iv.instructions
    if iv.meeting_link:
        desc += "\nJoin: " + iv.meeting_link
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//My Office HRMS//Interviews//EN", f"METHOD:{method}",
        "BEGIN:VEVENT", f"UID:interview-{iv.id}@myofficehrms", f"DTSTAMP:{timezone.now().astimezone(_dt_tz.utc):%Y%m%dT%H%M%SZ}",
        f"DTSTART:{start:%Y%m%dT%H%M%SZ}", f"DTEND:{end:%Y%m%dT%H%M%SZ}",
        f"SUMMARY:{esc(f'Interview: {iv.round_name} — {org.organization_name}')}",
        f"DESCRIPTION:{esc(desc)}", f"LOCATION:{esc(where)}",
        f"SEQUENCE:{int(iv.updated_at.timestamp()) % 100000 if iv.updated_at else 0}",
        "STATUS:" + ("CANCELLED" if method == "CANCEL" else "CONFIRMED"), "END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(lines) + "\r\n"


def _interviewer_email(emp):
    if emp is None:
        return None
    if emp.user_id and emp.user and emp.user.email:
        return emp.user.email
    return emp.personal_email or None


def _send(to, subject, iv, applicant, kind, for_interviewer):
    if not to:
        return
    try:
        from common.emails import send_branded_email
        when = timezone.localtime(iv.scheduled_at) if iv.scheduled_at else None
        who = None
        if iv.interviewer_id:
            who = f"{iv.interviewer.first_name} {iv.interviewer.last_name or ''}".strip()
        ctx = {"kind": kind, "for_interviewer": for_interviewer, "round": iv.round_name,
               "when": when, "duration": iv.duration_minutes, "mode": iv.get_mode_display(),
               "link": iv.meeting_link, "location": iv.location, "instructions": iv.instructions,
               "interviewer": who, "applicant_name": f"{applicant.first_name} {applicant.last_name or ''}".strip(),
               "applicant_code": applicant.applicant_code, "position": applicant.position_title or ""}
        text = [f"{subject}", f"Round: {iv.round_name}"]
        if when:
            text.append(f"When: {when:%A, %d %b %Y, %I:%M %p} ({iv.duration_minutes} min)")
        if iv.meeting_link:
            text.append(f"Join: {iv.meeting_link}")
        if iv.location:
            text.append(f"Where: {iv.location}")
        att = []
        if iv.scheduled_at and kind in ("SCHEDULED", "CHANGED", "CANCELLED", "REMINDER"):
            att = [("interview.ics", _ics(iv, applicant, "CANCEL" if kind == "CANCELLED" else "REQUEST"),
                    "text/calendar; method=" + ("CANCEL" if kind == "CANCELLED" else "REQUEST"))]
        send_branded_email(to=to, subject=subject, template="email/interview_notice.html",
                           context=ctx, organization=applicant.organization, text="\n".join(text),
                           attachments=att, fail_silently=True)
    except Exception:                                          # noqa: BLE001
        logger.exception("Interview email failed")


def _notify_interviewer(emp, title, body, iv):
    if emp is None or not emp.user_id:
        return
    try:
        from app.communications.notification_service import notify
        notify(users=[emp.user], event_code="INTERVIEW_ASSIGNED", title=title, body=body,
               reference_type="applicant", reference_id=iv.applicant_id)
    except Exception:                                          # noqa: BLE001
        logger.exception("Interview notice failed")


def announce(iv, applicant, kind, old_interviewer=None, send_email=True):
    """kind: SCHEDULED | CHANGED | CANCELLED | REMINDER. Emails (if send_email) + in-app to the interviewer."""
    org = applicant.organization
    when = timezone.localtime(iv.scheduled_at).strftime("%d %b, %I:%M %p") if iv.scheduled_at else "time to be set"
    words = {"SCHEDULED": "Interview scheduled", "CHANGED": "Interview updated", "CANCELLED": "Interview cancelled",
             "REMINDER": "Interview in 1 hour"}
    name = f"{applicant.first_name} {applicant.last_name or ''}".strip()
    if send_email and applicant.email:
        _send(applicant.email, f"{words[kind]}: {iv.round_name} — {org.organization_name}", iv, applicant, kind, False)
    if iv.interviewer_id:
        if send_email:
            _send(_interviewer_email(iv.interviewer), f"{words[kind]}: {iv.round_name} with {name}", iv, applicant,
                  kind, True)
        _notify_interviewer(iv.interviewer, f"{words[kind]}: {iv.round_name}",
                            f"{name} ({applicant.applicant_code}) — {when}.", iv)
    if old_interviewer is not None and old_interviewer.id != iv.interviewer_id:
        if send_email:
            _send(_interviewer_email(old_interviewer), f"Interview reassigned: {iv.round_name} with {name}", iv,
                  applicant, "CANCELLED", True)
        _notify_interviewer(old_interviewer, f"Interview reassigned: {iv.round_name}",
                            f"{name} ({applicant.applicant_code}) is no longer with you.", iv)


def send_reminders(now=None):
    """Beat every 15 min: interviews starting in 45-75 minutes, once."""
    now = now or timezone.now()
    qs = ApplicantInterview.objects.filter(result=ACTIVE, reminder_sent_at__isnull=True, applicant__is_active=True,
                                           scheduled_at__gte=now + timedelta(minutes=45),
                                           scheduled_at__lte=now + timedelta(minutes=75)) \
        .select_related("applicant__organization", "interviewer__user")
    n = 0
    for iv in qs:
        ApplicantInterview.objects.filter(pk=iv.pk).update(reminder_sent_at=now)
        announce(iv, iv.applicant, "REMINDER")
        n += 1
    return n


# ---------------------------------------------------------------- rounds per opening + next step
def rounds_progress(applicant):
    """{rounds: [{name, status, interview_id}], done, total, next_round} from the opening's rounds."""
    opening = applicant.job_opening
    names = list((opening.rounds or []) if opening else [])
    ivs = list(applicant.interviews.all().order_by("scheduled_at", "id"))
    out, done = [], 0
    for name in names:
        match = [i for i in ivs if norm(i.round_name) == norm(name)]
        last = match[-1] if match else None
        st = last.result if last else "NOT_SCHEDULED"
        if st == "PASSED":
            done += 1
        out.append({"name": name, "status": st, "interview_id": last.id if last else None})
    nxt = next((r["name"] for r in out if r["status"] in ("NOT_SCHEDULED", "CANCELLED", "NO_SHOW")), None)
    return {"rounds": out, "done": done, "total": len(names), "next_round": nxt}


def next_step(applicant, iv):
    """Suggestion after a result (never applied by itself)."""
    if iv.result == "PASSED":
        prog = rounds_progress(applicant)
        if prog["total"] and prog["next_round"]:
            return {"action": "SCHEDULE_NEXT", "round_name": prog["next_round"],
                    "message": f"Schedule {prog['next_round']}?"}
        return {"action": "SELECT", "message": "All rounds passed. Select this applicant?"}
    if iv.result == "FAILED":
        return {"action": "REJECT", "message": "Reject this applicant?"}
    if iv.result == "NO_SHOW":
        return {"action": "RESCHEDULE", "round_name": iv.round_name, "message": f"Reschedule {iv.round_name}?"}
    return {"action": None, "message": None}


def list_columns(applicant_ids):
    """{applicant_id: {next_interview, rounds_done, rounds_total, last_result}} for list rows."""
    out = {i: {"next_interview": None, "rounds_done": 0, "rounds_total": 0, "last_result": None} for i in applicant_ids}
    now = timezone.now()
    for iv in ApplicantInterview.objects.filter(applicant_id__in=applicant_ids).select_related(
            "applicant__job_opening").order_by("scheduled_at", "id"):
        row = out[iv.applicant_id]
        if iv.result == ACTIVE and iv.scheduled_at and iv.scheduled_at >= now and row["next_interview"] is None:
            row["next_interview"] = {"id": iv.id, "round_name": iv.round_name, "scheduled_at": iv.scheduled_at}
        if iv.result != ACTIVE:
            row["last_result"] = {"round_name": iv.round_name, "result": iv.result}
        if iv.result == "PASSED":
            row["rounds_done"] += 1
        op = iv.applicant.job_opening
        row["rounds_total"] = len(op.rounds or []) if op else 0
    return out
