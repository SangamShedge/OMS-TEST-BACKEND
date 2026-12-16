"""
Batch 31 checks: exits (resignation, 2-level approval, checklist with asset return, withdraw,
HR-started termination), full & final settlement (salary, leave encashment, gratuity, notice
recovery / pay, reimbursements, manual lines, approve by someone else, pay, payroll skip,
complete), and the PF ECR / ESI / PT / LWF returns.
The clock starts at 10 December 2026.

Run after the settings / urls lines, makemigrations exits approvals, migrate,
seed_org_access --update-defaults; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch31.py').read())"
"""
import sys
import traceback
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest import mock
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

D = Decimal
RESULTS = []
CLOCK = [timezone.make_aware(datetime.combine(date(2026, 12, 10), time(10, 0)))]
TARGET = "app.payroll.services.computation.compute_attendance_counts"


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None):
    r = c.post("/" + url, data or {}, format="json")
    ctype = r.get("Content-Type", "")
    if ctype.startswith("application/pdf"):
        return r.status_code, {"pdf": r.content[:5]}
    if ctype.startswith("text/plain"):
        return r.status_code, {"text": r.content.decode()}
    if ctype.startswith("application/vnd.openxmlformats"):
        return r.status_code, {"xlsx": True}
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def attendance(days, absent=0):
    Z = D("0")
    return {
        "counts": {"working_days": D(days), "present_days": D(days - absent), "half_days": Z, "absent_days": D(absent),
                   "paid_leave_days": Z, "unpaid_leave_days": Z, "holiday_days": Z, "weekly_off_days": Z,
                   "not_employed_days": Z, "not_employed_working_days": Z},
        "overtime_minutes": 0, "late_minutes": 0, "warnings": [], "notes": [],
        "requires_review": False, "sources": {},
    }


