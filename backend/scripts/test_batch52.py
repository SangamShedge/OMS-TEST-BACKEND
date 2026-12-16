"""
Batch 52 checks: company defaults on create (settings + starter data), super admin apply-defaults, platform setup
status / run (roles, permissions, tax rules, PF / ESI rates with the 25,000 ceiling, Maharashtra PT incl. women,
company settings, links to missing users), PT by gender, renumber API guard, colleague search, list safety cap.
Everything is rolled back. Renumbering itself is not run here (it rewrites ids); only its preview / guard.

    python manage.py shell -c "exec(open('scripts/test_batch52.py').read())"
"""
import sys
import traceback
from datetime import date
from decimal import Decimal
from uuid import uuid4

from django.db import connection, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import Organization, OrganizationMembership, Role, User
from app.employees.models import Department, Employee

D = Decimal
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
        return r.status_code, {"_raw": r}


def run():
    from app.accounts.company_defaults import ensure_company_settings
    from app.assets.models import AssetCategory
    from app.attendance.models import AttendanceSettings, Shift
    from app.calendar_app.models import WeeklyOffRule
    from app.clients.models import Client
    from app.helpdesk.models import TicketCategory
    from app.leave.models import LeaveType
    from app.location_master.models import StateMaster
    from app.payroll.models import (CompanyStatutorySettings, EmployeeSalaryAssignment, PayrollSettings,
                                    SalaryStructure, StatutoryRateConfig, StatutorySlab)
    from app.payroll.services.common import get_pt_slab_amount
    from app.worklog.models import WorkCategory

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]

    def user(name, role=emp_role, su=False):
        n[0] += 1
        u = User.objects.create(username=f"b52_{name}_{tag}", email=f"b52_{name}_{tag}@x.test",
                                mobile=f"52{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(), last_name="T",
                                is_superuser=su)
        u.set_password("Old#pass1")
        u.save()
        return u

    def client(u):
        x = APIClient()
        x.force_authenticate(u)
        return x

    sup, owner = user("su", admin_role, su=True), user("owner", admin_role)
    CS, CO = client(sup), client(owner)

    # ================= new company: everything automatic
    s, body = post(CS, "accounts/organization/create/", {"organization_name": f"B52 Alpha {tag}"})
    org = Organization.objects.get(organization_name=f"B52 Alpha {tag}")
    check("company created", s == 201, (s, body.get("message")))
    check("settings records created with the company (attendance, payroll, statutory ...)",
          AttendanceSettings.objects.filter(organization=org).exists()
          and PayrollSettings.objects.filter(organization=org).exists()
          and CompanyStatutorySettings.objects.filter(organization=org, is_pf_applicable=False).exists()
          and ensure_company_settings(org) == [])
    sh = Shift.objects.filter(organization=org).first()
    check("starter shift General 09:00-18:00 with Sunday off",
          sh and sh.name == "General" and str(sh.start_time)[:5] == "09:00" and str(sh.end_time)[:5] == "18:00"
          and WeeklyOffRule.objects.filter(shift=sh, day_of_week=6, week_of_month__isnull=True).exists(), sh)
    lts = {lt.code: lt.annual_allocation for lt in LeaveType.objects.filter(organization=org)}
    check("starter leave types Casual 12 / Sick 6 / Earned 15",
          lts.get("CL") == 12 and lts.get("SL") == 6 and lts.get("EL") == 15, lts)
    check("starter categories: helpdesk, assets, work log",
          set(TicketCategory.objects.filter(organization=org).values_list("name", flat=True)) == {"IT", "HR", "Payroll", "Admin"}
          and AssetCategory.objects.filter(organization=org).count() == 4
          and set(WorkCategory.objects.filter(organization=org).values_list("code", flat=True)) == {"DEV", "MEET", "SUP", "OTHER"})
    std = SalaryStructure.objects.filter(organization=org, code="STD").first()
    con = SalaryStructure.objects.filter(organization=org, code="CONSOL").first()
    check("starter salary structures Standard + Consolidated, nobody assigned",
          std and con and std.components.count() == 3 and con.components.count() == 1 and not con.apply_pf
          and not EmployeeSalaryAssignment.objects.filter(salary_structure__organization=org).exists())

    # the Standard split really works in payroll (calculator, FULL mode)
    org.owner = owner
    org.save(update_fields=["owner"])
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    PayrollSettings.objects.filter(organization=org).update(payslip_mode="FULL")
    calc_emp = Employee.objects.create(organization=org, first_name="Calc", last_name="Emp", mobile=f"63{dg}00001"[:10],
                                       joining_date=date(2025, 1, 1), employee_code=f"K{tag}1")
    s, body = post(CO, "payroll/calculator/", {"period_start": "2026-12-01", "period_end": "2026-12-31",
                                               "salary_structure_id": std.id, "monthly_gross": "30000", "employee_id": calc_emp.id,
                                               "present_days": 31, "payslip_mode": "FULL"})
    items = {i["component_code"]: D(str(i["amount"])) for i in (body.get("data") or {}).get("line_items", [])}
    check("Standard: gross 30,000 -> Basic 15,000 / HRA 6,000 / Special 9,000",
          s == 200 and items.get("BASIC") == 15000 and items.get("HRA") == 6000 and items.get("SPECIAL") == 9000,
          (s, body.get("message"), items))
    s, body = post(CO, "payroll/calculator/", {"period_start": "2026-12-01", "period_end": "2026-12-31",
                                               "salary_structure_id": con.id, "monthly_gross": "18000", "employee_id": calc_emp.id,
                                               "present_days": 31, "payslip_mode": "FULL"})
    items = {i["component_code"]: D(str(i["amount"])) for i in (body.get("data") or {}).get("line_items", [])}
    check("Consolidated: gross 18,000 -> one part 18,000", s == 200 and items.get("CONSOL") == 18000, items)

    # ================= apply-defaults for an existing (bare) company
    bare = Organization.objects.create(organization_name=f"B52 Bare {tag}")
    Shift.objects.create(organization=bare, name="Night", start_time="22:00", end_time="06:00", crosses_midnight=True)
    s, body = post(CO, "accounts/organization/su/apply-defaults/", {"organization_id": bare.id})
    check("apply-defaults: super admin only", s == 403, s)
    s, body = post(CS, "accounts/organization/su/apply-defaults/", {"organization_id": bare.id, "starter_data": True})
    check("apply-defaults preview lists settings + starter data, changes nothing",
          s == 200 and len(body["data"]["settings"]) >= 10 and body["data"]["starter_data"]
          and not AttendanceSettings.objects.filter(organization=bare).exists(), body)
    s, body = post(CS, "accounts/organization/su/apply-defaults/", {"organization_id": bare.id, "starter_data": True,
                                                                     "confirm": True})
    check("apply-defaults confirm: settings added; starter only into empty lists (own Night shift kept, no General)",
          s == 200 and AttendanceSettings.objects.filter(organization=bare).exists()
          and list(Shift.objects.filter(organization=bare).values_list("name", flat=True)) == ["Night"]
          and LeaveType.objects.filter(organization=bare, code="CL").exists()
          and SalaryStructure.objects.filter(organization=bare, code="STD").exists(), body)
    s, body = post(CS, "accounts/organization/su/apply-defaults/", {"organization_id": bare.id, "starter_data": True,
                                                                     "confirm": True})
    check("apply-defaults twice: nothing added", s == 200 and body["data"]["settings"] == []
          and body["data"]["starter_data"] == [], body)

    # ================= platform setup
    StatutoryRateConfig.objects.filter(organization__isnull=True).delete()
    mh = StateMaster.objects.filter(state_name__iexact="Maharashtra").first() or \
        StateMaster.objects.create(state_name="Maharashtra")
    StatutorySlab.objects.filter(slab_type="PT", state=mh).delete()
    bare2 = Organization.objects.create(organization_name=f"B52 Bare2 {tag}")
    s, body = post(CO, "accounts/platform/setup/status/")
    check("platform status: super admin only", s == 403, s)
    s, body = post(CS, "accounts/platform/setup/status/")
    items = {i["key"]: i for i in body["data"]["items"]}
    check("status: checklist with missing items, changes nothing",
          s == 200 and items["statutory_rates"]["status"] == "missing" and items["pt_maharashtra"]["status"] == "missing"
          and items["company_settings"]["status"] == "missing"
          and not StatutoryRateConfig.objects.filter(organization__isnull=True).exists()
          and not AttendanceSettings.objects.filter(organization=bare2).exists(), body["data"]["items"])
    s, body = post(CS, "accounts/platform/setup/run/", {"confirm": True})
    check("run: missing parts filled", s == 200 and body["data"]["added"] >= 3, body.get("message"))
    today = timezone.localdate()

    def cover(code, day):
        return (StatutoryRateConfig.objects.filter(organization__isnull=True, component_code=code,
                                                   effective_from__lte=day)
                .exclude(effective_to__lt=day).order_by("-effective_from").first())
    check("PF ceiling 15,000 before 17 Sep 2026 and 25,000 from it; ESI 0.75 / 3.25 at 21,000",
          cover("PF_EMPLOYEE", date(2026, 9, 1)).wage_ceiling == 15000
          and cover("PF_EMPLOYEE", today).wage_ceiling == 25000 and cover("EPS", today).rate_percentage == D("8.33")
          and cover("ESI_EMPLOYER", today).rate_percentage == D("3.25")
          and cover("ESI_EMPLOYEE", today).wage_ceiling == 21000)
    check("company settings filled for an older company", AttendanceSettings.objects.filter(organization=bare2).exists())
    check("roles Admin and Employee present", Role.objects.filter(name="Admin").exists()
          and Role.objects.filter(name="Employee").exists())
    s, body = post(CS, "accounts/platform/setup/run/", {"confirm": True})
    check("run twice: nothing added (safe to press again)", s == 200 and body["data"]["added"] == 0,
          [i for i in body["data"]["items"] if i["added"]])

    # PT Maharashtra by gender
    feb, dec = date(2027, 2, 15), date(2026, 12, 15)
    check("PT men / everyone: 9,000 -> 175; 20,000 -> 200; February 300",
          get_pt_slab_amount(mh, D("9000"), dec, gender="MALE") == 175
          and get_pt_slab_amount(mh, D("20000"), dec) == 200
          and get_pt_slab_amount(mh, D("20000"), feb, is_february=True, gender="MALE") == 300)
    check("PT women: 20,000 -> nil; 30,000 -> 200, February 300",
          get_pt_slab_amount(mh, D("20000"), dec, gender="FEMALE") == 0
          and get_pt_slab_amount(mh, D("30000"), dec, gender="FEMALE") == 200
          and get_pt_slab_amount(mh, D("30000"), feb, is_february=True, gender="FEMALE") == 300)
    other = StateMaster.objects.exclude(id=mh.id).first() or StateMaster.objects.create(state_name=f"B52 State {tag}")
    StatutorySlab.objects.filter(slab_type="PT", state=other).delete()
    StatutorySlab.objects.create(slab_type="PT", state=other, income_from=D("0"), fixed_amount=D("150"),
                                 effective_from=date(2020, 1, 1))
    check("state without women's slabs: women use the general slabs (as before)",
          get_pt_slab_amount(other, D("20000"), dec, gender="FEMALE") == 150)

    # outdated PF ceiling: warning, then fix_outdated
    StatutoryRateConfig.objects.filter(organization__isnull=True, component_code="PF_EMPLOYEE").delete()
    StatutoryRateConfig.objects.create(component_code="PF_EMPLOYEE", rate_percentage=D("12"),
                                       wage_ceiling=D("15000"), calculation_base="PF_ELIGIBLE",
                                       effective_from=date(2014, 9, 1))
    s, body = post(CS, "accounts/platform/setup/status/")
    st = {i["key"]: i for i in body["data"]["items"]}["statutory_rates"]
    check("open-ended 15,000 PF row -> warning, nothing changed", st["status"] == "warning" and "25,000" in st["detail"]
          and cover("PF_EMPLOYEE", today).wage_ceiling == 15000, st)
    s, body = post(CS, "accounts/platform/setup/run/", {"confirm": True, "fix_outdated": True})
    check("fix_outdated: old row closed 16 Sep 2026, 25,000 from 17 Sep 2026",
          cover("PF_EMPLOYEE", date(2026, 9, 16)).wage_ceiling == 15000
          and cover("PF_EMPLOYEE", today).wage_ceiling == 25000, body.get("message"))

    # imported rows pointing at a user that does not exist here
    slab = StatutorySlab.objects.filter(slab_type="PT", state=mh).first()
    if connection.vendor == "mysql":
        with connection.cursor() as c:
            c.execute("SET FOREIGN_KEY_CHECKS = 0")
            c.execute(f"UPDATE statutory_slabs SET created_by_id = 987654321 WHERE id = {slab.id}")
            c.execute("SET FOREIGN_KEY_CHECKS = 1")
    else:
        StatutorySlab.objects.filter(id=slab.id).update(created_by_id=987654321)
    s, body = post(CS, "accounts/platform/setup/run/", {"confirm": True})
    slab.refresh_from_db()
    check("links to missing users cleared", slab.created_by_id is None, slab.created_by_id)

    # ================= renumber API: guard + preview only
    s, body = post(CO, "accounts/platform/renumber/")
    check("renumber: super admin only", s == 403, s)
    s, body = post(CS, "accounts/platform/renumber/")
    if connection.vendor == "mysql":
        tables = [t["table"] for t in (body.get("data") or {}).get("tables", [])]
        check("renumber preview lists the 7 export tables (MySQL)",
              s == 200 and tables == ["state_master", "district_master", "taluka_master", "pincode_office",
                                      "tax_rules", "statutory_rate_configs", "statutory_slabs"], (s, tables))
    else:
        check("renumber on SQLite refused (MySQL only)", s == 400 and "MySQL" in body.get("message", ""), body)
    with override_settings(DEBUG=False):
        s, body = post(CS, "accounts/platform/renumber/", {"confirm": True})
    check("renumber confirm refused when DEBUG is off (live)", s == 403 and "DEBUG" in body["message"], s)

    # ================= colleague search
    dept = Department.objects.create(organization=org, name=f"Ops {tag}")
    me = Employee.objects.create(organization=org, first_name="Meera", last_name="Self", mobile=f"61{dg}00001"[:10],
                                 user=owner, joining_date=date(2025, 1, 1), employee_code=f"Q{tag}1")
    a = Employee.objects.create(organization=org, first_name="Anand", last_name="Rao", mobile=f"61{dg}00002"[:10],
                                joining_date=date(2025, 1, 1), employee_code=f"Q{tag}2", department_ref=dept,
                                personal_email="anand@x.test")
    Employee.objects.create(organization=org, first_name="Anita", last_name="Gone", mobile=f"61{dg}00003"[:10],
                            joining_date=date(2025, 1, 1), employee_code=f"Q{tag}3", is_active=False)
    Employee.objects.create(organization=bare, first_name="Anand", last_name="Other", mobile=f"61{dg}00004"[:10],
                            joining_date=date(2025, 1, 1), employee_code=f"Q{tag}4")
    s, body = post(CO, "employees/colleagues/", {"search": "an"})
    names = [r["name"] for r in body.get("data", [])]
    check("colleagues: own company, active only, me left out", s == 200 and names == ["Anand Rao"], (s, names))
    row = (body.get("data") or [{}])[0]
    check("colleagues: safe fields only (no mobile / email)", set(row) == {"id", "employee_code", "name",
                                                                          "designation", "department", "profile_photo"},
          row)
    s, body = post(CO, "employees/colleagues/", {"search": "Anand Rao"})
    check("colleagues: full name search", [r["id"] for r in body["data"]] == [a.id], body)
    s, body = post(CO, "employees/colleagues/", {"search": "a"})
    check("colleagues: 1 letter refused", s == 400, s)
    s, body = post(CO, "employees/colleagues/", {"department_id": dept.id, "page_size": 100})
    check("colleagues: browse a department; page_size capped at 20",
          s == 200 and [r["id"] for r in body["data"]] == [a.id] and body["pagination"]["page_size"] == 20, body)

    # ================= list safety cap
    for i in range(3):
        Client.objects.create(organization=org, client_name=f"Cap {tag} {i}", email=f"cap{i}{tag}@x.test",
                              mobile=f"62{dg}0000{i}"[:10], client_code=f"C{tag}{i}")
    with override_settings(LIST_SAFETY_CAP=2):
        s, body = post(CO, "clients/list/", {"search": f"Cap {tag}"})
        check("no page + more rows than the cap: cap rows + pagination.truncated",
              s == 200 and len(body["data"]) == 2 and body["pagination"]["truncated"] is True
              and body["pagination"]["total"] == 3, (s, len(body.get("data") or []), body.get("pagination")))
        s, body = post(CO, "clients/list/", {"search": f"Cap {tag}", "page": 2, "page_size": 2})
        check("page sent: normal page, no truncated flag", s == 200 and len(body["data"]) == 1
              and "truncated" not in body["pagination"] and body["pagination"]["total"] == 3, body.get("pagination"))
    s, body = post(CO, "clients/list/", {"search": f"Cap {tag}"})
    check("under the cap: all rows, no pagination key (as before)", s == 200 and len(body["data"]) == 3
          and "pagination" not in body, body.get("pagination"))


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
print(f"\nBatch 52: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
