"""
Batch 47 checks: performance — settings, task ratings, review cycles, goals, self review, manager review
(department manager role, reporting manager without a role, HR), suggested score (goals, tasks,
punctuality, work diary), finalise, send back, report, close. Everything is rolled back.
Codes are kept short (MySQL column limits).

    python manage.py shell -c "exec(open('scripts/test_batch47.py').read())"
"""
import sys
import traceback
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest import mock
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

D = Decimal
RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None):
    r = c.post("/" + url, data or {}, format="json")
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from app.attendance.models import AttendanceRecord
    from app.clients.models import Client
    from app.communications.models import Notification
    from app.performance.models import PerformanceReview
    from app.projects.models import Project, ProjectTeamAllocation, Task
    from app.worklog.models import WorkEntry

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b47_{name}_{tag}", email=f"b47_{name}_{tag}@x.test",
                                   mobile=f"47{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title(),
                                   last_name="T")

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B47 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None, boss=None):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B47-{n[0]:02d}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2024, 1, 1), reports_to=boss)

    hr = employee("hr", roles["HR Manager"])
    mgr = employee("mgr", roles["Department Manager"])
    rm = employee("rm")                                   # reporting manager without a role
    a = employee("a", boss=mgr)
    b = employee("b", boss=rm)
    c = employee("c")

    def client(u):
        x = APIClient()
        x.force_authenticate(u)
        return x

    CO, CH, CM, CR, CA, CB, CC = (client(x) for x in (owner, hr.user, mgr.user, rm.user, a.user, b.user, c.user))
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
    oc.start()
    try:
        today = timezone.localdate()
        p1 = today - timedelta(days=20)
        # ================= settings
        s, body = post(CA, "performance/settings/")
        check("settings: employee without a code refused", s == 403, s)
        s, body = post(CH, "performance/settings/", {"default_weights": {"goals": 50, "tasks": 20}})
        check("settings: weights must add up to 100", s == 400, body)
        s, body = post(CM, "performance/settings/", {"task_rating_enabled": True})
        check("settings: manager cannot change", s == 403, s)
        s, body = post(CH, "performance/settings/", {"task_rating_enabled": True,
                                                     "default_weights": {"goals": 40, "tasks": 30,
                                                                         "punctuality": 20, "worklog": 10}})
        check("settings saved", s == 200 and body["data"]["default_weights"]["tasks"] == 30, body)

        # ================= task ratings
        cl = Client.objects.create(organization=org, client_code=f"C{tag}", client_name="ABC")
        pr = Project.objects.create(organization=org, client=cl, project_code=f"P{tag}", project_name="Portal")
        ProjectTeamAllocation.objects.create(project=pr, employee=mgr, is_project_head=True)
        ProjectTeamAllocation.objects.create(project=pr, employee=a)
        done_at = timezone.make_aware(datetime.combine(today - timedelta(days=5), time(12)))
        t1 = Task.objects.create(project=pr, organization=org, title="API", status="DONE", assigned_to=a,
                                 due_date=today - timedelta(days=4), completed_at=done_at)
        t2 = Task.objects.create(project=pr, organization=org, title="UI", status="IN_PROGRESS", assigned_to=a)
        s, body = post(CA, "projects/task/rate/", {"task_id": t1.id, "rating": 5})
        check("task rate: assignee cannot rate own task", s == 403, body)
        s, body = post(CM, "projects/task/rate/", {"task_id": t2.id, "rating": 4})
        check("task rate: not done refused", s == 400, body)
        s, body = post(CM, "projects/task/rate/", {"task_id": t1.id, "rating": 7})
        check("task rate: 1-5 only", s == 400, body)
        s, body = post(CM, "projects/task/rate/", {"task_id": t1.id, "rating": 4, "comment": "Clean work"})
        check("task rated by the project head (+ on_time, assignee told)", s == 200 and body["data"]["rating"] == 4
              and body["data"]["on_time"] is True and Notification.objects.filter(
                  recipient=a.user, event_code="TASK_RATED").exists(), body)

        # ================= cycle
        s, body = post(CH, "performance/cycles/save/", {"name": "H2", "period_start": str(today),
                                                        "period_end": str(p1)})
        check("cycle: end before start refused", s == 400, body)
        s, body = post(CH, "performance/cycles/save/", {"name": "H2 review", "period_start": str(p1),
                                                        "period_end": str(today),
                                                        "self_review_due": str(today + timedelta(days=7))})
        cy = body.get("data") or {}
        check("cycle created with default weights", s == 201 and cy.get("weights", {}).get("tasks") == 30
              and cy.get("status") == "DRAFT", body)
        s, body = post(CH, "performance/cycles/activate/", {"cycle_id": cy["id"],
                                                            "employee_ids": [hr.id, mgr.id, rm.id, a.id, b.id, c.id]})
        check("cycle started: 6 reviews, employees told", s == 200 and PerformanceReview.objects.filter(
            cycle_id=cy["id"]).count() == 6 and Notification.objects.filter(
            recipient=a.user, event_code="PERFORMANCE_CYCLE_STARTED").exists(), body)
        s, body = post(CH, "performance/cycles/save/", {"cycle_id": cy["id"], "weights": {"goals": 100}})
        check("started cycle: weights locked", s == 400, body)
        ra = PerformanceReview.objects.get(cycle_id=cy["id"], employee=a)
        rb = PerformanceReview.objects.get(cycle_id=cy["id"], employee=b)
        rh = PerformanceReview.objects.get(cycle_id=cy["id"], employee=hr)
        check("review manager = reporting manager", ra.manager_id == mgr.id and rb.manager_id == rm.id)

        # ================= goals
        s, body = post(CA, "performance/goals/save/", {"review_id": ra.id, "title": "Ship billing", "weight": 60})
        g1 = body.get("data") or {}
        check("goal added by the employee (weights warning)", s == 201 and "60%" in body.get("message", ""), body)
        s, body = post(CA, "performance/goals/save/", {"review_id": ra.id, "title": "Docs", "weight": 40,
                                                       "achievement": 90})
        check("employee cannot set achievement", s == 400 and "achievement" in body.get("errors", {}), body)
        s, body = post(CA, "performance/goals/save/", {"review_id": ra.id, "title": "Docs", "weight": 40})
        g2 = body.get("data") or {}
        check("second goal, total 100", s == 201 and body["data"]["total_weight"] == 100, body)
        s, body = post(CC, "performance/goals/save/", {"goal_id": g1["id"], "weight": 10})
        check("other employee cannot edit", s == 403, s)

        # ================= self review
        s, body = post(CA, "performance/reviews/self/", {"review_id": ra.id, "rating": 9})
        check("self review: rating 1-5", s == 400, body)
        s, body = post(CA, "performance/reviews/self/", {"review_id": ra.id, "rating": 4, "comments": "Good half",
                                                         "goals": [{"goal_id": g1["id"], "progress": 100},
                                                                   {"goal_id": g2["id"], "progress": 50}]})
        check("self review sent, manager told", s == 200 and body["data"]["status"] == "PENDING_MANAGER"
              and Notification.objects.filter(recipient=mgr.user, event_code="SELF_REVIEW_SUBMITTED").exists(), body)
        s, body = post(CA, "performance/reviews/self/", {"review_id": ra.id, "rating": 4})
        check("self review only once", s == 400, body)
        s, body = post(CA, "performance/goals/save/", {"goal_id": g2["id"], "progress": 80})
        check("employee goals locked after self review", s == 403, body)

        # ================= data for the score: attendance (1 late of 4) + work diary (2 of 4 days)
        days = [p1 + timedelta(days=i) for i in (1, 2, 3, 4)]
        for i, d in enumerate(days):
            AttendanceRecord.objects.create(organization=org, employee=a, work_date=d, status="PRESENT",
                                            late_minutes=20 if i == 0 else 0)
        for d in days[:2]:
            WorkEntry.objects.create(organization=org, employee=a, work_date=d, title="Work", status="APPROVED",
                                     start_time=time(10), end_time=time(11),
                                     duration_minutes=60)

        # ================= manager review
        s, body = post(CB, "performance/reviews/manager/", {"review_id": ra.id, "rating": 4})
        check("unrelated employee cannot manager-review", s == 403, s)
        s, body = post(CM, "performance/reviews/team/")
        check("team queue for the department manager", s == 200 and [x["id"] for x in body["data"]] == [ra.id], body)
        s, body = post(CM, "performance/reviews/manager/", {"review_id": ra.id, "rating": 4, "comments": "Solid",
                                                            "goals": [{"goal_id": g1["id"], "achievement": 100},
                                                                      {"goal_id": g2["id"], "achievement": 50}]})
        d = body.get("data") or {}
        bd = d.get("score_breakdown") or {}
        # goals 80% -> 4.00; tasks 4.00; punctuality 3/4 -> 3.75; worklog 2/4 -> 2.50
        # weights 40/30/20/10 -> (160 + 120 + 75 + 25) / 100 = 3.80
        check("manager review -> suggested score 3.80", s == 200 and d.get("status") == "PENDING_HR"
              and d.get("suggested_score") == "3.80", (d.get("suggested_score"), bd))
        check("breakdown per part", bd.get("goals", {}).get("value") == "4.00" and bd.get("tasks", {}).get("value")
              == "4.00" and bd.get("punctuality", {}).get("value") == "3.75"
              and bd.get("worklog", {}).get("value") == "2.50", bd)
        check("HR told", Notification.objects.filter(recipient=hr.user, event_code="MANAGER_REVIEW_SUBMITTED").exists())
        s, body = post(CA, "performance/reviews/detail/", {"review_id": ra.id})
        check("employee sees no suggested score", s == 200 and "suggested_score" not in body["data"]
              and "score_breakdown" not in body["data"], list(body.get("data", {}).keys()))
        s, body = post(CM, "performance/reviews/detail/", {"review_id": ra.id})
        check("manager sees the score", s == 200 and body["data"].get("suggested_score") == "3.80", body)

        # reporting manager without a role
        s, body = post(CB, "performance/reviews/self/", {"review_id": rb.id, "rating": 3})
        s, body = post(CR, "performance/reviews/team/")
        check("reporting manager (no role) sees the team review", [x["id"] for x in body.get("data", [])] == [rb.id], body)
        s, body = post(CR, "performance/reviews/manager/", {"review_id": rb.id, "rating": 3})
        check("reporting manager submits the manager review", s == 200 and body["data"]["status"] == "PENDING_HR", body)

        # ================= HR: send back, finalise
        s, body = post(CH, "performance/reviews/send-back/", {"review_id": rb.id, "to": "MANAGER", "note": "More detail"})
        check("send back to the manager", s == 200 and body["data"]["status"] == "PENDING_MANAGER", body)
        post(CR, "performance/reviews/manager/", {"review_id": rb.id, "rating": 3, "comments": "Detail added"})
        s, body = post(CM, "performance/reviews/finalize/", {"review_id": ra.id, "final_rating": 4})
        check("finalise: manager without performance.manage refused", s == 403, s)
        s, body = post(CH, "performance/reviews/finalize/", {"review_id": ra.id, "final_rating": 4,
                                                             "comments": "Calibrated"})
        check("finalise by HR, employee told", s == 200 and body["data"]["status"] == "FINAL"
              and body["data"]["final_rating"] == 4 and Notification.objects.filter(
                  recipient=a.user, event_code="REVIEW_FINALIZED").exists(), body)
        s, body = post(CH, "performance/reviews/finalize/", {"review_id": rb.id})
        check("finalise default = manager rating", s == 200 and body["data"]["final_rating"] == 3, body)
        post(CH, "performance/reviews/self/", {"review_id": rh.id, "rating": 5})
        post(CO, "performance/reviews/manager/", {"review_id": rh.id, "rating": 5})
        s, body = post(CH, "performance/reviews/finalize/", {"review_id": rh.id, "final_rating": 5})
        check("HR cannot finalise own review", s == 403, s)

        # ================= reports / lists
        s, body = post(CH, "performance/report/", {"cycle_id": cy["id"]})
        rep = body.get("data") or {}
        check("report: distribution + status counts", s == 200 and rep["final_rating_distribution"]["4"] == 1
              and rep["final_rating_distribution"]["3"] == 1 and rep["by_status"]["FINAL"] == 2
              and rep["employees"] == 6, rep.get("by_status"))
        s, body = post(CM, "performance/reviews/list/", {"cycle_id": cy["id"]})
        check("department manager list = own team only", s == 200 and {x["employee"]["id"] for x in body["data"]}
              <= {a.id, mgr.id}, [x["employee"]["id"] for x in body.get("data", [])])
        s, body = post(CA, "performance/my/reviews/")
        check("my reviews (no score)", s == 200 and body["data"][0]["final_rating"] == 4
              and "suggested_score" not in body["data"][0], body)

        # ================= close
        s, body = post(CH, "performance/cycles/close/", {"cycle_id": cy["id"]})
        check("cycle closed (4 not final reported)", s == 200 and "4 review(s)" in body.get("message", ""), body)
        rc = PerformanceReview.objects.get(cycle_id=cy["id"], employee=c)
        s, body = post(CC, "performance/goals/save/", {"review_id": rc.id, "title": "Late goal", "weight": 100})
        check("closed cycle: goals locked", s == 400, body)
        s, body = post(CH, "performance/cycles/list/")
        row = next((x for x in body.get("data", []) if x["id"] == cy["id"]), {})
        check("cycle list counts", row.get("status") == "CLOSED" and row["counts"]["FINAL"] == 2, row)

        # ================= task rating off
        post(CH, "performance/settings/", {"task_rating_enabled": False})
        s, body = post(CM, "projects/task/rate/", {"task_id": t1.id, "rating": 3})
        check("task rating off -> refused", s == 400 and "not turned on" in body.get("message", ""), body)
    finally:
        oc.stop()


try:
    with transaction.atomic():
        run()
        raise Rollback
except Rollback:
    pass
except Exception:
    traceback.print_exc()
    RESULTS.append(("unexpected error", False))

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\nBatch 47: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
