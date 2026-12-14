"""
Batch 50 checks: company status flow. Owner requests (deactivate / close / reactivate, reason, document,
effective date, one open request, cancel), old deactivate endpoint = request, status not editable through
organization/update, super admin list / review (reject needs a note, dated approval applied by the daily
task), direct suspend / reactivate, history; while stopped: employees blocked at sign-in / token refresh /
company endpoints with a clear message, owner can still sign in and ask for reactivation; reactivation tells
everyone; scheduled reminders skip stopped companies. S3 upload and the login rate limit are mocked.
Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch50.py').read())"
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
PWD = "Test@12345"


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
    from app.accounts import org_status
    from app.accounts.models import OrganizationStatusLog, OrganizationStatusRequest
    from app.accounts.tasks import apply_organization_status_task
    from app.accounts.views import LoginRateThrottle
    from app.communications.models import Notification
    from app.employees.lifecycle import send_end_reminders

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role, su=False):
        n[0] += 1
        u = User.objects.create(username=f"b50_{name}_{tag}", email=f"b50_{name}_{tag}@x.test",
                                mobile=f"50{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title(),
                                last_name="T", is_superuser=su)
        u.set_password(PWD)
        u.save()
        return u

    sup = user("su", admin_role, su=True)
    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B50 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B50-{n[0]:02d}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2024, 1, 1), **kw)

    hr = employee("hr", roles["HR Manager"])
    emp = employee("emp", roles.get("Employee"),
                   employment_type="CONTRACT", employment_end_date=timezone.localdate() + timedelta(days=10))

    def client(u):
        x = APIClient()
        x.force_authenticate(u)
        return x

    CS, CO, CH, CE = client(sup), client(owner), client(hr.user), client(emp.user)
    anon = APIClient()

    def login(u):
        return post(anon, "accounts/login/", {"username": u.username, "password": PWD})

    patches = [mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn()),
               mock.patch.object(LoginRateThrottle, "allow_request", return_value=True),
               mock.patch("common.s3_utils.upload_to_s3", return_value="organizations/status_requests/x.pdf")]
    for p in patches:
        p.start()
    try:
        # ================= no direct switch-off any more
        s, body = post(CO, "accounts/organization/update/", {"id": org.id, "is_active": False, "status": "CLOSED"})
        org.refresh_from_db()
        check("organization/update cannot change is_active / status", org.is_active and org.status == "ACTIVE",
              (s, body))
        s, body = post(CO, "accounts/organization/deactivate/", {"id": org.id})
        check("old deactivate endpoint: reason required", s == 400 and "reason" in body.get("errors", {}), body)
        s, body = post(CO, "accounts/organization/deactivate/", {"id": org.id, "reason": "Moving to another HR tool"})
        org.refresh_from_db()
        check("old deactivate endpoint now sends a request (company stays active)",
              s == 201 and body["data"]["status"] == "PENDING" and body["data"]["request_type"] == "DEACTIVATE"
              and org.is_active, body)
        check("super admin told about the request",
              Notification.objects.filter(recipient=sup, event_code="ORGANIZATION_STATUS_REQUESTED").exists())
        s, body = post(CO, "accounts/organization/status-request/", {"request_type": "CLOSE",
                                                                     "reason": "Closing the company down"})
        check("only one open request", s == 400 and "already open" in body.get("message", ""), body)
        s, body = post(CH, "accounts/organization/status-request/", {"request_type": "CLOSE",
                                                                     "reason": "Closing the company down"})
        check("HR (not the owner) cannot request", s == 403, body)
        s, body = post(CO, "accounts/organization/status/")
        st = body.get("data") or {}
        check("owner status page: active, open request, impact, nothing more to request",
              s == 200 and st["status"] == "ACTIVE" and st["open_request"]["request_type"] == "DEACTIVATE"
              and st["impact"]["active_employees"] == 2 and st["can_request"] == [], st)
        s, body = post(CO, "accounts/organization/status-request/cancel/", {"request_id": st["open_request"]["id"]})
        check("owner cancels the open request", s == 200 and body["data"]["status"] == "CANCELLED", body)

        # ================= close request with date + document
        s, body = post(CO, "accounts/organization/status-request/", {"request_type": "REACTIVATE",
                                                                     "reason": "Please reopen us now"})
        check("reactivate while active refused", s == 400 and "request_type" in body.get("errors", {}), body)
        s, body = post(CO, "accounts/organization/status-request/", {"request_type": "CLOSE", "reason": "short"})
        check("reason at least 10 characters", s == 400 and "reason" in body.get("errors", {}), body)
        far = (timezone.localdate() + timedelta(days=200)).isoformat()
        s, body = post(CO, "accounts/organization/status-request/", {"request_type": "CLOSE",
                                                                     "reason": "Business closed for good",
                                                                     "effective_date": far})
        check("effective date more than 90 days ahead refused", s == 400 and "effective_date" in body["errors"], body)
        bad = SimpleUploadedFile("x.exe", b"MZ", content_type="application/octet-stream")
        s, body = post(CO, "accounts/organization/status-request/", {"request_type": "CLOSE",
                                                                     "reason": "Business closed for good",
                                                                     "document": bad}, fmt="multipart")
        check("document must be PDF / JPG / PNG", s == 400 and "document" in body.get("errors", {}), body)
        tomorrow = timezone.localdate() + timedelta(days=1)
        doc = SimpleUploadedFile("board.pdf", b"%PDF-1.4 test", content_type="application/pdf")
        s, body = post(CO, "accounts/organization/status-request/", {"request_type": "CLOSE",
                                                                     "reason": "Business closed for good",
                                                                     "effective_date": tomorrow.isoformat(),
                                                                     "document": doc}, fmt="multipart")
        close_id = (body.get("data") or {}).get("id")
        check("close request with document and effective date", s == 201 and body["data"]["document"]
              and body["data"]["effective_date"] == tomorrow.isoformat(), body)

        # ================= super admin review
        s, body = post(CO, "accounts/organization/su/status-requests/")
        check("owner cannot see the super admin queue", s == 403, s)
        s, body = post(CS, "accounts/organization/su/status-requests/", {"status": "PENDING",
                                                                         "organization_id": org.id})
        check("super admin queue lists it with company + owner", s == 200 and body["data"][0]["id"] == close_id
              and body["data"][0]["organization"]["owner_email"] == owner.email, body)
        s, body = post(CS, "accounts/organization/su/status-requests/review/", {"request_id": close_id,
                                                                                "approve": False})
        check("reject needs a note", s == 400 and "review_note" in body.get("errors", {}), body)
        s, body = post(CS, "accounts/organization/su/status-requests/review/", {"request_id": close_id,
                                                                                "approve": True})
        org.refresh_from_db()
        check("approved for tomorrow: not applied yet", s == 200 and "applies on" in body["message"]
              and org.is_active, body)
        check("owner told it is approved",
              Notification.objects.filter(recipient=owner, event_code="ORGANIZATION_REQUEST_REVIEWED").exists())
        apply_organization_status_task()
        org.refresh_from_db()
        check("daily task: nothing before the date", org.is_active)
        with mock.patch("django.utils.timezone.localdate", return_value=tomorrow):
            r = org_status.apply_due()
        org.refresh_from_db()
        check("on the date: company CLOSED, inactive, logged", r >= 1 and org.status == "CLOSED"
              and not org.is_active and OrganizationStatusLog.objects.filter(organization=org,
                                                                             to_status="CLOSED").exists(), org.status)

        # ================= while closed
        s, body = login(emp.user)
        check("employee sign-in blocked with a clear message", s == 403 and "closed" in body.get("message", "")
              and body["data"]["organization_status"]["status"] == "CLOSED", body)
        s, body = post(CE, "reports/dashboard/")
        check("employee with an old token: company endpoints say the company is closed",
              s == 403 and "closed" in body.get("message", ""), body)
        from rest_framework_simplejwt.tokens import RefreshToken
        s, body = post(anon, "accounts/refresh-token/", {"refresh": str(RefreshToken.for_user(emp.user))})
        check("token refresh refused for the employee", s == 403, body)
        s, body = login(owner)
        check("owner can still sign in", s == 200 and body["status"], body)
        s, body = post(CO, "accounts/my-profile/")
        os_ = body["data"].get("organization_status") or {}
        check("my-profile: organization_status CLOSED, is_owner", s == 200 and os_.get("status") == "CLOSED"
              and os_.get("is_owner") and body["data"]["organization"] is None, os_)
        s, body = post(CO, "accounts/organization/status/")
        check("owner status page works while closed, can ask to reactivate",
              s == 200 and body["data"]["status"] == "CLOSED" and body["data"]["can_request"] == ["REACTIVATE"]
              and len(body["data"]["history"]) == 1, body)
        Notification.objects.filter(recipient__in=[owner, hr.user, emp.user]).delete()
        send_end_reminders(days=30)
        check("scheduled reminders skip a closed company",
              not Notification.objects.filter(recipient__in=[owner, hr.user],
                                              event_code="EMPLOYMENT_ENDING").exists())

        # ================= reactivation
        s, body = post(CO, "accounts/organization/status-request/", {"request_type": "REACTIVATE",
                                                                     "reason": "We are back in business",
                                                                     "effective_date": tomorrow.isoformat()})
        check("reactivate: no effective date", s == 400 and "effective_date" in body.get("errors", {}), body)
        s, body = post(CO, "accounts/organization/status-request/", {"request_type": "REACTIVATE",
                                                                     "reason": "We are back in business"})
        rid = (body.get("data") or {}).get("id")
        s, body = post(CS, "accounts/organization/su/status-requests/review/", {"request_id": rid, "approve": True,
                                                                                "review_note": "Welcome back"})
        org.refresh_from_db()
        check("reactivation approved -> active at once", s == 200 and org.is_active and org.status == "ACTIVE"
              and org.status_reason == "", body)
        check("everyone told the company is active again",
              Notification.objects.filter(recipient=emp.user, event_code="ORGANIZATION_REACTIVATED").exists()
              and Notification.objects.filter(recipient=hr.user, event_code="ORGANIZATION_REACTIVATED").exists())
        send_end_reminders(days=30)
        check("active again: the same reminder is sent",
              Notification.objects.filter(recipient__in=[owner, hr.user], event_code="EMPLOYMENT_ENDING").exists())
        s, body = login(emp.user)
        check("employee can sign in again", s == 200, body)
        s, body = post(CE, "accounts/my-profile/")
        check("my-profile: organization back, status ACTIVE", body["data"]["organization"]
              and body["data"]["organization_status"]["status"] == "ACTIVE", body["data"].get("organization_status"))

        # ================= super admin direct
        post(CO, "accounts/organization/status-request/", {"request_type": "DEACTIVATE",
                                                          "reason": "Short pause for audit"})
        s, body = post(CS, "accounts/organization/su/set-status/", {"organization_id": org.id, "status": "SUSPENDED",
                                                                    "reason": "x"})
        check("direct change needs a reason", s == 400 and "reason" in body.get("errors", {}), body)
        s, body = post(CS, "accounts/organization/su/set-status/", {"organization_id": org.id, "status": "SUSPENDED",
                                                                    "reason": "Payment overdue"})
        org.refresh_from_db()
        check("super admin suspends directly; open request closed", s == 200 and org.status == "SUSPENDED"
              and not OrganizationStatusRequest.objects.filter(organization=org, status="PENDING").exists(), body)
        s, body = login(emp.user)
        check("suspended: sign-in message says deactivated", s == 403 and "deactivated" in body.get("message", ""),
              body)
        s, body = post(CS, "accounts/organization/su/set-status/", {"organization_id": org.id, "status": "SUSPENDED",
                                                                    "reason": "Payment overdue"})
        check("same status again refused", s == 400, body)
        s, body = post(CS, "accounts/organization/list/", {"status": "SUSPENDED", "q": f"B50 {tag}"})
        check("super admin company list can show suspended companies",
              s == 200 and any(o["id"] == org.id and o["status"] == "SUSPENDED" for o in body["data"]), body)
        s, body = post(CS, "accounts/organization/list/")
        check("default company list unchanged (active only)", not any(o["id"] == org.id for o in body["data"]))
        s, body = post(CS, "accounts/organization/detail/", {"id": org.id})
        check("super admin can open a suspended company", s == 200 and body["data"]["status"] == "SUSPENDED", body)
        s, body = post(CS, "accounts/organization/su/set-status/", {"organization_id": org.id, "status": "ACTIVE",
                                                                    "reason": "Payment received"})
        s2, hist = post(CS, "accounts/organization/su/status-history/", {"organization_id": org.id})
        check("super admin reactivates; history has every change", s == 200 and
              [h["to_status"] for h in hist["data"]["history"]] == ["ACTIVE", "SUSPENDED", "ACTIVE", "CLOSED"], hist)

        # ================= older data
        old = Organization(is_active=False, status="ACTIVE")
        check("older inactive companies count as SUSPENDED", org_status.effective_status(old) == "SUSPENDED")
    finally:
        for p in patches:
            p.stop()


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
print(f"\nBatch 50: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
