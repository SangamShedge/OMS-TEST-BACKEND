"""
Performance (batch 47). All POST, envelope {status, message, data, errors?}.

  #A  settings/  cycles/list|save|activate|close  reviews/list  reviews/finalize  reviews/send-back  report/
  #E  my/reviews/  reviews/detail/  goals/save|delete  reviews/self/
  #E #RM #A  reviews/team/  reviews/manager/   (the employee's manager, performance.review_team in team scope,
             or performance.manage)
Codes: performance.manage (HR), performance.view_all (reports), performance.review_team (managers).
The suggested score is shown to managers / HR only, never in the employee's own view.
"""
from datetime import date

from django.db import transaction
from django.utils import timezone
from rest_framework import status

from app.audit.services import log_activity
from app.communications.notification_service import notify
from common.pagination import PaginationError, paginate
from common.permissions import OrgAPIView, RequiredPermsMixin, get_user_employee, has_any_perm, has_perm, resolve_scope
from common.services import get_user_organization

from . import services as svc
from .models import Goal, PerformanceReview, ReviewCycle

VIEW_CODES = ("performance.manage", "performance.view_all", "performance.review_team")


def _tell(users, event, title, body, ref_id):
    users = [u for u in (users or []) if u]
    if users:
        transaction.on_commit(lambda: notify(users=users, event_code=event, title=title, body=body,
                                             reference_type="performance_review", reference_id=ref_id))


def _hr_users(organization, exclude=None):
    from app.approvals.engine import _users_with_code
    return [u for u in _users_with_code(organization, "performance.manage") if u.id != exclude]


class PerfBase(RequiredPermsMixin, OrgAPIView):
    def org(self, request):
        return get_user_organization(request)

    def err(self, exc):
        return self.fail(str(exc), exc.errors, http_status=exc.http_status)

    def me(self, request, organization):
        return get_user_employee(request.user, organization)

    def manage(self, request, organization):
        return has_perm(request, organization, "performance.manage")

    def team_scope(self, request, organization):
        if not has_perm(request, organization, "performance.review_team"):
            return None
        scope, err = resolve_scope(request, organization, "team", self_code=None, team_code="employee.view_team",
                                   all_code="employee.view_all")
        return scope if err is None else None

    def can_view(self, request, organization, r, me):
        if self.manage(request, organization) or has_perm(request, organization, "performance.view_all"):
            return True
        if me is not None and (me.id == r.employee_id or me.id == r.manager_id):
            return True
        scope = self.team_scope(request, organization)
        return bool(scope and scope.allows(r.employee_id))

    def can_manager(self, request, organization, r, me):
        if me is not None and me.id == r.employee_id:
            return False
        if me is not None and me.id == r.manager_id:
            return True
        if self.manage(request, organization):
            return True
        scope = self.team_scope(request, organization)
        return bool(scope and scope.allows(r.employee_id))

    def get_review(self, request, organization):
        r = PerformanceReview.objects.filter(id=request.data.get("review_id") or 0, organization=organization) \
            .select_related("cycle", "employee", "employee__user", "employee__department_ref", "manager",
                            "manager__user").first()
        if r is None:
            return None, self.fail("Review not found.", http_status=status.HTTP_404_NOT_FOUND)
        return r, None

    def audit(self, request, object_type, object_id, description):
        try:
            log_activity(request=request, action="UPDATE", module="PERFORMANCE", object_type=object_type,
                         object_id=object_id, description=description)
        except Exception:
            pass


def _date(v, field, errors, required=False):
    if v in (None, ""):
        if required:
            errors[field] = ["Required (YYYY-MM-DD)."]
        return None
    try:
        return date.fromisoformat(str(v))
    except ValueError:
        errors[field] = ["Use YYYY-MM-DD."]
        return None


