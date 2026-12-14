"""
Performance management (batch 47): cycles, goals, reviews, suggested score.

Suggested score (0-5, advisory) = weighted average of the parts that have data for the cycle period:
  goals        weighted achievement % (manager's, else the employee's progress) of non-dropped goals  -> x 5 / 100
  tasks        average rating of the employee's rated tasks completed in the period (1-5)
  punctuality  share of worked days (PRESENT / HALF_DAY) without late minutes                       -> x 5
  worklog      share of worked days with a submitted / verified work-diary entry (only when the
               organization uses the work diary)                                                     -> x 5
Weights come from the cycle (default goals 50, tasks 20, punctuality 15, worklog 15); parts without data
are left out and the rest re-weighted. The final rating (1-5) is decided by people.
"""
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from .models import DEFAULT_WEIGHTS, Goal, PerformanceReview, PerformanceSettings, ReviewCycle

PARTS = ("goals", "tasks", "punctuality", "worklog")
FIVE = Decimal("5")


class PerfError(ValueError):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.errors = errors
        self.http_status = http_status


def q2(v):
    return Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_settings(organization):
    st, _ = PerformanceSettings.objects.get_or_create(organization=organization)
    return st


def clean_weights(raw):
    if not isinstance(raw, dict):
        raise PerfError("Validation failed.", {"weights": ["An object like {\"goals\": 50, \"tasks\": 20, ...}."]})
    out = {}
    for k in PARTS:
        v = raw.get(k, 0)
        try:
            v = int(v)
        except (TypeError, ValueError):
            raise PerfError("Validation failed.", {"weights": [f"{k}: a whole number 0-100."]})
        if not 0 <= v <= 100:
            raise PerfError("Validation failed.", {"weights": [f"{k}: 0-100."]})
        out[k] = v
    if set(raw) - set(PARTS):
        raise PerfError("Validation failed.", {"weights": ["Only " + ", ".join(PARTS) + "."]})
    if sum(out.values()) != 100:
        raise PerfError("Validation failed.", {"weights": [f"The parts must add up to 100 (now {sum(out.values())})."]})
    return out


def rating_value(v, field):
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise PerfError("Validation failed.", {field: ["A rating from 1 to 5."]})
    if not 1 <= v <= 5:
        raise PerfError("Validation failed.", {field: ["A rating from 1 to 5."]})
    return v


def percent_value(v, field):
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise PerfError("Validation failed.", {field: ["0 to 100."]})
    if not 0 <= v <= 100:
        raise PerfError("Validation failed.", {field: ["0 to 100."]})
    return v


# ---------------------------------------------------------------- score
def score_parts(review):
    from app.attendance.models import AttendanceRecord
    from app.projects.models import Task
    from app.worklog.models import WorkEntry
    cycle, emp = review.cycle, review.employee
    d1, d2 = cycle.period_start, cycle.period_end
    parts = {}

    goals = list(Goal.objects.filter(cycle=cycle, employee=emp).exclude(status="DROPPED"))
    if goals:
        total_w = sum(g.weight for g in goals)
        vals = [(g.weight if total_w else 1, g.achievement if g.achievement is not None else g.progress)
                for g in goals]
        w_sum = sum(w for w, _ in vals)
        pct = Decimal(sum(w * v for w, v in vals)) / Decimal(w_sum) if w_sum else Decimal(0)
        parts["goals"] = {"value": q2(pct * FIVE / 100), "detail": f"{len(goals)} goal(s), {q2(pct)}% achieved"}

    # completed_at is a DateTimeField: compare local dates in Python (no __date lookups).
    rated = [t for t in Task.objects.filter(assigned_to=emp, is_active=True, rating__isnull=False,
                                            completed_at__isnull=False)
             if d1 <= timezone.localtime(t.completed_at).date() <= d2]
    if rated:
        avg = Decimal(sum(t.rating for t in rated)) / Decimal(len(rated))
        on_time = sum(1 for t in rated if t.due_date and timezone.localtime(t.completed_at).date() <= t.due_date)
        parts["tasks"] = {"value": q2(avg), "detail": f"{len(rated)} rated task(s), {on_time} on time"}

    worked = list(AttendanceRecord.objects.filter(employee=emp, work_date__range=(d1, d2),
                                                  status__in=("PRESENT", "HALF_DAY"))
                  .values_list("work_date", "late_minutes"))
    if worked:
        on_time_days = sum(1 for _d, late in worked if not late)
        parts["punctuality"] = {"value": q2(Decimal(on_time_days) * FIVE / Decimal(len(worked))),
                                "detail": f"{on_time_days} of {len(worked)} worked day(s) on time"}
        if WorkEntry.objects.filter(organization=review.organization).exists():
            days = {d for d, _l in worked}
            logged = set(WorkEntry.objects.filter(employee=emp, work_date__in=days,
                                                  status__in=("SUBMITTED", "APPROVED"))
                         .values_list("work_date", flat=True))
            parts["worklog"] = {"value": q2(Decimal(len(logged)) * FIVE / Decimal(len(days))),
                                "detail": f"work diary on {len(logged)} of {len(days)} worked day(s)"}
    return parts


