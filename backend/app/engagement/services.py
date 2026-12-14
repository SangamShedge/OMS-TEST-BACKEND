"""Engagement rules (batch 49). Views stay thin."""
from collections import Counter
from datetime import datetime, time, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone

from .models import (EngagementSettings, Recognition, RecognitionLike, Survey, SurveyAnswer, SurveyQuestion,
                     SurveyResponse)

ANON_MIN_GROUP = 3            # anonymous results: department split shown only for groups of 3 or more
BADGES = dict(Recognition.BADGE_CHOICES)
QTYPES = dict(SurveyQuestion.TYPE_CHOICES)


class EngagementError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def get_settings(organization):
    st, _ = EngagementSettings.objects.get_or_create(organization=organization)
    return st


def ename(e):
    return " ".join(p for p in (e.first_name, getattr(e, "middle_name", None), e.last_name) if p) if e else None


def emp_brief(e):
    if e is None:
        return None
    ref = getattr(e, "department_ref", None)
    photo = None
    if getattr(e, "profile_photo", None):
        try:
            from common.s3_utils import get_s3_file_url
            photo = get_s3_file_url(e.profile_photo)
        except Exception:
            photo = None
    return {"id": e.id, "employee_code": e.employee_code, "name": ename(e),
            "department": ref.name if ref else (getattr(e, "department", None) or None), "photo": photo}


# ---------------------------------------------------------------- surveys
def close_expired(organization):
    now = timezone.now()
    Survey.objects.filter(organization=organization, status="ACTIVE", closes_at__isnull=False,
                          closes_at__lte=now).update(status="CLOSED", closed_at=now)


def audience_qs(survey):
    from app.employees.models import Employee
    qs = Employee.objects.filter(organization=survey.organization, is_active=True, employment_status="ACTIVE")
    ids = [int(x) for x in (survey.audience_ids or []) if str(x).isdigit()]
    if survey.audience_type == "DEPARTMENTS":
        qs = qs.filter(department_ref_id__in=ids)
    elif survey.audience_type == "BRANCHES":
        qs = qs.filter(branch_id__in=ids)
    return qs


def in_audience(survey, employee):
    return employee is not None and audience_qs(survey).filter(id=employee.id).exists()


def _parse_dt(value, field):
    if value in (None, ""):
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        try:
            d = datetime.fromisoformat(str(value)[:10]).date()
            dt = datetime.combine(d, time(23, 59))
        except ValueError:
            raise EngagementError("Validation failed.", {field: ["Use YYYY-MM-DD or an ISO date-time."]})
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt)
    return dt


def _clean_questions(kind, rows):
    if not isinstance(rows, list) or not rows:
        raise EngagementError("Validation failed.", {"questions": ["Add at least one question."]})
    if kind == "POLL" and len(rows) != 1:
        raise EngagementError("Validation failed.", {"questions": ["A poll has exactly one question."]})
    if len(rows) > 50:
        raise EngagementError("Validation failed.", {"questions": ["At most 50 questions."]})
    out, errors = [], {}
    for i, q in enumerate(rows):
        q = q if isinstance(q, dict) else {}
        text = str(q.get("text") or "").strip()
        qtype = str(q.get("qtype") or "").upper()
        opts = q.get("options") or []
        e = []
        if not 1 <= len(text) <= 500:
            e.append("text 1-500 characters.")
        if qtype not in QTYPES:
            e.append(f"qtype one of {', '.join(QTYPES)}.")
        if kind == "POLL" and qtype not in ("SINGLE", "MULTI", "YES_NO"):
            e.append("A poll question is SINGLE, MULTI or YES_NO.")
        if qtype in ("SINGLE", "MULTI"):
            opts = [str(o).strip() for o in opts if str(o).strip()] if isinstance(opts, list) else []
            if not 2 <= len(opts) <= 20 or len(set(opts)) != len(opts) or any(len(o) > 200 for o in opts):
                e.append("2-20 different options, up to 200 characters each.")
        elif qtype == "YES_NO":
            opts = ["Yes", "No"]
        else:
            opts = []
        if e:
            errors[f"questions[{i}]"] = e
        out.append({"text": text, "qtype": qtype, "options": opts,
                    "required": str(q.get("required", True)).lower() not in ("0", "false", "no")})
    if errors:
        raise EngagementError("Validation failed.", errors)
    return out


