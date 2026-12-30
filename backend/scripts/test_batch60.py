"""
Batch 60 checks: job openings (create / update / status / link), careers page, public application form
(HTML + JSON, honeypot, IP limit, résumé checks, questions, duplicates, plan check), employee referral link,
HR notice, applicant list filters; automatic daily database backup (settings, run, failure alert + email,
retention AUTO keep-last-N / MANUAL days, health item). S3 / mysqldump mocked; everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch60.py', encoding='utf-8').read())"
"""
import sys
import traceback
from datetime import date, timedelta
from unittest import mock
from uuid import uuid4

from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import Client, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Permission, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

RESULTS = []
LOCMEM = "django.core.mail.backends.locmem.EmailBackend"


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


def pdf(name="cv.pdf", size=None):
    return SimpleUploadedFile(name, b"%PDF-1.4 " + (b"x" * (size or 10)), "application/pdf")


def run():
    from app.accounts.backup_services import run_auto_backup
    from app.accounts.models import BackupSettings, DatabaseBackup
    from app.accounts.permission_catalog import PERMISSIONS
    from app.communications.models import Notification
    from app.platform_support.models import PlatformSupportSettings
    from app.recruitment.models import Applicant, ApplicantDocument, JobOpening, ReferralSettings
    from app.recruitment import openings as op
    from app.storage_manager import services as storage
    from app.storage_manager.models import StoragePolicy
    from app.subscriptions.models import Plan
    from app.subscriptions.services import assign_plan, seed_default_plans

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
        return User.objects.create(username=f"b60_{name}_{tag}", email=f"b60_{name}_{tag}@x.test",
                                   mobile=f"60{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(), **kw)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B60 Careers {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)

    def emp(name, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B60-{name}-{tag}", user=u, employment_status="ACTIVE",
                                       joining_date=date(2025, 1, 1), **kw)

    hr_role = AccessRole.objects.create(organization=org, name=f"HR {tag}")
    for c in ("applicant.view", "applicant.update", "applicant.create"):
        hr_role.permissions.add(Permission.objects.get(code=c))
    viewer_role = AccessRole.objects.create(organization=org, name=f"Viewer {tag}")
    viewer_role.permissions.add(Permission.objects.get(code="applicant.view"))
    hr = emp("hr", access_role=hr_role)
    viewer = emp("viewer", access_role=viewer_role)
    plain = emp("plain")
    CO, CH, CV, CP = client(owner), client(hr.user), client(viewer.user), client(plain.user)
    web = Client()
    cache.clear()

    # ================= 1. openings
    s, body = post(CV, "recruitment/openings/save/", {"title": "X"})
    check("applicant.view only: cannot create an opening (403)", s == 403, s)
    s, body = post(CH, "recruitment/openings/save/", {"title": "", "experience_min": 5, "experience_max": 2,
                                                       "questions": [{"label": ""}]})
    check("validation: title, experience range, question label", s == 400 and {"title", "experience_max",
                                                                               "questions"} <= set(body.get("errors", {})), body)
    s, body = post(CH, "recruitment/openings/save/", {
        "title": "Backend Developer", "location": "Pune", "job_type": "FULL_TIME", "work_mode": "HYBRID",
        "experience_min": 1, "experience_max": 4, "salary_text": "6-9 LPA", "description": "Python, Django",
        "openings": 2, "questions": [{"label": "Can you join in 30 days?", "type": "YESNO", "required": True},
                                     {"label": "Portfolio link", "type": "TEXT"}]})
    d = body.get("data") or {}
    check("opening created as DRAFT with a link and q1 / q2", s == 201 and d.get("status") == "DRAFT"
          and "/recruitment/jobs/" in (d.get("link") or "") and [q["id"] for q in d["questions"]] == ["q1", "q2"]
          and d["accepting"] is False, body)
    o = JobOpening.objects.get(pk=d["id"])
    r = web.get(f"/recruitment/jobs/{o.token}/")
    check("draft opening page: 410, not accepting", r.status_code == 410 and b"not open" in r.content, r.status_code)
    s, body = post(CH, "recruitment/openings/status/", {"opening_id": o.id, "status": "OPEN"})
    check("opening set OPEN -> accepting", s == 200 and body["data"]["accepting"] is True, body)
    s, body = post(CH, "recruitment/openings/save/", {"opening_id": o.id, "openings": 3})
    check("partial update keeps the rest", s == 200 and body["data"]["openings"] == 3
          and body["data"]["title"] == "Backend Developer" and len(body["data"]["questions"]) == 2, body)
    s, body = post(CV, "recruitment/openings/list/", {"status": "OPEN"})
    check("list (applicant.view): 1 open, summary by status, careers page off",
          s == 200 and len(body["data"]) == 1 and body["summary"]["OPEN"] == 1
          and body["careers_page"]["enabled"] is False, body)

    # ================= 2. careers page
    r = web.get("/recruitment/careers/whatever-slug/")
    check("unknown careers page: 404", r.status_code == 404, r.status_code)
    s, body = post(CV, "recruitment/careers/settings/")
    slug = (body.get("data") or {}).get("slug")
    check("careers settings: off by default, slug from company name", s == 200 and body["data"]["enabled"] is False
          and slug and slug.startswith("b60-careers"), body)
    s, body = post(CV, "recruitment/careers/settings/", {"enabled": True})
    check("applicant.view cannot switch it on (403)", s == 403, s)
    r = web.get(f"/recruitment/careers/{slug}/")
    check("careers page off: 404", r.status_code == 404, r.status_code)
    s, body = post(CH, "recruitment/careers/settings/", {"slug": "settings"})
    check("reserved slug refused", s == 400 and "slug" in body.get("errors", {}), body)
    s, body = post(CH, "recruitment/careers/settings/", {"enabled": True, "intro": "We build HR software."})
    check("careers page on, 1 open job", s == 200 and body["data"]["enabled"] and body["data"]["open_jobs"] == 1, body)
    r = web.get(f"/recruitment/careers/{slug}/")
    check("careers page lists the open job", r.status_code == 200 and b"Backend Developer" in r.content
          and b"We build HR software." in r.content, r.status_code)
    s, body = post(APIClient(), "recruitment/public/careers/", {"slug": slug})
    check("JSON careers: company + 1 job (no sign-in)", s == 200 and len(body["data"]["jobs"]) == 1
          and body["data"]["jobs"][0]["token"] == o.token, body)

    # ================= 3. public application (HTML)
    r = web.get(f"/recruitment/jobs/{o.token}/")
    check("job page shows form + required question", r.status_code == 200 and b"Can you join in 30 days?" in r.content
          and b'name="website"' in r.content, r.status_code)
    good = {"first_name": "Asha", "last_name": "Rao", "email": f"asha{tag}@mail.test", "mobile": f"98{dg}11111"[:10],
            "total_experience_years": "2.5", "expected_ctc": "800000", "answer_q1": "YES", "answer_q2": "x.dev",
            "consent": "1"}                                                   # batch 66: consent required
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda f, *a, **k: f())
    s3 = mock.patch("common.s3_utils.upload_to_s3", side_effect=lambda file, folder: f"{folder}/{file.name}")
    with oc, s3:
        r = web.post(f"/recruitment/jobs/{o.token}/", {**good, "website": "spam"})
        check("honeypot filled: refused, nothing saved", r.status_code == 400
              and not Applicant.objects.filter(email=good["email"]).exists(), r.status_code)
        r = web.post(f"/recruitment/jobs/{o.token}/", {**good, "answer_q1": "", "mobile": "12345"})
        check("missing required answer / bad mobile / no résumé: 400 with errors",
              r.status_code == 400 and b"required" in r.content and b"10-digit" in r.content
              and b"resume" in r.content, r.status_code)                         # batch 66: "Resume" spelling
        r = web.post(f"/recruitment/jobs/{o.token}/", {**good, "resume": SimpleUploadedFile("cv.exe", b"MZ")})
        check("résumé type checked", r.status_code == 400 and b"PDF, DOC or DOCX" in r.content, r.status_code)
        r = web.post(f"/recruitment/jobs/{o.token}/", {**good, "resume": pdf()})
        a = Applicant.objects.filter(organization=org, email=good["email"]).first()
        check("application saved: applicant WEBSITE, linked to the opening, answers, position title",
              r.status_code == 200 and b"application was received" in r.content and a and a.source == "WEBSITE"
              and a.job_opening_id == o.id and a.applied_via_link and a.answers["q1"]["answer"] == "YES"
              and a.position_title == "Backend Developer" and a.stage == "APPLICANT" and a.status == "PENDING", r.status_code)
        check("résumé saved as RESUME document", ApplicantDocument.objects.filter(applicant=a, document_type="RESUME")
              .exists())
        notes = Notification.objects.filter(event_code="APPLICATION_RECEIVED", reference_id=a.id)
        users = set(notes.values_list("recipient_id", flat=True)) if hasattr(Notification, "recipient_id") else set(
            notes.values_list("user_id", flat=True))
        check("HR (applicant.update) and owner notified; viewer not", hr.user_id in users and owner.id in users
              and viewer.user_id not in users, users)
        r = web.post(f"/recruitment/jobs/{o.token}/", {**good, "resume": pdf()})
        check("same person again: 409 already applied", r.status_code == 409 and b"already applied" in r.content,
              r.status_code)

        # ================= 4. referral link
        s, body = post(CP, "recruitment/referrals/my-link/")
        check("referral program off: no code", s == 200 and body["data"]["enabled"] is False, body)
        ReferralSettings.objects.update_or_create(organization=org, defaults={"enabled": True})
        s, body = post(CP, "recruitment/referrals/my-link/")
        d = body.get("data") or {}
        code = d.get("code")
        check("my referral link: code, careers link and job links with ?ref=", s == 200 and code
              and d["careers_link"].endswith(f"?ref={code}") and d["jobs"][0]["link"].endswith(f"?ref={code}"), body)
        s, body2 = post(CP, "recruitment/referrals/my-link/")
        check("same code every time", body2["data"]["code"] == code, body2)
        r = web.get(f"/recruitment/jobs/{o.token}/?ref={code}")
        check("job page shows the referrer", b"Referred by Plain" in r.content, r.status_code)
        ref_mail = f"ravi{tag}@mail.test"
        r = web.post(f"/recruitment/jobs/{o.token}/?ref={code}", {**good, "email": ref_mail,
                                                                   "mobile": f"97{dg}22222"[:10], "resume": pdf()})
        b = Applicant.objects.filter(organization=org, email=ref_mail).first()
        check("referral application: source REFERRAL, referred_by = employee", r.status_code == 200 and b
              and b.source == "REFERRAL" and b.referred_by_id == plain.id, r.status_code)
        s, body = post(CP, "recruitment/referrals/my/")
        check("shows in the employee's referrals", s == 200 and any(x["applicant_id"] == b.id
                                                                    for x in body["data"]["referrals"]), body)
        r = web.post(f"/recruitment/jobs/{o.token}/?ref=nonsense", {**good, "email": f"z{tag}@mail.test",
                                                                     "mobile": f"96{dg}33333"[:10], "resume": pdf()})
        c3 = Applicant.objects.filter(organization=org, email=f"z{tag}@mail.test").first()
        check("unknown ref code: plain WEBSITE application", c3 and c3.source == "WEBSITE" and c3.referred_by_id is None)

        # ================= 5. JSON apply + rate limit
        s, body = post(APIClient(), "recruitment/public/job/", {"token": o.token})
        check("JSON job: questions, accepting", s == 200 and body["data"]["accepting"] and len(body["data"]["questions"]) == 2,
              body)
        s, body = post(APIClient(), "recruitment/public/apply/", {"token": o.token, **good, "email": f"j{tag}@mail.test",
                                                                  "mobile": f"95{dg}44444"[:10], "resume": pdf()},
                       fmt="multipart")
        check("JSON apply: 201 with reference", s == 201 and body["data"]["reference"], body)
        cache.clear()
        with override_settings():
            for i in range(op.PER_IP_PER_HOUR):
                web.post(f"/recruitment/jobs/{o.token}/", {"first_name": ""})
            r = web.post(f"/recruitment/jobs/{o.token}/", {**good, "email": f"k{tag}@mail.test",
                                                           "mobile": f"94{dg}55555"[:10], "resume": pdf()})
        check("11th submission from one IP in an hour: 429", r.status_code == 429, r.status_code)
        cache.clear()

    # ================= 6. list filters
    s, body = post(CH, "recruitment/applicant/list/", {"job_opening_id": o.id})
    rows = body.get("data") or []
    check("applicant list filter job_opening_id + job_opening / referrer fields",
          s == 200 and len(rows) == 4 and all(x["job_opening"]["id"] == o.id for x in rows)
          and any(x["referrer"] and x["referrer"]["id"] == plain.id for x in rows), rows[:1])
    s, body = post(CH, "recruitment/applicant/list/", {"job_opening_id": o.id, "source": "REFERRAL"})
    check("filter source REFERRAL", s == 200 and len(body["data"]) == 1, len(body.get("data") or []))
    s, body = post(CH, "recruitment/applicant/detail/", {"applicant_id": a.id})
    check("detail has answers", s == 200 and ((body.get("data") or {}).get("applicant") or {}).get("answers", {}).get("q1"), body.get("message"))
    s, body = post(CH, "recruitment/openings/detail/", {"opening_id": o.id})
    check("opening detail: 4 applications by source", s == 200 and body["data"]["applications"] == 4
          and body["data"]["by_source"].get("REFERRAL") == 1, body.get("data", {}).get("by_source"))

    # ================= 7. link off / regenerate / closing date / plan
    old = o.token
    s, body = post(CH, "recruitment/openings/link/", {"opening_id": o.id, "regenerate": True})
    o.refresh_from_db()
    check("regenerate: new link, old link 404", s == 200 and o.token != old
          and web.get(f"/recruitment/jobs/{old}/").status_code == 404, body)
    s, body = post(CH, "recruitment/openings/link/", {"opening_id": o.id, "link_enabled": False})
    check("link off: page 410", s == 200 and web.get(f"/recruitment/jobs/{o.token}/").status_code == 410, body)
    post(CH, "recruitment/openings/link/", {"opening_id": o.id, "link_enabled": True})
    post(CH, "recruitment/openings/save/", {"opening_id": o.id, "closes_on": str(timezone.localdate() - timedelta(days=1))})
    r = web.get(f"/recruitment/jobs/{o.token}/")
    check("closing date passed: closed", r.status_code == 410 and b"closed" in r.content, r.status_code)
    post(CH, "recruitment/openings/save/", {"opening_id": o.id, "closes_on": ""})
    plan = Plan.objects.filter(is_active=True).first()
    plan_mods = list(plan.modules or [])
    plan.modules = [m for m in plan_mods if m != "recruitment"]
    plan.save()
    assign_plan(org, plan, owner, status="ACTIVE", period_end=timezone.localdate() + timedelta(days=30),
                reason="test")
    r = web.get(f"/recruitment/jobs/{o.token}/")
    check("plan without recruitment: not accepting", r.status_code == 410, r.status_code)
    s, body = post(APIClient(), "recruitment/public/careers/", {"slug": slug})
    check("careers JSON: no jobs when module missing", s == 200 and body["data"]["jobs"] == [], body)
    plan.modules = plan_mods
    plan.save()

    # ================= 8. automatic backup
    su = user("su", admin_role, is_superuser=True)
    CS = client(su)
    s, body = post(CO, "accounts/database/backup/settings/")
    check("backup settings: super admin only", s == 403, s)
    s, body = post(CS, "accounts/database/backup/settings/")
    check("defaults: off, keep 7 automatic, manual 30 days", s == 200 and body["data"]["auto_backup_enabled"] is False
          and body["data"]["keep_auto_backups"] == 7 and body["data"]["keep_manual_days"] == 30, body)
    check("daily task off -> nothing", run_auto_backup() == {"status": "OFF"})
    s, body = post(CS, "accounts/database/backup/settings/", {"auto_backup_enabled": True, "keep_auto_backups": 3,
                                                                "keep_manual_days": 400})
    check("keep_manual_days validated", s == 400 and "keep_manual_days" in body.get("errors", {}), body)
    s, body = post(CS, "accounts/database/backup/settings/", {"auto_backup_enabled": True, "keep_auto_backups": 3,
                                                                "keep_manual_days": 10})
    check("saved: on, keep 3 (storage rule), manual 10 days", s == 200 and body["data"]["auto_backup_enabled"]
          and StoragePolicy.objects.get(category="DB_BACKUPS").keep_last == 3 and body["data"]["keep_manual_days"] == 10,
          body)
    DatabaseBackup.objects.all().delete()
    fake = {"i": 0}

    def fake_dump(created_by):
        fake["i"] += 1
        return DatabaseBackup.objects.create(file=f"database_backups/full/auto{fake['i']}.sql", file_size=100,
                                             created_by=created_by)

    with mock.patch("app.accounts.backup_services.create_database_backup", side_effect=fake_dump):
        res = run_auto_backup()
    bk = DatabaseBackup.objects.order_by("-id").first()
    st = BackupSettings.get()
    check("daily run makes an AUTO backup; settings show DONE", res["status"] == "DONE" and bk.kind == "AUTO"
          and bk.duration_seconds is not None and st.last_status == "DONE" and st.last_backup_id == bk.id, res)
    from app.accounts.health import _backups
    level, msg, extra = _backups()
    check("health: ok after a fresh backup", level == "ok", (level, msg))
    DatabaseBackup.objects.filter(id=bk.id).update(created_at=timezone.now() - timedelta(hours=27))
    level, msg, extra = _backups()
    check("health: warning when the last backup is older than 26 h", level == "warning" and "26" in msg, (level, msg))

    PlatformSupportSettings.objects.update_or_create(id=PlatformSupportSettings.objects.order_by("id").values_list(
        "id", flat=True).first() or 1, defaults={"alert_emails": ["ops@platform.test"], "alert_email_events": []})
    mail.outbox = []
    with override_settings(EMAIL_BACKEND=LOCMEM), \
            mock.patch("app.accounts.backup_services.create_database_backup", side_effect=RuntimeError("disk full")):
        res = run_auto_backup()
    st = BackupSettings.get()
    check("failure: saved as FAILED with the error", res["status"] == "FAILED" and st.last_status == "FAILED"
          and "disk full" in st.last_error, res)
    check("failure: super admin alerted in-app", Notification.objects.filter(event_code="PLATFORM_BACKUP_FAILED").exists())
    check("failure: emailed even though the event is not ticked", any("ops@platform.test" in m.to and "backup" in
                                                                      m.subject.lower() for m in mail.outbox),
          [m.subject for m in mail.outbox])
    level, msg, extra = _backups()
    check("health: warning after a failed run", level == "warning" and "failed" in msg, msg)

    # retention: AUTO keep last 3, MANUAL older than 10 days
    DatabaseBackup.objects.all().delete()
    now = timezone.now()
    for i in range(5):
        b = DatabaseBackup.objects.create(file=f"database_backups/full/a{i}.sql", kind="AUTO")
        DatabaseBackup.objects.filter(id=b.id).update(created_at=now - timedelta(days=5 - i))
    m_old = DatabaseBackup.objects.create(file="database_backups/full/m_old.sql", kind="MANUAL")
    DatabaseBackup.objects.filter(id=m_old.id).update(created_at=now - timedelta(days=12))
    m_new = DatabaseBackup.objects.create(file="database_backups/full/m_new.sql", kind="MANUAL")
    DatabaseBackup.objects.filter(id=m_new.id).update(created_at=now - timedelta(days=1))
    t = storage.targets("DB_BACKUPS", keep_last=3)
    flat = " ".join(str(x) for x in t)
    check("clean-up: 2 oldest AUTO + the 12-day-old MANUAL; recent manual kept",
          len(t) == 3 and "a0.sql" in flat and "a1.sql" in flat and "m_old.sql" in flat and "m_new.sql" not in flat
          and "a4.sql" not in flat, flat[:300])
    s, body = post(CS, "accounts/database/backup/list/", {"kind": "MANUAL"})
    check("backup list: kind filter + kind field", s == 200 and body["data"]["total_backups"] == 2
          and body["data"]["backups"][0]["kind"] == "MANUAL", body.get("data"))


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
print(f"\nBatch 60: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
