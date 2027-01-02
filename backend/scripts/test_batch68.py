"""
Batch 68 checks: kiosk offline (config, heartbeat, staff list, sync + merge + review), device settings from the admin
website and the kiosk (PIN), block and wipe, group photo / session (online + offline), face files moved to face/,
maintenance notices (503 MODULE_MAINTENANCE, system status), SERVICE_DOWN. Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch68.py', encoding='utf-8').read())"
"""
import base64
import json
import sys
import traceback
from datetime import date, datetime, time, timedelta
from unittest import mock
from uuid import uuid4

import numpy as np
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {str(detail)[:700]}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, fmt="json"):
    r = c.post("/" + url.lstrip("/"), data or {}, format=fmt)
    try:
        body = r.json()
    except Exception:                                          # noqa: BLE001
        body = {}
    return r.status_code, body


def run():
    from app.accounts.models import Organization, OrganizationMembership, Permission, Role, User
    from app.accounts.permission_catalog import PERMISSIONS
    from app.accounts.services import seed_organization_defaults
    from app.attendance.face import identify as fi
    from app.attendance.models import AttendanceSettings, EmployeeShiftAssignment, FaceEmbedding, Shift
    from app.employees.models import Employee
    from app.payroll.models import PayrollSettings

    for code, group, label in PERMISSIONS:
        Permission.objects.get_or_create(code=code, defaults={"group": group, "label": label})
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]
    tz = timezone.get_current_timezone()

    def user(name, **kw):
        n[0] += 1
        return User.objects.create(username=f"b68_{name}_{tag}", email=f"b68_{name}_{tag}@x.test",
                                   mobile=f"68{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(), **kw)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    owner = user("owner")
    org = Organization.objects.create(organization_name=f"B68 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    AttendanceSettings.objects.update_or_create(organization=org, defaults={
        "auto_mark_absent": False, "photo_required": False, "location_required": False,
        "kiosk_face_identify": True, "kiosk_match_scope": "COMPANY"})
    PayrollSettings.objects.update_or_create(organization=org, defaults={"cycle_start_day": 1})
    shift = Shift.objects.create(organization=org, name=f"Day {tag}", start_time=time(9), end_time=time(18))

    def emp(name, joined=date(2025, 1, 1)):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        n[0] += 1
        e = Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                    employee_code=f"B68{name.upper()}{tag}", user=u, employment_status="ACTIVE",
                                    joining_date=joined, mobile=f"69{dg}{n[0]:05d}"[:10])
        EmployeeShiftAssignment.objects.create(organization=org, employee=e, shift=shift, effective_from=date(2024, 1, 1))
        Employee.objects.filter(pk=e.pk).update(profile_photo=f"emp/{name}_{tag}.jpg")
        v = np.random.rand(128).astype(np.float32)
        FaceEmbedding.objects.update_or_create(employee=e, defaults={
            "organization": org, "vector": (v / np.linalg.norm(v)).tobytes(), "photo_name": f"emp/{name}_{tag}.jpg",
            "status": "OK"})
        e.refresh_from_db()
        return e

    E1, E2, E3 = emp("ana"), emp("bob"), emp("cai")
    NEW = emp("neo", joined=timezone.localdate() + timedelta(days=30))
    by_name = {f"{e.first_name.lower()}.jpg": e.id for e in (E1, E2, E3, NEW)}

    def fake_identify(organization, selfie, branch_id=None, threshold=0.45, margin=0.06):
        name = (getattr(selfie, "name", "") or "").split("/")[-1]
        if name == "down.jpg":
            raise fi.NoMatch("Face check is not available right now.", "SERVICE_DOWN")
        if name not in by_name:
            raise fi.NoMatch("Face not recognised.", "NO_MATCH", {"score": 0.2})
        return by_name[name], 0.81, 0.3

    patches = [mock.patch("django.db.transaction.on_commit", side_effect=lambda f, *a, **k: f()),
               mock.patch.object(fi, "identify", side_effect=fake_identify),
               mock.patch("common.s3_utils.upload_to_s3", side_effect=lambda file, folder: f"{folder}/{file.name}"),
               mock.patch("app.attendance.services.upload_to_s3",
                          side_effect=lambda file, folder: f"{folder}/{file.name}")]
    for p in patches:
        p.start()
    try:
        _run(locals())
    finally:
        for p in reversed(patches):
            p.stop()