def run():
    from app.assets.models import Asset, AssetAssignment, AssetCategory
    from app.exits.models import ExitChecklistItem, ExitRequest
    from app.expenses.models import EmployeeReimbursement
    from app.leave.models import EmployeeLeaveBalance, LeaveType
    from app.payroll.models import (
        CompanyStatutorySettings, EmployeeSalaryAssignment, PayrollRun, PayrollSettings, SalaryComponent,
        SalaryStructure, SalaryStructureComponent, StatutoryRateConfig,
    )
    from app.payroll.services.processing import finalize_payroll, generate_payroll

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b31_{name}_{tag}", email=f"b31_{name}_{tag}@x.test",
                                   mobile=f"31{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B31 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        kw.setdefault("joining_date", date(2024, 1, 1))
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B31-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", **kw)

    hr = employee("hr", roles["HR Manager"])
    mgr = employee("mgr", roles["Department Manager"], reports_to=hr)
    pm = employee("pm", roles["Payroll Manager"])
    a = employee("a", reports_to=mgr, joining_date=date(2020, 1, 1), date_of_birth=date(1990, 5, 1),
                 pf_uan="100100100100", pan_number="AAAPA1234A", esi_ip_number="1111111111")
    b = employee("b", reports_to=mgr, joining_date=date(2026, 6, 1), date_of_birth=date(1995, 5, 1),
                 pf_uan="200200200200", pan_number="BBBPB1234B", esi_ip_number="2222222222")

    def client(u):
        x = APIClient()
        x.force_authenticate(u)
        return x

    CO, CH, CM, CP, CA, CB = (client(x) for x in (owner, hr.user, mgr.user, pm.user, a.user, b.user))

    # ---- payroll fixture: PF + ESI; a 1,00,000 (basic 50,000), b 18,000 (ESI covered)
    PayrollSettings.objects.filter(organization=org).delete()
    PayrollSettings.objects.create(organization=org, cycle_start_day=1, payslip_mode="FULL", salary_basis="CALENDAR_DAYS")
    CompanyStatutorySettings.objects.filter(organization=org).delete()
    CompanyStatutorySettings.objects.create(organization=org, is_pf_applicable=True, is_esi_applicable=True,
                                            pf_contribution_type="COMPANY_SPECIFIC")  # batch 52: own rates, whatever platform rates exist
    for code, rate, ceiling, base in (("PF_EMPLOYEE", "12", "15000", "PF_ELIGIBLE"),
                                      ("PF_EMPLOYER", "12", "15000", "PF_ELIGIBLE"),
                                      ("EPS", "8.33", "15000", "PF_ELIGIBLE"), ("EDLI", "0.5", "15000", "PF_ELIGIBLE"),
                                      ("ESI_EMPLOYEE", "0.75", "21000", "ESI_ELIGIBLE"),
                                      ("ESI_EMPLOYER", "3.25", "21000", "ESI_ELIGIBLE")):
        StatutoryRateConfig.objects.create(organization=org, component_code=code, rate_percentage=D(rate),
                                           wage_ceiling=D(ceiling), calculation_base=base,
                                           effective_from=date(2014, 1, 1))
    comps = {}
    for code, role, pf in (("BASIC", "BASIC", True), ("HRA", "HRA", False), ("SPECIAL", "ALLOWANCE", False)):
        comps[code] = SalaryComponent.objects.create(organization=org, name=code.title(), code=code,
                                                     component_type="EARNING", calculation_type="FIXED",
                                                     component_role=role, is_pf_eligible=pf, is_esi_eligible=True)
    for code_, parts, e in (("S100", (("BASIC", 50000), ("HRA", 20000), ("SPECIAL", 30000)), a),
                            ("S18", (("BASIC", 10000), ("SPECIAL", 8000)), b)):
        stc = SalaryStructure.objects.create(organization=org, name=code_, code=code_)
        for c_, amt in parts:
            SalaryStructureComponent.objects.create(salary_structure=stc, salary_component=comps[c_], amount=D(amt))
        EmployeeSalaryAssignment.objects.create(organization=org, employee=e, salary_structure=stc,
                                                effective_from=e.joining_date)

    # ================= statutory returns from November (1 absent day each)
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(30, absent=1)):
        nov = PayrollRun.objects.create(organization=org, period_start=date(2026, 11, 1), period_end=date(2026, 11, 30))
        generate_payroll(nov)
    finalize_payroll(nov)
    s, body = post(CA, "payroll/statutory/reports/pf-ecr/", {"run_id": nov.id})
    check("employee cannot open statutory returns", s == 403, s)
    s, body = post(CP, "payroll/statutory/reports/pf-ecr/", {"run_id": nov.id})
    rows = {r["employee_code"]: r for r in body.get("data", {}).get("rows", [])}
    ra = rows.get(a.employee_code, {})
    check("ECR a: gross 96,667, EPF/EPS/EDLI wages 15,000, EE 1,800, EPS 1,250, ER 550, NCP 1",
          s == 200 and (ra.get("gross_wages"), ra.get("epf_wages"), ra.get("eps_wages"), ra.get("edli_wages"),
                        ra.get("ee_share"), ra.get("eps_contribution"), ra.get("er_share"), ra.get("ncp_days"))
          == (96667, 15000, 15000, 15000, 1800, 1250, 550, 1), ra)
    s, body = post(CP, "payroll/statutory/reports/pf-ecr/", {"run_id": nov.id, "format": "txt"})
    lines = body.get("text", "").splitlines()
    check("ECR text: one line per member, 11 fields joined by #~#",
          s == 200 and len(lines) == 2 and all(len(l.split("#~#")) == 11 for l in lines)
          and lines[0] == "100100100100#~#A T#~#96667#~#15000#~#15000#~#15000#~#1800#~#1250#~#550#~#1#~#0", lines)
    s, body = post(CP, "payroll/statutory/reports/esi/", {"run_id": nov.id})
    rows = {r["employee_code"]: r for r in body.get("data", {}).get("rows", [])}
    check("ESI: b covered (29 days, wages 17,400), a above ceiling (reason 4)",
          s == 200 and rows[b.employee_code]["days"] == 29 and rows[b.employee_code]["wages"] == 17400
          and rows[b.employee_code]["reason_code"] == "" and rows[a.employee_code]["reason_code"] == "4", rows)
    s, body = post(CP, "payroll/statutory/reports/esi/", {"run_id": nov.id, "format": "xlsx"})
    check("ESI Excel", s == 200 and body.get("xlsx"), s)
    s1, b1 = post(CP, "payroll/statutory/reports/pt/", {"run_id": nov.id})
    s2, b2 = post(CP, "payroll/statutory/reports/lwf/", {"run_id": nov.id})
    check("PT / LWF reports (not applicable -> empty)", s1 == 200 and b1["data"]["rows"] == []
          and s2 == 200 and b2["data"]["rows"] == [], (b1, b2))
    s, body = post(CP, "payroll/statutory/reports/esi/", {"run_id": nov.id, "format": "txt"})
    check("txt only for ECR", s == 400, s)

    # ================= exit settings
    el = LeaveType.objects.create(organization=org, name="Earned", code="EL", annual_allocation=D("12"), is_paid=True)
    EmployeeLeaveBalance.objects.create(organization=org, employee=a, leave_type=el, leave_year=2026,
                                        opening_balance=D("0"), allocated_days=D("10"), used_days=D("0"),
                                        pending_days=D("0"))
    s, body = post(CH, "exits/settings/", {"encashable_leave_type_ids": [999999]})
    check("unknown leave type refused", s == 400, body)
    s, body = post(CH, "exits/settings/", {"encashable_leave_type_ids": [el.id]})
    check("settings saved (defaults: 30 days notice, gratuity 5 / 1 years, 2 working days)",
          s == 200 and body["data"]["default_notice_days"] == 30 and body["data"]["gratuity_min_years"] == 5
          and body["data"]["gratuity_min_years_fixed_term"] == 1 and body["data"]["fnf_due_working_days"] == 2, body)

    # assets + reimbursement held by a
    cat = AssetCategory.objects.create(organization=org, name="Laptops")
    asset = Asset.objects.create(organization=org, asset_code=f"LT-{tag}", category=cat, name="ThinkPad",
                                 status="ASSIGNED", current_holder=a)
    assign = AssetAssignment.objects.create(asset=asset, employee=a, assigned_on=date(2024, 1, 2))
    EmployeeReimbursement.objects.create(organization=org, employee=a, reimbursement_number=f"R31-{tag}",
                                         title="Cab", expense_type="travel", amount=D("1500"),
                                         expense_date=date(2026, 12, 1), status="APPROVED")

    # ================= resignation
    s, body = post(CA, "exits/my/status/")
    check("status: no exit, notice 30 days", s == 200 and body["data"] is None and body["rules"]["notice_days"] == 30,
          body)
    s, body = post(CA, "exits/my/resign/", {"reason_category": "BETTER_OPPORTUNITY"})
    check("reason required", s == 400 and "reason" in body.get("errors", {}), body)
    s, body = post(CA, "exits/my/resign/", {"reason_category": "BETTER_OPPORTUNITY", "reason": "New role",
                                            "requested_last_day": "2026-12-31"})
    ex = body.get("data") or {}
    check("resigned: PENDING, last day 31 Dec, 9 notice days short", s == 201 and ex["status"] == "PENDING"
          and ex["last_working_day"] == "2026-12-31" and ex["notice_shortfall_days"] == 9, ex)
    s, body = post(CA, "exits/my/resign/", {"reason": "again"})
    check("second open exit refused", s == 400, body)

    post(CO, "approvals/workflows/", {"module": "EXIT", "levels": 2})
    s, body = post(CA, "exits/review/", {"exit_id": ex["id"], "approve": True})
    check("employee cannot review", s == 403, s)
    s, body = post(CM, "exits/review/", {"exit_id": ex["id"], "approve": True})
    check("manager approves stage 1 -> still PENDING at stage 2", s == 200 and body["data"]["status"] == "PENDING"
          and body["data"]["approval"]["current_stage"] == 2, body)
    s, body = post(CM, "exits/review/", {"exit_id": ex["id"], "approve": True})
    check("manager cannot do stage 2", s == 403, (s, body))
    s, body = post(CH, "approvals/inbox/")
    check("HR inbox shows the exit", s == 200 and any(r["module"] == "EXIT" for r in body["data"]), body)
    s, body = post(CH, "exits/review/", {"exit_id": ex["id"], "approve": True})
    a.refresh_from_db()
    d = body.get("data") or {}
    check("HR final approval -> APPROVED, resignation_date set, checklist 5 + 1 asset",
          s == 200 and d["status"] == "APPROVED" and a.resignation_date == date(2026, 12, 31)
          and len(d["checklist"]) == 6 and any(i["asset_assignment_id"] == assign.id for i in d["checklist"]), d)
    s, body = post(CM, "exits/list/")
    check("manager list (team scope) shows a", s == 200 and body["scope_applied"] == "team"
          and [r["employee"]["id"] for r in body["data"]] == [a.id], body)
    s, body = post(CA, "employees/detail/", {"employee_id": a.id})
    check("employee detail carries the exit block", s == 200 and body["data"]["exit"]["status"] == "APPROVED", body)

    # ================= settlement
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(31)):
        s, body = post(CP, "exits/fnf/calculate/", {"exit_id": ex["id"]})
    st = body.get("data") or {}
    lines = {l["code"]: l for l in st.get("lines", [])}
    check("salary Dec 1,00,000 + PF 1,800", lines.get("SALARY", {}).get("amount") == "100000.00"
          and lines.get("PF", {}).get("amount") == "1800.00", lines)
    check("leave encashment 10 days x 1,666.67 = 16,666.70", lines.get("LEAVE_ENC", {}).get("amount") == "16666.70",
          lines.get("LEAVE_ENC"))
    check("gratuity 7 years: 15/26 x 50,000 x 7 = 2,01,923.08", lines.get("GRATUITY", {}).get("amount") == "201923.08",
          lines.get("GRATUITY"))
    check("notice recovery 9 days x 3,333.33 = 29,999.97",
          lines.get("NOTICE_RECOVERY", {}).get("amount") == "29999.97", lines.get("NOTICE_RECOVERY"))
    check("approved reimbursement 1,500", lines.get("REIMB", {}).get("amount") == "1500.00", lines.get("REIMB"))
    check("net = 3,20,089.78 - 31,799.97 = 2,88,289.81; due after the last day; asset warning",
          st["net_payable"] == "288289.81" and str(st["due_date"]) == "2027-01-02"
          and any("asset" in w for w in st["warnings"]), (st["net_payable"], st["due_date"], st["warnings"]))
    s, body = post(CP, "exits/fnf/approve/", {"exit_id": ex["id"]})
    check("the person who calculated cannot approve", s == 403, (s, body))

    post(CH, "exits/update/", {"exit_id": ex["id"], "notice_recovery_waived": True})
    s, body = post(CH, "exits/fnf/line/add/", {"exit_id": ex["id"], "line_type": "DEDUCTION", "name": "Asset damage",
                                               "amount": "2000"})
    check("manual line added", s == 200 and any(l["is_manual"] for l in body["data"]["lines"]), body)
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(31)):
        s, body = post(CH, "exits/fnf/calculate/", {"exit_id": ex["id"]})
    st = body["data"]
    codes = [l["code"] for l in st["lines"]]
    check("recalculate: recovery waived (no NOTICE_RECOVERY), manual 2,000 kept: net 3,20,089.78 - 3,800 = 3,16,289.78",
          "NOTICE_RECOVERY" not in codes and "MANUAL" in codes and st["net_payable"] == "316289.78", (codes, st["net_payable"]))
    s, body = post(CH, "exits/fnf/approve/", {"exit_id": ex["id"]})
    check("HR (no fnf.approve) cannot approve", s == 403, s)
    s, body = post(CP, "exits/fnf/approve/", {"exit_id": ex["id"]})
    check("payroll manager approves", s == 200 and body["data"]["status"] == "APPROVED", body)
    s, body = post(CH, "exits/fnf/line/add/", {"exit_id": ex["id"], "line_type": "EARNING", "name": "x", "amount": "1"})
    check("approved settlement is locked", s == 400, body)
    s, body = post(CA, "exits/my/settlement/")
    check("employee downloads the settlement PDF", s == 200 and body.get("pdf") == b"%PDF-", s)
    s, body = post(CH, "exits/complete/", {"exit_id": ex["id"]})
    check("complete refused: last day ahead, checklist pending, not paid", s == 400
          and len(body["errors"]["blocking"]) == 3, body)

    # payroll for December skips a (paid in the settlement)
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(31)):
        dec = PayrollRun.objects.create(organization=org, period_start=date(2026, 12, 1), period_end=date(2026, 12, 31))
        generate_payroll(dec)
    rec = dec.records.get(employee=a)
    check("December payroll skips a: paid in full & final", rec.generation_status == "SKIPPED"
          and "full & final" in (rec.generation_notes or ""), (rec.generation_status, rec.generation_notes))

    s, body = post(CP, "exits/fnf/mark-paid/", {"exit_id": ex["id"], "paid_on": "2027-01-02", "payment_mode": "BANK",
                                                "payment_reference": "UTR9"})
    bal = EmployeeLeaveBalance.objects.get(employee=a, leave_type=el, leave_year=2026)
    check("paid: reimbursement PAID, leave balance encashed to 0",
          s == 200 and body["data"]["status"] == "PAID"
          and EmployeeReimbursement.objects.get(reimbursement_number=f"R31-{tag}").status == "PAID"
          and bal.available == 0, (body, bal.available))

    # checklist and completion after the last day
    CLOCK[0] = timezone.make_aware(datetime.combine(date(2027, 1, 5), time(10, 0)))
    for item in ExitChecklistItem.objects.filter(exit_id=ex["id"]):
        s, body = post(CH, "exits/checklist/update/", {"item_id": item.id, "status": "DONE", "condition": "GOOD"})
    assign.refresh_from_db()
    check("asset item done -> asset assignment returned", assign.returned_on == date(2027, 1, 5), assign.returned_on)
    s, body = post(CH, "exits/complete/", {"exit_id": ex["id"]})
    a.refresh_from_db()
    check("exit completed -> employee RESIGNED", s == 200 and body["data"]["status"] == "COMPLETED"
          and a.employment_status == "RESIGNED", (body, a.employment_status))
    s, body = post(CP, "exits/fnf/statement/", {"exit_id": ex["id"]})
    check("admin statement PDF", s == 200 and body.get("pdf") == b"%PDF-", s)
    CLOCK[0] = timezone.make_aware(datetime.combine(date(2026, 12, 10), time(10, 0)))

    # ================= withdraw, HR-started termination
    s, body = post(CB, "exits/my/resign/", {"reason": "Studies", "reason_category": "HIGHER_STUDIES"})
    eb = body["data"]["id"]
    s, body = post(CB, "exits/my/withdraw/", {"exit_id": eb})
    check("pending resignation withdrawn", s == 200 and body["data"]["status"] == "WITHDRAWN", body)
    s, body = post(CH, "exits/initiate/", {"employee_id": b.id, "exit_type": "TERMINATION", "reason": "Role closed",
                                           "reason_category": "OTHER", "last_working_day": "2026-12-15",
                                           "approve_now": True})
    et = body.get("data") or {}
    b.refresh_from_db()
    check("HR termination approved at once (initiated by organization), resignation_date set",
          s == 201 and et["status"] == "APPROVED" and et["initiated_by"] == "ORGANIZATION"
          and b.resignation_date == date(2026, 12, 15), et)
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(31)):
        s, body = post(CP, "exits/fnf/calculate/", {"exit_id": et["id"]})
    codes = {l["code"]: l for l in body["data"]["lines"]}
    check("notice pay in lieu for 25 days; no gratuity under 5 years",
          codes.get("NOTICE_PAY", {}).get("details", {}).get("days") == 25 and "GRATUITY" not in codes, codes)
    s, body = post(CH, "exits/withdraw/", {"exit_id": et["id"]})
    b.refresh_from_db()
    check("HR withdraws before the last day: resignation_date cleared, draft settlement removed",
          s == 200 and body["data"]["status"] == "WITHDRAWN" and b.resignation_date is None
          and body["data"]["settlement"] is None, (body, b.resignation_date))
    check("permission seeding", roles["Payroll Manager"].permissions.filter(code="fnf.approve").exists()
          and roles["Department Manager"].permissions.filter(code="exit.approve").exists()
          and roles["HR Manager"].permissions.filter(code="exit.manage").exists())


def main():
    clock = mock.patch("django.utils.timezone.now", side_effect=lambda: CLOCK[0])
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
    clock.start()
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
        clock.stop()
        oc.stop()
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\nBatch 31: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
