"""
Batch 48 checks: storage management (super admin only — policies, preview, clean now with the selfie safety
rules, database backups keep-last, auto cleanup, usage scan per category / company, orphan files, log) and
punch reminders (in / out, once a day, leave / no shift / holiday / not joined skipped, night shift, switch).
S3 is mocked (listing + delete). Everything is rolled back. Codes are kept short (MySQL column limits).

    python manage.py shell -c "exec(open('scripts/test_batch48.py').read())"
"""
import sys
import traceback
from datetime import date, datetime, time, timedelta
from unittest import mock
from uuid import uuid4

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


def post(c, url, data=None):
    r = c.post("/" + url, data or {}, format="json")
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from app.accounts.models import DatabaseBackup
    from app.attendance.models import (AttendanceCorrection, AttendancePunch, AttendanceRecord, AttendanceSettings,
                                       EmployeeShiftAssignment, PunchReminder, Shift)
    from app.attendance.reminders import send_punch_reminders
    from app.communications.models import Notification
    from app.payroll.models import PayrollRun
    from app.storage_manager import services as svc
    from app.storage_manager import tasks as stasks
    from app.storage_manager.models import StorageCleanupLog, StoragePolicy, StorageUsageSnapshot
    manual_before = StorageCleanupLog.objects.filter(run_type="MANUAL").count()   # real runs already in the DB
    from app.visitors.models import Visit

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role, su=False):
        n[0] += 1
        return User.objects.create(username=f"b48_{name}_{tag}", email=f"b48_{name}_{tag}@x.test",
                                   mobile=f"48{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title(),
                                   last_name="T", is_superuser=su)

    sup = user("su", admin_role, su=True)
    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B48 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}
    org2 = Organization.objects.create(organization_name=f"B48b {tag}", owner=user("own2", admin_role))

    def employee(name, joining=date(2024, 1, 1)):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B48-{n[0]:02d}-{tag}", user=u,
                                       access_role=roles.get("Employee"), employment_status="ACTIVE",
                                       joining_date=joining)

    def client(u):
        x = APIClient()
        x.force_authenticate(u)
        return x

    CS, CO = client(sup), client(owner)
    now = timezone.now()
    today = timezone.localdate()

    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
    oc.start()
    # background jobs run inline
    d1 = mock.patch.object(stasks.storage_job_task, "delay", side_effect=lambda *a: stasks.storage_job_task(*a))
    d2 = mock.patch.object(stasks.storage_usage_task, "delay", side_effect=lambda *a: stasks.storage_usage_task(*a))
    d1.start()
    d2.start()
    bucket = {}                     # key -> (size, last_modified)  (fake S3)

    def fake_list(prefix=""):
        for k, (size, lm) in sorted(bucket.items()):
            if k.startswith(prefix):
                yield k, size, lm

    def fake_delete(keys):
        # only test files exist in the fake bucket; anything else (real data on your database) is reported as
        # failed and its record is left alone
        gone = {k for k in keys if k in bucket}
        for k in gone:
            bucket.pop(k)
        return gone, len(set(keys) - gone)

    l1 = mock.patch.object(svc, "list_objects", side_effect=fake_list)
    l2 = mock.patch.object(svc, "delete_keys", side_effect=fake_delete)
    l1.start()
    l2.start()
    try:
        # ================= access
        s, body = post(CO, "storage/su/usage/")
        check("company owner refused (super admin only)", s == 403, s)
        s, body = post(CO, "storage/su/policies/")
        check("company owner cannot see policies", s == 403, s)

        # ================= policies
        s, body = post(CS, "storage/su/policies/")
        pol = {p["category"]: p for p in body.get("data", [])}
        check("policies: deletable categories with defaults (10 since batch 59)",
              s == 200 and len(pol) >= 9 and pol["ATTENDANCE_SELFIES"]["retention_days"] == 60
              and pol["ATTENDANCE_SELFIES"]["enabled"] and pol["DB_BACKUPS"]["keep_last"] == 7
              and pol["DB_BACKUPS"]["unit"] == "backups" and pol["WORKLOG_FILES"]["enabled"] is False
              and pol["CHAT_FILES"]["retention_days"] == 180, body)
        s, body = post(CS, "storage/su/policies/", {"policies": [{"category": "ATTENDANCE_SELFIES",
                                                                  "retention_days": 3}]})
        check("policies: fewer than 7 days refused", s == 400 and "ATTENDANCE_SELFIES" in body.get("errors", {}), body)
        s, body = post(CS, "storage/su/policies/", {"policies": [{"category": "EMPLOYEE_FILES", "enabled": True}]})
        check("policies: protected category refused", s == 400, body)
        s, body = post(CS, "storage/su/policies/", {"policies": [
            {"category": "VISITOR_PHOTOS", "retention_days": 30},
            {"category": "DB_BACKUPS", "keep_last": 3}, {"category": "WORKLOG_FILES", "enabled": True}]})
        pol = {p["category"]: p for p in body.get("data", [])}
        check("policies saved", s == 200 and pol["VISITOR_PHOTOS"]["retention_days"] == 30
              and pol["DB_BACKUPS"]["keep_last"] == 3 and pol["WORKLOG_FILES"]["enabled"], body)

        # ================= data: selfies
        DatabaseBackup.objects.all().delete()        # existing backups out of the way (rolled back)
        a = employee("a")
        O = {"organization_id": org.id}

        def punch(day, key, status="INCOMPLETE"):
            rec, _ = AttendanceRecord.objects.get_or_create(organization=org, employee=a, work_date=day,
                                                            defaults={"status": status})
            p = AttendancePunch.objects.create(attendance=rec, punch_type="CHECK_IN",
                                               punched_at=timezone.make_aware(datetime.combine(day, time(9))),
                                               selfie=key)
            bucket[key] = (1000, now - timedelta(days=(today - day).days))
            return rec, p

        _r1, p_old = punch(today - timedelta(days=100), "attendance/selfies/old.jpg")
        _r2, p_new = punch(today - timedelta(days=10), "attendance/selfies/new.jpg")
        r3, p_corr = punch(today - timedelta(days=95), "attendance/selfies/corr.jpg")
        AttendanceCorrection.objects.create(attendance=r3, field_name="STATUS", new_value={"status": "PRESENT"},
                                            reason="x", status="PENDING", requested_by=a.user)
        run_day = today - timedelta(days=80)
        _r4, p_run = punch(run_day, "attendance/selfies/run.jpg")
        PayrollRun.objects.create(organization=org, period_start=run_day - timedelta(days=3),
                                  period_end=run_day + timedelta(days=3), status="GENERATED")

        s, body = post(CS, "storage/su/cleanup/preview/", {"category": "ATTENDANCE_SELFIES", **O})
        check("preview selfies (policy 60 days): only the old one — pending correction / open payroll kept",
              s == 200 and body["data"]["files"] == 1 and body["data"]["sample"] == ["attendance/selfies/old.jpg"]
              and body["data"]["older_than_days"] == 60, body)
        s, body = post(CS, "storage/su/cleanup/preview/", {"category": "ATTENDANCE_SELFIES",
                                                           "organization_id": org2.id})
        check("preview filtered to another company: nothing", s == 200 and body["data"]["files"] == 0, body)
        s, body = post(CS, "storage/su/cleanup/preview/", {"category": "EXPENSE_FILES"})
        check("preview protected category refused", s == 400 and "protected" in body.get("message", ""), body)
        s, body = post(CS, "storage/su/cleanup/preview/", {"category": "ATTENDANCE_SELFIES", "older_than_days": 2})
        check("preview: under 7 days refused", s == 400, body)
        s, body = post(CS, "storage/su/cleanup/run/", {"category": "ATTENDANCE_SELFIES"})
        check("clean now without confirm refused", s == 400 and "confirm" in body.get("errors", {}), body)
        s, body = post(CS, "storage/su/cleanup/run/", {"category": "ATTENDANCE_SELFIES", "confirm": True, **O})
        log = StorageCleanupLog.objects.get(id=body["data"]["id"]) if s == 200 else None
        p_old.refresh_from_db()
        p_corr.refresh_from_db()
        p_run.refresh_from_db()
        p_new.refresh_from_db()
        check("clean now: old selfie deleted, record kept, field emptied",
              log and log.status == "DONE" and log.files_deleted == 1 and log.bytes_freed == 1000
              and not p_old.selfie and "attendance/selfies/old.jpg" not in bucket, body)
        check("clean now: pending-correction / open-payroll / recent selfies kept",
              p_corr.selfie and p_run.selfie and p_new.selfie, (p_corr.selfie, p_run.selfie, p_new.selfie))
        s, body = post(CS, "storage/su/cleanup/run/", {"category": "ATTENDANCE_SELFIES", "older_than_days": 7,
                                                       "confirm": True, **O})
        p_new.refresh_from_db()
        check("clean now older than 7 days: recent (10 days) selfie deleted too", s == 200 and not p_new.selfie,
              body)

        # ================= database backups keep last N
        for i in range(5):
            b = DatabaseBackup.objects.create(file=f"database_backups/full/b{i}.sql", file_size=10,
                                              kind="AUTO")      # batch 60: keep-last-N counts automatic ones
            DatabaseBackup.objects.filter(id=b.id).update(created_at=now - timedelta(days=10 - i))
            bucket[f"database_backups/full/b{i}.sql"] = (10, now - timedelta(days=10 - i))
        s, body = post(CS, "storage/su/cleanup/preview/", {"category": "DB_BACKUPS"})
        check("backups preview: keep last 3 (policy) -> 2", s == 200 and body["data"]["files"] == 2
              and body["data"]["keep_last"] == 3, body)
        s, body = post(CS, "storage/su/cleanup/run/", {"category": "DB_BACKUPS", "confirm": True})
        left = list(DatabaseBackup.objects.filter(file__startswith="database_backups/full/b")
                    .values_list("file", flat=True))
        check("backups: two oldest rows + files deleted", s == 200 and len(left) == 3
              and "database_backups/full/b0.sql" not in left and "database_backups/full/b0.sql" not in bucket,
              left)

        # ================= auto cleanup (visitor photos 30 days, policy)
        v_old = Visit.objects.create(organization=org, visit_code=f"V1{tag}", visitor_name="X", visitor_mobile="1",
                                     purpose="MEETING", photo="visitors/photos/v1.jpg")
        Visit.objects.filter(id=v_old.id).update(created_at=now - timedelta(days=40))
        v_new = Visit.objects.create(organization=org, visit_code=f"V2{tag}", visitor_name="Y", visitor_mobile="2",
                                     purpose="MEETING", photo="visitors/photos/v2.jpg")
        bucket["visitors/photos/v1.jpg"] = (300, now - timedelta(days=40))
        bucket["visitors/photos/v2.jpg"] = (300, now)
        logs = stasks.storage_auto_cleanup_task()
        v_old.refresh_from_db()
        v_new.refresh_from_db()
        vis = next((x for x in logs if x["category"] == "VISITOR_PHOTOS"), {})
        check("auto cleanup: enabled policies run, old visitor photo deleted, new kept",
              vis.get("files") == 1 and not v_old.photo and v_new.photo
              and not any(x["category"] == "SOCIAL_MEDIA_FILES" for x in logs), logs)
        check("auto cleanup: policy last run saved",
              StoragePolicy.objects.get(category="VISITOR_PHOTOS").last_run_files == 1)

        # ================= usage scan
        bucket["employees/profile/replaced.jpg"] = (500, now - timedelta(days=30))     # orphan
        bucket["employees/profile/fresh.jpg"] = (50, now - timedelta(hours=1))         # too new to call orphan
        bucket["misc/unknown.bin"] = (70, now - timedelta(days=30))                    # unknown folder: never orphan
        Employee.objects.filter(id=a.id).update(profile_photo="employees/profile/a.jpg")
        bucket["employees/profile/a.jpg"] = (800, now - timedelta(days=30))
        s, body = post(CS, "storage/su/usage/refresh/")
        check("scan started (runs in background)", s == 200 and body["data"]["status"] == "RUNNING", body)
        s, body = post(CS, "storage/su/usage/")
        latest = body.get("data", {}).get("latest") or {}
        cats = {c["category"]: c for c in latest.get("by_category", [])}
        orgs = {o.get("organization_id"): o for o in latest.get("by_organization", [])}
        check("usage: totals + per category", latest.get("status") == "DONE"
              and latest["total_files"] == len(bucket) and latest["total_bytes"] == sum(v[0] for v in bucket.values())
              and cats["ATTENDANCE_SELFIES"]["files"] == 2 and cats["EMPLOYEE_FILES"]["bytes"] == 1350
              and cats["OTHER"]["files"] == 1 and cats["EMPLOYEE_FILES"]["deletable"] is False, latest)
        check("usage: per company (selfies 2000 + photo 800 + visitor 300)",
              orgs.get(org.id, {}).get("bytes") == 3100 and orgs[org.id]["name"] == org.organization_name, orgs)
        check("usage: one orphan (old, unreferenced, known folder)", latest.get("orphan_files") == 1
              and latest.get("orphan_bytes") == 500, latest)
        StorageUsageSnapshot.objects.create(status="RUNNING", requested_by=sup)
        s, body = post(CS, "storage/su/usage/refresh/")
        check("second scan while one is running refused", s == 400, body)
        s, body = post(CS, "storage/su/usage/")
        check("usage shows the running scan", body["data"]["running"] is not None, body)
        StorageUsageSnapshot.objects.filter(status="RUNNING").update(status="FAILED")
        s, body = post(CS, "storage/su/cleanup/preview/", {"category": "VISITOR_PHOTOS", "older_than_days": 7,
                                                           **O})
        check("preview estimates bytes from the last scan", s == 200 and body["data"]["files"] == 0
              and body["data"]["estimated_bytes"] == 0, body)

        # ================= orphans
        s, body = post(CS, "storage/su/orphans/")
        check("orphans view", s == 200 and body["data"]["files"] == 1
              and body["data"]["sample"] == ["employees/profile/replaced.jpg"], body)
        s, body = post(CS, "storage/su/orphans/delete/")
        check("orphan delete needs confirm", s == 400, body)
        s, body = post(CS, "storage/su/orphans/delete/", {"confirm": True})
        lg = StorageCleanupLog.objects.get(id=body["data"]["id"]) if s == 200 else None
        check("orphans deleted: only old unreferenced in known folders",
              lg and lg.files_deleted == 1 and "employees/profile/replaced.jpg" not in bucket
              and "employees/profile/fresh.jpg" in bucket and "misc/unknown.bin" in bucket
              and "employees/profile/a.jpg" in bucket and "database_backups/full/b4.sql" in bucket, body)

        # ================= log
        s, body = post(CS, "storage/su/logs/", {"run_type": "MANUAL", "page": 1, "page_size": 10})
        check("log: manual runs listed with size + who", s == 200 and body["pagination"]["total"] == manual_before + 3
              and body["data"][0]["started_by_name"] and "size_freed" in body["data"][0], body)
        s, body = post(CS, "storage/su/logs/", {"run_type": "AUTO"})
        check("log: auto runs say System (daily)", s == 200 and body["data"]
              and body["data"][0]["started_by_name"] == "System (daily)", body)
    finally:
        l1.stop()
        l2.stop()
        d1.stop()
        d2.stop()

    # ================= punch reminders
    try:
        st = AttendanceSettings.objects.filter(organization=org).first()
        if st is None:
            from app.attendance.services import get_attendance_settings
            st = get_attendance_settings(org)
        s, body = post(CO, "attendance/settings/")
        check("attendance settings: punch_reminders_enabled on by default",
              s == 200 and body["data"].get("punch_reminders_enabled") is True, body.get("data", {}).keys())
        day_shift = Shift.objects.create(organization=org, name="Day", start_time=time(9), end_time=time(18))
        night = Shift.objects.create(organization=org, name="Night", start_time=time(22), end_time=time(6),
                                     crosses_midnight=True)
        e_in = employee("ein")
        e_out = employee("eout")
        e_leave = employee("elv")
        e_noshift = employee("ens")
        e_new = employee("enew", joining=today + timedelta(days=1))
        e_hol = employee("ehol")
        e_night = employee("enight")
        for e in (e_in, e_out, e_leave, e_new, e_hol):
            EmployeeShiftAssignment.objects.create(organization=org, employee=e, shift=day_shift,
                                                   effective_from=date(2024, 1, 1))
        EmployeeShiftAssignment.objects.create(organization=org, employee=e_night, shift=night,
                                               effective_from=date(2024, 1, 1))
        tz = timezone.get_current_timezone()
        at = lambda d, h, m=0: datetime.combine(d, time(h, m)).replace(tzinfo=tz)
        AttendanceRecord.objects.create(organization=org, employee=e_out, work_date=today, status="INCOMPLETE",
                                        check_in=at(today, 9, 5), scheduled_start=at(today, 9),
                                        scheduled_end=at(today, 18))
        AttendanceRecord.objects.create(organization=org, employee=e_leave, work_date=today, status="ON_LEAVE")
        y = today - timedelta(days=1)
        AttendanceRecord.objects.create(organization=org, employee=e_night, work_date=y, status="INCOMPLETE",
                                        check_in=at(y, 22), scheduled_start=at(y, 22),
                                        scheduled_end=at(today, 6))
        PunchReminder.objects.create(organization=org, employee=e_night, work_date=y, kind="IN")

        def cal(organization=None, target_date=None, shift=None, employee=None, **kw):
            holiday = employee is not None and employee.id == e_hol.id
            return {"date": target_date, "day_type": "HOLIDAY" if holiday else "WORKING_DAY",
                    "is_working_day": not holiday}

        def sent(e, code):
            return Notification.objects.filter(recipient=e.user, event_code=code).count()

        with mock.patch("app.calendar_app.services.get_calendar_day", side_effect=cal):
            send_punch_reminders(organization_ids=[org.id], now=at(today, 9, 20))
            check("before start + 30 min: no reminder", sent(e_in, "PUNCH_IN_REMINDER") == 0)
            r = send_punch_reminders(organization_ids=[org.id], now=at(today, 9, 35))
            check("punch-in reminder 30 min after shift start", sent(e_in, "PUNCH_IN_REMINDER") == 1
                  and "9:00 AM" in Notification.objects.filter(recipient=e_in.user).first().body, r)
            check("no punch-in reminder: punched in / leave / no shift / not joined / holiday",
                  all(sent(e, "PUNCH_IN_REMINDER") == 0 for e in (e_out, e_leave, e_noshift, e_new, e_hol)))
            send_punch_reminders(organization_ids=[org.id], now=at(today, 10, 0))
            check("sent only once a day", sent(e_in, "PUNCH_IN_REMINDER") == 1)
            r = send_punch_reminders(organization_ids=[org.id], now=at(today, 6, 40))
            check("night shift: punch-out reminder for yesterday's shift (ended 6 AM)",
                  sent(e_night, "PUNCH_OUT_REMINDER") == 1, r)
            send_punch_reminders(organization_ids=[org.id], now=at(today, 18, 10))
            check("before end + 30 min: no punch-out reminder", sent(e_out, "PUNCH_OUT_REMINDER") == 0)
            send_punch_reminders(organization_ids=[org.id], now=at(today, 18, 35))
            check("punch-out reminder 30 min after shift end", sent(e_out, "PUNCH_OUT_REMINDER") == 1)
            check("after the shift ended no punch-in reminder for someone new",
                  sent(e_noshift, "PUNCH_IN_REMINDER") == 0)
            e_late = employee("elate")
            EmployeeShiftAssignment.objects.create(organization=org, employee=e_late, shift=day_shift,
                                                   effective_from=date(2024, 1, 1))
            AttendanceRecord.objects.create(organization=org, employee=e_late, work_date=today, status="INCOMPLETE",
                                            check_in=at(today, 9), scheduled_end=at(today, 18))
            send_punch_reminders(organization_ids=[org.id], now=at(today, 23, 0))
            check("more than 4 h after end: no punch-out reminder (session goes to review)",
                  sent(e_late, "PUNCH_OUT_REMINDER") == 0)
            e_off = employee("eoff")
            EmployeeShiftAssignment.objects.create(organization=org, employee=e_off, shift=day_shift,
                                                   effective_from=date(2024, 1, 1))
            s, body = post(CO, "attendance/settings/", {"punch_reminders_enabled": False})
            check("switch off saved", s == 200 and body["data"]["punch_reminders_enabled"] is False, body)
            send_punch_reminders(organization_ids=[org.id], now=at(today, 9, 40))
            check("switch off: no reminders", sent(e_off, "PUNCH_IN_REMINDER") == 0)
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
print(f"\nBatch 48: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
