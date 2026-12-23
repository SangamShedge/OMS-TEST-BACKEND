"""
Batch 59 checks: bulk mark present, manual register, undo, attendance mode, photo / location "check or not",
the attendance block for the apps, payroll counting of manual days; companies without a plan; platform alerts
(alert emails, urgent / overdue tickets, leads, payments, storage, digest); storage clean-up requests; deleting a
data export. Emails go to memory; everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch59.py', encoding='utf-8').read())"
"""
import sys
import traceback
from datetime import date, time, timedelta
from decimal import Decimal
from unittest import mock
from uuid import uuid4

from django.core import mail
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Permission, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

RESULTS = []
D = Decimal
LOCMEM = "django.core.mail.backends.locmem.EmailBackend"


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
    from app.accounts.permission_catalog import PERMISSIONS
    from app.attendance.models import AttendanceRecord, AttendanceSettings, EmployeeShiftAssignment, Shift
    from app.calendar_app.models import CalendarHoliday, WeeklyOffRule
    from app.leave.models import LeaveApplication, LeaveType
    from app.payroll.models import PayrollRun, PayrollSettings
    from app.payroll.services.attendance import compute_attendance_counts
    from app.platform_support import alerts
    from app.platform_support import services as support
    from app.platform_support.models import PlatformTicket
    from app.subscriptions.models import DataExport, DemoRequest, Plan, Subscription
    from app.subscriptions.services import seed_default_plans

    seed_default_plans()
    for code, group, label in PERMISSIONS:
        Permission.objects.get_or_create(code=code, defaults={"group": group, "label": label})
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]

    def user(name, role=emp_role, **kw):
        n[0] += 1
        return User.objects.create(username=f"b59_{name}_{tag}", email=kw.pop("email", f"b59_{name}_{tag}@x.test"),
                                   mobile=f"59{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(), **kw)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B59 {tag}", owner=owner, latitude=D("18.5204"),
                                      longitude=D("73.8567"))
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    AttendanceSettings.objects.update_or_create(organization=org, defaults={"auto_mark_absent": False})

    def emp(name, joining=date(2025, 1, 1), **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B59-{name}-{tag}", user=u, employment_status="ACTIVE",
                                       joining_date=joining, **kw)

    lead_role = AccessRole.objects.create(organization=org, name=f"Lead {tag}")
    for c in ("attendance.correct", "attendance.view_team", "attendance.view_self"):
        lead_role.permissions.add(Permission.objects.get(code=c))
    mgr = emp("mgr", access_role=lead_role)
    e1 = emp("e1", reports_to=mgr)
    e2 = emp("e2", joining=date(2026, 11, 16), reports_to=mgr)
    e3 = emp("e3")                                   # not in mgr's team
    nos = emp("noshift")                             # no shift assigned
    plain = emp("plain")
    CO, CM, CP = client(owner), client(mgr.user), client(plain.user)

    day = Shift.objects.create(organization=org, name=f"Day {tag}", start_time=time(9, 0), end_time=time(18, 0))
    WeeklyOffRule.objects.create(shift=day, day_of_week=6, effective_from=date(2020, 1, 1))     # Sunday
    for e in (mgr, e1, e2, e3, plain):
        EmployeeShiftAssignment.objects.create(organization=org, employee=e, shift=day, effective_from=date(2025, 1, 1))
    CalendarHoliday.objects.create(organization=org, date=date(2026, 11, 10), name="Test holiday", pay_type="PAID")
    lt = LeaveType.objects.create(organization=org, name="Casual", code=f"CL{tag[:3]}", is_paid=True)
    LeaveApplication.objects.create(organization=org, employee=e1, leave_type=lt, start_date=date(2026, 11, 12),
                                    end_date=date(2026, 11, 12), total_days=1, reason="x", status="APPROVED")

    # ================= 1. app block
    s, body = post(CM, "accounts/my-profile/")
    att = (body.get("data") or {}).get("attendance") or {}
    check("my-profile attendance block: PUNCH, can punch, manager can mark, photo / location flags",
          att.get("mode") == "PUNCH" and att.get("can_punch") is True and att.get("can_mark_manual") is True
          and "photo_required" in att and "location_required" in att, att)
    s, body = post(CP, "accounts/my-profile/")
    check("plain employee: can_mark_manual false", body["data"]["attendance"]["can_mark_manual"] is False,
          body["data"].get("attendance"))

    # ================= 2. bulk mark present
    base = {"from_date": "2026-11-01", "to_date": "2026-11-14", "status": "P"}
    s, body = post(CP, "attendance/bulk-mark-present/", {**base, "employee_ids": [e1.id]})
    check("employee without attendance.correct: 403", s == 403, s)
    s, body = post(CM, "attendance/bulk-mark-present/", {**base, "employee_ids": [e3.id]})
    check("team lead cannot mark outside the team", s == 400 and "employee_ids" in body.get("errors", {}), body)
    s, body = post(CO, "attendance/bulk-mark-present/", {**base, "employee_ids": [e1.id, e2.id], "preview": True})
    d = body.get("data") or {}
    reasons = {r["reason"]: r["days"] for r in d.get("skipped_by_reason", [])}
    e1_rows = [r for r in d.get("rows", []) if r["employee_id"] == e1.id and r["result"] == "CREATED"]
    check("preview: e1 10 working days (Sundays, holiday, leave skipped), e2 skipped before joining, nothing saved",
          s == 200 and len(e1_rows) == 10 and reasons.get("WEEKLY_OFF") == 2 + 0 and reasons.get("HOLIDAY") == 1
          and reasons.get("ON_LEAVE") == 1 and reasons.get("NOT_EMPLOYED") == 14
          and not AttendanceRecord.objects.filter(employee=e1, entry_source="BULK").exists(), (len(e1_rows), reasons))
    s, body = post(CO, "attendance/bulk-mark-present/", {**base, "employee_ids": [e1.id]})
    rec = AttendanceRecord.objects.get(employee=e1, work_date=date(2026, 11, 2))
    check("saved: BULK records with shift times 09:00-18:00, 540 min, no late / overtime",
          s in (200, 201) and AttendanceRecord.objects.filter(employee=e1, entry_source="BULK").count() == 10
          and rec.status == "PRESENT" and timezone.localtime(rec.check_in).time() == time(9, 0)
          and timezone.localtime(rec.check_out).time() == time(18, 0) and rec.net_work_minutes == 540
          and rec.overtime_minutes == 0 and rec.late_minutes == 0 and rec.created_by_id == owner.id, rec.__dict__)
    s, body = post(CO, "attendance/bulk-mark-present/", {**base, "employee_ids": [e1.id]})
    check("running again changes nothing (already the same)", body["data"]["counts"]["created"] == 0
          and body["data"]["counts"]["updated"] == 0, body["data"]["counts"])
    s, body = post(CM, "attendance/bulk-mark-present/", {"from_date": "2026-11-16", "to_date": "2026-11-16",
                                                         "status": "HD", "employee_ids": [e2.id]})
    r2 = AttendanceRecord.objects.get(employee=e2, work_date=date(2026, 11, 16))
    check("half day, auto: 09:00-13:30 (half the shift)", r2.status == "HALF_DAY"
          and timezone.localtime(r2.check_out).time() == time(13, 30) and r2.net_work_minutes == 270, r2.__dict__)
    s, body = post(CM, "attendance/bulk-mark-present/", {"from_date": "2026-11-17", "to_date": "2026-11-17",
                                                         "status": "P", "employee_ids": [e2.id], "in_time": "09:45",
                                                         "out_time": "19:30"})
    r3 = AttendanceRecord.objects.get(employee=e2, work_date=date(2026, 11, 17))
    check("given times: late 30 (15 grace), overtime 90, status stays P",
          r3.status == "PRESENT" and r3.late_minutes == 30 and r3.overtime_minutes == 90, r3.__dict__)
    s, body = post(CM, "attendance/bulk-mark-present/", {"from_date": "2026-11-18", "to_date": "2026-11-18",
                                                         "status": "P"})
    own_marked = AttendanceRecord.objects.filter(employee=mgr, work_date=date(2026, 11, 18)).exists()
    check("team lead's own attendance is never marked", s in (200, 201) and not own_marked, body.get("message"))
    s, body = post(CO, "attendance/bulk-mark-present/", {"from_date": "2026-11-02", "to_date": "2026-11-02",
                                                         "status": "P", "employee_ids": [nos.id]})
    check("bulk skips employees with no shift", body["data"]["skipped_by_reason"][0]["reason"] == "NO_SHIFT", body["data"])
    future = timezone.localdate() + timedelta(days=1)
    s, body = post(CO, "attendance/bulk-mark-present/", {"from_date": str(future), "to_date": str(future),
                                                         "status": "P", "employee_ids": [e1.id]})
    check("future dates refused", s == 400, body)

    # punched day + overwrite
    punched = AttendanceRecord.objects.create(
        organization=org, employee=e3, work_date=date(2026, 11, 19), shift=day, status="HALF_DAY",
        check_in=timezone.make_aware(timezone.datetime(2026, 11, 19, 9, 0)),
        check_out=timezone.make_aware(timezone.datetime(2026, 11, 19, 12, 0)), net_work_minutes=180)
    s, body = post(CO, "attendance/bulk-mark-present/", {"from_date": "2026-11-19", "to_date": "2026-11-19",
                                                         "status": "P", "employee_ids": [e3.id]})
    punched.refresh_from_db()
    check("punched day kept", body["data"]["rows"][0]["reason"] == "PUNCHED" and punched.status == "HALF_DAY",
          body["data"]["rows"])
    s, body = post(CO, "attendance/bulk-mark-present/", {"from_date": "2026-11-19", "to_date": "2026-11-19",
                                                         "status": "P", "employee_ids": [e3.id], "overwrite": True})
    check("overwrite needs a reason", s == 400 and "reason" in body.get("errors", {}), body)
    s, body = post(CO, "attendance/bulk-mark-present/", {"from_date": "2026-11-19", "to_date": "2026-11-19",
                                                         "status": "P", "employee_ids": [e3.id], "overwrite": True,
                                                         "reason": "Forgot to punch out"})
    punched.refresh_from_db()
    check("overwrite + reason: replaced, labelled BULK with the reason",
          punched.status == "PRESENT" and punched.entry_source == "BULK" and punched.manual_note == "Forgot to punch out",
          punched.__dict__)

    # payroll lock / draft warning
    PayrollRun.objects.create(organization=org, period_start=date(2026, 10, 1), period_end=date(2026, 10, 31),
                              status="FINALIZED")
    PayrollRun.objects.create(organization=org, period_start=date(2026, 11, 1), period_end=date(2026, 11, 30),
                              status="DRAFT")
    s, body = post(CO, "attendance/bulk-mark-present/", {"from_date": "2026-10-05", "to_date": "2026-10-05",
                                                         "status": "P", "employee_ids": [e3.id]})
    check("finalized payroll month locked", body["data"]["rows"][0]["reason"] == "PAYROLL_FINALIZED", body["data"]["rows"])
    s, body = post(CO, "attendance/bulk-mark-present/", {"from_date": "2026-11-20", "to_date": "2026-11-20",
                                                         "status": "P", "employee_ids": [e3.id]})
    check("draft payroll: regenerate warning", body["data"]["regenerate_payroll"] and body["data"]["warnings"],
          body["data"].get("warnings"))

    # ================= 3. manual register
    s, body = post(CM, "attendance/manual/sheet/", {"date": "2026-11-23"})
    ids = {r["employee_id"] for r in body["data"]["rows"]}
    check("team lead's sheet: own team only, not self", s == 200 and {e1.id, e2.id} <= ids and e3.id not in ids
          and mgr.id not in ids, ids)
    s, body = post(CO, "attendance/manual/sheet/", {"date": "2026-11-12", "employee_ids": [e1.id]})
    row = body["data"]["rows"][0]
    check("sheet shows leave day as locked", row["editable"] is False and row["locked_reason"] == "ON_LEAVE", row)
    rows = [{"employee_id": e1.id, "status": "P"}, {"employee_id": e2.id, "status": "HD", "note": "Left early"},
            {"employee_id": e3.id, "status": "A"}, {"employee_id": nos.id, "status": "P"}]
    s, body = post(CO, "attendance/manual/save/", {"date": "2026-11-23", "rows": rows})
    recs = {r.employee_id: r for r in AttendanceRecord.objects.filter(work_date=date(2026, 11, 23),
                                                                      employee__in=[e1, e2, e3, nos])}
    check("manual save: P / HD / A + no-shift employee with company default times, all MANUAL",
          s == 200 and recs[e1.id].status == "PRESENT" and recs[e2.id].status == "HALF_DAY"
          and recs[e2.id].manual_note == "Left early" and recs[e3.id].status == "ABSENT" and recs[e3.id].check_in is None
          and recs[nos.id].status == "PRESENT" and all(r.entry_source == "MANUAL" for r in recs.values()),
          {k: (v.status, v.entry_source) for k, v in recs.items()})
    s, body = post(CO, "attendance/manual/save/", {"date": "2026-11-23", "rows": [
        {"employee_id": e3.id, "status": "P", "in_time": "10:00", "out_time": "19:00"}]})
    recs[e3.id].refresh_from_db()
    check("register updates its own entry (absent -> present with times)", recs[e3.id].status == "PRESENT"
          and recs[e3.id].late_minutes == 45, recs[e3.id].__dict__)
    s, body = post(CO, "attendance/manual/save/", {"date": "2026-11-23", "rows": [
        {"employee_id": e3.id, "status": "A", "in_time": "10:00", "out_time": "11:00"}]})
    check("absent with times refused", s == 400, body)
    s, body = post(CM, "attendance/manual/save/", {"date": "2026-11-23", "rows": [
        {"employee_id": e3.id, "status": "P"}]})
    check("team lead cannot save outside the team", s == 400 and body.get("errors"), body)

    # ================= 4. payroll counts manual days
    ps = PayrollSettings.objects.filter(organization=org).first() or PayrollSettings.objects.create(
        organization=org, cycle_start_day=1, salary_basis="CALENDAR_DAYS")
    ps.missing_attendance_action = "ABSENT"
    post(CO, "attendance/bulk-mark-present/", {"from_date": "2026-11-15", "to_date": "2026-11-30", "status": "P",
                                               "employee_ids": [e1.id]})
    res = compute_attendance_counts(e1, org, date(2026, 11, 1), date(2026, 11, 30), ps)
    c = res["counts"]
    check("payroll: e1 whole November marked -> no absent days, 1 paid leave, 1 holiday",
          c["absent_days"] == 0 and c["paid_leave_days"] == 1 and c["holiday_days"] == 1 and c["present_days"] >= 23,
          c)
    res2 = compute_attendance_counts(e2, org, date(2026, 11, 16), date(2026, 11, 16), ps)
    check("payroll: manual half day counts as half day", res2["counts"]["half_days"] == 1, res2["counts"])

    # ================= 5. undo
    s, body = post(CO, "attendance/manual/undo/", {"from_date": "2026-11-19", "to_date": "2026-11-23",
                                                   "employee_ids": [e3.id], "preview": True})
    check("undo preview lists the manual days (nothing removed yet)",
          s == 200 and body["data"]["counts"]["removed"] >= 1, body["data"]["counts"])
    s, body = post(CO, "attendance/manual/undo/", {"from_date": "2026-11-01", "to_date": "2026-11-14",
                                                   "employee_ids": [e1.id]})
    check("undo removes BULK days only", body["data"]["counts"]["removed"] == 10
          and not AttendanceRecord.objects.filter(employee=e1, work_date__lte=date(2026, 11, 14),
                                                  entry_source="BULK").exists(), body["data"]["counts"])

    # ================= 6. mode + photo / location
    from app.attendance import services as att_svc
    AttendanceSettings.objects.filter(organization=org).update(attendance_mode="MANUAL")
    try:
        att_svc.process_attendance_punch(e1, org)
        refused = False
    except ValueError as exc:
        refused = "switched off" in str(exc)
    s, body = post(CP, "accounts/my-profile/")
    check("MANUAL mode: punch refused, app told can_punch false",
          refused and body["data"]["attendance"]["mode"] == "MANUAL" and body["data"]["attendance"]["can_punch"] is False,
          body["data"].get("attendance"))
    AttendanceSettings.objects.filter(organization=org).update(attendance_mode="PUNCH", photo_required=False,
                                                               location_required=False)
    allday = Shift.objects.create(organization=org, name=f"All {tag}", start_time=time(0, 0), end_time=time(23, 59))
    p4 = emp("punch")
    EmployeeShiftAssignment.objects.create(organization=org, employee=p4, shift=allday, effective_from=date(2025, 1, 1))
    from django.core.files.uploadedfile import SimpleUploadedFile
    selfie = SimpleUploadedFile("s.jpg", b"\xff\xd8\xff\xe0fakejpeg", content_type="image/jpeg")
    with mock.patch.object(att_svc, "verify_employee_face", side_effect=AssertionError("must not run")), \
            mock.patch.object(att_svc, "upload_to_s3", return_value="attendance/selfies/test.jpg"):
        try:
            a, punch = att_svc.process_attendance_punch(p4, org, latitude=D("18.5300"), longitude=D("73.8600"),
                                                        selfie_file=selfie)
            ok = (punch.selfie.name == "attendance/selfies/test.jpg" and punch.face_verified is False
                  and punch.office_distance_meters and punch.office_distance_meters > 0
                  and "Not checked" in punch.verification_details["face_verification"])
            detail = (punch.selfie.name, punch.office_distance_meters, punch.verification_details)
        except Exception as exc:
            ok, detail = False, repr(exc)
    check("photo / location checks off: photo kept (no face check), distance recorded", ok, detail)

    # ================= 7. companies without a plan
    su = user("su", admin_role, is_superuser=True)
    CS = client(su)
    s, body = post(CS, "subscriptions/su/no-plan/list/", {"search": tag})
    check("companies without a plan: listed with employee count", s == 200
          and any(r["organization_id"] == org.id and r["employees"] >= 6 for r in body["data"]["rows"]), body.get("data"))
    org2 = Organization.objects.create(organization_name=f"B59 two {tag}", owner=user("owner2", admin_role))
    std = Plan.objects.get(code="STANDARD")
    s, body = post(CS, "subscriptions/su/no-plan/assign/", {"organization_ids": [org.id, org2.id], "plan_id": std.id,
                                                            "start": "TRIAL", "trial_days": 15})
    sub = Subscription.objects.get(organization=org)
    check("bulk assign: 15-day Standard trial for both", s == 200 and len(body["data"]["assigned"]) == 2
          and sub.status == "TRIAL" and sub.plan_id == std.id, body)
    s, body = post(CS, "subscriptions/su/no-plan/assign/", {"organization_ids": [org.id], "plan_id": std.id,
                                                            "start": "ACTIVE", "period_end": "2027-01-31"})
    check("a company that has a plan is skipped", body["data"]["skipped"][0]["reason"] == "Already has a plan", body)
    s, body = post(CO, "subscriptions/su/no-plan/list/")
    check("company owner cannot use it", s == 403, s)

    # ================= 8. platform alerts
    s, body = post(CS, "support/su/settings/", {"alert_emails": ["ops@x.test", "bad-address"]})
    check("alert emails validated", s == 400 and "alert_emails" in body.get("errors", {}), body)
    s, body = post(CS, "support/su/settings/", {"alert_emails": ["ops@x.test"], "daily_digest": True})
    check("alert settings saved; default email events include urgent / overdue / lead",
          s == 200 and body["data"]["alert_emails"] == ["ops@x.test"] and body["data"]["daily_digest"] is True
          and {"TICKET_URGENT", "TICKET_OVERDUE", "LEAD_NEW"} <= set(body["data"]["alert_email_events"]), body.get("data"))
    now_commit = mock.patch("django.db.transaction.on_commit", side_effect=lambda f, *a, **k: f())
    with override_settings(EMAIL_BACKEND=LOCMEM), now_commit:
        mail.outbox = []
        support.create_ticket(org, owner, {"subject": "Normal one", "description": "x", "priority": "NORMAL"}, [])
        normal_mails = len(mail.outbox)
        t = support.create_ticket(org, owner, {"subject": "Payroll down", "description": "Cannot run payroll",
                                               "priority": "URGENT"}, [])
        check("urgent ticket emailed to the alert address; normal ticket not (default events)",
              normal_mails == 0 and len(mail.outbox) == 1 and mail.outbox[0].to == ["ops@x.test"]
              and t.number in mail.outbox[0].subject, [m.subject for m in mail.outbox])
        PlatformTicket.objects.filter(id=t.id).update(first_response_due=timezone.now() - timedelta(hours=1))
        mail.outbox = []
        alerts.check_overdue()
        t.refresh_from_db()
        first = [m for m in mail.outbox if t.number in m.subject]
        mail.outbox = []
        alerts.check_overdue()
        again = [m for m in mail.outbox if t.number in m.subject]
        check("overdue ticket: one alert (email + flag), not repeated", len(first) == 1 and not again
              and "FIRST_RESPONSE" in t.overdue_alerts, (len(first), len(again), t.overdue_alerts))
        lead = DemoRequest.objects.create(token=uuid4().hex, company_name=f"Lead {tag}", contact_name="Ravi",
                                          email=f"lead_{tag}@x.test", mobile=f"78{dg}00001", status="NEW",
                                          follow_up_on=timezone.localdate())
        mail.outbox = []
        from app.subscriptions.leads import _tell_admins
        _tell_admins(lead)
        check("new lead emailed", any(lead.company_name in m.subject for m in mail.outbox), [m.subject for m in mail.outbox])
        mail.outbox = []
        alerts.lead_follow_ups()
        check("lead follow-up due today: reminder", any("follow-up" in m.subject for m in mail.outbox),
              [m.subject for m in mail.outbox])
        from app.subscriptions import billing
        from app.subscriptions.models import Invoice, Payment
        inv = billing.create_invoice(org, "NEW", [{"description": "x", "quantity": 1, "rate": "100", "amount": "100"}],
                                     plan=std)
        pay = Payment.objects.create(organization=org, invoice=inv, method="RAZORPAY", amount=inv.total)
        mail.outbox = []
        billing.payment_failed(pay, "Card declined")
        check("payment failed: platform alert email", any("Payment failed" in m.subject for m in mail.outbox),
              [m.subject for m in mail.outbox])
        from app.subscriptions import services as sub_svc
        real = sub_svc.storage_for
        mail.outbox = []
        with mock.patch.object(sub_svc, "storage_for",
                               side_effect=lambda o: {"bytes": 95 * 1048576, "quota_mb": 100} if o.id == org.id
                               else {"bytes": 0, "quota_mb": 100}):
            from app.communications.models import Notification
            before = Notification.objects.filter(recipient=owner, event_code="STORAGE_NEAR_QUOTA").count()
            alerts.storage_warnings()
            after = Notification.objects.filter(recipient=owner, event_code="STORAGE_NEAR_QUOTA").count()
        check("storage 95 %: company admin notified (super admins in-app)", after == before + 1, (before, after))
        mail.outbox = []
        alerts.digest()
        check("daily digest email", any("Daily summary" in m.subject for m in mail.outbox), [m.subject for m in mail.outbox])

    # ================= 9. storage clean-up request
    s, body = post(CO, "subscriptions/storage/request-cleanup/")
    codes = [t_["code"] for t_ in body["data"]["types"]]
    check("clean-up options: deletable types only", s == 200 and "ATTENDANCE_SELFIES" in codes
          and "EMPLOYEE_FILES" not in codes and "DATA_EXPORTS" in codes, codes)
    s, body = post(CO, "subscriptions/storage/request-cleanup/", {"types": ["EMPLOYEE_FILES"], "older_than_days": 90})
    check("protected type refused", s == 400 and "types" in body.get("errors", {}), body)
    s, body = post(CO, "subscriptions/storage/request-cleanup/", {"types": ["ATTENDANCE_SELFIES"], "older_than_days": 3})
    check("fewer than 7 days refused", s == 400 and "older_than_days" in body.get("errors", {}), body)
    s, body = post(CO, "subscriptions/storage/request-cleanup/", {"types": ["ATTENDANCE_SELFIES", "CHAT_FILES"],
                                                                 "older_than_days": 90, "note": "Space is low"})
    tk = PlatformTicket.objects.filter(id=(body.get("data") or {}).get("ticket_id")).first()
    check("request -> platform support ticket STORAGE with the details", s == 201 and tk and tk.category == "STORAGE"
          and tk.request_details["types"] == ["ATTENDANCE_SELFIES", "CHAT_FILES"]
          and tk.request_details["older_than_days"] == 90, body)
    s, body = post(CS, "support/su/tickets/detail/", {"ticket_id": tk.id})
    prev = (body.get("data") or {}).get("cleanup_preview") or []
    check("super admin ticket detail: ready clean-up preview for that company",
          s == 200 and len(prev) == 2 and prev[0]["run_with"]["organization_id"] == org.id, prev)

    # ================= 10. data export delete
    from app.subscriptions import dataprivacy
    ex = DataExport.objects.create(organization=org, status="DONE", file_key=f"exports/org_{org.id}/x.zip",
                                   finished_at=timezone.now(), requested_by=owner)
    s, _ = post(client(e1.user), "subscriptions/data-export/delete/", {"export_id": ex.id})
    check("only the owner deletes an export", s == 403, s)
    with mock.patch.object(dataprivacy, "delete_files", return_value=(1, [])) as dele:
        s, body = post(CO, "subscriptions/data-export/delete/", {"export_id": ex.id})
    ex.refresh_from_db()
    check("owner deletes the export now: file removed, status DELETED", s == 200 and ex.status == "DELETED"
          and ex.file_key == "" and dele.called, (s, ex.status))
    s, body = post(CO, "subscriptions/data-export/download/", {"export_id": ex.id})
    check("deleted export cannot be downloaded", s == 404, s)
    ex2 = DataExport.objects.create(organization=org, status="EXPIRED", file_key="", requested_by=owner)
    s, body = post(CS, "subscriptions/su/data-export/delete/", {"export_id": ex2.id})
    check("super admin can delete one too", s == 200, body)
    from app.storage_manager.services import DELETABLE, SPEC
    check("storage category 'Company data exports' (deletable)", "DATA_EXPORTS" in DELETABLE
          and SPEC["DATA_EXPORTS"]["prefixes"] == ("exports/",), SPEC.get("DATA_EXPORTS"))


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
print(f"\nBatch 59: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
