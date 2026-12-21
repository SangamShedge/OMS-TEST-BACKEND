"""
Engagement (batch 49). All POST, envelope {status, message, data, errors?}.

  #A  (engagement.manage)  settings/  surveys/list/  surveys/save/  surveys/publish/  surveys/close/
      surveys/delete/  surveys/results/  recognition/list/  recognition/hide/  recognition/report/
  #E  my/surveys/  surveys/detail/  surveys/submit/  recognition/badges/  recognition/give/  recognition/feed/
      recognition/like/  recognition/my/  recognition/leaderboard/
"""
from datetime import date

from django.db import transaction
from rest_framework import status

from app.audit.services import log_activity
from app.communications.notification_service import notify
from common.pagination import PaginationError, paginate
from common.permissions import OrgAPIView, RequiredPermsMixin, get_user_employee, has_perm
from common.services import get_user_organization

from . import services as svc
from .models import Recognition, RecognitionLike, Survey, SurveyResponse

MANAGE = ("engagement.manage",)


def _tell(users, event, title, body, ref_type, ref_id):
    users = [u for u in (users or []) if u]
    if users:
        transaction.on_commit(lambda: notify(users=users, event_code=event, title=title, body=body,
                                             reference_type=ref_type, reference_id=ref_id))


def survey_row(s, me=None, answered=None, hr=False):
    row = {"id": s.id, "kind": s.kind, "title": s.title, "description": s.description, "status": s.status,
           "is_anonymous": s.is_anonymous, "results_visibility": s.results_visibility, "closes_at": s.closes_at,
           "published_at": s.published_at, "closed_at": s.closed_at, "question_count": s.questions.count()}
    if hr:
        row.update({"audience_type": s.audience_type, "audience_ids": s.audience_ids,
                    "responses": SurveyResponse.objects.filter(survey=s).count(), "created_at": s.created_at})
    if answered is not None:
        row["answered"] = answered
        row["can_see_results"] = can_see_results(s, answered)
    return row


def can_see_results(s, answered):
    if s.results_visibility == "AFTER_SUBMIT":
        return bool(answered) or s.status == "CLOSED"
    if s.results_visibility == "AFTER_CLOSE":
        return s.status == "CLOSED"
    return False


def questions(s):
    return [{"id": q.id, "order": q.order, "text": q.text, "qtype": q.qtype, "options": q.options,
             "required": q.required} for q in s.questions.all()]


class EngBase(RequiredPermsMixin, OrgAPIView):
    def org(self, request):
        return get_user_organization(request)

    def me(self, request, organization):
        return get_user_employee(request.user, organization)

    def err(self, exc):
        return self.fail(str(exc), exc.errors, http_status=exc.http_status)

    def survey(self, request, organization, **extra):
        s = Survey.objects.filter(id=request.data.get("survey_id") or 0, organization=organization, **extra).first()
        return s, (None if s else self.fail("Survey not found.", http_status=status.HTTP_404_NOT_FOUND))

    def audit(self, request, action, obj, description):
        try:
            log_activity(request=request, action=action, module="ENGAGEMENT", object_type=type(obj).__name__,
                         object_id=obj.id, description=description)
        except Exception:
            pass


# ================================================================ HR (#A)
class SettingsAPIView(EngBase):
    """#A {} = get; {recognition_enabled?, recognition_monthly_limit?} = save."""
    required_perms = MANAGE

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        st = svc.get_settings(organization)
        changed = False
        if "recognition_enabled" in request.data:
            st.recognition_enabled = bool(self.parse_bool(request.data.get("recognition_enabled")))
            changed = True
        if "recognition_monthly_limit" in request.data:
            try:
                n = int(request.data.get("recognition_monthly_limit") or 0)
                if not 0 <= n <= 1000:
                    raise ValueError
            except (TypeError, ValueError):
                return self.fail("Validation failed.", {"recognition_monthly_limit": ["0 (no limit) to 1000."]})
            st.recognition_monthly_limit, changed = n, True
        if changed:
            st.updated_by = request.user
            st.save()
        return self.ok("Engagement settings saved." if changed else "Engagement settings fetched successfully.",
                       {"recognition_enabled": st.recognition_enabled,
                        "recognition_monthly_limit": st.recognition_monthly_limit,
                        "badges": [{"badge": k, "label": v} for k, v in svc.BADGES.items()],
                        "updated_at": st.updated_at})