def save_survey(organization, data, user):
    """Create (no survey_id) or update. Questions can change only while DRAFT."""
    s = None
    if data.get("survey_id"):
        s = Survey.objects.filter(id=data.get("survey_id"), organization=organization).first()
        if s is None:
            raise EngagementError("Survey not found.", http_status=404)
        if s.status == "CLOSED":
            raise EngagementError("This survey is closed.")
    kind = (s.kind if s else str(data.get("kind") or "SURVEY").upper())
    if kind not in ("POLL", "SURVEY"):
        raise EngagementError("Validation failed.", {"kind": ["POLL or SURVEY."]})
    errors = {}
    if s is None or "title" in data:
        title = str(data.get("title") or "").strip()
        if not 1 <= len(title) <= 200:
            errors["title"] = ["1-200 characters."]
    closes_at = _parse_dt(data.get("closes_at"), "closes_at") if "closes_at" in data else (s.closes_at if s else None)
    if "closes_at" in data and closes_at and closes_at <= timezone.now():
        errors["closes_at"] = ["Must be in the future."]
    locked = s is not None and s.status != "DRAFT"
    if locked and ({"questions", "kind", "is_anonymous", "audience_type", "audience_ids"} & set(data)):
        errors["questions"] = ["Questions, audience and anonymity cannot change after publishing."]
    aud = str(data.get("audience_type") or (s.audience_type if s else "ALL")).upper()
    if aud not in ("ALL", "DEPARTMENTS", "BRANCHES"):
        errors["audience_type"] = ["ALL, DEPARTMENTS or BRANCHES."]
    ids = data.get("audience_ids", s.audience_ids if s else [])
    if aud != "ALL":
        if not isinstance(ids, list) or not ids or not all(str(x).isdigit() for x in ids):
            errors["audience_ids"] = ["List of department / branch ids."]
        else:
            from app.accounts.models import Branch
            from app.employees.models import Department
            model = Department if aud == "DEPARTMENTS" else Branch
            found = set(model.objects.filter(organization=organization, id__in=ids).values_list("id", flat=True))
            if found != {int(x) for x in ids}:
                errors["audience_ids"] = ["Unknown id for this company."]
    else:
        ids = []
    vis = str(data.get("results_visibility") or (s.results_visibility if s else "NEVER")).upper()
    if vis not in ("NEVER", "AFTER_SUBMIT", "AFTER_CLOSE"):
        errors["results_visibility"] = ["NEVER, AFTER_SUBMIT or AFTER_CLOSE."]
    questions = None
    if not locked and (s is None or "questions" in data):
        try:
            questions = _clean_questions(kind, data.get("questions"))
        except EngagementError as exc:
            errors.update(exc.errors or {})
    if errors:
        raise EngagementError("Validation failed.", errors)
    with transaction.atomic():
        if s is None:
            s = Survey(organization=organization, kind=kind, created_by=user)
        if "title" in data or not s.pk:
            s.title = str(data.get("title")).strip()
        if "description" in data:
            s.description = str(data.get("description") or "").strip()[:5000]
        if not locked:
            if "is_anonymous" in data or not s.pk:
                s.is_anonymous = str(data.get("is_anonymous", False)).lower() in ("1", "true", "yes")
            s.audience_type, s.audience_ids = aud, [int(x) for x in ids]
        s.results_visibility, s.closes_at = vis, closes_at
        s.save()
        if questions is not None:
            s.questions.all().delete()
            SurveyQuestion.objects.bulk_create([SurveyQuestion(survey=s, order=i, **q) for i, q in enumerate(questions)])
    return s


def publish(s):
    if s.status != "DRAFT":
        raise EngagementError("Only a draft can be published.")
    if not s.questions.exists():
        raise EngagementError("Add questions first.")
    if s.closes_at and s.closes_at <= timezone.now():
        raise EngagementError("Validation failed.", {"closes_at": ["Must be in the future."]})
    users = [e.user for e in audience_qs(s).filter(user__isnull=False, user__is_active=True).select_related("user")]
    if not users:
        raise EngagementError("Nobody is in the audience.")
    s.status, s.published_at = "ACTIVE", timezone.now()
    s.save(update_fields=["status", "published_at", "updated_at"])
    return users


def close(s):
    if s.status != "ACTIVE":
        raise EngagementError("Only an active survey can be closed.")
    s.status, s.closed_at = "CLOSED", timezone.now()
    s.save(update_fields=["status", "closed_at", "updated_at"])