# ---------------------------------------------------------------- settings / cycles
class SettingsAPIView(PerfBase):
    """#A get {} / set {task_rating_enabled?, default_weights?} (set: performance.manage)."""
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        st = svc.get_settings(organization)
        keys = {"task_rating_enabled", "default_weights"} & set(request.data.keys())
        if keys:
            if not self.manage(request, organization):
                return self.fail("You do not have permission to change performance settings.", http_status=403)
            if "task_rating_enabled" in keys:
                if not isinstance(request.data.get("task_rating_enabled"), bool):
                    return self.fail("Validation failed.", {"task_rating_enabled": ["true or false."]})
                st.task_rating_enabled = request.data.get("task_rating_enabled")
            if "default_weights" in keys:
                try:
                    st.default_weights = svc.clean_weights(request.data.get("default_weights"))
                except svc.PerfError as exc:
                    return self.err(exc)
            st.updated_by = request.user
            st.save()
        return self.ok("Performance settings.", {"task_rating_enabled": st.task_rating_enabled,
                                                 "default_weights": st.default_weights})


class CycleListAPIView(PerfBase):
    """#A cycles with review counts by status."""
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        rows = []
        for c in ReviewCycle.objects.filter(organization=organization):
            counts = {k: 0 for k, _l in PerformanceReview.STATUS_CHOICES}
            for s in c.reviews.values_list("status", flat=True):
                counts[s] += 1
            rows.append(svc.cycle_row(c, counts))
        return self.ok("Review cycles fetched successfully.", rows)