class SurveyListAPIView(EngBase):
    """#A {kind?, status?, page?, page_size?}"""
    required_perms = MANAGE

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        svc.close_expired(organization)
        qs = Survey.objects.filter(organization=organization)
        for k in ("kind", "status"):
            if request.data.get(k):
                qs = qs.filter(**{k: str(request.data.get(k)).upper()})
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        body = self.ok("Surveys fetched successfully.", [survey_row(s, hr=True) for s in rows])
        if pagination:
            body.data["pagination"] = pagination
        return body


class SurveySaveAPIView(EngBase):
    """#A create (no survey_id) or update. {kind POLL|SURVEY, title, description, is_anonymous, audience_type,
    audience_ids, results_visibility, closes_at, questions [{text, qtype, options, required}]}"""
    required_perms = MANAGE

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        new = not request.data.get("survey_id")
        try:
            s = svc.save_survey(organization, request.data, request.user)
        except svc.EngagementError as exc:
            return self.err(exc)
        self.audit(request, "CREATE" if new else "UPDATE", s, f"{s.kind.title()} '{s.title}' saved.")
        data = survey_row(s, hr=True)
        data["questions"] = questions(s)
        return self.ok(f"{s.get_kind_display()} saved.", data, http_status=201 if new else 200)


class SurveyPublishAPIView(EngBase):
    """#A {survey_id} DRAFT -> ACTIVE; the audience is told."""
    required_perms = MANAGE

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        s, err = self.survey(request, organization)
        if err:
            return err
        try:
            users = svc.publish(s)
        except svc.EngagementError as exc:
            return self.err(exc)
        what = "poll" if s.kind == "POLL" else "survey"
        _tell(users, "SURVEY_PUBLISHED", f"New {what}: {s.title}",
              (f"Please answer by {s.closes_at:%d %b %Y}." if s.closes_at else "Please take a moment to answer.")
              + (" Your answers are anonymous." if s.is_anonymous else ""), "survey", s.id)
        self.audit(request, "UPDATE", s, f"{s.kind.title()} '{s.title}' published to {len(users)} people.")
        return self.ok(f"Published to {len(users)} people.", survey_row(s, hr=True))


class SurveyCloseAPIView(EngBase):
    """#A {survey_id} ACTIVE -> CLOSED."""
    required_perms = MANAGE

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        s, err = self.survey(request, organization)
        if err:
            return err
        try:
            svc.close(s)
        except svc.EngagementError as exc:
            return self.err(exc)
        self.audit(request, "UPDATE", s, f"{s.kind.title()} '{s.title}' closed.")
        return self.ok("Closed.", survey_row(s, hr=True))


class SurveyDeleteAPIView(EngBase):
    """#A {survey_id} drafts only."""
    required_perms = MANAGE

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        s, err = self.survey(request, organization)
        if err:
            return err
        if s.status != "DRAFT":
            return self.fail("Only a draft can be deleted; close it instead.")
        self.audit(request, "DELETE", s, f"{s.kind.title()} '{s.title}' deleted.")
        s.delete()
        return self.ok("Deleted.")


class SurveyResultsAPIView(EngBase):
    """#A {survey_id, format json|xlsx}"""
    required_perms = MANAGE

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        svc.close_expired(organization)
        s, err = self.survey(request, organization)
        if err:
            return err
        data = svc.results(s, for_hr=True)
        fmt = str(request.data.get("format") or "json").lower()
        if fmt == "xlsx":
            from common.exports import xlsx_response
            return xlsx_response(svc.results_xlsx_report(s, data), organization)
        if fmt != "json":
            return self.fail("format must be json or xlsx.")
        return self.ok("Results fetched successfully.", data)