def submit(s, employee, answers):
    if s.status != "ACTIVE" or (s.closes_at and s.closes_at <= timezone.now()):
        raise EngagementError("This survey is closed.")
    if not in_audience(s, employee):
        raise EngagementError("This survey is not for you.", http_status=403)
    if SurveyResponse.objects.filter(survey=s, employee=employee).exists():
        raise EngagementError("You have already answered.")
    given = {}
    for a in answers if isinstance(answers, list) else []:
        if isinstance(a, dict) and str(a.get("question_id") or "").isdigit():
            given[int(a["question_id"])] = a
    errors, rows = {}, []
    for q in s.questions.all():
        a = given.pop(q.id, None)
        key = f"question_{q.id}"
        if a is None or (q.qtype in ("SINGLE", "MULTI", "YES_NO") and not a.get("choices")) or \
                (q.qtype == "RATING" and a.get("rating") in (None, "")) or \
                (q.qtype == "TEXT" and not str(a.get("text") or "").strip()):
            if q.required:
                errors[key] = ["Required."]
            continue
        if q.qtype in ("SINGLE", "MULTI", "YES_NO"):
            ch = a.get("choices")
            ch = ch if isinstance(ch, list) else [ch]
            try:
                ch = sorted({int(x) for x in ch})
            except (TypeError, ValueError):
                errors[key] = ["choices: option indexes."]
                continue
            if any(not 0 <= x < len(q.options) for x in ch) or (q.qtype != "MULTI" and len(ch) != 1):
                errors[key] = ["Pick one option." if q.qtype != "MULTI" else "Pick valid options."]
                continue
            rows.append(SurveyAnswer(question=q, choices=ch))
        elif q.qtype == "RATING":
            try:
                r = int(a.get("rating"))
                if not 1 <= r <= 5:
                    raise ValueError
            except (TypeError, ValueError):
                errors[key] = ["rating 1-5."]
                continue
            rows.append(SurveyAnswer(question=q, rating=r))
        else:
            t = str(a.get("text") or "").strip()
            if len(t) > 2000:
                errors[key] = ["Up to 2000 characters."]
                continue
            rows.append(SurveyAnswer(question=q, text=t))
    if given:
        errors["answers"] = ["Unknown question id(s): " + ", ".join(str(k) for k in given)]
    if errors:
        raise EngagementError("Validation failed.", errors)
    try:
        with transaction.atomic():
            resp = SurveyResponse.objects.create(survey=s, employee=employee)
            for r in rows:
                r.response = resp
            SurveyAnswer.objects.bulk_create(rows)
    except IntegrityError:
        raise EngagementError("You have already answered.")
    return resp


def results(s, for_hr=True):
    """Aggregated answers. Text answers and per-person rows only for HR (never names when anonymous)."""
    responses = list(SurveyResponse.objects.filter(survey=s).select_related(
        "employee", "employee__department_ref").prefetch_related("answers"))
    audience = audience_qs(s).count() if s.status != "DRAFT" else 0
    by_q = {}
    for r in responses:
        for a in r.answers.all():
            by_q.setdefault(a.question_id, []).append((r, a))
    out = []
    for q in s.questions.all():
        got = by_q.get(q.id, [])
        row = {"question_id": q.id, "text": q.text, "qtype": q.qtype, "answered": len(got)}
        if q.qtype in ("SINGLE", "MULTI", "YES_NO"):
            c = Counter(x for _r, a in got for x in a.choices)
            row["options"] = [{"index": i, "option": o, "count": c.get(i, 0),
                               "percent": round(c.get(i, 0) * 100 / len(got), 1) if got else 0}
                              for i, o in enumerate(q.options)]
        elif q.qtype == "RATING":
            vals = [a.rating for _r, a in got if a.rating]
            c = Counter(vals)
            row["average"] = round(sum(vals) / len(vals), 2) if vals else None
            row["distribution"] = [{"rating": i, "count": c.get(i, 0)} for i in range(1, 6)]
        elif for_hr:
            row["texts"] = [({"text": a.text} if s.is_anonymous else
                             {"text": a.text, "employee": emp_brief(r.employee)}) for r, a in got]
        out.append(row)
    data = {"survey_id": s.id, "title": s.title, "kind": s.kind, "status": s.status, "is_anonymous": s.is_anonymous,
            "responses": len(responses), "audience": audience,
            "response_rate": round(len(responses) * 100 / audience, 1) if audience else None, "questions": out}
    if for_hr:
        dept = Counter(emp_brief(r.employee)["department"] or "No department" for r in responses)
        data["by_department"] = [{"department": d, "responses": n} for d, n in sorted(dept.items())
                                 if not s.is_anonymous or n >= ANON_MIN_GROUP]
        if not s.is_anonymous:
            data["respondents"] = [{"employee": emp_brief(r.employee), "submitted_at": r.submitted_at}
                                   for r in responses]
    return data