def suggested(review):
    weights = {**DEFAULT_WEIGHTS, **(review.cycle.weights or {})}
    parts = score_parts(review)
    used = {k: v for k, v in parts.items() if weights.get(k, 0) > 0}
    w_sum = sum(weights[k] for k in used)
    score = q2(sum(Decimal(weights[k]) * v["value"] for k, v in used.items()) / Decimal(w_sum)) if w_sum else None
    breakdown = {k: {"weight": weights.get(k, 0), "used": k in used,
                     "value": str(parts[k]["value"]) if k in parts else None,
                     "detail": parts[k]["detail"] if k in parts else "no data"} for k in PARTS}
    return score, breakdown


# ---------------------------------------------------------------- cycle
@transaction.atomic
def activate(cycle, user, employee_ids=None):
    from app.employees.models import Employee
    if cycle.status != "DRAFT":
        raise PerfError("Only a draft cycle can be started.")
    qs = Employee.objects.filter(organization=cycle.organization, is_active=True, employment_status="ACTIVE")
    if employee_ids:
        qs = qs.filter(id__in=employee_ids)
    emps = list(qs.select_related("user"))
    if not emps:
        raise PerfError("No active employees to review.")
    for e in emps:
        PerformanceReview.objects.get_or_create(cycle=cycle, employee=e,
                                                defaults={"organization": cycle.organization,
                                                          "manager_id": e.reports_to_id})
    cycle.status, cycle.activated_at = "ACTIVE", timezone.now()
    cycle.save(update_fields=["status", "activated_at", "updated_at"])
    return emps


def editable_goals(review):
    return review.cycle.status == "ACTIVE" and review.status != "FINAL"


@transaction.atomic
def submit_self(review, data):
    review = PerformanceReview.objects.select_for_update().select_related("cycle").get(pk=review.pk)
    if review.cycle.status != "ACTIVE":
        raise PerfError("This review cycle is not open.")
    if review.status != "PENDING_SELF":
        raise PerfError("Your self review is already submitted.")
    review.self_rating = rating_value(data.get("rating"), "rating")
    review.self_comments = str(data.get("comments") or "").strip()[:5000]
    _goal_updates(review, data.get("goals"), "progress")
    review.self_submitted_at = timezone.now()
    review.status = "PENDING_MANAGER"
    review.save()
    return review


@transaction.atomic
def submit_manager(review, data, user):
    review = PerformanceReview.objects.select_for_update().select_related("cycle", "employee").get(pk=review.pk)
    if review.cycle.status != "ACTIVE":
        raise PerfError("This review cycle is not open.")
    if review.status != "PENDING_MANAGER":
        raise PerfError("This review is not waiting for the manager.")
    review.manager_rating = rating_value(data.get("rating"), "rating")
    review.manager_comments = str(data.get("comments") or "").strip()[:5000]
    _goal_updates(review, data.get("goals"), "achievement")
    review.suggested_score, review.score_breakdown = suggested(review)
    review.manager_submitted_at, review.manager_by = timezone.now(), user
    review.status = "PENDING_HR"
    review.save()
    return review


@transaction.atomic
def finalize(review, data, user):
    review = PerformanceReview.objects.select_for_update().select_related("cycle").get(pk=review.pk)
    if review.cycle.status == "CLOSED":
        raise PerfError("This review cycle is closed.")
    if review.status != "PENDING_HR":
        raise PerfError("Only a review waiting for HR can be finalised.")
    rating = data.get("final_rating", review.manager_rating)
    review.final_rating = rating_value(rating, "final_rating")
    review.hr_comments = str(data.get("comments") or "").strip()[:5000]
    review.suggested_score, review.score_breakdown = suggested(review)
    review.finalized_at, review.finalized_by = timezone.now(), user
    review.status = "FINAL"
    review.save()
    return review


