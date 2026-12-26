"""
Batch 63 checks: late rule (COUNT_RULE: free late days per payroll period, half / full day after; overtime covers
late; old switches still work; carry command), absent-then-punch, attendance file import from any device
(inspect / guess / profiles / preview / merge rules / confirm / undo / device IDs, punch log + daily summary +
ZKTeco attlog), face-only kiosk (index, 1:N match, threshold + margin, branch scope, liveness, code fallback,
undo, config). Face signatures are stubbed except one real OpenCV check; everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch63.py', encoding='utf-8').read())"
"""
import io
import json
import os
import sys
import tempfile
import traceback
from datetime import date, datetime, time, timedelta
from unittest import mock
from uuid import uuid4

import numpy as np
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Branch, Organization, OrganizationMembership, Permission, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

RESULTS = []
TODAY = timezone.localdate()


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {str(detail)[:700]}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, fmt="json"):
    r = c.post("/" + url, data or {}, format=fmt)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def aware(d, hh, mm=0):
    return timezone.make_aware(datetime.combine(d, time(hh, mm)))


def jpeg(name):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), (200, 160, 120)).save(buf, "JPEG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/jpeg")


def run():
    from app.accounts.permission_catalog import PERMISSIONS
    from app.attendance import face_identify as fi
    from app.attendance.models import (AttendanceDevice, AttendanceRecord, AttendanceSettings,
                                       EmployeeShiftAssignment, FaceEmbedding, Shift)
    from app.attendance.services import process_attendance_punch
    from app.attendance.views import hash_device_token
    from app.calendar_app.models import WeeklyOffRule
    from app.communications.models import Notification
    from app.data_import.models import ImportJob
    from app.payroll.models import PayrollSettings
    from app.payroll.services.attendance import compute_attendance_counts

    for code, group, label in PERMISSIONS:
        Permission.objects.get_or_create(code=code, defaults={"group": group, "label": label})
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b63_{name}_{tag}", email=f"b63_{name}_{tag}@x.test",
                                   mobile=f"66{dg}{n[0]:05d}"[:10], role=role, first_name=name.title())

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B63 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    AttendanceSettings.objects.update_or_create(organization=org, defaults={
        "auto_mark_absent": False, "photo_required": False, "location_required": False})
    PayrollSettings.objects.update_or_create(organization=org, defaults={"cycle_start_day": 1})
    br1 = Branch.objects.create(organization=org, name=f"Pune {tag}")
    br2 = Branch.objects.create(organization=org, name=f"Mumbai {tag}")

    def emp(name, branch=br1, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        n[0] += 1
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B63{name.upper()}{tag}", user=u, employment_status="ACTIVE",
                                       joining_date=date(2025, 1, 1), branch=branch, mobile=f"67{dg}{n[0]:05d}"[:10],
                                       **kw)

    A, B, C, Dd = emp("ana"), emp("bob"), emp("cara"), emp("dan")
    M = emp("mia", branch=br2)
    allday = Shift.objects.create(organization=org, name=f"Day {tag}", start_time=time(9, 0), end_time=time(18, 0))
    WeeklyOffRule.objects.create(shift=allday, day_of_week=6, effective_from=date(2020, 1, 1))
    for e in (A, B, C, Dd, M):
        EmployeeShiftAssignment.objects.create(organization=org, employee=e, shift=allday,
                                               effective_from=date(2025, 1, 1))
    CO, CA = client(owner), client(A.user)
    from app.attendance import tasks as atasks
    from app.data_import import tasks as itasks
    # background jobs run inline here (with a reachable Celery broker they would run outside this test's transaction)
    patches = [mock.patch("django.db.transaction.on_commit", side_effect=lambda f, *a, **k: f()),
               mock.patch.object(itasks.run_import_task, "delay", side_effect=lambda *a: itasks.run_import_task(*a)),
               mock.patch.object(atasks.face_index_task, "delay", side_effect=lambda *a: atasks.face_index_task(*a)),
               mock.patch.object(atasks.face_signature_task, "delay",
                                 side_effect=lambda *a: atasks.face_signature_task(*a))]
    for p in patches:
        p.start()
    try:
        # ================= 1. late rule
        ps = PayrollSettings.objects.get(organization=org)
        mon = date(2026, 11, 2)                                      # Monday
        week = [mon + timedelta(days=i) for i in range(5)]
        for i, d in enumerate(week):
            AttendanceRecord.objects.create(organization=org, employee=A, work_date=d, status="PRESENT",
                                            check_in=aware(d, 9, 20), check_out=aware(d, 18 if i != 3 else 19),
                                            late_minutes=20, overtime_minutes=60 if i == 3 else 0)
        ps.late_penalty_mode, ps.late_free_count, ps.late_penalty, ps.overtime_covers_late = "COUNT_RULE", 3, "HALF_DAY", False
        ps.save()
        r = compute_attendance_counts(A, org, week[0], week[-1], ps)
        lr = r["late_rule"]
        check("COUNT_RULE: 3 free -> only the 4th late day is a half day (5th is free again)",
              r["counts"]["half_days"] == 1 and r["counts"]["present_days"] == 4 and lr["penalty_days"] == [week[3]],
              (r["counts"], lr))
        # 10 late days in one cycle -> 4th and 8th; next cycle starts again (left-over days do not carry)
        nov = [d for d in (date(2026, 11, 9) + timedelta(days=i) for i in range(14)) if d.weekday() != 6][:10]
        dec = [d for d in (date(2026, 12, 1) + timedelta(days=i) for i in range(6)) if d.weekday() != 6][:4]
        for d in nov + dec:
            AttendanceRecord.objects.create(organization=org, employee=M, work_date=d, status="PRESENT",
                                            check_in=aware(d, 9, 20), check_out=aware(d, 18), late_minutes=20)
        r10 = compute_attendance_counts(M, org, date(2026, 11, 1), date(2026, 11, 30), ps)["late_rule"]
        rdec = compute_attendance_counts(M, org, date(2026, 12, 1), date(2026, 12, 31), ps)["late_rule"]
        check("10 late days: half day on the 4th and 8th only", r10["penalty_days"] == [nov[3], nov[7]], r10)
        check("new cycle: count starts again, its 4th late day is the half day", rdec["penalty_days"] == [dec[3]],
              rdec)
        ps.overtime_covers_late = True
        ps.late_ot_basis = "SAME_DAY"                                # batch 63c: same-day cancelling
        ps.save()
        r = compute_attendance_counts(A, org, week[0], week[-1], ps)
        check("overtime covers that day's late -> not counted; only day 5 is a half day",
              r["counts"]["half_days"] == 1 and r["late_rule"]["covered_by_overtime"] == [week[3]]
              and r["late_rule"]["penalty_days"] == [week[4]], r["late_rule"])
        ps.late_penalty = "FULL_DAY"
        ps.save()
        r = compute_attendance_counts(A, org, week[0], week[-1], ps)
        check("FULL_DAY penalty -> absent day", r["counts"]["absent_days"] == 1 and r["counts"]["half_days"] == 0,
              r["counts"])
        check("no month offset of late against overtime in COUNT_RULE", ps.adjust_late_with_overtime is False)
        s, b = post(CA, "attendance/my-late/", {"reference": "2026-11"})
        d = b.get("data") or {}
        check("my-late: counts, next penalty and a plain message for the employee", s == 200
              and d.get("mode") == "COUNT_RULE" and d.get("counted_late_days") == 4 and d.get("penalty_count") == 1
              and d.get("free_left") == 3 and d.get("next_late_is_penalty") is False
              and "late 4 times" in d.get("message", "") and "absent day" in d.get("message", ""), d)
        s, b = post(client(M.user), "attendance/my-late/", {"reference": "2026-11"})
        d = b.get("data") or {}
        check("after 10 late days: 2 half days, next late day would not be one (2 more allowed)",
              d.get("penalty_count") == 2 and d.get("free_left") == 1 and "1 more late day allowed" in d.get("message", ""),
              d.get("message"))
        from app.attendance.views import late_message
        check("message when the next late day is a penalty",
              "next late day will count as a half day" in late_message(3, 0, 1, 3, "HALF_DAY"),
              late_message(3, 0, 1, 3, "HALF_DAY"))
        s, b = post(CO, "payroll/settings/", {"late_deduction_enabled": True})
        ps.refresh_from_db()
        check("old switch still accepted: late_deduction_enabled true -> PER_MINUTE",
              s == 200 and ps.late_penalty_mode == "PER_MINUTE" and b["data"]["late_deduction_enabled"] is True, b)
        s, b = post(CO, "payroll/settings/", {"late_penalty_mode": "COUNT_RULE", "late_free_count": 2,
                                              "late_penalty": "HALF_DAY", "overtime_covers_late": True})
        check("new fields saved; old ones read from them", s == 200 and b["data"]["late_penalty_mode"] == "COUNT_RULE"
              and b["data"]["late_free_count"] == 2 and b["data"]["adjust_late_with_overtime"] is False
              and b["data"]["late_deduction_enabled"] is False, b)
        s, b = post(CO, "payroll/settings/", {"late_free_count": 40})
        check("late_free_count 0-31", s == 400, b)
        ps2 = PayrollSettings(organization=org)
        ps2.adjust_late_with_overtime = True
        check("PER_MINUTE / NONE keep the old month offset", ps2.adjust_late_with_overtime is True
              and ps2.late_penalty_mode == "NONE")
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        with open(path, "w", encoding="utf-8") as f:
            json.dump([{"organization_id": org.id, "late_deduction_enabled": True, "adjust_late_with_overtime": True}], f)
        call_command("payroll_late_carry", "--apply", "--file", path, stdout=io.StringIO())
        os.remove(path)
        ps.refresh_from_db()
        check("carry command: old switches -> PER_MINUTE + overtime_covers_late",
              ps.late_penalty_mode == "PER_MINUTE" and ps.overtime_covers_late is True)

        # ================= 2. absent then punch
        noon = aware(TODAY, 12, 0)
        rec = AttendanceRecord.objects.create(organization=org, employee=B, work_date=TODAY, status="ABSENT",
                                              entry_source="MANUAL", manual_note="Marked by HR",
                                              scheduled_start=aware(TODAY, 9), scheduled_end=aware(TODAY, 18))
        with mock.patch("django.utils.timezone.now", return_value=noon):
            att, punch = process_attendance_punch(B, org)
        att.refresh_from_db()
        check("marked absent, then punched in: allowed, day follows the punch", att.id == rec.id
              and att.entry_source == "PUNCH" and att.check_in == noon and "punched in" in att.manual_note, att.manual_note)
        check("HR told", Notification.objects.filter(event_code="ATTENDANCE_ABSENT_THEN_PUNCHED",
                                                     recipient=owner).exists())

        # ================= 3. file import
        AttendanceSettings.objects.filter(organization=org).update(device_import_merge="MERGE")
        Employee.objects.filter(id=A.id).update(biometric_id="101")
        Employee.objects.filter(id=C.id).update(biometric_id="103")
        d1, d2 = date(2026, 11, 16), date(2026, 11, 17)        # Mon, Tue
        AttendanceRecord.objects.create(organization=org, employee=C, work_date=d2, status="PRESENT",
                                        entry_source="MANUAL", check_in=aware(d2, 9), check_out=aware(d2, 18))
        app_rec = AttendanceRecord.objects.create(organization=org, employee=A, work_date=d2, status="PRESENT",
                                                  check_in=aware(d2, 9, 30), check_out=aware(d2, 17, 0))
        fut = TODAY + timedelta(days=5)
        csv_text = ("Attendance log\nAC-No.,Name,Time,State\n"
                    f"101,Ana,16/11/2026 09:05 AM,C/In\n101,Ana,16/11/2026 09:05 AM,C/In\n"
                    f"101,Ana,16/11/2026 06:40 PM,C/Out\n101,Ana,17/11/2026 09:10,C/In\n101,Ana,17/11/2026 18:30,C/Out\n"
                    f"103,Cara,17/11/2026 09:00,C/In\n103,Cara,17/11/2026 18:00,C/Out\n"
                    f"999,Zed Unknown,16/11/2026 09:00,C/In\n101,Ana,{fut:%d/%m/%Y} 09:00,C/In\n")

        def up(name=f"att_{tag}.csv", text=csv_text):
            return SimpleUploadedFile(name, text.encode("utf-8"), content_type="text/csv")
        s, b = post(CO, "attendance/import/inspect/", {"file": up()}, fmt="multipart")
        d = b.get("data") or {}
        check("inspect: header found under a title row, matching guessed, layout recognised", s == 200
              and d.get("shape") == "PUNCH_LOG" and d["mapping"].get("person") == "AC-No."
              and d["mapping"].get("datetime") == "Time" and "ZKTeco" in (d.get("preset") or ""), d)
        s, b = post(CA, "attendance/import/inspect/", {"file": up()}, fmt="multipart")
        check("import needs attendance.correct", s == 403, s)
        s, b = post(CO, "attendance/import/preview/", {"file": up(), "shape": "PUNCH_LOG",
                                                       "mapping": json.dumps(d["mapping"]), "save_profile_name": "Gate"},
                    fmt="multipart")
        job = b.get("data") or {}
        summ = (job.get("attendance") or {}).get("summary") or {}
        days = {(x["employee_code"], x["date"]): x for x in job.get("days") or []}
        check("preview: new day, merge with app punches, manual day kept, future skipped, unknown ID listed",
              s == 201 and summ.get("ADD") == 1 and summ.get("MERGE") == 1 and summ.get("ALREADY_MARKED") == 1
              and summ.get("FUTURE") == 1 and summ.get("UNMATCHED") == 1
              and job["attendance"]["unmatched"][0]["name"] == "Zed Unknown", (s, summ, b.get("errors")))
        ana1 = days.get((A.employee_code, d1.isoformat())) or {}
        check("duplicate punch counted once; first in / last out", ana1.get("punches") == 2
              and ana1.get("in", "").startswith("2026-11-16T09:05") and "18:40" in (ana1.get("out") or ""), ana1)
        mg = days.get((A.employee_code, d2.isoformat())) or {}
        check("merge = earliest in (device 09:10 vs app 09:30) + latest out (device 18:30)",
              "09:10" in (mg.get("in") or "") and "18:30" in (mg.get("out") or ""), mg)
        check("nothing saved before confirm", not AttendanceRecord.objects.filter(employee=A, work_date=d1).exists())
        check("profile saved from the preview", job["attendance"].get("profile_id") is not None)
        s, b = post(CO, "imports/confirm/", {"job_id": job["id"]})
        j = ImportJob.objects.get(id=job["id"])
        r1 = AttendanceRecord.objects.get(employee=A, work_date=d1)
        app_rec.refresh_from_db()
        check("confirm: day added from the device", s == 200 and j.status == "DONE" and j.done_rows == 2
              and r1.entry_source == "DEVICE" and timezone.localtime(r1.check_in).strftime("%H:%M") == "09:05"
              and r1.status in ("PRESENT", "HALF_DAY"), (s, j.status, j.results[:3], r1.status))
        check("app day merged, app punch row kept", timezone.localtime(app_rec.check_in).strftime("%H:%M") == "09:10"
              and timezone.localtime(app_rec.check_out).strftime("%H:%M") == "18:30" and app_rec.entry_source == "PUNCH"
              and app_rec.punches.count() <= 2, (app_rec.check_in, app_rec.check_out))
        s, b = post(CO, "imports/list/", {"kind": "ATTENDANCE"})
        check("import history lists it", s == 200 and any(x["id"] == j.id for x in b.get("data") or []), b)
        s, b = post(CO, "attendance/import/undo/", {"job_id": j.id})
        app_rec.refresh_from_db()
        check("undo: added day removed, merged day back to app times", s == 200 and b["data"]["undone"] == 2
              and not AttendanceRecord.objects.filter(employee=A, work_date=d1).exists()
              and timezone.localtime(app_rec.check_in).strftime("%H:%M") == "09:30", b)
        s, b = post(CO, "attendance/import/undo/", {"job_id": j.id})
        check("undo only once", s == 400, b)

        AttendanceSettings.objects.filter(organization=org).update(device_import_merge="KEEP_APP")
        s, b = post(CO, "attendance/import/preview/", {"file": up(), "profile_id": job["attendance"]["profile_id"]},
                    fmt="multipart")
        check("KEEP_APP: app day skipped; saved profile reused", s == 201
              and b["data"]["attendance"]["summary"].get("APP_PUNCHES") == 1, b.get("data", {}).get("attendance"))
        s, b = post(CO, "attendance/import/preview/", {"file": up(), "profile_id": job["attendance"]["profile_id"],
                                                       "overwrite": "true"}, fmt="multipart")
        check("overwrite needs a reason", s == 400 and "reason" in (b.get("errors") or {}), b)

        # daily summary (register), employee codes, status A, overnight
        reg = ("Emp Code,Att Date,In Time,Out Time,Status\n"
               f"{Dd.employee_code},2026-11-18,21:00,06:00,\n{Dd.employee_code},2026-11-19,,,A\n"
               f"{Dd.employee_code},2026-11-20,,,L\n")
        s, b = post(CO, "attendance/import/inspect/", {"file": up("reg.csv", reg)}, fmt="multipart")
        d = b.get("data") or {}
        check("register layout: daily summary, Y-M-D dates", s == 200 and d.get("shape") == "DAILY_SUMMARY"
              and d.get("date_order") == "YMD" and d["mapping"].get("in_time") == "In Time", d)
        s, b = post(CO, "attendance/import/preview/", {"file": up("reg.csv", reg), "shape": "DAILY_SUMMARY",
                                                       "mapping": json.dumps(d["mapping"]), "date_order": "YMD",
                                                       "match_by": "EMPLOYEE_CODE"}, fmt="multipart")
        sm = b["data"]["attendance"]["summary"]
        dd = {x["date"]: x for x in b["data"]["days"]}
        check("summary: overnight day, A = absent, leave not imported", sm.get("ADD") == 1 and sm.get("ABSENT") == 1
              and sm.get("LEAVE_IN_FILE") == 1 and (dd["2026-11-18"].get("out") or "").startswith("2026-11-19T06:00"), sm)
        post(CO, "imports/confirm/", {"job_id": b["data"]["id"]})
        check("absent day saved from the register", AttendanceRecord.objects.filter(
            employee=Dd, work_date=date(2026, 11, 19), status="ABSENT", entry_source="DEVICE").exists())

        # ZKTeco attlog text (no header)
        attlog = "  101\t2026-11-23 09:01:12\t1\t0\t1\t0\n  101\t2026-11-23 18:02:00\t1\t1\t1\t0\n"
        s, b = post(CO, "attendance/import/inspect/", {"file": up("1_attlog.dat", attlog)}, fmt="multipart")
        d = b.get("data") or {}
        check("ZKTeco attlog .dat without a header is read", s == 200 and d.get("shape") == "PUNCH_LOG"
              and d["mapping"].get("person") == "Device ID" and "ZKTeco" in (d.get("preset") or ""), d)
        s, b = post(CO, "attendance/import/inspect/", {"file": SimpleUploadedFile("old.xls", b"x")}, fmt="multipart")
        check(".xls gets a clear message", s == 400 and "xlsx" in b.get("message", ""), b)

        # device IDs
        s, b = post(CO, "attendance/import/link-ids/", {"links": [{"device_id": "999", "employee_id": B.id},
                                                                   {"device_id": "101", "employee_id": B.id}]})
        B.refresh_from_db()
        check("link unknown IDs to employees (taken ID refused)", s == 200 and B.biometric_id == "999"
              and len(b["data"]["errors"]) == 1, b)
        s, b = post(CO, "employees/update/", {"employee_id": C.id, "biometric_id": "101"})
        check("device ID unique in the company", s == 400 and "biometric_id" in str(b.get("errors")), b)
        s, b = post(CO, "attendance/import/profiles/", {})
        check("profiles list", s == 200 and any(p["name"] == "Gate" for p in b["data"]), b)

        # ================= 4. face-only kiosk
        from app.attendance import face_recognition_opencv_service as fr
        rng = np.random.default_rng(7)
        vec = {e.id: fi._unit(rng.normal(size=128)) for e in (A, B, C, Dd, M)}
        probe = {"ana.jpg": vec[A.id] + 0.05 * fi._unit(rng.normal(size=128)),
                 "mia.jpg": vec[M.id].copy(), "stranger.jpg": fi._unit(rng.normal(size=128)),
                 "between.jpg": fi._unit(vec[A.id] + vec[B.id])}

        def fake_detect(img):
            if isinstance(img, tuple) and img[0] == "emp":
                return vec[img[1]].reshape(1, -1)
            if isinstance(img, tuple) and img[0] == "selfie":
                return probe[img[1]].reshape(1, -1)
            raise fr.FaceVerificationError("No face detected. Look at the camera with your face clearly visible.")
        fpatch = [mock.patch.object(fi, "_photo_image", side_effect=lambda e: ("emp", e.id)),
                  mock.patch.object(fr, "_detect_single_face", side_effect=fake_detect),
                  mock.patch.object(fr, "_read_uploaded_image", side_effect=lambda f: ("selfie", f.name)),
                  mock.patch("app.attendance.services.upload_to_s3", return_value="attendance/selfies/x.jpg")]
        for p in fpatch:
            p.start()
        try:
            for e in (A, B, C, Dd, M):
                Employee.objects.filter(id=e.id).update(profile_photo=f"employees/profile/{e.id}.jpg")
            s, b = post(CO, "attendance/settings/", {"kiosk_face_identify": True, "kiosk_undo_seconds": 30})
            check("switching on builds the face index", s == 200 and FaceEmbedding.objects.filter(
                organization=org, status="OK").count() == 5, (s, FaceEmbedding.objects.filter(organization=org).count()))
            s, b = post(CO, "attendance/face-index/", {})
            check("face index status: all ready", s == 200 and b["data"]["ready"] == 5 and b["data"]["index_ready"], b)
            dev = AttendanceDevice.objects.create(organization=org, branch=br1, name="Gate", device_code=f"K{tag}",
                                                  password="pw")
            tok = "dvc_" + tag
            dev.token_hash = hash_device_token(tok)
            dev.save()
            K = APIClient()
            K.credentials(HTTP_AUTHORIZATION=f"Device {tok}")
            s, b = post(K, "attendance/kiosk/config/", {})
            fc = (b.get("data") or {}).get("face_identify") or {}
            check("kiosk config: face-only on, branch scope, liveness, undo, version", s == 200 and fc.get("enabled")
                  and fc.get("match_scope") == "BRANCH" and fc.get("liveness_required") and fc.get("undo_seconds") == 30
                  and b["data"].get("config_version") and "AUTO" in b["data"]["punch_types"], b)
            noon = aware(TODAY, 12, 0)
            AttendanceRecord.objects.filter(employee=A, work_date=TODAY).delete()
            with mock.patch("django.utils.timezone.now", return_value=noon):
                s, b = post(K, "attendance/kiosk/punch/", {"punch_type": "AUTO", "selfie": jpeg("ana.jpg")}, fmt="multipart")
                check("liveness required", s == 400 and "LIVENESS_REQUIRED" in str(b.get("errors")), b)
                s, b = post(K, "attendance/kiosk/punch/", {"punch_type": "AUTO", "selfie": jpeg("ana.jpg"),
                                                           "liveness_passed": True}, fmt="multipart")
                d = b.get("data") or {}
                check("face alone finds the person and checks in", s == 201 and d["employee"]["id"] == A.id
                      and d["identified"]["by"] == "FACE" and d["punch"]["punch_type"] == "CHECK_IN"
                      and d.get("undo_token"), b)
                tok_undo = d.get("undo_token")
                s, b = post(K, "attendance/kiosk/undo/", {"undo_token": tok_undo})
                check("Not you? -> punch taken back (day removed)", s == 200 and not AttendanceRecord.objects.filter(
                    employee=A, work_date=TODAY).exists(), b)
                s, b = post(K, "attendance/kiosk/undo/", {"undo_token": tok_undo})
                check("undo once", s == 410, b)
                s, b = post(K, "attendance/kiosk/punch/", {"punch_type": "AUTO", "selfie": jpeg("stranger.jpg"),
                                                           "liveness_passed": True}, fmt="multipart")
                check("unknown face: no punch, code fallback offered", s == 422 and "NO_MATCH" in str(b.get("errors"))
                      and b["data"]["code_fallback"] is True, b)
                s, b = post(K, "attendance/kiosk/punch/", {"punch_type": "AUTO", "selfie": jpeg("between.jpg"),
                                                           "liveness_passed": True}, fmt="multipart")
                check("too close to two people: refused", s == 422 and "AMBIGUOUS" in str(b.get("errors")), b)
                s, b = post(K, "attendance/kiosk/punch/", {"punch_type": "AUTO", "selfie": jpeg("mia.jpg"),
                                                           "liveness_passed": True}, fmt="multipart")
                check("branch scope: someone from another branch is not matched here", s == 422, b)
                s, b = post(K, "attendance/kiosk/punch/", {"punch_type": "CHECK_IN", "employee_code": C.employee_code},
                            fmt="multipart")
                check("code still works (fallback on)", s == 201, b)
                AttendanceSettings.objects.filter(organization=org).update(kiosk_code_fallback=False)
                s, b = post(K, "attendance/kiosk/punch/", {"punch_type": "CHECK_IN", "employee_code": Dd.employee_code},
                            fmt="multipart")
                check("fallback off: code refused", s == 400 and "CODE_NOT_ALLOWED" in str(b.get("errors")), b)
                AttendanceSettings.objects.filter(organization=org).update(kiosk_code_fallback=True)
            Employee.objects.get(id=B.id).save()                 # photo unchanged: nothing rebuilt
            e = Employee.objects.get(id=B.id)
            e.profile_photo = f"employees/profile/{B.id}_new.jpg"
            e.save()
            check("new photo -> signature rebuilt", FaceEmbedding.objects.get(employee=B).photo_name.endswith("_new.jpg"))
            e.profile_photo = None
            e.save()
            check("photo removed -> signature deleted", not FaceEmbedding.objects.filter(employee=B).exists())
            e = Employee.objects.get(id=Dd.id)
            e.employment_status = "RESIGNED"
            e.save()
            check("person left -> signature deleted", not FaceEmbedding.objects.filter(employee=Dd).exists())
        finally:
            for p in fpatch:
                p.stop()
        fi.clear(org.id)
        try:
            fi.identify(org, jpeg("blank.jpg"))
            check("real OpenCV: blank image has no face", False, "matched")
        except fi.NoMatch as exc:
            check("real OpenCV models load; blank image -> NO_FACE", exc.reason == "NO_FACE", exc.message)
        s, b = post(CA, "attendance/face-index/", {})
        check("face index needs settings.manage / attendance.correct", s == 403, s)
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
try:
    from app.attendance.face_identify import _CACHE
    _CACHE.clear()
except Exception:
    pass

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\nBatch 63: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