def results_xlsx_report(s, data):
    rows = []
    for q in data["questions"]:
        if "options" in q:
            for o in q["options"]:
                rows.append({"question": q["text"], "answer": o["option"], "count": o["count"], "percent": o["percent"]})
        elif "distribution" in q:
            rows.append({"question": q["text"], "answer": "Average", "count": q["answered"], "percent": q["average"]})
            for d in q["distribution"]:
                rows.append({"question": q["text"], "answer": f"{d['rating']} star", "count": d["count"],
                             "percent": None})
        else:
            for t in q.get("texts", []):
                rows.append({"question": q["text"], "answer": t["text"],
                             "count": None, "percent": None,
                             "employee": (t.get("employee") or {}).get("name")})
    cols = [("question", "Question", "text"), ("answer", "Answer", "text"), ("count", "Count", "number"),
            ("percent", "% / average", "number")]
    if not s.is_anonymous:
        cols.append(("employee", "Employee", "text"))
    return {"report": f"{s.kind.lower()}_results", "title": f"{s.title} - results",
            "filters": {"responses": data["responses"], "audience": data["audience"], "status": s.status},
            "columns": [{"key": k, "label": l, "type": t} for k, l, t in cols], "rows": rows}


# ---------------------------------------------------------------- recognition
def month_range(day=None):
    day = day or timezone.localdate()
    start = day.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1)
    tz = timezone.get_current_timezone()
    return datetime.combine(start, time.min, tzinfo=tz), datetime.combine(end, time.min, tzinfo=tz), start


def give(organization, giver, data):
    from app.employees.models import Employee
    st = get_settings(organization)
    if not st.recognition_enabled:
        raise EngagementError("Recognition is turned off for your company.")
    if giver is None:
        raise EngagementError("No active employee profile is linked to this user.", http_status=404)
    errors = {}
    to = Employee.objects.filter(id=data.get("to_employee_id") or 0, organization=organization, is_active=True,
                                 employment_status="ACTIVE").first()
    if to is None:
        errors["to_employee_id"] = ["Colleague not found."]
    elif to.id == giver.id:
        errors["to_employee_id"] = ["You cannot recognise yourself."]
    badge = str(data.get("badge") or "").upper()
    if badge not in BADGES:
        errors["badge"] = [f"One of {', '.join(BADGES)}."]
    msg = str(data.get("message") or "").strip()
    if not 3 <= len(msg) <= 500:
        errors["message"] = ["3-500 characters."]
    if errors:
        raise EngagementError("Validation failed.", errors)
    if st.recognition_monthly_limit:
        a, b, _s = month_range()
        used = Recognition.objects.filter(organization=organization, giver=giver, created_at__gte=a,
                                          created_at__lt=b).count()
        if used >= st.recognition_monthly_limit:
            raise EngagementError(f"You have used all {st.recognition_monthly_limit} recognitions for this month.")
    return Recognition.objects.create(organization=organization, giver=giver, receiver=to, badge=badge, message=msg,
                                      is_public=str(data.get("is_public", True)).lower() not in ("0", "false", "no"))


def recognition_rows(qs, me=None, hr=False):
    qs = qs.select_related("giver", "giver__department_ref", "receiver", "receiver__department_ref").annotate(
        like_count=Count("likes", distinct=True))
    items = list(qs)
    liked = set(RecognitionLike.objects.filter(recognition__in=items, employee=me).values_list(
        "recognition_id", flat=True)) if me else set()
    out = []
    for r in items:
        row = {"id": r.id, "giver": emp_brief(r.giver), "receiver": emp_brief(r.receiver), "badge": r.badge,
               "badge_label": BADGES.get(r.badge), "message": r.message, "is_public": r.is_public,
               "likes": r.like_count, "liked_by_me": r.id in liked, "created_at": r.created_at}
        if hr:
            row.update({"is_hidden": r.is_hidden, "hidden_reason": r.hidden_reason or None})
        out.append(row)
    return out


def leaderboard(organization, start, end, limit=10):
    base = Recognition.objects.filter(organization=organization, is_hidden=False, created_at__gte=start,
                                      created_at__lt=end)
    from app.employees.models import Employee

    def top(field):
        rows = list(base.values(field).annotate(n=Count("id")).order_by("-n", field)[:limit])
        emps = {e.id: e for e in Employee.objects.filter(id__in=[r[field] for r in rows]).select_related("department_ref")}
        return [{"employee": emp_brief(emps.get(r[field])), "count": r["n"]} for r in rows]

    badges = Counter(base.values_list("badge", flat=True))
    return {"top_received": top("receiver"), "top_given": top("giver"),
            "badges": [{"badge": b, "label": BADGES[b], "count": badges.get(b, 0)} for b in BADGES],
            "total": base.count()}