class RecognitionListAPIView(EngBase):
    """#A every recognition incl. private / hidden. {employee_id?, badge?, hidden?, page?, page_size?}"""
    required_perms = MANAGE

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        qs = Recognition.objects.filter(organization=organization)
        d = request.data
        if d.get("employee_id"):
            qs = qs.filter(Q_either(d.get("employee_id")))
        if d.get("badge"):
            qs = qs.filter(badge=str(d.get("badge")).upper())
        if d.get("hidden") not in (None, ""):
            qs = qs.filter(is_hidden=bool(self.parse_bool(d.get("hidden"))))
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        if pagination is None:
            rows = rows[:200]
        body = self.ok("Recognitions fetched successfully.",
                       svc.recognition_rows(Recognition.objects.filter(id__in=[r.id for r in rows]), hr=True))
        if pagination:
            body.data["pagination"] = pagination
        return body


def Q_either(employee_id):
    from django.db.models import Q
    return Q(giver_id=employee_id) | Q(receiver_id=employee_id)


class RecognitionHideAPIView(EngBase):
    """#A {recognition_id, hidden true|false, reason?} moderation."""
    required_perms = MANAGE

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        r = Recognition.objects.filter(id=request.data.get("recognition_id") or 0, organization=organization).first()
        if r is None:
            return self.fail("Recognition not found.", http_status=status.HTTP_404_NOT_FOUND)
        hide = self.parse_bool(request.data.get("hidden"))
        hide = True if hide is None else hide
        r.is_hidden = hide
        r.hidden_reason = str(request.data.get("reason") or "").strip()[:255] if hide else ""
        r.hidden_by = request.user if hide else None
        r.save(update_fields=["is_hidden", "hidden_reason", "hidden_by"])
        self.audit(request, "UPDATE", r, f"Recognition {r.id} {'hidden' if hide else 'shown again'}.")
        return self.ok("Hidden from the feed." if hide else "Shown again.",
                       svc.recognition_rows(Recognition.objects.filter(id=r.id), hr=True)[0])


class RecognitionReportAPIView(EngBase):
    """#A {from_date?, to_date?} (default this month) leaderboard + badges + by department."""
    required_perms = MANAGE

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        try:
            start, end = _range(request.data)
        except ValueError:
            return self.fail("Validation failed.", {"from_date": ["YYYY-MM-DD, from <= to."]})
        data = svc.leaderboard(organization, start, end, limit=20)
        from collections import Counter
        dept = Counter()
        for r in Recognition.objects.filter(organization=organization, is_hidden=False, created_at__gte=start,
                                            created_at__lt=end).select_related("receiver__department_ref"):
            ref = r.receiver.department_ref
            dept[ref.name if ref else "No department"] += 1
        data["by_department"] = [{"department": k, "received": v} for k, v in dept.most_common()]
        data["from"], data["to"] = start, end
        return self.ok("Recognition report fetched successfully.", data)


def _range(d):
    from datetime import datetime, time, timedelta

    from django.utils import timezone
    tz = timezone.get_current_timezone()
    if d.get("from_date") or d.get("to_date"):
        f = date.fromisoformat(str(d.get("from_date") or d.get("to_date")))
        t = date.fromisoformat(str(d.get("to_date") or d.get("from_date")))
        if t < f:
            raise ValueError
        return datetime.combine(f, time.min, tzinfo=tz), datetime.combine(t + timedelta(days=1), time.min, tzinfo=tz)
    if d.get("month"):
        y, m = (int(x) for x in str(d.get("month")).split("-")[:2])
        a, b, _s = svc.month_range(date(y, m, 1))
        return a, b
    a, b, _s = svc.month_range()
    return a, b


