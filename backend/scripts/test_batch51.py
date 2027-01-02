"""
Batch 51 checks: codes (company letters, QS001 employee codes, per-company document numbers, hyphen-free search,
QS999 -> QS1000, letters change, renumber, old staff number, company code command), login emails (temporary
password + set-password link, password_is_temporary flag, link page, resend, reminder, test password setting),
imports (template, preview errors, confirm, manager from a row above, logins, leave balances, salary, result file),
face engine switch, tds_check, ensure_memberships. Everything is rolled back. Codes kept short (MySQL limits).

    python manage.py shell -c "exec(open('scripts/test_batch51.py').read())"
"""
import io
import re
import sys
import traceback
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock
from uuid import uuid4

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import transaction
from django.db.models.functions import Length
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Department, Employee

D = Decimal
RESULTS = []
YY = timezone.localdate().year % 100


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
        return r.status_code, {"_raw": r}


def xlsx(header, rows, name="data.xlsx"):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    ws.append(header)
    for r in rows:
        ws.append(r)
    b = io.BytesIO()
    wb.save(b)
    return SimpleUploadedFile(name, b.getvalue(),
                              content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def run():
    from app.accounts.models import CodeSequence, PasswordSetupToken
    from app.accounts.password_setup import send_reminders
    from app.accounts.views import LoginRateThrottle
    from app.clients.models import Client
    from app.communications.models import Notification
    from app.data_import import tasks as itasks
    from app.data_import.models import ImportJob
    from app.leave.models import EmployeeLeaveBalance, LeaveBalanceTransaction, LeaveType
    from app.payroll.models import (EmployeeSalaryAssignment, PayrollRun, SalaryComponent, SalaryStructure,
                                    SalaryStructureComponent)
    from common.numbering import code_sort_key, employee_code

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"  # digits only, for mobiles
    n = [0]

    def user(name, role=emp_role, su=False):
        n[0] += 1
        u = User.objects.create(username=f"b51_{name}_{tag}", email=f"b51_{name}_{tag}@x.test",
                                mobile=f"51{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(),
                                last_name="T", is_superuser=su)
        u.set_password("Old#pass1")
        u.save()
        return u

    sup = user("su", admin_role, su=True)
    owner = user("owner", admin_role)
    owner2 = user("own2", admin_role)

    def client(u):
        x = APIClient()
        x.force_authenticate(u)
        return x

    CS, CO, CO2 = client(sup), client(owner), client(owner2)
    anon = APIClient()

    patches = [mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn()),
               mock.patch.object(LoginRateThrottle, "allow_request", return_value=True),
               mock.patch.object(itasks.run_import_task, "delay", side_effect=lambda *a: itasks.run_import_task(*a))]
    mail_cfg = override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    mail_cfg.enable()
    for p in patches:
        p.start()
    try:
        # ================= company letters
        letters = ("Z" + tag[:3]).upper().replace("0", "Q").replace("1", "R").replace("2", "S").replace("3", "T") \
            .replace("4", "U").replace("5", "V").replace("6", "W").replace("7", "X").replace("8", "Y").replace("9", "P")
        letters = re.sub(r"[^A-Z]", "K", letters)[:4]
        s, body = post(CS, "accounts/organization/su/code-check/", {"letters": letters, "name": "Zebra Quartz Labs"})
        check("letters check: free + suggestion from initials", s == 200 and body["data"]["available"]
              and body["data"]["suggestion"], body)
        s, body = post(CO, "accounts/organization/su/code-check/", {"letters": "AB"})
        check("letters check: super admin only", s == 403, s)
        s, body = post(CS, "accounts/organization/create/", {"organization_name": f"B51 Zeta {tag}",
                                                            "code_letters": "a1"})
        check("create company: bad letters refused", s == 400 and "code_letters" in body.get("errors", {}), body)
        s, body = post(CS, "accounts/organization/create/", {"organization_name": f"B51 Zeta {tag}",
                                                            "code_letters": letters})
        org = Organization.objects.get(organization_name=f"B51 Zeta {tag}")
        check("create company: company code = letters + date (no hyphens)", s == 201 and org.code_prefix == letters
              and org.organization_code == f"{letters}{timezone.localdate():%y%m%d}", (s, org.organization_code))
        s, body = post(CS, "accounts/organization/su/code-check/", {"letters": letters})
        check("letters now taken", body["data"]["available"] is False, body)
        org.owner = owner
        org.save(update_fields=["owner"])
        OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
        org2 = Organization.objects.create(organization_name=f"B51 Other {tag}", owner=owner2)
        OrganizationMembership.objects.create(organization=org2, user=owner2, is_active=True)
        seed_organization_defaults(org2)
        call_command("assign_company_codes", stdout=io.StringIO())
        org2.refresh_from_db()
        check("assign_company_codes gives old companies letters + code", org2.code_prefix
              and org2.organization_code.startswith(org2.code_prefix) and "-" not in org2.organization_code,
              org2.organization_code)

        # ================= employee codes, logins, emails
        dept = Department.objects.create(organization=org, name="Sales")
        mail.outbox = []
        s, body = post(CO, "employees/create/", {"first_name": "Asha", "last_name": "K", "mobile": "9" + dg + "100001"[:6],
                                                 "personal_email": f"asha_{tag}@x.test", "create_user": True,
                                                 "old_staff_number": "ST-045", "joining_date": "2025-01-01"})
        e1 = Employee.objects.filter(organization=org).order_by("id").first()
        check("employee code QS001-style (letters + 3 digits)", s == 201 and e1.employee_code == f"{letters}001",
              (s, body.get("errors"), e1 and e1.employee_code))
        u1 = e1.user
        check("username = code in capitals, temporary password flag on", u1 and u1.username == e1.employee_code
              and u1.password_is_temporary and u1.temp_password_sent_at, u1 and u1.username)
        m = mail.outbox[-1] if mail.outbox else None
        html = m.alternatives[0][0] if m else ""
        link = re.search(r"https?://[^\"\s]+/accounts/set-password/([A-Za-z0-9_\-]+)/", html)
        check("welcome email: username, temporary password, set-password link, change-password tip",
              m and e1.employee_code in html and "Temporary password" in html and link
              and "Change password" in html, m.subject if m else None)
        s, body = post(CO, "employees/create/", {"first_name": "Bina", "last_name": "K", "mobile": "8" + dg + "100002"[:6],
                                                 "old_staff_number": "st-045", "joining_date": "2025-01-01"})
        check("old staff number unique in the company (any case)", s == 400 and "old_staff_number" in body.get("errors", {}),
              body)
        s, body = post(CO, "employees/create/", {"first_name": "Bina", "last_name": "K", "mobile": "8" + dg + "100002"[:6],
                                                 "old_staff_number": "ST-046", "joining_date": "2025-02-01"})
        e2 = Employee.objects.get(id=body["data"]["id"])
        check("second employee QS002", e2.employee_code == f"{letters}002", e2.employee_code)
        s, body = post(CO, "employees/list/", {"search": f"{letters.lower()}002"})
        check("search code in small letters", s == 200 and [x["id"] for x in body["data"]] == [e2.id], body)
        s, body = post(CO, "employees/list/", {"search": "ST046"})
        check("search old staff number without hyphen", [x["id"] for x in body["data"]] == [e2.id], body)
        Employee.objects.filter(id=e2.id).update(employee_code=f"OLD-{tag[:5]}")
        s, body = post(CO, "employees/list/", {"search": f"OLD{tag[:5]}"})
        check("old hyphen codes found without typing the hyphen", [x["id"] for x in body["data"]] == [e2.id], body)
        Employee.objects.filter(id=e2.id).update(employee_code=f"{letters}002")

        # login + flag
        pwd = re.search(r"Temporary password.*?font-weight:bold;color:#173b67;[^>]*>([^<]+)<", html, re.S)
        temp = __import__("html").unescape(pwd.group(1).strip()) if pwd else ""
        s, body = post(anon, "accounts/login/", {"username": e1.employee_code.lower(), "password": temp})
        check("sign in with the temporary password (any case); flag in the response",
              s == 200 and body["data"]["user"]["password_is_temporary"] is True, (s, body.get("message")))
        s, body = post(client(u1), "accounts/my-profile/")
        check("my-profile: password_is_temporary true", body["data"].get("password_is_temporary") is True,
              body["data"].get("password_is_temporary"))
        s, body = post(CO, "employees/detail/", {"employee_id": e1.id})
        check("HR sees login status (email sent, still temporary)", body["data"]["login_status"]["password_is_temporary"]
              and body["data"]["login_status"]["email_sent_at"], body["data"].get("login_status"))
        token = link.group(1) if link else "x"
        r = anon.get(f"/accounts/set-password/{token}/")
        check("set-password page opens", r.status_code == 200 and b"Set your password" in r.content, r.status_code)
        r = anon.post(f"/accounts/set-password/{token}/", {"password": "Newpass123", "confirm_password": "Other123"})
        check("page: passwords must match", r.status_code == 400 and b"do not match" in r.content, r.status_code)
        r = anon.post(f"/accounts/set-password/{token}/", {"password": "Newpass123", "confirm_password": "Newpass123"})
        u1.refresh_from_db()
        check("page: password set, flag off", r.status_code == 200 and b"Password set" in r.content
              and not u1.password_is_temporary and u1.check_password("Newpass123"), r.status_code)
        r = anon.get(f"/accounts/set-password/{token}/")
        check("link works once", r.status_code == 410 and b"no longer active" in r.content, r.status_code)

        # resend
        mail.outbox = []
        s, body = post(CO, "employees/resend-login/", {"employee_id": e1.id})
        u1.refresh_from_db()
        check("resend: new temporary password + new link emailed, flag on again",
              s == 200 and u1.password_is_temporary and len(mail.outbox) == 1
              and "New sign-in details" in mail.outbox[0].subject and not u1.check_password("Newpass123"), body)
        s, body = post(CO, "employees/resend-login/", {"employee_id": e2.id})
        check("resend without a login refused", s == 400, body)
        s, body = post(client(u1), "accounts/change-password/", {"old_password": "x", "new_password": "y"})
        u1.temp_password_sent_at = timezone.now() - timedelta(days=8)
        u1.save(update_fields=["temp_password_sent_at"])
        send_reminders()
        send_reminders()
        check("reminder after 7 days, only once", Notification.objects.filter(
            recipient=u1, event_code="TEMP_PASSWORD_REMINDER").count() == 1)
        Employee.objects.filter(id=e2.id).update(personal_email=f"bina_{tag}@x.test")
        with override_settings(EMPLOYEE_TEST_PASSWORD="user@123", DEBUG=True):
            s, body = post(CO, "employees/create-user/", {"employee_id": e2.id})
        e2.refresh_from_db()
        check("EMPLOYEE_TEST_PASSWORD used while DEBUG (local testing)", s == 201 and e2.user
              and e2.user.check_password("user@123"), body)

        # ================= counters
        seq = CodeSequence.objects.get(organization=org, key="EMPLOYEE", year=0)
        seq.last_value = 998
        seq.save()
        a = employee_code(org)
        b = employee_code(org)
        check("QS999 then QS1000", a == f"{letters}999" and b == f"{letters}1000", (a, b))
        check("codes sort by number (QS999 before QS1000)",
              sorted([b, a], key=code_sort_key) == [a, b])
        s, body = post(CO, "clients/create/", {"client_name": f"Acme {tag}", "email": f"acme{tag}@x.test",
                                               "mobile": "9" + dg + "200001"[:6]})
        s2, body2 = post(CO2, "clients/create/", {"client_name": f"Beta {tag}", "email": f"beta{tag}@x.test",
                                                  "mobile": "9" + dg + "200002"[:6]})
        c1 = Client.objects.filter(organization=org).first()
        c2 = Client.objects.filter(organization=org2).first()
        check("document numbers per company and year: both companies start at CLT{yy}0001",
              c1 and c2 and c1.client_code == f"CLT{YY:02d}0001" and c2.client_code == f"CLT{YY:02d}0001",
              (s, body.get("errors"), c1 and c1.client_code, s2, c2 and c2.client_code))

        # ================= letters change + renumber
        new_letters = (letters[:3] + "M") if letters[-1] != "M" else (letters[:3] + "N")
        s, body = post(CS, "accounts/organization/su/set-code/", {"organization_id": org.id, "letters": new_letters})
        check("change letters: preview with warning", s == 200 and body["data"]["employees_keeping_old_codes"] >= 2
              and body["data"]["warning"], body)
        s, body = post(CS, "accounts/organization/su/set-code/", {"organization_id": org.id, "letters": new_letters,
                                                                  "confirm": True})
        org.refresh_from_db()
        e1.refresh_from_db()
        nxt = employee_code(org)
        check("letters changed: company code updated, old codes kept, new series", org.code_prefix == new_letters
              and org.organization_code.startswith(new_letters) and e1.employee_code == f"{letters}001"
              and nxt == f"{new_letters}001", (org.organization_code, e1.employee_code, nxt))
        s, body = post(CS, "accounts/organization/su/renumber-employees/", {"organization_id": org.id})
        check("renumber: preview", s == 200 and body["data"]["employees"][0]["new_code"] == f"{new_letters}001", body)
        s, body = post(CS, "accounts/organization/su/renumber-employees/", {"organization_id": org.id, "confirm": True})
        e1.refresh_from_db()
        check("renumber: codes and usernames changed, employee told", s == 200
              and e1.employee_code == f"{new_letters}001" and e1.user.username == e1.employee_code
              and Notification.objects.filter(recipient=e1.user, event_code="EMPLOYEE_CODE_CHANGED").exists(), body)
        PayrollRun.objects.create(organization=org, period_start=date(2026, 1, 1), period_end=date(2026, 1, 31),
                                  status="FINALIZED")
        s, body = post(CS, "accounts/organization/su/renumber-employees/", {"organization_id": org.id})
        check("renumber refused after a finalised payroll", s == 400 and "finalised" in body.get("message", ""), body)

        # ================= imports: employees
        s, body = post(CO, "imports/templates/", {"kind": "EMPLOYEES"})
        r = CO.post("/imports/templates/", {"kind": "EMPLOYEES"}, format="json")
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(r.content))
        check("template: Data / Help / Lists sheets, departments listed", r.status_code == 200
              and wb.sheetnames == ["Data", "Help", "Lists"] and "Sales" in [c.value for c in wb["Lists"]["A"]],
              wb.sheetnames)
        hdr = ["First name", "Last name", "Mobile", "Email", "Joining date", "Department", "Reporting manager",
               "Old staff number"]
        m1, m2, m3, m4, m5 = (f"7{dg}{i:06d}"[:10] for i in range(1, 6))
        rows = [["Ravi", "M", m1, f"ravi{tag}@x.test", "01-04-2024", "Sales", "", "ST-100"],
                ["Uma", "N", m2, f"uma{tag}@x.test", date(2024, 5, 1), "Sales", "ST-100", "ST-101"],
                ["Bad", "Dept", m3, f"bad{tag}@x.test", "2024-04-01", "Nope", "", ""],
                ["Dup", "Mob", m1, f"dup{tag}@x.test", "2024-04-01", "", "", ""],
                ["Later", "Mgr", m4, f"lat{tag}@x.test", "2024-04-01", "", "ST-999", "ST-102"],
                ["No", "Mail", m5, "", "2024-04-01", "", "", ""]]
        s, body = post(CO, "imports/preview/", {"kind": "EMPLOYEES", "create_logins": "true",
                                                "file": xlsx(hdr, rows)}, fmt="multipart")
        job = body.get("data") or {}
        errs = {e["row"]: e["errors"] for e in job.get("errors", [])}
        check("preview: 2 ready, 4 with errors, nothing saved", s == 201 and job["valid_rows"] == 2
              and job["error_rows"] == 4 and not Employee.objects.filter(mobile=m1).exists(), job)
        check("preview errors per column (unknown department, same mobile, unknown manager, email for login)",
              "department" in errs.get(4, {}) and "mobile" in errs.get(5, {}) and "reporting_manager" in errs.get(6, {})
              and "personal_email" in errs.get(7, {}), errs)
        CE = client(e1.user)
        s, body = post(CE, "imports/preview/", {"kind": "EMPLOYEES", "file": xlsx(hdr, rows)}, fmt="multipart")
        check("employee without codes cannot import", s == 403, s)
        mail.outbox = []
        s, body = post(CO, "imports/confirm/", {"job_id": job["id"]})
        j = ImportJob.objects.get(id=job["id"])
        ravi = Employee.objects.filter(organization=org, mobile=m1).first()
        uma = Employee.objects.filter(organization=org, mobile=m2).first()
        check("confirm: rows imported in the background, codes given", s == 200 and j.status == "DONE"
              and j.done_rows == 2 and ravi and uma and ravi.employee_code.startswith(new_letters)
              and ravi.department_ref_id == dept.id, (j.status, j.results[:3], j.error))
        check("manager from a row above linked", uma and uma.reports_to_id == ravi.id, uma and uma.reports_to_id)
        check("logins created + welcome emails", ravi.user and uma.user and len(mail.outbox) == 2
              and ravi.user.password_is_temporary, len(mail.outbox))
        s, body = post(CO, "imports/confirm/", {"job_id": job["id"]})
        check("confirm twice refused", s == 400, body)
        r = CO.post("/imports/result-file/", {"job_id": job["id"]}, format="json")
        check("result file (Excel)", r.status_code == 200 and "spreadsheetml" in r["Content-Type"], r.status_code)
        s, body = post(CO, "imports/list/", {"kind": "EMPLOYEES"})
        check("import history", s == 200 and body["data"][0]["id"] == job["id"] and body["data"][0]["done_rows"] == 2,
              body)
        check("import finished notification", Notification.objects.filter(recipient=owner,
                                                                           event_code="IMPORT_FINISHED").exists())

        # ================= imports: leave balances
        lt = LeaveType.objects.create(organization=org, name="Casual", code=f"C{tag[:3]}".upper()[:20])
        s, body = post(CO, "imports/preview/", {"kind": "LEAVE_BALANCES", "file": xlsx(
            ["Employee", "Leave type", "Opening balance"],
            [[ravi.employee_code, lt.code, "4.5"], ["NOPE1", lt.code, "2"], [uma.employee_code, "zzz", "1"]])},
            fmt="multipart")
        lj = body.get("data") or {}
        check("leave preview: 1 ready, unknown employee / leave type", s == 201 and lj["valid_rows"] == 1
              and lj["error_rows"] == 2, lj)
        post(CO, "imports/confirm/", {"job_id": lj["id"]})
        bal = EmployeeLeaveBalance.objects.filter(employee=ravi, leave_type=lt).first()
        check("opening balance set with a ledger entry", bal and bal.opening_balance == D("4.5")
              and LeaveBalanceTransaction.objects.filter(leave_balance=bal, transaction_type="CARRY_FORWARD",
                                                         days=D("4.5")).exists(), bal and bal.opening_balance)

        # ================= imports: salary
        from app.payroll.models import PayrollSettings
        PayrollSettings.objects.filter(organization=org).delete()   # batch 52: new companies get them automatically
        s, body = post(CO, "imports/preview/", {"kind": "SALARY", "file": xlsx(
            ["Employee", "Salary structure", "Effective from", "Monthly gross"], [["ST-100", "Std", "2026-04-01", "1"]])},
            fmt="multipart")
        check("salary import without payroll settings: told to set them up first", s == 400
              and "payroll settings" in body.get("message", "").lower(), body)
        PayrollSettings.objects.get_or_create(organization=org)
        basic = SalaryComponent.objects.create(organization=org, name="Basic", code=f"B{tag[:4]}".upper(),
                                               component_type="EARNING", component_role="BASIC")
        st = SalaryStructure.objects.create(organization=org, name="Std", code=f"S{tag[:4]}".upper())
        SalaryStructureComponent.objects.create(salary_structure=st, salary_component=basic, amount=D("20000"))
        s, body = post(CO, "imports/preview/", {"kind": "SALARY", "file": xlsx(
            ["Employee", "Salary structure", "Effective from", "Monthly gross"],
            [["ST-100", "Std", "2026-04-01", "20000"], [uma.employee_code, "Std", "2026-04-01", ""],
             ["ST-101", "Std", "2026-04-15", "20000"]])}, fmt="multipart")
        sj = body.get("data") or {}
        serr = {e["row"]: e["errors"] for e in sj.get("errors", [])}
        check("salary preview: employee by old staff number; CTC / gross required; cycle start checked",
              s == 201 and sj["valid_rows"] == 1 and sj["error_rows"] == 2 and "annual_ctc" in serr.get(3, {})
              and "effective_from" in serr.get(4, {}), sj)
        post(CO, "imports/confirm/", {"job_id": sj["id"]})
        check("salary assignment created", EmployeeSalaryAssignment.objects.filter(
            employee=ravi, salary_structure=st, effective_from=date(2026, 4, 1)).exists(),
            ImportJob.objects.get(id=sj["id"]).results)

        # ================= face engine switch
        import app.attendance.face.service as fsw
        fake = mock.MagicMock()
        fake.FaceVerificationError = type("E", (Exception,), {})
        fake.verify_employee_face.return_value = {"verified": True, "similarity": 0.38, "threshold": 0.35,
                                                  "threshold_percent": 35.0}
        with mock.patch.object(fsw, "_engine", fake), mock.patch.object(fsw, "_engine_name", "dlib"):
            res = fsw.verify_employee_face(e1, None)
        check("dlib: company threshold 35 checked as 40 (0.38 fails)", res["verified"] is False
              and res["threshold_percent"] == 40.0 and res["engine"] == "dlib", res)
        fake.validate_profile_photo.side_effect = fake.FaceVerificationError("No face found")
        with mock.patch.object(fsw, "_engine", fake), mock.patch.object(fsw, "_engine_name", "opencv"):
            try:
                fsw.validate_profile_photo(None)
                ok = False
            except fsw.FaceVerificationError as exc:
                ok = str(exc) == "No face found"
        check("engine errors come out as the one FaceVerificationError", ok)
        real = __import__("importlib").import_module

        def broken(name, *a, **k):
            if name.endswith(("dlib_service", "dlib_engine")):     # batch 68: face/dlib_engine.py
                raise ImportError("no dlib")
            return real(name, *a, **k)
        with mock.patch.object(fsw, "_engine", None), mock.patch.object(fsw, "_engine_name", None), \
                mock.patch("importlib.import_module", side_effect=broken), override_settings(FACE_ENGINE="dlib"):
            fsw._load()
            name = fsw._engine_name
        check("dlib missing -> falls back to OpenCV instead of failing", name == "opencv", name)

        # ================= commands
        out = io.StringIO()
        call_command("tds_check", "--year", "2026", "--org", str(org.id), stdout=out)
        check("tds_check runs (read only)", "TDS check 2026-27" in out.getvalue(), out.getvalue()[-200:])
        OrganizationMembership.objects.filter(organization=org, user=uma.user).update(is_active=False)
        out = io.StringIO()
        call_command("ensure_memberships", stdout=out)
        check("ensure_memberships re-enables a missing membership", OrganizationMembership.objects.filter(
            organization=org, user=uma.user, is_active=True).exists(), out.getvalue()[-200:])
    finally:
        for p in patches:
            p.stop()
        mail_cfg.disable()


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
print(f"\nBatch 51: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)