"""
Batch 26 checks: My Work Diary (worklog app) — categories, settings, entry
rules (dates, overlap, midnight, files, project / task, leave, off days),
submit / withdraw / day submit, review by manager and project head, scope,
summary, Excel export, reports registry. S3 calls are mocked.

Run after the settings / urls lines, makemigrations worklog, migrate,
seed_org_access --update-defaults; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch26.py').read())"
"""
import sys
import traceback
from datetime import date, time, timedelta
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.calendar_app.models import CalendarHoliday
from app.communications.models import Notification
from app.employees.models import Employee
from app.leave.models import LeaveApplication, LeaveType
from app.worklog.models import WorkEntry, WorkLogSettings

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, fmt="json"):
    r = c.post("/" + url, data or {}, format=fmt)
    if r.get("Content-Type", "").startswith("application/vnd.openxmlformats"):
        return r.status_code, {"xlsx": True}
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from app.projects.models import Project, ProjectTeamAllocation, Task
    from app.clients.models import Client

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b26_{name}", email=f"b26_{name}@x.test", mobile=f"26000000{n[0]:02d}",
                                   role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name="B26 Org", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B26-{name}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2025, 1, 1), **kw)

    mgr = employee("mgr", roles["Department Manager"])
    a = employee("a", reports_to=mgr)
    b = employee("b")
    h = employee("h")
    client_obj = Client.objects.create(**{k: v for k, v in dict(organization=org, client_name="Acme", client_code="B26-C1",
                                                                   email="acme@x.test").items()
                                          if k in {f.name for f in Client._meta.get_fields()}})
    proj_fields = {f.name for f in Project._meta.get_fields()}
    proj = Project.objects.create(**{k: v for k, v in dict(project_code="B26-P1", project_name="Portal",
                                                            client=client_obj, organization=org).items()
                                     if k in proj_fields})
    other = Project.objects.create(**{k: v for k, v in dict(project_code="B26-P2", project_name="Other",
                                                             client=client_obj, organization=org).items()
                                      if k in proj_fields})
    ProjectTeamAllocation.objects.create(project=proj, employee=a, is_active=True)
    ProjectTeamAllocation.objects.create(project=proj, employee=h, is_active=True, is_project_head=True)
    task = Task.objects.create(project=proj, organization=org, title="Login page", assigned_to=a)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CO, CA, CM, CB, CH = client(owner), client(a.user), client(mgr.user), client(b.user), client(h.user)
    today = timezone.localdate()
    y = today - timedelta(days=1)

    s3 = mock.patch("common.s3_utils.upload_to_s3", side_effect=lambda file, folder: f"{folder}/{file.name}")
    s3d = mock.patch("common.s3_utils.delete_from_s3", return_value=True)
    s3u = mock.patch("common.s3_utils.get_s3_file_url", side_effect=lambda k: f"https://cdn.test/{k}")
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
    s3.start(); deleted = s3d.start(); s3u.start(); oc.start()
    try:
        # ---- categories + settings
        s, body = post(CO, "worklog/categories/create/", {"name": "Development", "code": "dev"})
        dev = (body.get("data") or {}).get("id")
        check("category create (code upper-cased)", s == 201 and body["data"]["code"] == "DEV", body)
        s, body = post(CO, "worklog/categories/create/", {"name": "Dev 2", "code": "DEV"})
        check("duplicate code refused", s == 400 and "code" in body.get("errors", {}), body)
        s, body = post(CO, "worklog/categories/create/", {"name": "Site visit", "code": "SITE",
                                                          "requires_location": True, "requires_attachment": True})
        site = body["data"]["id"]
        s, body = post(CA, "worklog/categories/create/", {"name": "X", "code": "X"})
        check("employee cannot manage categories", s == 403, s)
        s, body = post(CO, "worklog/categories/list/")
        check("categories list with entries count", s == 200 and len(body["data"]) == 2
              and all(r["entries"] == 0 for r in body["data"]), (s, body))
        s, body = post(CA, "worklog/categories/options/")
        check("options: categories + rules for employee", s == 200 and len(body["data"]["categories"]) == 2
              and body["data"]["rules"]["backdate_days"] == 7, body)
        s, body = post(CO, "worklog/settings/")
        check("settings defaults", s == 200 and body["data"]["backdate_days"] == 7
              and body["data"]["project_head_can_approve"] is True, body)
        s, body = post(CO, "worklog/settings/", {"backdate_days": 3})
        check("settings update", s == 200 and body["data"]["backdate_days"] == 3, body)

        # ---- create
        f1 = SimpleUploadedFile("proof.pdf", b"%PDF-1.4 x", content_type="application/pdf")
        s, body = post(CA, "worklog/my/create/", {"work_date": str(y), "title": "Built login", "start_time": "09:00",
                                                  "end_time": "10:30", "category_id": dev, "task_id": task.id,
                                                  "attachments": f1}, fmt="multipart")
        e1 = body.get("data") or {}
        check("create draft with file: 90 min, project from task, file url",
              s == 201 and e1.get("status") == "DRAFT" and e1["duration_minutes"] == 90
              and e1["project"]["id"] == proj.id and e1["attachments"][0]["url"].startswith("https://cdn.test/")
              and e1["actions"]["can_submit"] is True, (s, body))
        s, body = post(CA, "worklog/my/create/", {"work_date": str(y), "title": "Overlap", "start_time": "10:00",
                                                  "end_time": "11:00"})
        check("overlap refused", s == 400 and "start_time" in body.get("errors", {}), body)
        d2 = today - timedelta(days=2)
        s, body = post(CA, "worklog/my/create/", {"work_date": str(d2), "title": "Night deploy", "start_time": "23:00",
                                                  "end_time": "01:00"})
        check("past-midnight entry = 120 min", s == 201 and body["data"]["duration_minutes"] == 120, body)
        s, body = post(CA, "worklog/my/create/", {"work_date": str(y), "title": "Early", "start_time": "00:30",
                                                  "end_time": "02:00"})
        check("overlap with previous night's entry refused", s == 400, body)
        s, body = post(CA, "worklog/my/create/", {"work_date": str(today + timedelta(days=1)), "title": "F",
                                                  "start_time": "09:00", "end_time": "10:00"})
        check("future date refused", s == 400 and "work_date" in body.get("errors", {}), body)
        s, body = post(CA, "worklog/my/create/", {"work_date": str(today - timedelta(days=4)), "title": "Old",
                                                  "start_time": "09:00", "end_time": "10:00"})
        check("older than backdate limit refused", s == 400 and "last 3 day" in str(body.get("errors")), body)
        s, body = post(CA, "worklog/my/create/", {"work_date": str(y), "title": "Bad file", "start_time": "12:00",
                                                  "end_time": "13:00",
                                                  "attachments": SimpleUploadedFile("x.exe", b"MZ")}, fmt="multipart")
        check("file type refused", s == 400 and "attachments" in body.get("errors", {}), body)
        s, body = post(CA, "worklog/my/create/", {"work_date": str(y), "title": "Wrong project", "start_time": "12:00",
                                                  "end_time": "13:00", "project_id": other.id})
        check("project not allocated refused", s == 400 and "project_id" in body.get("errors", {}), body)
        s, body = post(CA, "worklog/my/create/", {"work_date": str(today), "title": "Client site", "start_time": "11:00",
                                                  "end_time": "12:00", "category_id": site, "submit": True})
        check("submit refused when category needs location + file (draft not kept)",
              s == 400 and {"attachments", "latitude"} <= set(body.get("errors", {})), body)
        check("nothing saved on refused create", not WorkEntry.objects.filter(title="Client site").exists())

        # ---- leave + off days
        lt = LeaveType.objects.create(organization=org, name="CL", code="CL", annual_allocation=12)
        LeaveApplication.objects.create(organization=org, employee=b, leave_type=lt, start_date=y, end_date=y,
                                        total_days=1, status="APPROVED")
        s, body = post(CB, "worklog/my/create/", {"work_date": str(y), "title": "On leave", "start_time": "09:00",
                                                  "end_time": "10:00"})
        check("approved leave day refused", s == 400 and "leave" in str(body.get("errors")), body)
        CalendarHoliday.objects.create(organization=org, date=d2, name="Fest", pay_type="PAID")
        s, body = post(CB, "worklog/my/create/", {"work_date": str(d2), "title": "Holiday work", "start_time": "09:00",
                                                  "end_time": "10:00"})
        check("holiday entry allowed and flagged off_day", s == 201 and body["data"]["off_day"] is True
              and body["data"]["day_type"] == "HOLIDAY", body)
        WorkLogSettings.objects.filter(organization=org).update(allow_off_day_entries=False)
        s, body = post(CB, "worklog/my/create/", {"work_date": str(d2), "title": "Holiday 2", "start_time": "11:00",
                                                  "end_time": "12:00"})
        check("off-day entries refused when setting off", s == 400, body)
        WorkLogSettings.objects.filter(organization=org).update(allow_off_day_entries=True)

        # ---- list, submit, withdraw, day submit
        s, body = post(CA, "worklog/my/list/", {})
        check("my list with day_totals", s == 200 and body["pagination"]["total"] == 2
              and {str(d["work_date"]) for d in body["day_totals"]} == {str(y), str(d2)}, body)
        s, body = post(CA, "worklog/my/submit/", {"entry_id": e1["id"]})
        check("submit -> SUBMITTED, manager + project head notified",
              s == 200 and body["data"]["status"] == "SUBMITTED"
              and Notification.objects.filter(recipient=mgr.user, event_code="WORKLOG_SUBMITTED").exists()
              and Notification.objects.filter(recipient=h.user, event_code="WORKLOG_SUBMITTED").exists(), body)
        s, body = post(CA, "worklog/my/update/", {"entry_id": e1["id"], "title": "x"})
        check("submitted entry cannot be edited", s == 400 and "Withdraw" in body.get("message", ""), body)
        s, body = post(CA, "worklog/my/withdraw/", {"entry_id": e1["id"]})
        check("withdraw -> DRAFT", s == 200 and body["data"]["status"] == "DRAFT", body)
        post(CA, "worklog/my/create/", {"work_date": str(y), "title": "Code review", "start_time": "14:00",
                                        "end_time": "15:00", "project_id": proj.id})
        s, body = post(CA, "worklog/my/submit-day/", {"work_date": str(y)})
        check("submit-day submits both drafts of the day", s == 200 and body["data"]["submitted"] == 2, body)
        s, body = post(CA, "worklog/my/submit-day/", {"work_date": str(y)})
        check("submit-day with nothing left -> 400", s == 400, body)

        # ---- admin visibility
        mine = WorkEntry.objects.create(organization=org, employee=mgr, work_date=y, title="Mgr own",
                                        start_time=time(9), end_time=time(10), duration_minutes=60, status="SUBMITTED")
        s, body = post(CM, "worklog/list/", {})
        titles = {r["title"] for r in body.get("data", [])}
        check("manager list: team submitted entries, no drafts of others", s == 200
              and body["scope_applied"] == "team" and {"Built login", "Code review"} <= titles
              and "Night deploy" not in titles, (s, titles))
        row = next(r for r in body["data"] if r["title"] == "Built login")
        check("can_review true for manager on team entry", row["actions"]["can_review"] is True, row["actions"])
        s, body = post(CB, "worklog/list/", {})
        check("plain employee: self scope only", s == 200 and body["scope_applied"] == "self"
              and all(r["employee"]["id"] == b.id for r in body["data"]), body)
        s, body = post(CH, "worklog/list/", {})
        titles = {r["title"] for r in body.get("data", [])}
        check("project head sees entries of the project only", {"Built login", "Code review"} <= titles
              and "Mgr own" not in titles, titles)

        # ---- review
        s, body = post(CM, "worklog/review/", {"entry_ids": [e1["id"]], "action": "RETURN"})
        check("return needs a comment", s == 400 and "comment" in body.get("errors", {}), body)
        s, body = post(CM, "worklog/review/", {"entry_ids": [e1["id"]], "action": "RETURN", "comment": "Add details"})
        check("manager returns -> RETURNED, employee notified", s == 200 and body["data"]["updated"] == [e1["id"]]
              and Notification.objects.filter(recipient=a.user, event_code="WORKLOG_RETURNED").exists(), body)
        s, body = post(CA, "worklog/my/update/", {"entry_id": e1["id"], "description": "Login with OTP",
                                                  "submit": True})
        check("employee fixes returned entry and resubmits", s == 200 and body["data"]["status"] == "SUBMITTED", body)
        s, body = post(CM, "worklog/review/", {"entry_ids": [e1["id"], mine.id, 999999], "action": "APPROVE"})
        skipped = {x["entry_id"] for x in body.get("data", {}).get("skipped", [])}
        check("bulk approve: own and unknown skipped, team entry verified",
              s == 200 and body["data"]["updated"] == [e1["id"]] and skipped == {mine.id, 999999}, body)
        s, body = post(CA, "worklog/my/delete/", {"entry_id": e1["id"]})
        check("verified entry cannot be deleted", s == 400, body)
        cr = WorkEntry.objects.get(title="Code review")
        s, body = post(CH, "worklog/review/", {"entry_ids": [cr.id], "action": "APPROVE"})
        check("project head verifies project entry", s == 200 and WorkEntry.objects.get(pk=cr.pk).reviewer_role
              == "PROJECT_HEAD", body)
        s, body = post(CH, "worklog/review/", {"entry_ids": [mine.id], "action": "APPROVE"})
        check("project head cannot verify entries outside the project", s == 400, body)
        s, body = post(CA, "worklog/my/detail/", {"entry_id": e1["id"]})
        acts = [x["action"] for x in body["data"]["history"]]
        check("history timeline", acts == ["CREATED", "SUBMITTED", "WITHDRAWN", "SUBMITTED", "RETURNED", "UPDATED",
                                          "SUBMITTED", "APPROVED"], acts)

        # ---- summary, export, reports
        s, body = post(CO, "worklog/categories/update/", {"category_id": site, "name": "Field visit",
                                                          "requires_attachment": False})
        check("category update", s == 200 and body["data"]["name"] == "Field visit"
              and body["data"]["requires_attachment"] is False, body)
        s, body = post(CO, "worklog/categories/update/", {"category_id": site, "code": "dev"})
        check("category update duplicate code refused", s == 400, body)
        s, body = post(CO, "worklog/categories/deactivate/", {"category_id": site})
        check("category deactivate", s == 200 and body["data"]["is_active"] is False, body)
        s, body = post(CA, "worklog/categories/options/")
        check("inactive category hidden from options", [c["code"] for c in body["data"]["categories"]] == ["DEV"], body)
        s, body = post(CM, "worklog/detail/", {"entry_id": e1["id"]})
        check("admin detail with history", s == 200 and body["data"]["id"] == e1["id"] and body["data"]["history"], s)
        s, body = post(CB, "worklog/detail/", {"entry_id": e1["id"]})
        check("admin detail out of scope -> 404", s == 404, s)
        s, body = post(CO, "worklog/categories/list/", {"include_inactive": True})
        cnt = {r["code"]: r["entries"] for r in body.get("data", [])}
        check("categories list counts entries", s == 200 and cnt.get("DEV") == 1, (s, cnt))
        s, body = post(CO, "worklog/summary/", {})
        row = next((r for r in body["data"]["rows"] if r["employee_code"] == "B26-a"), {})
        check("summary: logged 2.5h, verified 2.5h for a", s == 200 and row.get("logged_hours") == 2.5
              and row.get("approved_hours") == 2.5, body.get("data", {}).get("rows"))
        s, body = post(CO, "worklog/list/", {"format": "xlsx"})
        check("list export xlsx", s == 200 and body.get("xlsx"), (s, body))
        s, body = post(CM, "worklog/summary/", {"format": "xlsx"})
        check("summary export xlsx (manager)", s == 200 and body.get("xlsx"), (s, body))
        s, body = post(CO, "reports/list/")
        check("reports list includes Work diary", any(r["key"] == "worklog" for r in body["data"]["reports"]), s)
        s, body = post(CO, "reports/worklog/", {"view": "entries"})
        check("reports/worklog entries (drafts excluded)", s == 200 and body["data"]["rows"]
              and all(r.get("status") != "Draft" for r in body["data"]["rows"]), body.get("message"))
        s, body = post(CB, "reports/worklog/", {})
        check("reports/worklog refused without view codes", s == 403, s)

        # ---- delete draft removes files
        f2 = SimpleUploadedFile("a.png", b"\x89PNG", content_type="image/png")
        s, body = post(CA, "worklog/my/create/", {"work_date": str(today), "title": "Temp", "start_time": "16:00",
                                                  "end_time": "16:30", "attachments": f2}, fmt="multipart")
        tid = body["data"]["id"]
        deleted.reset_mock()
        s, body = post(CA, "worklog/my/delete/", {"entry_id": tid})
        check("delete draft removes its files", s == 200 and deleted.called and not WorkEntry.objects.filter(pk=tid).exists())
        s, body = post(CB, "worklog/my/detail/", {"entry_id": e1["id"]})
        check("other employee cannot open my entry", s == 404, s)
    finally:
        s3.stop(); s3d.stop(); s3u.stop(); oc.stop()


def main():
    try:
        with transaction.atomic():
            run()
            raise Rollback()
    except Rollback:
        pass
    except Exception:
        traceback.print_exc()
        RESULTS.append(("unexpected exception", False))
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\nBatch 26: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