# ================================================================ employees (#E)
class MySurveysAPIView(EngBase):
    """#E active surveys / polls for me (+ closed ones I can see results of). {status? ACTIVE|CLOSED}"""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        me = self.me(request, organization)
        if me is None:
            return self.fail("No active employee profile is linked to this user.", http_status=status.HTTP_404_NOT_FOUND)
        svc.close_expired(organization)
        want = str(request.data.get("status") or "ACTIVE").upper()
        qs = Survey.objects.filter(organization=organization, status=want if want in ("ACTIVE", "CLOSED") else "ACTIVE")
        done = set(SurveyResponse.objects.filter(employee=me, survey__organization=organization)
                   .values_list("survey_id", flat=True))
        rows = [survey_row(s, me, s.id in done) for s in qs[:200] if svc.in_audience(s, me) or s.id in done]
        return self.ok("Surveys fetched successfully.", rows)


class SurveyDetailAPIView(EngBase):
    """#E {survey_id} questions (+ my answers; results when allowed)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        me = self.me(request, organization)
        svc.close_expired(organization)
        s, err = self.survey(request, organization, status__in=("ACTIVE", "CLOSED"))
        if err:
            return err
        resp = SurveyResponse.objects.filter(survey=s, employee=me).prefetch_related("answers").first() if me else None
        if resp is None and not svc.in_audience(s, me) and not has_perm(request, organization, "engagement.manage"):
            return self.fail("This survey is not for you.", http_status=status.HTTP_403_FORBIDDEN)
        data = survey_row(s, me, resp is not None)
        data["questions"] = questions(s)
        data["can_answer"] = resp is None and s.status == "ACTIVE" and svc.in_audience(s, me)
        if resp is not None:
            data["my_answers"] = [{"question_id": a.question_id, "choices": a.choices, "rating": a.rating,
                                   "text": a.text or None} for a in resp.answers.all()]
            data["submitted_at"] = resp.submitted_at
        if data["can_see_results"]:
            data["results"] = svc.results(s, for_hr=False)
        return self.ok("Survey fetched successfully.", data)


class SurveySubmitAPIView(EngBase):
    """#E {survey_id, answers: [{question_id, choices: [i] | rating: 1-5 | text}]}"""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        me = self.me(request, organization)
        if me is None:
            return self.fail("No active employee profile is linked to this user.", http_status=status.HTTP_404_NOT_FOUND)
        svc.close_expired(organization)
        s, err = self.survey(request, organization)
        if err:
            return err
        try:
            svc.submit(s, me, request.data.get("answers"))
        except svc.EngagementError as exc:
            return self.err(exc)
        data = survey_row(s, me, True)
        if data["can_see_results"]:
            data["results"] = svc.results(s, for_hr=False)
        return self.ok("Thank you, your answers were saved.", data, http_status=201)


class BadgesAPIView(EngBase):
    """#E badges + whether recognition is on + how many I can still give this month."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        st = svc.get_settings(organization)
        me = self.me(request, organization)
        left = None
        if st.recognition_monthly_limit and me:
            a, b, _s = svc.month_range()
            used = Recognition.objects.filter(organization=organization, giver=me, created_at__gte=a,
                                              created_at__lt=b).count()
            left = max(st.recognition_monthly_limit - used, 0)
        return self.ok("Badges fetched successfully.", {
            "enabled": st.recognition_enabled, "monthly_limit": st.recognition_monthly_limit or None,
            "left_this_month": left, "badges": [{"badge": k, "label": v} for k, v in svc.BADGES.items()]})


class GiveAPIView(EngBase):
    """#E {to_employee_id, badge, message, is_public (default true)}"""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        me = self.me(request, organization)
        try:
            r = svc.give(organization, me, request.data)
        except svc.EngagementError as exc:
            return self.err(exc)
        if r.receiver.user_id:
            _tell([r.receiver.user], "RECOGNITION_RECEIVED", f"{svc.ename(me)} recognised you",
                  f"{svc.BADGES[r.badge]}: {r.message}", "recognition", r.id)
        return self.ok("Recognition sent.", svc.recognition_rows(Recognition.objects.filter(id=r.id), me)[0],
                       http_status=201)