def _run(ctx):
    from app.accounts.models import Organization
    from app.attendance.models import (AttendanceDevice, AttendancePunch, AttendanceRecord, AttendanceSettings,
                                       KioskGroupCapture, KioskOfflinePunch)
    from app.attendance.views import hash_device_token
    from app.communications.models import Notification
    from app.payroll.models import PayrollRun
    from app.subscriptions import maintenance
    org, owner, E1, E2, E3, NEW, tz = ctx["org"], ctx["owner"], ctx["E1"], ctx["E2"], ctx["E3"], ctx["NEW"], ctx["tz"]
    client, user = ctx["client"], ctx["user"]
    CO = client(owner)
    AttendanceSettings.objects.filter(organization=org).update(kiosk_offline_enabled=True, kiosk_group_enabled=True)

    # ---------------------------------------------------------------- 0. face files moved
    import importlib
    ok = True
    for old in ("face_identify", "face_recognition_service", "face_recognition_opencv_service"):
        try:
            importlib.import_module(f"app.attendance.{old}")
            ok = False
        except ImportError:
            pass
    from app.attendance.face import engine, service
    check("face files live in attendance/face/ (old modules gone, model files still found)",
          ok and engine.DETECTOR_MODEL.parent.name == "models" and engine.DETECTOR_MODEL.parent.parent.name == "attendance"
          and service.ENGINES["opencv"] == "app.attendance.face.engine")

    # ---------------------------------------------------------------- 1. company settings
    s, b = post(CO, "attendance/settings/", {"kiosk_group_max_faces": 11})
    s2, b2 = post(CO, "attendance/settings/", {"kiosk_offline_max_hours": 30})
    check("company caps validated (group 2-10, offline 1-24 h)", s == 400 and s2 == 400, (s, s2))
    AttendanceSettings.objects.filter(organization=org).update(kiosk_face_identify=False)
    s, b = post(CO, "attendance/settings/", {"kiosk_offline_enabled": True})
    check("offline needs face identification on", s == 400 and "kiosk_offline_enabled" in str(b), b)
    AttendanceSettings.objects.filter(organization=org).update(kiosk_face_identify=True)

    dev = AttendanceDevice.objects.create(organization=org, name="Gate", device_code=f"K68{ctx['tag']}".upper(),
                                          password="x", token_hash=hash_device_token("dvc_b68"))
    K = APIClient()
    K.credentials(HTTP_AUTHORIZATION="Device dvc_b68")

    # ---------------------------------------------------------------- 2. config + heartbeat
    s, b = post(K, "attendance/kiosk/config/")
    d = b.get("data") or {}
    check("config: offline on (24 h limit, valid_until), group, device, model, roster_version, heartbeat 300",
          s == 200 and d["offline"]["enabled"] and d["offline"]["hours"] == 24 and d["offline"]["valid_until"]
          and d["group"]["allowed"] and d["device"]["effective"]["kiosk_mode"] == "SINGLE"
          and d["face_identify"]["model"]["version"] and d["roster_version"] and d["heartbeat_seconds"] == 300
          and d["app_defaults"]["max_queue"] == 2000, d)
    v1 = d.get("config_version")
    s, b = post(K, "attendance/kiosk/heartbeat/", {"app_version": "2.0.1", "pending_count": 3, "face_ms": 40,
                                                   "phone_model": "Pixel 7", "storage_free_mb": "900"})
    dev.refresh_from_db()
    hb = b.get("data") or {}
    check("heartbeat: health saved, phone speed 40 ms -> suggests 12 faces, versions + maintenance back",
          s == 200 and dev.health.get("pending_count") == 3 and dev.health.get("storage_free_mb") == 900
          and dev.suggested_faces == 12 and hb.get("wipe") is False and "maintenance" in hb
          and hb.get("config_version") != v1, (s, dev.health, dev.suggested_faces, hb))

    # ---------------------------------------------------------------- 3. staff list
    s, b = post(K, "attendance/kiosk/roster/")
    r = b.get("data") or {}
    sig = next((p for p in r.get("employees", []) if p["id"] == E1.id), {})
    check("staff list: full first time, signatures (128 float32), ids, model",
          s == 200 and r["full"] and set(r["ids"]) >= {E1.id, E2.id, E3.id}
          and len(base64.b64decode(sig.get("signature", ""))) == 512 and r["model"]["version"], (s, r.get("ids")))
    cursor = r.get("cursor")
    cur = cursor.isoformat() if hasattr(cursor, "isoformat") else cursor
    s, b = post(K, "attendance/kiosk/roster/", {"since": cur, "model_version": r["model"]["version"]})
    r2 = b.get("data") or {}
    check("staff list since cursor: no changes -> no people, ids still full",
          s == 200 and not r2["full"] and r2["employees"] == [] and set(r2["ids"]) == set(r["ids"]), r2)
    E2.last_name = "Renamed"
    E2.save()
    s, b = post(K, "attendance/kiosk/roster/", {"since": cur, "model_version": r["model"]["version"]})
    r3 = b.get("data") or {}
    check("staff list: only the changed person; a different model version -> full list",
          [p["id"] for p in r3["employees"]] == [E2.id]
          and post(K, "attendance/kiosk/roster/", {"since": cur, "model_version": "old"})[1]["data"]["full"], r3)

    # ---------------------------------------------------------------- 4. device settings (admin website) + kiosk PIN
    s, b = post(CO, "attendance/device/settings/", {"device_id": dev.id})
    check("admin device settings: same fields + effective + company caps", s == 200
          and set(b["data"]["settings"]) == {"kiosk_mode", "max_faces", "session_seconds", "session_max_faces",
                                             "offline_enabled", "offline_hours"} and not b["data"]["pin_set"], b)
    s, b = post(CO, "attendance/device/settings/", {"device_id": dev.id, "kiosk_mode": "GROUP_PHOTO", "max_faces": 8})
    check("max faces above the company cap (5) refused", s == 400 and "max_faces" in b.get("errors", {}), b)
    s, b = post(CO, "attendance/device/settings/", {"device_id": dev.id, "admin_pin": "12a"})
    check("PIN 4-8 digits", s == 400 and "admin_pin" in b.get("errors", {}), b)
    s, b = post(K, "attendance/kiosk/settings/", {"pin": "1234"})
    check("kiosk admin screen without a PIN set -> 403 NO_PIN", s == 403 and "NO_PIN" in str(b), (s, b))
    s, b = post(CO, "attendance/device/settings/", {"device_id": dev.id, "kiosk_mode": "GROUP_PHOTO", "max_faces": 4,
                                                    "admin_pin": "2468"})
    check("admin saves mode / faces / PIN", s == 200 and b["data"]["pin_set"] and b["data"]["effective"]["max_faces"] == 4
          and b["data"]["effective"]["kiosk_mode"] == "GROUP_PHOTO", b)
    s, b = post(K, "attendance/kiosk/settings/", {"pin": "2468", "offline_hours": 12})
    dev.refresh_from_db()
    check("kiosk admin screen with the PIN changes the same fields", s == 200 and dev.offline_hours == 12
          and b["data"]["settings"]["offline_hours"] == 12, b)
    s, b = post(K, "attendance/kiosk/settings/", {"pin": "2468", "offline_hours": 30})
    check("kiosk screen uses the same checks (offline hours <= company 24)", s == 400, b)
    codes = [post(K, "attendance/kiosk/settings/", {"pin": "0000"})[0] for _ in range(5)]
    s, b = post(K, "attendance/kiosk/settings/", {"pin": "2468"})
    check("5 wrong PINs -> locked (423)", codes[:4] == [403] * 4 and s == 423, (codes, s))
    AttendanceDevice.objects.filter(pk=dev.pk).update(pin_locked_until=None, pin_failed=0, offline_hours=24)
    dev.refresh_from_db()

    # ---------------------------------------------------------------- 5. sync + merge
    now = timezone.now()
    D = timezone.localdate() - timedelta(days=1)

    def at(day, h, m=0):
        return timezone.make_aware(datetime.combine(day, time(h, m)), tz)

    def item(cid, e, when, anchor=True, **kw):
        it = {"client_id": cid, "employee_id": e.id if e else 999999, "device_time": when.isoformat(),
              "liveness_passed": True, "score": 0.8}
        if anchor:
            it.update(anchor_server_time=(when - timedelta(hours=1)).isoformat(), elapsed_ms=3600000)
        it.update(kw)
        return it

    def sync(items, files=None):
        data = {"items": json.dumps(items)}
        for k, f in (files or {}).items():
            data[k] = f
        s, b = post(K, "attendance/kiosk/sync/", data, fmt="multipart")
        return s, b, {x["client_id"]: x for x in (b.get("data") or {}).get("results", [])}

    def photo(name):
        return SimpleUploadedFile(name, b"\xff\xd8jpeg", content_type="image/jpeg")

    # the case asked about: offline check-in 9:00 (not synced), mobile punch at 18:00 saved as check-in
    rec = AttendanceRecord.objects.create(organization=org, employee=E1, work_date=D, shift=shift_of(E1, D),
                                          status="INCOMPLETE", check_in=at(D, 18), scheduled_start=at(D, 9),
                                          scheduled_end=at(D, 18))
    mob = AttendancePunch.objects.create(attendance=rec, punch_type="CHECK_IN", punched_at=at(D, 18),
                                         verification_status="VERIFIED", verification_details={"source": "APP"})
    s, b, res = sync([item("c1", E1, at(D, 9))], {"selfie_c1": photo("ana.jpg")})
    rec.refresh_from_db()
    mob.refresh_from_db()
    new = AttendancePunch.objects.filter(attendance=rec, punch_type="CHECK_IN").first()
    check("kiosk 9:00 + mobile 18:00 (saved as check-in): mobile becomes check-out, 9:00 the check-in",
          s == 200 and res["c1"]["status"] == "APPLIED" and rec.check_in == at(D, 9) and rec.check_out == at(D, 18)
          and mob.punch_type == "CHECK_OUT" and new and new.verification_details.get("source") == "KIOSK_OFFLINE"
          and new.selfie.name.endswith("ana.jpg") and rec.status in ("PRESENT", "HALF_DAY")
          and "Reordered by kiosk sync" in rec.manual_note, (res, rec.check_in, rec.check_out, mob.punch_type,
                                                              rec.status, rec.manual_note))
    check("employee told: 'Attendance for .. updated from kiosk: In 09:00, Out 18:00'",
          Notification.objects.filter(recipient=E1.user, event_code="ATTENDANCE_KIOSK_SYNC",
                                      body__contains="In 09:00, Out 18:00").exists())
    s, b, res = sync([item("c1", E1, at(D, 9))])
    check("same client_id again -> first result, nothing added", res["c1"]["repeat"] and res["c1"]["status"] == "APPLIED"
          and AttendancePunch.objects.filter(attendance=rec).count() == 2, res)
    s, b, res = sync([item("c2", E1, at(D, 9, 1)), item("c3", E1, at(D, 12))],
                     {"selfie_c2": photo("ana.jpg"), "selfie_c3": photo("ana.jpg")})
    check("within 2 min -> DUPLICATE SAME_TIME; between in and out -> DUPLICATE MIDDLE_PUNCH",
          res["c2"]["reason"] == "SAME_TIME" and res["c3"]["status"] == "DUPLICATE"
          and res["c3"]["reason"] == "MIDDLE_PUNCH", res)
    s, b, res = sync([item("c4", E1, at(D, 18, 30))], {"selfie_c4": photo("ana.jpg")})
    rec.refresh_from_db()
    row = KioskOfflinePunch.objects.get(device=dev, client_id="c4")
    check("later than the check-out -> new check-out; old one kept in the sync history",
          res["c4"]["status"] == "APPLIED" and rec.check_out == at(D, 18, 30)
          and row.details["changes"]["superseded"][0]["source"] == "APP"
          and AttendancePunch.objects.filter(attendance=rec).count() == 2, (res, row.details))

    # HR-entered day -> review, approve applies
    rec2 = AttendanceRecord.objects.create(organization=org, employee=E2, work_date=D, status="PRESENT",
                                           entry_source="MANUAL", check_in=at(D, 10), check_out=at(D, 17),
                                           scheduled_start=at(D, 9), scheduled_end=at(D, 18))
    s, b, res = sync([item("c5", E2, at(D, 9, 5))], {"selfie_c5": photo("bob.jpg")})
    rec2.refresh_from_db()
    check("day entered by hand -> REVIEW MANUAL_DAY, day unchanged",
          res["c5"]["status"] == "REVIEW" and res["c5"]["reason"] == "MANUAL_DAY" and rec2.check_in == at(D, 10), res)
    rid = res["c5"]["offline_punch_id"]
    s, b = post(CO, "attendance/kiosk-sync/decide/", {"id": rid, "action": "REJECT"})
    check("reject needs a reason", s == 400, b)
    s, b = post(CO, "attendance/kiosk-sync/decide/", {"ids": [rid], "action": "APPROVE"})
    rec2.refresh_from_db()
    check("HR approves -> applied (earliest in)", s == 200 and b["data"][0]["ok"] and rec2.check_in == at(D, 9, 5)
          and KioskOfflinePunch.objects.get(pk=rid).status == "APPLIED", b)

    # clock checks
    s, b, res = sync([item("c6", E3, at(D, 9), anchor=False)], {"selfie_c6": photo("cai.jpg")})
    check("no clock anchor (phone restarted) -> REVIEW CLOCK_UNVERIFIED", res["c6"]["reason"] == "CLOCK_UNVERIFIED", res)
    wrong = item("c7", E3, at(D, 9, 30), device_time=at(D, 11, 30).isoformat())
    s, b, res = sync([wrong], {"selfie_c7": photo("cai.jpg")})
    r7 = KioskOfflinePunch.objects.get(device=dev, client_id="c7")
    check("phone clock changed: anchor + elapsed used (9:30, not 11:30), flagged CLOCK_CHANGED",
          res["c7"]["status"] == "APPLIED" and r7.taken_at == at(D, 9, 30) and "CLOCK_CHANGED" in r7.flags, (res, r7.flags))
    fut = now + timedelta(hours=3)
    s, b, res = sync([item("c8", E3, fut), item("c9", E3, now - timedelta(days=10))],
                     {"selfie_c8": photo("cai.jpg"), "selfie_c9": photo("cai.jpg")})
    check("future time -> CLOCK_SUSPECT; 10 days late -> LATE_SYNC (deadline 7)",
          res["c8"]["reason"] == "CLOCK_SUSPECT" and res["c9"]["reason"] == "LATE_SYNC", res)
    far = {"client_id": "c10", "employee_id": E3.id, "device_time": at(D, 14).isoformat(), "liveness_passed": True,
           "anchor_server_time": (at(D, 14) - timedelta(hours=30)).isoformat(), "elapsed_ms": 30 * 3600000}
    s, b, res = sync([far], {"selfie_c10": photo("cai.jpg")})
    check("taken after the offline limit (30 h > 24 h) -> OUTSIDE_OFFLINE_WINDOW",
          res["c10"]["reason"] == "OUTSIDE_OFFLINE_WINDOW", res)

    # face / liveness / people
    D2 = D - timedelta(days=1)
    s, b, res = sync([item("f1", E3, at(D2, 9)), item("f2", E3, at(D2, 9, 10), liveness_passed=False),
                      item("f3", E3, at(D2, 9, 20)), item("f4", None, at(D2, 9, 30)),
                      item("f5", NEW, at(D2, 9, 40)), item("f6", E3, at(D2, 9, 50))],
                     {"selfie_f2": photo("cai.jpg"), "selfie_f3": photo("bob.jpg"), "selfie_f4": photo("x.jpg"),
                      "selfie_f5": photo("neo.jpg"), "selfie_f6": photo("down.jpg")})
    check("no photo -> NO_PHOTO; liveness failed -> NO_LIVENESS; matched someone else -> FACE_MISMATCH",
          res["f1"]["reason"] == "NO_PHOTO" and res["f2"]["reason"] == "NO_LIVENESS"
          and res["f3"]["reason"] == "FACE_MISMATCH", res)
    check("unknown person -> REJECTED; not employed yet -> REJECTED NOT_EMPLOYED; face service down -> review",
          res["f4"]["status"] == "REJECTED" and res["f5"]["reason"] == "NOT_EMPLOYED"
          and res["f5"]["status"] == "REJECTED" and res["f6"]["reason"] == "FACE_SERVICE_DOWN", res)
    s, b, res = sync([{"client_id": "bad1"}, {"client_id": "", "device_time": "x"}])
    check("unreadable items -> INVALID (not kept)", res["bad1"]["status"] == "INVALID"
          and not KioskOfflinePunch.objects.filter(client_id="bad1").exists(), res)

    # finalised payroll
    D3 = D - timedelta(days=3)
    PayrollRun.objects.create(organization=org, period_start=D3, period_end=D3, status="FINALIZED",
                              **run_extra(PayrollRun))
    s, b, res = sync([item("p1", E3, at(D3, 9))], {"selfie_p1": photo("cai.jpg")})
    s2, b2 = post(CO, "attendance/kiosk-sync/decide/", {"id": res["p1"]["offline_punch_id"], "action": "APPROVE"})
    check("payroll finalised -> REVIEW, and approving is refused", res["p1"]["reason"] == "PAYROLL_FINALIZED"
          and s2 == 200 and not b2["data"][0]["ok"] and "finalised" in b2["data"][0]["message"], (res, b2))

    # finished day with one punch / stale day fixed by a later check-out
    D4 = D - timedelta(days=4)
    s, b, res = sync([item("o1", E3, at(D4, 9))], {"selfie_o1": photo("cai.jpg")})
    r4 = AttendanceRecord.objects.get(employee=E3, work_date=D4)
    check("one offline punch on a finished day -> day PENDING_REVIEW (HR adds the missing time)",
          res["o1"]["status"] == "APPLIED" and r4.status == "PENDING_REVIEW", (res, r4.status))
    s, b, res = sync([item("o2", E3, at(D4, 18, 5))], {"selfie_o2": photo("cai.jpg")})
    r4.refresh_from_db()
    check("later check-out for that day -> fixed (present)", res["o2"]["status"] == "APPLIED"
          and r4.check_out == at(D4, 18, 5) and r4.status == "PRESENT", (res, r4.status))

    # review list
    s, b = post(CO, "attendance/kiosk-sync/list/", {"status": "REVIEW", "page": 1})
    check("review list: filter, counts, reasons, selfie, pagination", s == 200 and b["data"]
          and all(x["status"] == "REVIEW" for x in b["data"]) and b["counts"]["REVIEW"] >= 5
          and "MANUAL_DAY" in b["reasons"] and b.get("pagination"), (s, b.get("counts")))
    s, b = post(CO, "attendance/device/list/")
    row = next((x for x in b.get("data", []) if x["id"] == dev.id), {})
    check("device list: health, effective, review count, last sync", row.get("review_count", 0) >= 5
          and row.get("health", {}).get("app_version") == "2.0.1" and row.get("last_sync_at")
          and row.get("effective", {}).get("kiosk_mode") == "GROUP_PHOTO", row)

    # ---------------------------------------------------------------- 6. group capture
    today10 = at(timezone.localdate(), 10)
    AttendanceDevice.objects.filter(pk=dev.pk).update(max_faces=2)
    faces = [{"index": 0, "box": [10, 10, 80, 80], "liveness_passed": True},
             {"index": 1, "box": [100, 10, 80, 80], "liveness_passed": True},
             {"index": 2, "box": [200, 10, 80, 80], "liveness_passed": True}]
    with mock.patch("django.utils.timezone.now", return_value=today10):
        s, b = post(K, "attendance/kiosk/punch-group/", {"mode": "GROUP_PHOTO", "faces": json.dumps(faces),
                                                         "face_0": photo("ana.jpg"), "face_1": photo("ana.jpg"),
                                                         "face_2": photo("cai.jpg")}, fmt="multipart")
    check("group photo is required", s == 400 and "photo" in str(b), (s, b))
    with mock.patch("django.utils.timezone.now", return_value=today10):
        s, b = post(K, "attendance/kiosk/punch-group/", {"mode": "GROUP_PHOTO", "faces": json.dumps(faces),
                                                         "photo": photo("group.jpg"), "face_0": photo("ana.jpg"),
                                                         "face_1": photo("ana.jpg"), "face_2": photo("cai.jpg")},
                    fmt="multipart")
    g = b.get("data") or {}
    rs = {x["index"]: x for x in g.get("results", [])}
    check("group: first person punched, same person again DUPLICATE, over the limit (2) GROUP_LIMIT",
          s == 201 and rs[0]["status"] == "OK" and rs[0]["punch_type"] == "CHECK_IN" and rs[0].get("undo_token")
          and rs[1]["status"] == "DUPLICATE" and rs[2]["reason"] == "GROUP_LIMIT" and g["recorded"] == 1, (s, b))
    p = AttendancePunch.objects.get(pk=rs[0]["punch_id"])
    check("each person's punch has their own crop; the group photo only on the group",
          p.selfie.name.endswith("ana.jpg") and p.verification_details.get("group_id") == g["group_id"]
          and KioskGroupCapture.objects.get(pk=g["group_id"]).photo.name.endswith("group.jpg"), p.verification_details)
    s, b = post(CO, "attendance/kiosk-group/detail/", {"group_id": g["group_id"]})
    check("admin group detail: photo + boxes + names", s == 200 and b["data"]["photo"] is not None
          and b["data"]["faces"][0]["employee"]["id"] == E1.id and b["data"]["faces"][0]["box"] == [10, 10, 80, 80], b)
    s, b = post(client(E1.user), "attendance/kiosk-group/detail/", {"group_id": g["group_id"]})
    check("employees cannot open the group photo", s == 403, s)
    s, b = post(K, "attendance/kiosk/punch-group/", {"mode": "GROUP_SESSION", "faces": "[]"}, fmt="multipart")
    check("mode must match the device's mode", s == 403, (s, b))
    gi = [item("g1", E2, at(D2, 9), group_client_id="grp1", group_mode="GROUP_SESSION", face_index=0, box=[1, 2, 3, 4]),
          item("g2", E3, at(D2, 9, 0, ) + timedelta(seconds=5), group_client_id="grp1", face_index=1)]
    s, b, res = sync(gi, {"selfie_g1": photo("bob.jpg"), "selfie_g2": photo("cai.jpg"), "group_grp1": photo("g.jpg")})
    grp = KioskGroupCapture.objects.filter(device=dev, client_id="grp1").first()
    check("offline group: one group row (photo once), both faces linked",
          grp is not None and grp.offline and grp.mode == "GROUP_SESSION" and len(grp.faces) == 2
          and KioskOfflinePunch.objects.filter(group=grp).count() == 2, (res, grp and grp.faces))

    # ---------------------------------------------------------------- 7. service down
    AttendanceDevice.objects.filter(pk=dev.pk).update(kiosk_mode="SINGLE")
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (120, 90, 60)).save(buf, "JPEG")
    real = SimpleUploadedFile("down.jpg", buf.getvalue(), content_type="image/jpeg")
    s, b = post(K, "attendance/kiosk/punch/", {"punch_type": "AUTO", "selfie": real,
                                               "liveness_passed": True}, fmt="multipart")
    check("face engine down -> 503 SERVICE_DOWN (same shape everywhere)", s == 503
          and (b.get("data") or {}).get("reason") == "SERVICE_DOWN", (s, b))

    # ---------------------------------------------------------------- 8. maintenance
    su = user("su", is_superuser=True, is_staff=True)
    SU = client(su)
    s, b = post(SU, "subscriptions/su/maintenance/save/", {"title": "x", "modules": ["nope"]})
    s2, b2 = post(SU, "subscriptions/su/maintenance/save/", {"title": "x", "modules": ["attendance"],
                                                             "starts_at": (now + timedelta(hours=2)).isoformat(),
                                                             "ends_at": (now + timedelta(hours=1)).isoformat()})
    check("notice checks: module must exist, end after start", s == 400 and s2 == 400, (b, b2))
    s, b = post(SU, "subscriptions/su/maintenance/save/", {"title": "Kiosk upgrade", "modules": ["attendance"],
                                                           "apps": ["KIOSK"],
                                                           "ends_at": (now + timedelta(hours=1)).isoformat()})
    nid = (b.get("data") or {}).get("id")
    s1, b1 = post(K, "attendance/kiosk/heartbeat/")
    s2, _ = post(CO, "attendance/device/list/")
    check("attendance maintenance for the kiosk: kiosk 503 MODULE_MAINTENANCE, admin website still works",
          s == 200 and s1 == 503 and (b1.get("data") or {}).get("reason") == "MODULE_MAINTENANCE"
          and (b1.get("data") or {}).get("until") and s2 == 200, (s, b, s1, b1, s2))
    s, b = post(APIClient(), "subscriptions/system-status/", {"app": "KIOSK"})
    s2, b2 = post(APIClient(), "subscriptions/system-status/", {"app": "EMPLOYEE"})
    check("system status: active for the kiosk, nothing for the employee app",
          s == 200 and [x["id"] for x in b["data"]["active"]] == [nid] and b2["data"]["active"] == [], (b, b2))
    post(SU, "subscriptions/su/maintenance/end/", {"notice_id": nid})
    s1, _ = post(K, "attendance/kiosk/heartbeat/")
    check("ended -> kiosk works again", s1 == 200, s1)
    other = Organization.objects.create(organization_name=f"B68 other {ctx['tag']}", owner=su)
    s, b = post(SU, "subscriptions/su/maintenance/save/", {"title": "All down", "modules": ["ALL"],
                                                           "organization_ids": [org.id]})
    all_id = b["data"]["id"]
    s1, b1 = post(CO, "employees/list/")
    s2, _ = post(CO, "accounts/my-profile/")
    s3, _ = post(SU, "employees/list/")
    check("whole-site notice for this company: other APIs 503, accounts/ open, super admin never blocked",
          s1 == 503 and s2 != 503 and s3 != 503, (s1, b1, s2, s3))
    post(SU, "subscriptions/su/maintenance/end/", {"notice_id": all_id})
    s, b = post(SU, "subscriptions/su/maintenance/save/", {"title": "Other company", "modules": ["ALL"],
                                                           "organization_ids": [other.id]})
    s1, _ = post(CO, "employees/list/")
    post(SU, "subscriptions/su/maintenance/end/", {"notice_id": b["data"]["id"]})
    s, b = post(SU, "subscriptions/su/maintenance/save/", {"title": "Payroll Sunday", "modules": ["payroll"],
                                                           "starts_at": (now + timedelta(hours=3)).isoformat(),
                                                           "ends_at": (now + timedelta(hours=4)).isoformat()})
    s2, b2 = post(CO, "subscriptions/system-status/", {"app": "ADMIN"})
    s3, _ = post(CO, "payroll/settings/")
    s4, b4 = post(SU, "subscriptions/su/maintenance/list/", {"state": "SCHEDULED"})
    check("another company's notice does not block; scheduled one shows as upcoming banner, not blocking",
          s1 != 503 and [x["title"] for x in b2["data"]["upcoming"]] == ["Payroll Sunday"] and s3 != 503
          and [x["title"] for x in b4["data"]] == ["Payroll Sunday"], (s1, b2, s3, b4))
    post(SU, "subscriptions/su/maintenance/end/", {"notice_id": b["data"]["id"]})
    maintenance.clear()

    # ---------------------------------------------------------------- 9. block and wipe
    s, b = post(CO, "attendance/device/deactivate/", {"device_id": dev.id, "wipe": True})
    s1, b1 = post(K, "attendance/kiosk/heartbeat/")
    s2, b2 = post(K, "attendance/kiosk/heartbeat/", {"wiped": True})
    dev.refresh_from_db()
    check("block and wipe: old token gets 401 DEVICE_BLOCKED wipe=true, then confirms",
          s == 200 and s1 == 401 and (b1.get("data") or {}).get("wipe") is True and dev.wiped_at is not None
          and dev.wipe_requested_at is not None, (s, b, s1, b1))


def shift_of(e, d):
    from app.attendance.services import get_employee_shift
    return get_employee_shift(e, e.organization, d)


def run_extra(model):
    """Required fields of PayrollRun besides the ones given (kept generic across versions)."""
    names = {f.name for f in model._meta.fields}
    out = {}
    if "cycle_type" in names:
        out["cycle_type"] = "MONTHLY"
    return out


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
print(f"\nBatch 68: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
