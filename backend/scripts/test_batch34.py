"""
Batch 34 checks: platform support — who may raise (owner, support.raise, support.view_all, not plain
employees), tickets with attachments, conversation with internal notes hidden from customers,
super admin queue / assign / status / priority / summary / settings, overdue, reopen, rating,
auto-close, and isolation between organizations. S3 calls are mocked.

Run after the settings / urls lines, makemigrations platform_support, migrate,
seed_org_access --update-defaults; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch34.py').read())"
"""
import sys
import traceback
from datetime import date, timedelta
from unittest import mock
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, fmt="json"):
    r = c.post("/" + url, data or {}, format=fmt)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from app.communications.models import Notification
    from app.platform_support.models import PlatformTicket, PlatformTicketAttachment
    from app.platform_support.services import auto_close

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role, **kw):
        n[0] += 1
        return User.objects.create(username=f"b34_{name}_{tag}", email=f"b34_{name}_{tag}@x.test",
                                   mobile=f"34{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title(), **kw)

    def make_org(label):
        owner = user(f"owner{label}", admin_role)
        org = Organization.objects.create(organization_name=f"B34{label} {tag}", owner=owner)
        OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
        seed_organization_defaults(org)
        return org, owner

    org, owner = make_org("a")
    org2, owner2 = make_org("b")
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(o, name, role=None):
        u = user(name)
        OrganizationMembership.objects.create(organization=o, user=u, is_active=True)
        return Employee.objects.create(organization=o, first_name=name.title(), last_name="T",
                                       employee_code=f"B34-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2024, 1, 1))

    hr = employee(org, "hr", roles["HR Manager"])
    pm = employee(org, "pm", roles["Payroll Manager"])
    plain = employee(org, "plain")
    su1 = user("su1", admin_role, is_superuser=True)
    su2 = user("su2", admin_role, is_superuser=True)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CO, CH, CP, CE, CO2, CS1, CS2 = (client(u) for u in (owner, hr.user, pm.user, plain.user, owner2, su1, su2))

    # ================= who may raise
    s, body = post(CE, "support/options/")
    check("plain employee cannot use platform support", s == 403, s)
    s, body = post(CH, "support/options/")
    check("HR Manager may raise (support.raise by default), sees own only", s == 200
          and body["data"]["can_view_all"] is False and len(body["data"]["categories"]) >= 7   # batch 59 adds STORAGE
          and body["data"]["priorities"][3]["first_response_hours"] == 2, body)
    s, body = post(CO, "support/options/")
    check("owner sees all of the organization's tickets", s == 200 and body["data"]["can_view_all"] is True, body)

    # ================= raise with attachments
    up = mock.patch("common.s3_utils.upload_to_s3", side_effect=lambda file, folder: f"{folder}/{file.name}")
    url = mock.patch("common.s3_utils.get_s3_file_url", side_effect=lambda k: f"https://cdn.test/{k}")
    up.start()
    url.start()
    s, body = post(CH, "support/tickets/create/", {"subject": "", "description": ""})
    check("subject and description required", s == 400 and {"subject", "description"} <= set(body["errors"]), body)
    s, body = post(CH, "support/tickets/create/", {"subject": "Payslip wrong", "description": "PF shows 0",
                                                   "attachments": [SimpleUploadedFile("x.exe", b"MZ")]},
                   fmt="multipart")
    check("bad file type refused", s == 400 and "attachments" in body["errors"], body)
    s, body = post(CH, "support/tickets/create/", {
        "subject": "Payslip PF shows zero", "description": "November payslips show PF 0 for everyone.",
        "category": "BUG", "priority": "URGENT", "module": "Payroll", "source": "WEB",
        "attachments": [SimpleUploadedFile("shot.png", b"\x89PNG", content_type="image/png")]}, fmt="multipart")
    t1 = body.get("data") or {}
    check("ticket raised: number PTYYNNNN (batch 51), URGENT targets (2h / 24h), attachment url",
          s == 201 and t1["number"].startswith(f"PT{timezone.now():%y}") and t1["status"] == "OPEN"
          and t1["attachments"][0]["url"].startswith("https://cdn.test/platform_support/")
          and t1["first_response_due"] and t1["resolution_due"], body)
    check("all super admins notified of the new ticket", Notification.objects.filter(
        recipient__in=[su1, su2], event_code="PLATFORM_TICKET_NEW").count() == 2)
    s, body = post(CP, "support/tickets/create/", {"subject": "Tax rules", "description": "Need 2027 rules",
                                                   "category": "FEATURE_REQUEST", "priority": "LOW"})
    t2 = body["data"]
    s, body = post(CO2, "support/tickets/create/", {"subject": "Other company", "description": "x"})
    t3 = body["data"]

    # ================= visibility / isolation
    s, body = post(CH, "support/tickets/list/")
    check("HR sees only own ticket", s == 200 and [r["id"] for r in body["data"]] == [t1["id"]], body)
    s, body = post(CO, "support/tickets/list/")
    check("owner sees both of the organization's tickets, not the other company's",
          {r["id"] for r in body["data"]} == {t1["id"], t2["id"]}, body)
    s, body = post(CH, "support/tickets/detail/", {"ticket_id": t2["id"]})
    check("HR cannot open the payroll manager's ticket", s == 404, s)
    s, body = post(CO, "support/tickets/detail/", {"ticket_id": t3["id"]})
    check("another organization's ticket -> 404", s == 404, s)
    s, body = post(CO, "support/su/tickets/list/")
    check("owner cannot open the platform queue", s == 403, s)

    # ================= super admin queue
    s, body = post(CS1, "support/su/tickets/list/", {"status": "OPEN_ANY", "order": "priority"})
    ids = [r["id"] for r in body.get("data", [])]
    check("queue across organizations, URGENT first", s == 200 and {t1["id"], t2["id"], t3["id"]} <= set(ids)
          and ids.index(t1["id"]) < ids.index(t2["id"]) and body["data"][0]["organization"]["name"], body)
    s, body = post(CS1, "support/su/tickets/reply/", {"ticket_id": t1["id"], "body": "Checking the PF config",
                                                      "internal": True})
    check("internal note: no first response recorded, customer not notified",
          s == 200 and body["data"]["first_responded_at"] is None
          and not Notification.objects.filter(recipient=hr.user, event_code="PLATFORM_TICKET_REPLY").exists(), body)
    s, body = post(CS1, "support/su/tickets/reply/", {"ticket_id": t1["id"], "body": "Can you share the run id?",
                                                      "status": "WAITING_ON_CUSTOMER"})
    d = body.get("data") or {}
    check("public reply: first response stamped, assigned to the replier, waiting on customer, customer notified",
          s == 200 and d["first_responded_at"] and d["status"] == "WAITING_ON_CUSTOMER" and d["assigned_to"] == su1.id
          and Notification.objects.filter(recipient=hr.user, event_code="PLATFORM_TICKET_REPLY").exists(), d)
    s, body = post(CH, "support/tickets/detail/", {"ticket_id": t1["id"]})
    msgs = body["data"]["messages"]
    check("customer sees the public reply only (internal note hidden, no is_internal key)",
          len(msgs) == 1 and msgs[0]["from_support"] and "is_internal" not in msgs[0], msgs)
    s, body = post(CH, "support/tickets/reply/", {"ticket_id": t1["id"], "body": "Run 42",
                                                  "attachment": SimpleUploadedFile("log.txt", b"run 42")},
                   fmt="multipart")
    check("customer reply moves it back to IN_PROGRESS and notifies the assignee",
          s == 200 and body["data"]["status"] == "IN_PROGRESS"
          and Notification.objects.filter(recipient=su1, event_code="PLATFORM_TICKET_REPLY").exists()
          and PlatformTicketAttachment.objects.filter(ticket_id=t1["id"]).count() == 2, body.get("data", {}).get("status"))

    s, body = post(CS1, "support/su/tickets/assign/", {"ticket_id": t1["id"], "assigned_to": hr.user.id})
    check("assign only to a super admin", s == 400, body)
    s, body = post(CS1, "support/su/tickets/assign/", {"ticket_id": t1["id"], "assigned_to": su2.id})
    check("assigned to su2 (notified)", s == 200 and body["data"]["assigned_to"] == su2.id
          and Notification.objects.filter(recipient=su2, event_code="PLATFORM_TICKET_ASSIGNED").exists(), body)
    s, body = post(CS2, "support/su/tickets/list/", {"assigned_to": "me"})
    check("su2 'assigned to me' filter", [r["id"] for r in body["data"]] == [t1["id"]], body)
    s, body = post(CS2, "support/su/tickets/update/", {"ticket_id": t2["id"], "priority": "HIGH", "category": "OTHER"})
    check("priority change recalculates the targets", s == 200 and body["data"]["priority"] == "HIGH"
          and body["data"]["first_response_due"] != t2["first_response_due"], body)

    # ================= overdue
    PlatformTicket.objects.filter(id=t2["id"]).update(first_response_due=timezone.now() - timedelta(hours=1))
    s, body = post(CS1, "support/su/tickets/list/", {"overdue": True})
    check("overdue filter: unanswered past target", [r["id"] for r in body["data"]] == [t2["id"]]
          and body["data"][0]["overdue_type"] == "FIRST_RESPONSE", body)

    # ================= resolve, reopen, rate, close
    s, body = post(CS2, "support/su/tickets/update/", {"ticket_id": t1["id"], "status": "RESOLVED"})
    check("resolved (customer notified)", s == 200 and body["data"]["status"] == "RESOLVED"
          and Notification.objects.filter(recipient=hr.user, event_code="PLATFORM_TICKET_STATUS").exists(), body)
    s, body = post(CH, "support/tickets/rate/", {"ticket_id": t1["id"], "rating": 9})
    check("rating 1-5 only", s == 400, body)
    s, body = post(CH, "support/tickets/rate/", {"ticket_id": t1["id"], "rating": 5, "feedback": "Fast"})
    check("customer rates 5", s == 200 and body["data"]["rating"] == 5, body)
    s, body = post(CH, "support/tickets/close/", {"ticket_id": t1["id"], "action": "reopen"})
    check("reopen a resolved ticket -> IN_PROGRESS (assigned)", s == 200 and body["data"]["status"] == "IN_PROGRESS",
          body)
    s, body = post(CH, "support/tickets/close/", {"ticket_id": t1["id"], "action": "close"})
    check("customer closes it", s == 200 and body["data"]["status"] == "CLOSED"
          and body["data"]["closed_reason"] == "CUSTOMER", body)
    s, body = post(CH, "support/tickets/reply/", {"ticket_id": t1["id"], "body": "one more"})
    check("no replies on a closed ticket", s == 400, body)
    PlatformTicket.objects.filter(id=t1["id"]).update(closed_at=timezone.now() - timedelta(days=8))
    s, body = post(CH, "support/tickets/close/", {"ticket_id": t1["id"], "action": "reopen"})
    check("closed longer than the auto-close days cannot be reopened", s == 400, body)

    # ================= auto-close
    post(CS1, "support/su/tickets/update/", {"ticket_id": t2["id"], "status": "WAITING_ON_CUSTOMER"})
    post(CS1, "support/su/tickets/update/", {"ticket_id": t3["id"], "status": "RESOLVED"})
    PlatformTicket.objects.filter(id=t2["id"]).update(waiting_since=timezone.now() - timedelta(days=8))
    PlatformTicket.objects.filter(id=t3["id"]).update(resolved_at=timezone.now() - timedelta(days=3))
    closed = auto_close()
    check("auto-close: waiting 8 days closed, resolved 3 days kept", closed == 1
          and PlatformTicket.objects.get(id=t2["id"]).closed_reason == "AUTO"
          and PlatformTicket.objects.get(id=t3["id"]).status == "RESOLVED", closed)

    # ================= summary + settings
    s, body = post(CS1, "support/su/summary/")
    d = body.get("data") or {}
    check("summary: statuses, avg first response, rating", s == 200 and d["by_status"]["CLOSED"] == 2
          and d["avg_first_response_hours"] is not None and d["rating"] == {"average": 5.0, "count": 1}, d)
    s, body = post(CS1, "support/su/settings/", {"first_response_hours": {"URGENT": -1}})
    check("settings: hours must be above 0", s == 400, body)
    s, body = post(CS1, "support/su/settings/", {"first_response_hours": {"URGENT": 1}, "auto_close_days": 5})
    check("settings saved (agents listed)", s == 200 and body["data"]["first_response_hours"]["URGENT"] == 1
          and body["data"]["first_response_hours"]["LOW"] == 48 and body["data"]["auto_close_days"] == 5
          and len(body["data"]["agents"]) >= 2, body)
    s, body = post(CO, "support/su/settings/")
    check("organization owner cannot change platform settings", s == 403, s)
    check("permission seeding: HR / Payroll Manager have support.raise, not view_all",
          roles["HR Manager"].permissions.filter(code="support.raise").exists()
          and roles["Payroll Manager"].permissions.filter(code="support.raise").exists()
          and not roles["HR Manager"].permissions.filter(code="support.view_all").exists())
    up.stop()
    url.stop()


def main():
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *a, **k: fn())
    oc.start()
    try:
        with transaction.atomic():
            run()
            raise Rollback()
    except Rollback:
        pass
    except Exception:
        traceback.print_exc()
        RESULTS.append(("unexpected exception", False))
    finally:
        oc.stop()
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\nBatch 34: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