class FeedAPIView(EngBase):
    """#E public recognitions (newest first). {page?, page_size?} (no page: latest 50)"""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        me = self.me(request, organization)
        qs = Recognition.objects.filter(organization=organization, is_public=True, is_hidden=False)
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        if pagination is None:
            rows = rows[:50]
        ids = [r.id for r in rows]
        data = sorted(svc.recognition_rows(Recognition.objects.filter(id__in=ids), me),
                      key=lambda x: ids.index(x["id"]))
        body = self.ok("Recognition feed fetched successfully.", data)
        if pagination:
            body.data["pagination"] = pagination
        return body


class LikeAPIView(EngBase):
    """#E {recognition_id} like / unlike (toggle)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        me = self.me(request, organization)
        if me is None:
            return self.fail("No active employee profile is linked to this user.", http_status=status.HTTP_404_NOT_FOUND)
        r = Recognition.objects.filter(id=request.data.get("recognition_id") or 0, organization=organization,
                                       is_hidden=False).first()
        if r is None or not (r.is_public or me.id in (r.giver_id, r.receiver_id)):
            return self.fail("Recognition not found.", http_status=status.HTTP_404_NOT_FOUND)
        like = RecognitionLike.objects.filter(recognition=r, employee=me).first()
        if like:
            like.delete()
        else:
            RecognitionLike.objects.get_or_create(recognition=r, employee=me)
        row = svc.recognition_rows(Recognition.objects.filter(id=r.id), me)[0]
        return self.ok("Liked." if row["liked_by_me"] else "Like removed.", row)


class MyRecognitionAPIView(EngBase):
    """#E what I received and gave (private ones too), counts by badge."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        me = self.me(request, organization)
        if me is None:
            return self.fail("No active employee profile is linked to this user.", http_status=status.HTTP_404_NOT_FOUND)
        got = Recognition.objects.filter(organization=organization, receiver=me, is_hidden=False)
        gave = Recognition.objects.filter(organization=organization, giver=me, is_hidden=False)
        from collections import Counter
        c = Counter(got.values_list("badge", flat=True))
        return self.ok("Your recognitions fetched successfully.", {
            "received": svc.recognition_rows(got[:100], me), "given": svc.recognition_rows(gave[:100], me),
            "received_count": got.count(), "given_count": gave.count(),
            "badges": [{"badge": b, "label": l, "count": c.get(b, 0)} for b, l in svc.BADGES.items() if c.get(b)]})


class LeaderboardAPIView(EngBase):
    """#E {month? YYYY-MM} top people recognised / recognising (default this month)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        try:
            start, end = _range({"month": request.data.get("month")} if request.data.get("month") else {})
        except (ValueError, TypeError):
            return self.fail("Validation failed.", {"month": ["YYYY-MM."]})
        data = svc.leaderboard(organization, start, end)
        data["from"], data["to"] = start, end
        return self.ok("Leaderboard fetched successfully.", data)


# =========================================================
# BATCH 53: ADMIN SURVEY DETAIL (any status, incl. drafts, to edit or review)
# =========================================================
class SurveyAdminDetailAPIView(EngBase):
    """#A {survey_id} perm engagement.manage: the survey with questions, audience names, audience size,
    responses and response rate. Results stay on surveys/results/."""
    required_perms = MANAGE

    def post(self, request):
        from app.accounts.models import Branch
        from app.employees.models import Department
        organization, err = self.org(request)
        if err:
            return err
        svc.close_expired(organization)
        s, err = self.survey(request, organization)
        if err:
            return err
        data = survey_row(s, hr=True)
        data["questions"] = questions(s)
        ids = [int(x) for x in (s.audience_ids or []) if str(x).isdigit()]
        model = {"DEPARTMENTS": Department, "BRANCHES": Branch}.get(s.audience_type)
        data["audience"] = ([{"id": o.id, "name": o.name}
                             for o in model.objects.filter(organization=organization, id__in=ids)] if model else [])
        size = svc.audience_qs(s).count()
        data["audience_size"] = size
        data["response_rate"] = round(data["responses"] * 100 / size, 1) if size else None
        data["can_edit"] = s.status == "DRAFT"
        data["updated_at"] = getattr(s, "updated_at", None)
        return self.ok("Survey fetched successfully.", data)
