"""
Batch 53 checks: fixes (probation date on edit, JSON edits no longer crash, LOP not booked twice in the
accounting journal, reporting managers see Approve on team gate passes / diary entries, import requires
mobile, missed-day pair id, survey admin detail, applicant pre-joining status) and the new bulk tools
(bulk transfer, manager handover + warnings, bulk logins, bulk resend, master export, project team bulk add,
bulk asset issue / return, super admin login lookup, owner sign-in help, assign-user by email).
Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch53.py').read())"
"""
import sys
import traceback
from datetime import date, time, timedelta
from decimal import Decimal
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

D = Decimal
RESULTS = []
TODAY = timezone.localdate()


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None):
    r = c.post("/" + url, data or {}, format="json")
    if r.get("Content-Type", "").startswith("application/vnd.openxmlformats"):
        return r.status_code, {"xlsx": r.content}
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from app.assets.models import Asset, AssetCategory
    from app.attendance.models import AttendanceCorrection
    from app.attendance.services import create_missed_day_request
    from app.clients.models import Client
    from app.employees.models import EmploymentEvent, ProbationEvent
    from app.engagement.models import Survey
    from app.expenses.models import Expense
    from app.gatepass.models import GatePass
    from app.payroll.models import PayrollLineItem, PayrollRecord, PayrollRun
    from app.payroll.services.accounting import journal
    from app.projects.models import Project, ProjectTeamAllocation
    from app.recruitment.models import Applicant
    from app.worklog.models import WorkEntry

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]

    def user(name, role=emp_role, su=False):
        n[0] += 1
        return User.objects.create(username=f"b53_{name}_{tag}", email=f"b53_{name}_{tag}@x.test",
                                   mobile=f"53{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(),
                                   last_name="T", is_superuser=su)

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B53 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, login=True, **kw):
        n[0] += 1
        u = None
        if login:
            u = user(name)
            OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        kw.setdefault("mobile", f"63{dg}{n[0]:05d}"[:10])
        kw.setdefault("personal_email", f"b53e_{name}_{tag}@x.test")
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B53-{name}-{tag}", user=u, employment_status="ACTIVE",
                                       joining_date=date(2024, 1, 1), **kw)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    hr = employee("hr", access_role=roles["HR Manager"])
    m = employee("m", reports_to=hr)                    # manager without a role
    r1 = employee("r1", reports_to=m)
    r2 = employee("r2", reports_to=m)
    m2 = employee("m2")
    CO, CM, C1 = client(owner), client(m.user), client(r1.user)

    # ================= 1. probation date on edit
    s, body = post(CO, "employees/update/", {"employee_id": r2.id, "probation_end_date": "2024-06-30"})
    r2.refresh_from_db()
    check("edit: probation date saved and probation started",
          s == 200 and r2.probation_end_date == date(2024, 6, 30) and r2.confirmation_status == "ON_PROBATION"
          and ProbationEvent.objects.filter(employee=r2, action="STARTED").exists(), body)
    s, body = post(CO, "employees/update/", {"employee_id": r2.id, "probation_end_date": "2024-09-30"})
    check("edit: change while on probation refused (use extend / confirm)",
          s == 400 and "probation_end_date" in (body.get("errors") or {}), body)
    s, body = post(CO, "employees/update/", {"employee_id": r1.id, "probation_end_date": "2023-01-01"})
    check("edit: probation before joining refused", s == 400, body)

    # ================= 2. JSON edits with a list of ids no longer crash
    cl = Client.objects.create(organization=org, client_code=f"C{tag}", client_name="Acme")
    s1, b1 = post(CO, "clients/update/", {"client_id": cl.id, "client_name": "Acme 2", "remove_document_ids": [999999]})
    pr = Project.objects.create(organization=org, client=cl, project_code=f"P{tag}", project_name="Portal",
                                total_cost=D("1000"), status="in_progress")
    s2, b2 = post(CO, "projects/update/", {"project_id": pr.id, "project_name": "Portal 2",
                                           "remove_document_ids": [999999]})
    ex = Expense.objects.create(organization=org, expense_number=f"EX{tag}", title="AWS", expense_type="cloud",
                                amount=D("100"), expense_date=TODAY, payment_status="paid", payment_date=TODAY,
                                payment_method="UPI")
    s3, b3 = post(CO, "expenses/update/", {"expense_id": ex.id, "title": "AWS 2", "remove_document_ids": "1,2"})
    check("JSON edit: client / project / expense save (was a server error)",
          (s1, s2, s3) == (200, 200, 200), [(s1, b1), (s2, b2), (s3, b3)])
    import pathlib
    left = [p for p in ("clients", "projects", "expenses", "payments", "communications")
            if ".data.getlist(" in pathlib.Path(f"app/{p}/views.py").read_text(encoding="utf-8")]
    check("no unguarded request.data.getlist left in the edit views", not left, left)
    from common.services import data_list
    check("data_list: JSON list, comma text, one value, junk dropped",
          data_list({"x": [1, "2"]}, "x", ints=True) == [1, 2] and data_list({"x": "3,4"}, "x", ints=True) == [3, 4]
          and data_list({"x": 5}, "x", ints=True) == [5] and data_list({"x": ["a", 6]}, "x", ints=True) == [6]
          and data_list({}, "x") == [])

    # ================= 3. LOP booked once in the journal
    run_ = PayrollRun.objects.create(organization=org, period_start=date(2026, 1, 1), period_end=date(2026, 1, 31),
                                     status="FINALIZED")
    rec = PayrollRecord.objects.create(payroll_run=run_, organization=org, employee=r1, monthly_salary=D("30000"),
                                       gross_earnings=D("30000"), total_deductions=D("2800"), net=D("27200"),
                                       pf_employee=D("1800"))
    for t, code, v in (("EARNING", "BASIC", 20000), ("EARNING", "HRA", 10000), ("LOP", "LOP", 1000),
                       ("DEDUCTION", "PF", 1800)):
        PayrollLineItem.objects.create(payroll_record=rec, component_code=code, component_name=code, component_type=t,
                                       amount=D(v))
    j = journal(run_)
    by = {e["ledger"]: e for e in j["entries"]}
    check("journal with LOP: no Salary Adjustments / Other deductions, salary expense = 29,000, balanced",
          j["balanced"] and "Salary Adjustments" not in by and not any("Other" in k for k in by)
          and abs(sum(e["debit"] for e in j["entries"] if "Salar" in e["ledger"] and e["debit"]) - 29000) < 0.01,
          j["entries"])

    # ================= 4. reporting manager sees Approve on team gate passes / diary entries
    gp = GatePass.objects.create(organization=org, employee=r1, pass_number=f"GP{tag}", pass_date=TODAY,
                                 out_time=time(11, 0), expected_return_time=time(12, 0), reason="Bank",
                                 approval_levels=1, current_stage=1)
    s, body = post(CM, "gatepass/list/", {"awaiting_me": True})
    rows = body.get("data") or []
    check("gate pass list: manager without a role gets can_review and awaiting_me",
          s == 200 and [r["id"] for r in rows] == [gp.id] and rows[0]["actions"]["can_review"] is True, body)
    s, body = post(CM, "gatepass/detail/", {"gate_pass_id": gp.id})
    check("gate pass detail: can_review for the manager", s == 200 and body["data"]["actions"]["can_review"] is True,
          body)
    s, body = post(C1, "gatepass/my/list/")
    check("the employee does not get can_review on their own pass",
          s == 200 and all(not r["actions"]["can_review"] for r in body.get("data") or []), body)
    we = WorkEntry.objects.create(organization=org, employee=r1, work_date=TODAY - timedelta(days=1), title="API",
                                  start_time=time(10, 0), end_time=time(12, 0), status="SUBMITTED")
    s, body = post(CM, "worklog/list/")
    row = next((r for r in body.get("data") or [] if r["id"] == we.id), None)
    check("work diary list: can_review for the manager", s == 200 and row and row["actions"]["can_review"] is True,
          body)
    s, body = post(CM, "worklog/detail/", {"entry_id": we.id})
    check("work diary detail: can_review for the manager",
          s == 200 and body["data"]["actions"]["can_review"] is True, body)

    # ================= 5. import: mobile required, 10 digits
    from app.data_import.services import COLUMNS
    import io
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    keys = [k for k, *_x in COLUMNS["EMPLOYEES"]]
    labels = [lb for _k, lb, *_x in COLUMNS["EMPLOYEES"]]
    ws.append(labels)

    def row_(**v):
        ws.append([v.get(k, "") for k in keys])
    row_(first_name="No", last_name="Mobile", joining_date="2025-04-01")
    row_(first_name="Short", last_name="Mobile", mobile="12345", joining_date="2025-04-01")
    row_(first_name="Plus", last_name="Ninety", mobile="+91 98765 " + dg + "21", joining_date="2025-04-01")
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    buf.name = "emp.xlsx"
    r = CO.post("/imports/preview/", {"kind": "EMPLOYEES", "file": buf}, format="multipart")
    body = r.json()
    prows = (body.get("data") or {}).get("errors") or []
    errs = {x.get("row"): x.get("errors") for x in prows}
    check("import preview: empty mobile -> Required; 5 digits -> 10-digit error; +91 form accepted",
          r.status_code in (200, 201) and "Required." in (errs.get(2) or {}).get("mobile", [])
          and any("10-digit" in m for m in (errs.get(3) or {}).get("mobile", []))
          and "mobile" not in (errs.get(4) or {}), body)

    # ================= 6. missed-day pair id
    _att, (ci, co) = create_missed_day_request(r1, org, TODAY - timedelta(days=3),
                                               timezone.make_aware(timezone.datetime.combine(TODAY - timedelta(days=3), time(9))),
                                               timezone.make_aware(timezone.datetime.combine(TODAY - timedelta(days=3), time(18))),
                                               "Forgot", r1.user)
    s, body = post(CO, "attendance/corrections/list/", {})
    pairs = {x["id"]: x.get("paired_correction_id") for x in (body.get("data") or [])}
    check("corrections list: each half of a missed-day request names the other",
          s == 200 and pairs.get(ci.id) == co.id and pairs.get(co.id) == ci.id, body)

    # ================= 7. survey admin detail
    sv = Survey.objects.create(organization=org, kind="SURVEY", title="Pulse", status="DRAFT",
                               audience_type="ALL", created_by=owner)
    s, body = post(CO, "engagement/surveys/admin-detail/", {"survey_id": sv.id})
    check("survey admin detail: draft with questions, audience size, can_edit",
          s == 200 and body["data"]["can_edit"] is True and body["data"]["questions"] == []
          and body["data"]["audience_size"] >= 5 and body["data"]["responses"] == 0, body)
    s, body = post(C1, "engagement/surveys/admin-detail/", {"survey_id": sv.id})
    check("survey admin detail: employee refused", s == 403, s)

    # ================= 8. applicant pre-joining status
    ap = Applicant.objects.create(organization=org, applicant_code=f"APP-{tag}", first_name="Cand", last_name="T",
                                  mobile=f"73{dg}00001", email=f"cand{tag}@x.test", applied_on=TODAY,
                                  status="SELECTED", stage="ONBOARDING", preboarding_sent_at=timezone.now())
    s, body = post(CO, "recruitment/applicant/detail/", {"applicant_id": ap.id})
    d = body.get("data") or {}
    d = d.get("applicant", d)
    check("applicant detail: pre-joining link sent, not filled yet",
          s == 200 and d.get("preboarding_status") == "SENT" and d.get("preboarding_sent_at")
          and d.get("preboarding_submitted_at") is None, body)

    # ================= 9. bulk transfer
    s, body = post(CO, "employees/bulk-transfer/", {"employee_ids": [r1.id, r2.id, 999999],
                                                    "reports_to_id": m2.id})
    check("bulk transfer preview: 2 would change, 1 error, nothing saved",
          s == 200 and body["data"]["summary"] == {"READY": 2, "NO_CHANGE": 0, "ERROR": 1}
          and Employee.objects.get(id=r1.id).reports_to_id == m.id, body)
    s, body = post(CO, "employees/bulk-transfer/", {"employee_ids": [m.id], "reports_to_id": r1.id})
    check("bulk transfer: reporting loop refused", s == 200 and body["data"]["rows"][0]["status"] == "ERROR"
          and "reports_to_id" in body["data"]["rows"][0]["errors"], body)
    s, body = post(CO, "employees/bulk-transfer/", {"employee_ids": [m2.id], "access_role_id": roles["HR Manager"].id,
                                                    "apply": True})
    m2.refresh_from_db()
    check("bulk transfer: access role applied", s == 200 and m2.access_role_id == roles["HR Manager"].id, body)
    s, body = post(client(hr.user), "employees/bulk-transfer/", {"employee_ids": [r1.id]})
    check("bulk transfer: nothing to change -> 400", s == 400, body)

    # ================= 10. manager handover
    s, body = post(CO, "employees/manager-handover/", {"from_employee_id": m.id, "to_employee_id": m2.id})
    check("handover preview: both reports, pending requests counted, nothing saved",
          s == 200 and body["data"]["summary"]["moved"] == 0 and body["data"]["summary"]["ready"] == 2
          and body["data"]["pending_total"] >= 2 and Employee.objects.get(id=r1.id).reports_to_id == m.id, body)
    s, body = post(CO, "employees/manager-handover/", {"from_employee_id": m.id, "to_employee_id": m2.id,
                                                       "apply": True})
    moved = Employee.objects.filter(id__in=[r1.id, r2.id], reports_to=m2).count()
    check("handover apply: both moved with a MANAGER_CHANGE history row",
          s == 200 and body["data"]["summary"]["moved"] == 2 and moved == 2
          and EmploymentEvent.objects.filter(employee=r1, event_type="MANAGER_CHANGE").exists(), body)
    s, body = post(CO, "employees/manager-handover/", {"from_employee_id": m.id, "to_employee_id": m2.id})
    check("handover: nobody left -> 400", s == 400, body)
    s, body = post(CO, "employees/deactivate/", {"employee_id": m2.id, "last_working_day": str(TODAY)})
    check("deactivate: warns about people still reporting to them",
          s == 200 and body["data"]["direct_reports"]["count"] == 2 and "Manager handover" in body["message"], body)
    s, body = post(CO, "employees/manager-handover/", {"from_employee_id": m2.id, "to_employee_id": m.id,
                                                       "apply": True})
    check("handover from an inactive manager works", s == 200 and body["data"]["summary"]["moved"] == 2, body)

    # ================= 11. bulk logins / resend
    a = employee("na", login=False)
    b = employee("nb", login=False, mobile=None)
    s, body = post(CO, "employees/bulk-create-logins/", {"employee_ids": [a.id, b.id, r1.id]})
    st = {x["employee_code"]: x["status"] for x in body["data"]["rows"]}
    check("bulk logins preview: ready / mobile missing / already has one",
          s == 200 and st == {a.employee_code: "READY", b.employee_code: "ERROR", r1.employee_code: "SKIPPED"}
          and not Employee.objects.get(id=a.id).user_id, body)
    s, body = post(CO, "employees/bulk-create-logins/", {"employee_ids": [a.id, b.id], "apply": True})
    a.refresh_from_db()
    check("bulk logins apply: login + membership for a, b listed",
          s == 200 and a.user_id and OrganizationMembership.objects.filter(organization=org, user_id=a.user_id).exists()
          and body["data"]["summary"]["ERROR"] == 1, body)
    s, body = post(CO, "employees/bulk-resend-login/", {"not_signed_in": True})
    check("bulk resend: everyone who never signed in", s == 200 and body["data"]["summary"]["SENT"] >= 5, body)
    s, body = post(C1, "employees/bulk-create-logins/", {"employee_ids": [a.id]})
    check("bulk logins: plain employee refused", s == 403, s)

    # ================= 12. master export
    Employee.objects.filter(id=r1.id).update(pan_number="ABCDE1234F", bank_account_number="50100234567890")
    s, body = post(CO, "employees/export/", {})
    from openpyxl import load_workbook
    ok_x = s == 200 and "xlsx" in body
    txt = ""
    if ok_x:
        wsx = load_workbook(io.BytesIO(body["xlsx"])).active
        txt = " ".join(str(c.value) for row in wsx.iter_rows() for c in row if c.value is not None)
    check("export: xlsx with the full master (PAN in full for employee.update)",
          ok_x and r1.employee_code in txt and "ABCDE1234F" in txt and "UAN" in txt, s)
    vrole = AccessRole.objects.create(organization=org, name=f"Viewer {tag}")
    from app.accounts.models import AccessRolePermission, Permission
    p = Permission.objects.filter(code="employee.view_all").first()
    if p:
        AccessRolePermission.objects.create(access_role=vrole, permission=p)
    viewer = employee("viewer", access_role=vrole)
    s, body = post(client(viewer.user), "employees/export/", {})
    txt = ""
    if s == 200 and "xlsx" in body:
        txt = " ".join(str(c.value) for row in load_workbook(io.BytesIO(body["xlsx"])).active.iter_rows()
                       for c in row if c.value is not None)
    check("export: view_all only -> PAN / account masked", s == 200 and "ABCDE1234F" not in txt
          and "XXXXXX234F" in txt, s)

    # ================= 13. project team bulk add
    ProjectTeamAllocation.objects.create(project=pr, employee=r2, allocation_percentage=50, allocated_by=owner)
    s, body = post(CO, "projects/team-allocation/bulk-create/", {"project": pr.id, "employee_ids": [r1.id, r2.id, a.id],
                                                                 "project_role": "Developer",
                                                                 "allocation_percentage": 50})
    check("team bulk add: 2 added, 1 already on the team skipped",
          s == 200 and body["data"]["summary"] == {"ADDED": 2, "SKIPPED": 1, "ERROR": 0}
          and ProjectTeamAllocation.objects.filter(project=pr, is_active=True).count() == 3, body)

    # ================= 14. bulk asset issue / return
    cat = AssetCategory.objects.create(organization=org, name=f"Laptop {tag}")
    a1, a2 = (Asset.objects.create(**{k: v for k, v in dict(organization=org, category=cat, name=f"L{i}",
                                                            asset_code=f"AS{tag}{i}", status="AVAILABLE").items()})
              for i in (1, 2))
    s, body = post(CO, "assets/asset/bulk-assign/", {"items": [{"asset_id": a1.id, "employee_id": r1.id},
                                                               {"asset_id": a2.id, "employee_id": r1.id},
                                                               {"asset_id": a1.id, "employee_id": r2.id}]})
    check("bulk issue: 2 issued, duplicate asset refused",
          s == 200 and body["data"]["summary"] == {"ASSIGNED": 2, "ERROR": 1}
          and Asset.objects.filter(current_holder=r1).count() == 2, body)
    s, body = post(CO, "assets/asset/bulk-return/", {"employee_id": r1.id})
    check("bulk return: everything r1 holds",
          s == 200 and body["data"]["summary"]["RETURNED"] == 2
          and not Asset.objects.filter(current_holder=r1).exists(), body)

    # ================= 15. super admin: lookup, owner sign-in help, assign-user by email
    sup = user("su", su=True)
    CS = client(sup)
    s, body = post(CS, "accounts/user/lookup/", {"email": owner.email.upper()})
    found = (body.get("data") or [{}])[0]
    check("lookup by email: the owner with company and owner flag",
          s == 200 and found.get("id") == owner.id
          and any(c["organization_id"] == org.id and c["is_owner"] for c in found.get("companies", [])), body)
    s, body = post(CS, "accounts/user/lookup/", {"mobile": "+91 " + r1.user.mobile})
    check("lookup by mobile (+91 ignored): employee record listed",
          s == 200 and body["data"][0]["employee_records"][0]["employee_id"] == r1.id, body)
    s, body = post(CO, "accounts/user/lookup/", {"email": owner.email})
    check("lookup: company owner refused", s == 403, s)
    old_hash = User.objects.get(id=owner.id).password
    s, body = post(CS, "accounts/organization/su/owner-login/", {"organization_id": org.id})
    owner.refresh_from_db()
    check("owner sign-in help: new temporary password", s == 200 and owner.password != old_hash
          and owner.password_is_temporary, body)
    s, body = post(CO, "accounts/organization/su/owner-login/", {"organization_id": org.id})
    check("owner sign-in help: only the super admin", s == 403, s)
    loose = user("loose")
    s, body = post(CO, "accounts/organization/assign-user/", {"organization_id": org.id, "email": loose.email})
    check("assign-user by email, role defaults to Employee",
          s in (200, 201) and OrganizationMembership.objects.filter(organization=org, user=loose, is_active=True).exists()
          and User.objects.get(id=loose.id).role_id == emp_role.id, body)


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
print(f"\nBatch 53: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