@transaction.atomic
def send_back(review, to, note=""):
    review = PerformanceReview.objects.select_for_update().select_related("cycle").get(pk=review.pk)
    if review.cycle.status != "ACTIVE" or review.status == "FINAL":
        raise PerfError("This review cannot be sent back.")
    if to == "SELF" and review.status in ("PENDING_MANAGER", "PENDING_HR"):
        review.status, review.self_submitted_at = "PENDING_SELF", None
    elif to == "MANAGER" and review.status == "PENDING_HR":
        review.status, review.manager_submitted_at = "PENDING_MANAGER", None
    else:
        raise PerfError("Validation failed.", {"to": ["SELF (from manager / HR step) or MANAGER (from HR step)."]})
    review.save()
    return review


def _goal_updates(review, rows, field):
    if rows in (None, ""):
        return
    if not isinstance(rows, list):
        raise PerfError("Validation failed.", {"goals": ["A list of {goal_id, " + field + "}."]})
    goals = {g.id: g for g in Goal.objects.filter(cycle=review.cycle, employee=review.employee)}
    for i, row in enumerate(rows):
        g = goals.get(int((row or {}).get("goal_id") or 0)) if str((row or {}).get("goal_id") or "").isdigit() else None
        if g is None:
            raise PerfError("Validation failed.", {f"goals[{i}]": ["Goal not found in this review."]})
        setattr(g, field, percent_value((row or {}).get(field), f"goals[{i}].{field}"))
        if field == "progress" and g.progress == 100 and g.status == "ACTIVE":
            g.status = "ACHIEVED"
        g.save()


# ---------------------------------------------------------------- rows
def _emp(e):
    return {"id": e.id, "employee_code": e.employee_code, "name": f"{e.first_name} {e.last_name or ''}".strip(),
            "department": e.department_ref.name if getattr(e, "department_ref_id", None) else (e.department or None)} \
        if e else None


def goal_row(g):
    return {"id": g.id, "cycle_id": g.cycle_id, "employee_id": g.employee_id, "title": g.title,
            "description": g.description, "target": g.target, "weight": g.weight, "progress": g.progress,
            "achievement": g.achievement, "status": g.status, "updated_at": g.updated_at}


def cycle_row(c, counts=None):
    row = {"id": c.id, "name": c.name, "period_start": c.period_start, "period_end": c.period_end,
           "self_review_due": c.self_review_due, "manager_review_due": c.manager_review_due,
           "weights": {**DEFAULT_WEIGHTS, **(c.weights or {})}, "status": c.status,
           "activated_at": c.activated_at, "closed_at": c.closed_at, "created_at": c.created_at}
    if counts is not None:
        row["counts"] = counts
    return row


def review_row(r, detail=False, show_score=True):
    row = {"id": r.id, "cycle": {"id": r.cycle_id, "name": r.cycle.name, "status": r.cycle.status},
           "employee": _emp(r.employee), "manager": _emp(r.manager), "status": r.status,
           "status_label": r.get_status_display(), "self_rating": r.self_rating, "manager_rating": r.manager_rating,
           "final_rating": r.final_rating, "finalized_at": r.finalized_at}
    if show_score:
        row["suggested_score"] = str(r.suggested_score) if r.suggested_score is not None else None
    if detail:
        row.update({
            "self_comments": r.self_comments, "self_submitted_at": r.self_submitted_at,
            "manager_comments": r.manager_comments, "manager_submitted_at": r.manager_submitted_at,
            "hr_comments": r.hr_comments,
            "goals": [goal_row(g) for g in Goal.objects.filter(cycle=r.cycle, employee=r.employee)],
        })
        if show_score:
            row["score_breakdown"] = r.score_breakdown or None
    return row


def report(cycle, reviews):
    reviews = list(reviews)
    by_status = {k: 0 for k, _l in PerformanceReview.STATUS_CHOICES}
    dist = {str(i): 0 for i in range(1, 6)}
    by_dept = {}
    scores = []
    for r in reviews:
        by_status[r.status] += 1
        if r.final_rating:
            dist[str(r.final_rating)] += 1
            dept = _emp(r.employee)["department"] or "No department"
            by_dept.setdefault(dept, []).append(r.final_rating)
        if r.suggested_score is not None:
            scores.append(r.suggested_score)
    return {
        "cycle": cycle_row(cycle), "employees": len(reviews), "by_status": by_status,
        "final_rating_distribution": dist,
        "average_final_rating": str(q2(sum(sum(v) for v in by_dept.values()) / max(1, sum(len(v) for v in by_dept.values()))))
        if by_dept else None,
        "average_suggested_score": str(q2(sum(scores) / len(scores))) if scores else None,
        "by_department": [{"department": k, "reviews": len(v), "average_final_rating": str(q2(Decimal(sum(v)) / len(v)))}
                          for k, v in sorted(by_dept.items())],
        "rows": [review_row(r) for r in reviews],
    }