class CycleSaveAPIView(PerfBase):
    """#A {cycle_id? (update, DRAFT only; dates of an ACTIVE cycle's due dates may change), name, period_start,
    period_end, self_review_due?, manager_review_due?, weights?} perm performance.manage."""
    required_perms = ("performance.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        d, errors = request.data, {}
        c = None
        if d.get("cycle_id"):
            c = ReviewCycle.objects.filter(id=d.get("cycle_id"), organization=organization).first()
            if c is None:
                return self.fail("Cycle not found.", http_status=404)
            if c.status == "CLOSED":
                return self.fail("A closed cycle cannot be changed.")
        created = c is None
        c = c or ReviewCycle(organization=organization, created_by=request.user,
                             weights=svc.get_settings(organization).default_weights)
        if c.status == "ACTIVE" and ({"period_start", "period_end", "weights"} & set(d.keys())):
            return self.fail("Only the name and due dates of a started cycle can change.")
        if "name" in d or created:
            name = " ".join(str(d.get("name") or "").split())
            if not name or len(name) > 120:
                errors["name"] = ["1 to 120 characters."]
            c.name = name
        for f in ("period_start", "period_end"):
            if f in d or created:
                setattr(c, f, _date(d.get(f), f, errors, required=True))
        for f in ("self_review_due", "manager_review_due"):
            if f in d:
                setattr(c, f, _date(d.get(f), f, errors))
        if "weights" in d:
            try:
                c.weights = svc.clean_weights(d.get("weights"))
            except svc.PerfError as exc:
                errors.update(exc.errors)
        if not errors and c.period_start and c.period_end and c.period_end < c.period_start:
            errors["period_end"] = ["Cannot be before period_start."]
        if errors:
            return self.fail("Validation failed.", errors)
        c.save()
        self.audit(request, "ReviewCycle", c.id, f"Review cycle '{c.name}' {'created' if created else 'updated'}.")
        return self.ok("Cycle saved.", svc.cycle_row(c), http_status=status.HTTP_201_CREATED if created else 200)


class CycleActivateAPIView(PerfBase):
    """#A {cycle_id, employee_ids? (default all active)} perm performance.manage: creates one review each."""
    required_perms = ("performance.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        c = ReviewCycle.objects.filter(id=request.data.get("cycle_id") or 0, organization=organization).first()
        if c is None:
            return self.fail("Cycle not found.", http_status=404)
        ids = request.data.get("employee_ids") or None
        if ids is not None and not (isinstance(ids, list) and all(str(i).isdigit() for i in ids)):
            return self.fail("Validation failed.", {"employee_ids": ["A list of employee ids."]})
        try:
            with transaction.atomic():
                emps = svc.activate(c, request.user, [int(i) for i in ids] if ids else None)
                users = [e.user for e in emps if e.user_id]
                if users:
                    transaction.on_commit(lambda: notify(
                        users=users, event_code="PERFORMANCE_CYCLE_STARTED", title=f"{c.name} has started",
                        body="Add your goals and send your self review"
                             + (f" by {c.self_review_due:%d %b %Y}." if c.self_review_due else "."),
                        reference_type="review_cycle", reference_id=c.id))
        except svc.PerfError as exc:
            return self.err(exc)
        self.audit(request, "ReviewCycle", c.id, f"Review cycle '{c.name}' started for {len(emps)} employee(s).")
        return self.ok(f"Cycle started for {len(emps)} employee(s).", svc.cycle_row(c))


class CycleCloseAPIView(PerfBase):
    """#A {cycle_id} perm performance.manage. Unfinished reviews stay as they are (reported)."""
    required_perms = ("performance.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        c = ReviewCycle.objects.filter(id=request.data.get("cycle_id") or 0, organization=organization).first()
        if c is None:
            return self.fail("Cycle not found.", http_status=404)
        if c.status != "ACTIVE":
            return self.fail("Only a running cycle can be closed.")
        c.status, c.closed_at = "CLOSED", timezone.now()
        c.save(update_fields=["status", "closed_at", "updated_at"])
        open_count = c.reviews.exclude(status="FINAL").count()
        self.audit(request, "ReviewCycle", c.id, f"Review cycle '{c.name}' closed ({open_count} not final).")
        return self.ok("Cycle closed." + (f" {open_count} review(s) were not final." if open_count else ""),
                       svc.cycle_row(c))


# ---------------------------------------------------------------- reviews
class ReviewListAPIView(PerfBase):
    """#A {cycle_id?, status?, employee_id?, page?}: all (manage / view_all) or my team (review_team)."""
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        qs = PerformanceReview.objects.filter(organization=organization).select_related(
            "cycle", "employee", "employee__department_ref", "manager")
        if not (self.manage(request, organization) or has_perm(request, organization, "performance.view_all")):
            scope = self.team_scope(request, organization)
            if scope is None:
                return self.fail("You can only see your team's reviews.", http_status=403)
            qs = scope.filter(qs, "employee_id")
        for f in ("cycle_id", "status", "employee_id"):
            if request.data.get(f):
                qs = qs.filter(**{f: request.data.get(f)})
        try:
            rows, pagination = paginate(request, qs)
        except PaginationError as exc:
            return self.fail(str(exc))
        resp = self.ok("Reviews fetched successfully.", [svc.review_row(r) for r in rows])
        if pagination:
            resp.data["pagination"] = pagination
        return resp


class ReviewDetailAPIView(PerfBase):
    """#E #RM #A {review_id}. The employee sees no suggested score."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        r, err = self.get_review(request, organization)
        if err:
            return err
        me = self.me(request, organization)
        if not self.can_view(request, organization, r, me):
            return self.fail("Review not found.", http_status=404)
        own = me is not None and me.id == r.employee_id
        row = svc.review_row(r, detail=True, show_score=not own)
        row["can"] = {"self_review": own and r.status == "PENDING_SELF" and r.cycle.status == "ACTIVE",
                      "manager_review": r.status == "PENDING_MANAGER" and r.cycle.status == "ACTIVE"
                      and self.can_manager(request, organization, r, me),
                      "finalize": r.status == "PENDING_HR" and r.cycle.status != "CLOSED" and not own
                      and self.manage(request, organization),
                      "edit_goals": svc.editable_goals(r) and (
                          (own and r.status == "PENDING_SELF") or self.can_manager(request, organization, r, me))}
        return self.ok("Review fetched successfully.", row)


class MyReviewsAPIView(PerfBase):
    """#E my reviews (newest cycle first)."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        me = self.me(request, organization)
        if me is None:
            return self.fail("No active employee profile is linked to this user.", http_status=404)
        qs = PerformanceReview.objects.filter(organization=organization, employee=me).select_related(
            "cycle", "employee", "manager").order_by("-cycle__period_start")
        return self.ok("Your reviews fetched successfully.", [svc.review_row(r, show_score=False) for r in qs])


class GoalSaveAPIView(PerfBase):
    """#E #RM #A {goal_id? | review_id (new), title, description?, target?, weight (0-100), progress?, status?}.
    The employee while the self review is open; the manager / HR until the review is final."""

    @transaction.atomic
    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        d, me = request.data, self.me(request, organization)
        g = None
        if d.get("goal_id"):
            g = Goal.objects.filter(id=d.get("goal_id"), organization=organization).first()
            if g is None:
                return self.fail("Goal not found.", http_status=404)
            r = PerformanceReview.objects.select_related("cycle").get(cycle=g.cycle, employee=g.employee)
        else:
            r, err = self.get_review(request, organization)
            if err:
                return err
        own = me is not None and me.id == r.employee_id
        if not svc.editable_goals(r):
            return self.fail("Goals of this review can no longer change.")
        if not ((own and r.status == "PENDING_SELF") or self.can_manager(request, organization, r, me)):
            return self.fail("You cannot change these goals.", http_status=403)
        created = g is None
        g = g or Goal(organization=organization, cycle=r.cycle, employee=r.employee, created_by=request.user)
        errors = {}
        if "title" in d or created:
            title = " ".join(str(d.get("title") or "").split())
            if not title or len(title) > 200:
                errors["title"] = ["1 to 200 characters."]
            g.title = title
        for f, n in (("description", 5000), ("target", 255)):
            if f in d:
                setattr(g, f, str(d.get(f) or "").strip()[:n])
        for f in ("weight", "progress"):
            if f in d:
                try:
                    setattr(g, f, svc.percent_value(d.get(f), f))
                except svc.PerfError as exc:
                    errors.update(exc.errors)
        if "achievement" in d:
            if own:
                errors["achievement"] = ["Achievement is set by your manager."]
            else:
                try:
                    g.achievement = svc.percent_value(d.get("achievement"), "achievement")
                except svc.PerfError as exc:
                    errors.update(exc.errors)
        if "status" in d:
            if d.get("status") not in ("ACTIVE", "ACHIEVED", "DROPPED"):
                errors["status"] = ["ACTIVE, ACHIEVED or DROPPED."]
            else:
                g.status = d.get("status")
        if errors:
            return self.fail("Validation failed.", errors)
        g.save()
        total = sum(Goal.objects.filter(cycle=r.cycle, employee=r.employee).exclude(status="DROPPED")
                    .values_list("weight", flat=True))
        return self.ok("Goal saved." + ("" if total == 100 else f" Goal weights now add up to {total}% (aim for 100)."),
                       {**svc.goal_row(g), "total_weight": total},
                       http_status=status.HTTP_201_CREATED if created else 200)


class GoalDeleteAPIView(PerfBase):
    """#E #RM #A {goal_id} same rules as goals/save."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        g = Goal.objects.filter(id=request.data.get("goal_id") or 0, organization=organization).first()
        if g is None:
            return self.fail("Goal not found.", http_status=404)
        r = PerformanceReview.objects.select_related("cycle").get(cycle=g.cycle, employee=g.employee)
        me = self.me(request, organization)
        own = me is not None and me.id == r.employee_id
        if not svc.editable_goals(r) or not ((own and r.status == "PENDING_SELF")
                                             or self.can_manager(request, organization, r, me)):
            return self.fail("You cannot delete this goal.", http_status=403)
        g.delete()
        return self.ok("Goal deleted.")


class SelfReviewAPIView(PerfBase):
    """#E {review_id, rating 1-5, comments, goals? [{goal_id, progress 0-100}]}."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        r, err = self.get_review(request, organization)
        if err:
            return err
        me = self.me(request, organization)
        if me is None or me.id != r.employee_id:
            return self.fail("This is not your review.", http_status=403)
        try:
            r = svc.submit_self(r, request.data)
        except svc.PerfError as exc:
            return self.err(exc)
        r = PerformanceReview.objects.select_related("cycle", "employee", "manager", "manager__user").get(pk=r.pk)
        users = [r.manager.user] if r.manager and r.manager.user_id else _hr_users(organization, request.user.id)
        _tell(users, "SELF_REVIEW_SUBMITTED", "Self review submitted",
              f"{me.first_name} {me.last_name or ''} sent the self review for {r.cycle.name}. Please review.", r.id)
        return self.ok("Self review submitted.", svc.review_row(r, detail=True, show_score=False))


class TeamReviewsAPIView(PerfBase):
    """#E #RM #A reviews waiting for my manager review {cycle_id?}."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        me = self.me(request, organization)
        qs = PerformanceReview.objects.filter(organization=organization, status="PENDING_MANAGER",
                                              cycle__status="ACTIVE").select_related("cycle", "employee", "manager")
        if request.data.get("cycle_id"):
            qs = qs.filter(cycle_id=request.data.get("cycle_id"))
        rows = [svc.review_row(r) for r in qs if self.can_manager(request, organization, r, me)]
        return self.ok("Reviews waiting for you.", rows)


class ManagerReviewAPIView(PerfBase):
    """#E #RM #A {review_id, rating 1-5, comments, goals? [{goal_id, achievement 0-100}]} -> suggested score,
    waiting for HR."""

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        r, err = self.get_review(request, organization)
        if err:
            return err
        me = self.me(request, organization)
        if not self.can_manager(request, organization, r, me):
            return self.fail("You cannot review this employee.", http_status=403)
        try:
            r = svc.submit_manager(r, request.data, request.user)
        except svc.PerfError as exc:
            return self.err(exc)
        r = PerformanceReview.objects.select_related("cycle", "employee", "manager").get(pk=r.pk)
        self.audit(request, "PerformanceReview", r.id, f"Manager review for {r.employee.employee_code}.")
        _tell(_hr_users(organization, request.user.id), "MANAGER_REVIEW_SUBMITTED", "Review ready for HR",
              f"{r.employee.first_name} {r.employee.last_name or ''}: manager rating {r.manager_rating}/5, "
              f"suggested {r.suggested_score}.", r.id)
        return self.ok("Manager review submitted; waiting for HR.", svc.review_row(r, detail=True))


class FinalizeAPIView(PerfBase):
    """#A {review_id, final_rating? (default manager rating), comments?} perm performance.manage; not own."""
    required_perms = ("performance.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        r, err = self.get_review(request, organization)
        if err:
            return err
        me = self.me(request, organization)
        if me is not None and me.id == r.employee_id:
            return self.fail("You cannot finalise your own review.", http_status=403)
        try:
            r = svc.finalize(r, request.data, request.user)
        except svc.PerfError as exc:
            return self.err(exc)
        r = PerformanceReview.objects.select_related("cycle", "employee", "employee__user", "manager").get(pk=r.pk)
        self.audit(request, "PerformanceReview", r.id, f"Review of {r.employee.employee_code} final: {r.final_rating}/5.")
        if r.employee.user_id:
            _tell([r.employee.user], "REVIEW_FINALIZED", f"{r.cycle.name}: your review is final",
                  f"Final rating {r.final_rating}/5. Open the review for comments.", r.id)
        return self.ok("Review finalised.", svc.review_row(r, detail=True))


class SendBackAPIView(PerfBase):
    """#A {review_id, to SELF|MANAGER, note?} perm performance.manage."""
    required_perms = ("performance.manage",)

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        r, err = self.get_review(request, organization)
        if err:
            return err
        to = str(request.data.get("to") or "").upper()
        try:
            r = svc.send_back(r, to, request.data.get("note"))
        except svc.PerfError as exc:
            return self.err(exc)
        r = PerformanceReview.objects.select_related("cycle", "employee", "employee__user", "manager",
                                                     "manager__user").get(pk=r.pk)
        who = r.employee.user if to == "SELF" else (r.manager.user if r.manager and r.manager.user_id else None)
        _tell([who], "REVIEW_SENT_BACK", "Review sent back",
              f"{r.cycle.name}: please look at the review again. {request.data.get('note') or ''}".strip(), r.id)
        return self.ok("Review sent back.", svc.review_row(r, detail=True))


class ReportAPIView(PerfBase):
    """#A {cycle_id}: status counts, rating distribution, averages by department, rows. All (manage / view_all)
    or my team (review_team)."""
    required_perms = VIEW_CODES

    def post(self, request):
        organization, err = self.org(request)
        if err:
            return err
        c = ReviewCycle.objects.filter(id=request.data.get("cycle_id") or 0, organization=organization).first()
        if c is None:
            return self.fail("Cycle not found.", http_status=404)
        qs = c.reviews.select_related("cycle", "employee", "employee__department_ref", "manager")
        if not (self.manage(request, organization) or has_perm(request, organization, "performance.view_all")):
            scope = self.team_scope(request, organization)
            if scope is None:
                return self.fail("You can only see your team.", http_status=403)
            qs = scope.filter(qs, "employee_id")
        return self.ok("Performance report.", svc.report(c, qs))
