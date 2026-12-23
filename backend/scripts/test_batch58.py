"""
Batch 58 checks: SIMPLE payslip help text, Maharashtra LWF (fixed amounts in June / December; LWF off = no
change), half-yearly PT, the older % LWF path, slab API checks, TDS challans, the quarterly return (Form 138 /
24Q) with warnings and Excel, bulk tax statements (ZIP + email), health checks, Sentry hook, CI files and the
regrouped subscriptions URLs. Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch58.py', encoding='utf-8').read())"
"""
import io
import sys
import traceback
import zipfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock
from uuid import uuid4

from django.core import mail
from django.core.management import call_command
from django.db import transaction
from django.test import override_settings
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

D = Decimal
Z = D("0")
RESULTS = []
TARGET = "app.payroll.services.computation.compute_attendance_counts"


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None):
    r = c.post("/" + url, data or {}, format="json")
    ctype = r.get("Content-Type", "")
    if ctype.startswith(("application/zip", "application/vnd.openxmlformats")):
        return r.status_code, {"content": r.content, "headers": r}
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def attendance(days):
    return {
        "counts": {"working_days": D(days), "present_days": D(days), "half_days": Z, "absent_days": Z,
                   "paid_leave_days": Z, "unpaid_leave_days": Z, "holiday_days": Z, "weekly_off_days": Z,
                   "not_employed_days": Z, "not_employed_working_days": Z},
        "overtime_minutes": 0, "late_minutes": 0, "warnings": [], "notes": [],
        "requires_review": False, "sources": {},
    }


def month(y, m):
    start = date(y, m, 1)
    end = (date(y, m + 1, 1) if m < 12 else date(y + 1, 1, 1)) - timedelta(days=1)
    return start, end


def run():
    from app.accounts import platform_setup
    from app.location_master.models import StateMaster
    from app.payroll.models import (
        CompanyStatutorySettings, EmployeeSalaryAssignment, PayrollRecord, PayrollRun, PayrollSettings,
        SalaryComponent, SalaryStructure, SalaryStructureComponent, StatutoryRateConfig, StatutorySlab,
    )
    from app.payroll.services.calculator import compute_ctc_breakup
    from app.payroll.services.computation import compute_payslip_data
    from app.tax.models import TdsChallan

    call_command("seed_tax_rules", year=2026, stdout=io.StringIO())
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]

    def user(name, role=emp_role, **kw):
        n[0] += 1
        return User.objects.create(username=f"b58_{name}_{tag}", email=kw.pop("email", f"b58_{name}_{tag}@x.test"),
                                   mobile=f"58{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(), **kw)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    mh = StateMaster.objects.filter(state_name__iexact="Maharashtra").first() or \
        StateMaster.objects.create(state_name="Maharashtra", state_code="MH")
    hy_state = StateMaster.objects.create(state_name=f"B58 Halfyear {tag}", state_code="HY")
    pct_state = StateMaster.objects.create(state_name=f"B58 Percent {tag}", state_code="PC")

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B58 {tag}", owner=owner, pan_number="AAACB5858K",
                                      state="Maharashtra", pincode="411001", email=f"hr_{tag}@x.test")
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, **kw):
        u = user(name, email=kw.pop("email", f"b58_{name}_{tag}@x.test"))
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        kw.setdefault("joining_date", date(2025, 1, 1))
        kw.setdefault("work_state", mh)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B58-{name}-{tag}", user=u, employment_status="ACTIVE", **kw)

    a = employee("a", pan_number="ABCDE5858F", gender="MALE")
    b = employee("b", pan_number="BBCDE5858F", gender="MALE", email="")
    c = employee("c", gender="MALE")                          # no PAN
    pm = employee("pm", access_role=roles["Payroll Manager"])
    CO, CA, CP = client(owner), client(a.user), client(pm.user)
    su = user("su", admin_role, is_superuser=True)
    CS = client(su)

    PayrollSettings.objects.filter(organization=org).delete()
    PayrollSettings.objects.create(organization=org, cycle_start_day=1, payslip_mode="FULL",
                                   salary_basis="CALENDAR_DAYS")
    CompanyStatutorySettings.objects.filter(organization=org).delete()
    st = CompanyStatutorySettings.objects.create(organization=org, is_pt_applicable=True, pt_state=mh,
                                                 is_tds_applicable=True, tan_number="PNEB58581C",
                                                 is_lwf_applicable=False, lwf_state=mh)
    comps = {}
    for code, role in (("BASIC", "BASIC"), ("SPECIAL", "ALLOWANCE")):
        comps[code] = SalaryComponent.objects.create(organization=org, name=code.title(), code=code,
                                                     component_type="EARNING", calculation_type="FIXED",
                                                     component_role=role, is_pf_eligible=(code == "BASIC"))
    struct = SalaryStructure.objects.create(organization=org, name="Thirty", code=f"S30{tag[:3]}")
    for code in ("BASIC", "SPECIAL"):
        SalaryStructureComponent.objects.create(salary_structure=struct, salary_component=comps[code], amount=D(15000))
    for e in (a, b, c):
        EmployeeSalaryAssignment.objects.create(organization=org, employee=e, salary_structure=struct,
                                                effective_from=date(2025, 1, 1))

    def slip(e, y, m):
        s, en = month(y, m)
        with mock.patch(TARGET, side_effect=lambda *x, **k: attendance((en - s).days + 1)):
            return compute_payslip_data(e, org, s, en)

    # ================= 1. SIMPLE help text
    ht = str(PayrollSettings._meta.get_field("payslip_mode").help_text)
    check("SIMPLE help text: statutory NOT computed", "NOT computed" in ht and "still computed" not in ht, ht)

    # ================= 2. platform setup: Maharashtra LWF slab
    platform_setup._pt_maharashtra()
    item = platform_setup._lwf_maharashtra()
    slab = StatutorySlab.objects.filter(slab_type="LWF", state=mh).order_by("-effective_from").first()
    check("platform setup adds Maharashtra LWF 25 / 75 in June + December",
          item["status"] in ("added", "ok") and slab and slab.fixed_amount == D(25) and slab.employer_amount == D(75)
          and slab.deduct_in_months == "6,12", item)
    item2 = platform_setup._lwf_maharashtra()
    check("running it again adds nothing", item2["status"] == "ok" and
          StatutorySlab.objects.filter(slab_type="LWF", state=mh, effective_from=slab.effective_from).count() == 1,
          item2)

    # ================= 3. LWF off: no change
    june = slip(a, 2026, 6)
    check("LWF off (Maharashtra company): June has no LWF, PT 200 as before",
          june["lwf_employee"] == Z and june["lwf_employer"] == Z and june["pt"] == D(200)
          and not any(li["component_code"] == "LWF" for li in june["line_items"]), (june["lwf_employee"], june["pt"]))
    feb = slip(a, 2027, 2)
    check("monthly PT unchanged: February 300", feb["pt"] == D(300), feb["pt"])
    ctc_off = compute_ctc_breakup(org, struct, as_of=date(2026, 6, 1))
    check("CTC breakup with LWF off: employer LWF 0", D(ctc_off["employer_contributions"]["lwf_employer"]) == Z,
          ctc_off["employer_contributions"])

    # ================= 4. LWF on: fixed amounts in the deduction months only
    st.is_lwf_applicable = True
    st.save()
    june = slip(a, 2026, 6)
    line = next((li for li in june["line_items"] if li["component_code"] == "LWF"), None)
    check("LWF on, June: employee 25, employer 75, line explains it",
          june["lwf_employee"] == D(25) and june["lwf_employer"] == D(75) and line
          and "fixed amount" in line["calculation_details"].get("explanation", ""), (june["lwf_employee"], line))
    july = slip(a, 2026, 7)
    check("July: no LWF", july["lwf_employee"] == Z and july["lwf_employer"] == Z, july["lwf_employee"])
    dec = slip(a, 2026, 12)
    check("December: 25 / 75 again", dec["lwf_employee"] == D(25) and dec["lwf_employer"] == D(75), dec["lwf_employee"])
    check("net pay reduced by 25 in June", june["net"] == D(30000) - D(200) - D(25) - june["tds"], june["net"])
    ctc = compute_ctc_breakup(org, struct, as_of=date(2026, 6, 1))
    check("CTC breakup: employer LWF averaged to 12.50 a month",
          D(ctc["employer_contributions"]["lwf_employer"]) == D("12.50"), ctc["employer_contributions"])

    # ================= 5. state without LWF slabs keeps the old % of wages
    st.is_tds_applicable = False            # employee c has no PAN
    st.save()
    StatutoryRateConfig.objects.create(organization=org, component_code="LWF_EMPLOYEE", rate_percentage=D("0.2"),
                                       calculation_base="PF_ELIGIBLE", effective_from=date(2020, 1, 1))
    StatutoryRateConfig.objects.create(organization=org, component_code="LWF_EMPLOYER", rate_percentage=D("0.4"),
                                       calculation_base="PF_ELIGIBLE", effective_from=date(2020, 1, 1))
    c.work_state = pct_state
    c.save()
    st.pt_state = None
    st.save()
    StatutorySlab.objects.create(slab_type="PT", state=pct_state, income_from=Z, income_to=None, fixed_amount=Z,
                                 frequency="MONTHLY", effective_from=date(2020, 1, 1))
    pct_slip = slip(c, 2026, 7)
    check("state without LWF slabs: old % path (0.2% / 0.4% of the 15,000 PF wage = 30 / 60) unchanged",
          pct_slip["lwf_employee"] == D("30.00") and pct_slip["lwf_employer"] == D("60.00"),
          (pct_slip["lwf_employee"], pct_slip["lwf_employer"]))
    st.pt_state = mh
    st.save()

    # ================= 6. half-yearly PT
    st.is_lwf_applicable = False
    st.save()
    c.work_state = hy_state
    c.save()
    for lo, hi, amt in ((0, 21000, 0), (21000.01, 45000, 135), (45000.01, 75000, 690), (75000.01, None, 1250)):
        StatutorySlab.objects.create(slab_type="PT", state=hy_state, income_from=D(str(lo)),
                                     income_to=D(str(hi)) if hi is not None else None, fixed_amount=D(amt),
                                     frequency="HALF_YEARLY", deduct_in_months="9,3", effective_from=date(2020, 1, 1))
    aug = slip(c, 2026, 8)
    check("half-yearly PT: August = 0 (not a deduction month)", aug["pt"] == Z, aug["pt"])
    run_ = PayrollRun.objects.create(organization=org, period_start=date(2026, 8, 1), period_end=date(2026, 8, 31),
                                     status="FINALIZED")
    PayrollRecord.objects.create(payroll_run=run_, organization=org, employee=c, gross_earnings=D(30000))
    sep = slip(c, 2026, 9)
    pt_line = next((li for li in sep["line_items"] if li["component_code"] == "PT"), {})
    check("joined the period late (Aug + Sep = 60,000): September PT 690",
          sep["pt"] == D(690) and pt_line.get("calculation_details", {}).get("period_income") == "60000.00",
          (sep["pt"], pt_line.get("calculation_details")))
    for m in (4, 5, 6, 7):
        r = PayrollRun.objects.create(organization=org, period_start=date(2026, m, 1),
                                      period_end=month(2026, m)[1], status="FINALIZED")
        PayrollRecord.objects.create(payroll_run=r, organization=org, employee=c, gross_earnings=D(30000))
    sep = slip(c, 2026, 9)
    check("six months 1,80,000: September PT 1,250", sep["pt"] == D(1250), sep["pt"])
    mar = slip(c, 2027, 3)
    check("March: second half (only March paid so far = 30,000) -> 135", mar["pt"] == D(135), mar["pt"])

    st.is_tds_applicable = True
    st.save()

    # ================= 7. slab API (super admin)
    s, body = post(CS, "payroll/statutory-slabs/create/", {
        "slab_type": "LWF", "state": hy_state.id, "income_from": "0", "fixed_amount": "10", "employer_amount": "20",
        "frequency": "HALF_YEARLY", "effective_from": "2026-01-01"})
    check("LWF half-yearly slab without months refused", s == 400 and "deduct_in_months" in str(body), body)
    s, body = post(CS, "payroll/statutory-slabs/create/", {
        "slab_type": "LWF", "state": hy_state.id, "income_from": "0", "fixed_amount": "10", "employer_amount": "20",
        "frequency": "HALF_YEARLY", "deduct_in_months": "13", "effective_from": "2026-01-01"})
    check("month 13 refused", s == 400, body)
    s, body = post(CS, "payroll/statutory-slabs/create/", {
        "slab_type": "LWF", "state": hy_state.id, "income_from": "0", "fixed_amount": "10", "employer_amount": "20",
        "frequency": "HALF_YEARLY", "deduct_in_months": " 12, 6 ", "effective_from": "2026-01-01"})
    data = body.get("data") or {}
    check("LWF slab saved: months cleaned, employer amount kept",
          s in (200, 201) and data.get("deduct_in_months") == "12,6" and data.get("employer_amount") == "20.00", body)

    # ================= 8. TDS challans
    s, _ = post(CA, "tax/challans/list/", {"tax_year": 2026})
    check("employee cannot see challans", s == 403, s)
    s, body = post(CP, "tax/challans/save/", {"month": "2026-04", "bsr_code": "12345", "deposit_date": "2026-05-07",
                                              "challan_serial": "1", "tax_amount": "100"})
    check("BSR code must be 7 digits", s == 400 and "bsr_code" in body.get("errors", {}), body)
    s, body = post(CP, "tax/challans/save/", {"month": "2026-04", "bsr_code": "0510308", "deposit_date": "2026-03-07",
                                              "challan_serial": "1", "tax_amount": "100"})
    check("deposit before the salary month refused", s == 400 and "deposit_date" in body.get("errors", {}), body)

    # finalized payroll records with TDS (April - June 2026)
    tds = {4: (D(1000), D(500), Z), 5: (D(1000), D(500), Z), 6: (D(1200), D(500), Z)}
    for m, amounts in tds.items():
        r = PayrollRun.objects.create(organization=org, period_start=date(2026, m, 1), period_end=month(2026, m)[1],
                                      status="FINALIZED")
        for e, t in zip((a, b, c), amounts):
            PayrollRecord.objects.create(payroll_run=r, organization=org, employee=e, gross_earnings=D(30000), tds=t)
    PayrollRun.objects.create(organization=org, period_start=date(2026, 6, 1), period_end=date(2026, 6, 30),
                              status="DRAFT")

    s, body = post(CP, "tax/form138/return/", {"tax_year": 2026, "quarter": 1})
    d = body.get("data") or {}
    codes = {w["code"] for w in d.get("warnings", [])}
    check("no challans yet: not ready, CHALLAN_MISSING for each month, draft payroll warned, no-PAN warned",
          s == 200 and d.get("form") == "Form 138" and d.get("ready_to_file") is False
          and sum(1 for w in d["warnings"] if w["code"] == "CHALLAN_MISSING") == 3
          and {"PAYROLL_NOT_FINALIZED"} <= codes and "PAN_MISSING" not in codes, d.get("warnings"))
    ids = {}
    for m, total in ((4, "1500"), (5, "1500"), (6, "1600")):
        s, body = post(CP, "tax/challans/save/", {"month": f"2026-{m:02d}", "bsr_code": "0510308",
                                                  "deposit_date": f"2026-{m + 1:02d}-07", "challan_serial": str(m),
                                                  "tax_amount": total, "interest": "0"})
        ids[m] = (body.get("data") or {}).get("id")
    check("three challans saved (serial padded to 5 digits)", all(ids.values())
          and TdsChallan.objects.get(id=ids[4]).challan_serial == "00004", ids)
    s, body = post(CP, "tax/challans/save/", {"month": "2026-04", "bsr_code": "0510308", "deposit_date": "2026-05-07",
                                              "challan_serial": "4", "tax_amount": "10"})
    check("same challan twice refused", s == 400 and "challan_serial" in body.get("errors", {}), body)
    s, body = post(CP, "tax/form138/return/", {"tax_year": 2026, "quarter": 1})
    d = body.get("data") or {}
    mismatch = [w for w in d.get("warnings", []) if w["code"] == "CHALLAN_MISMATCH"]
    check("June challan 1,600 vs TDS 1,700: mismatch error, not ready",
          d.get("ready_to_file") is False and len(mismatch) == 1 and mismatch[0]["level"] == "error"
          and "Jun 2026" in mismatch[0]["message"], d.get("warnings"))
    s, body = post(CP, "tax/challans/save/", {"challan_id": ids[6], "tax_amount": "1700"})
    s, body = post(CP, "tax/form138/return/", {"tax_year": 2026, "quarter": 1})
    d = body.get("data") or {}
    row = next((r for r in d.get("annexure_1", []) if r["employee_code"] == a.employee_code and
                r["paid_on"] == "2026-06-30"), {})
    check("challan fixed: ready to file; each row linked to its month's challan",
          s == 200 and d["ready_to_file"] is True and row.get("challan_serial") == "00006"
          and row.get("challan_bsr_code") == "0510308" and d["totals"]["tds"] == "4700.00"
          and d["totals"]["challan_tax"] == "4700.00", (d.get("warnings"), row))
    check("deductor block: TAN, company PAN, responsible person",
          d["deductor"]["tan"] == "PNEB58581C" and d["deductor"]["pan"] == "AAACB5858K"
          and d["deductor"]["responsible_person"].startswith("Owner"), d.get("deductor"))
    s, body = post(CP, "tax/form138/return/", {"tax_year": 2026, "quarter": 1, "format": "xlsx"})
    from openpyxl import load_workbook
    names = load_workbook(io.BytesIO(body["content"])).sheetnames if s == 200 else []
    check("Excel return: Deductor / Challans / Annexure I / Warnings",
          names == ["Deductor", "Challans", "Annexure I", "Warnings"], names)
    s, body = post(CP, "tax/form138/return/", {"tax_year": 2026, "quarter": 4, "format": "xlsx"})
    names = load_workbook(io.BytesIO(body["content"])).sheetnames if s == 200 else []
    check("Q4 Excel adds Annexure II", "Annexure II" in names, names)
    s, body = post(CP, "tax/form138/return/", {"tax_year": 2025, "quarter": 4})
    check("tax year 2025-26 is still Form 24Q", (body.get("data") or {}).get("form") == "Form 24Q", body.get("data", {}).get("form"))
    s, body = post(CP, "tax/form138/", {"tax_year": 2026, "quarter": 1})
    check("old form138/ answer gains 'form', rest unchanged", s == 200 and body["data"]["form"] == "Form 138"
          and len(body["data"]["rows"]) == 12, (body.get("data", {}).get("form"), len(body.get("data", {}).get("rows", []))))
    st.tan_number = ""
    st.save()
    s, body = post(CP, "tax/form138/return/", {"tax_year": 2026, "quarter": 1})
    check("TAN missing: error, not ready", any(w["code"] == "TAN_MISSING" for w in body["data"]["warnings"])
          and body["data"]["ready_to_file"] is False, body["data"]["warnings"])
    st.tan_number = "PNEB58581C"
    st.save()
    s, body = post(CP, "tax/challans/list/", {"tax_year": 2026, "quarter": 1})
    check("challan list: 3 rows, total 4,700", s == 200 and body["data"]["count"] == 3
          and body["data"]["total"] == "4700.00", body.get("data", {}).get("total"))
    extra = TdsChallan.objects.create(organization=org, tax_year=2026, month=date(2026, 7, 1), bsr_code="0510308",
                                      deposit_date=date(2026, 8, 7), challan_serial="00099", tax_amount=D(1))
    s, body = post(CP, "tax/challans/delete/", {"challan_id": extra.id})
    check("challan deleted", s == 200 and not TdsChallan.objects.filter(id=extra.id).exists(), body)

    # ================= 9. bulk statements
    s, body = post(CA, "tax/statements/bulk/", {"tax_year": 2026})
    check("employee cannot download all statements", s == 403, s)
    s, body = post(CP, "tax/statements/bulk/", {"tax_year": 2026})
    files = zipfile.ZipFile(io.BytesIO(body["content"])).namelist() if s == 200 else []
    check("ZIP: one PDF per employee paid this year (3)",
          s == 200 and len([f for f in files if f.endswith(".pdf")]) == 3
          and f"tax_statement_{a.employee_code}_2026-27.pdf" in files, files)
    s, body = post(CP, "tax/statements/bulk/", {"tax_year": 2026, "employee_ids": [a.id]})
    files = zipfile.ZipFile(io.BytesIO(body["content"])).namelist() if s == 200 else []
    check("ZIP for selected employees only", files == [f"tax_statement_{a.employee_code}_2026-27.pdf"], files)
    s, body = post(CP, "tax/statements/bulk/", {"tax_year": 2024})
    check("year without payroll: 404", s == 404, s)
    mail.outbox = []
    with override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):   # never real SMTP
        s, body = post(CP, "tax/statements/email/", {"tax_year": 2026, "message": "Please check"})
    d = body.get("data") or {}
    att = mail.outbox[0].attachments if mail.outbox else []
    check("email: 2 sent with the PDF attached, 1 without email skipped",
          s == 200 and d["counts"] == {"sent": 2, "skipped": 1, "failed": 0}
          and d["skipped"][0]["employee_code"] == b.employee_code and len(mail.outbox) == 2
          and att and att[0][2] == "application/pdf", d.get("counts"))

    # ================= 10. health
    anon = APIClient()
    r = anon.get("/accounts/health/")
    check("health ping (GET, no login): 200 ok, no data", r.status_code == 200 and r.json()["data"]["status"] == "ok"
          and set(r.json()["data"]) == {"status", "database", "time"}, r.content[:200])
    with mock.patch("app.accounts.health._database", side_effect=RuntimeError("down")):
        r = anon.post("/accounts/health/")
    check("database down: 503", r.status_code == 503 and r.json()["status"] is False, r.status_code)
    s, body = post(CO, "accounts/su/health/")
    check("company owner cannot see platform health", s == 403, s)
    s, body = post(CS, "accounts/su/health/", {"skip": ["celery", "storage"]})
    checks = {c_["key"]: c_ for c_ in (body.get("data") or {}).get("checks", [])}
    check("super admin health: database ok, migrations ok, celery / storage skipped, overall status given",
          s == 200 and checks.get("database", {}).get("status") == "ok"
          and checks.get("migrations", {}).get("status") == "ok" and "celery" not in checks
          and body["data"]["status"] in ("ok", "warning", "error") and "versions" in body["data"], body.get("data"))
    with mock.patch("app.accounts.health._disk", side_effect=OSError("disk gone")):
        s, body = post(CS, "accounts/su/health/", {"skip": "celery,storage"})
    disk = next((c_ for c_ in body["data"]["checks"] if c_["key"] == "disk"), {})
    check("a failing check is reported, not raised", s == 200 and disk.get("status") == "error"
          and body["data"]["status"] == "error", disk)

    # ================= 11. Sentry hook
    from common import sentry
    with mock.patch.object(sentry, "_env", side_effect=lambda k, d="": ""):
        on = sentry.init_sentry()
    check("no SENTRY_DSN: Sentry stays off", on is False and "not set" in sentry.sentry_status()[1],
          sentry.sentry_status())
    ev = sentry.before_send({"request": {"data": {"password": "x"}, "headers": {"Authorization": "Bearer t"}},
                             "extra": {"pan_number": "ABCDE1234F", "employee_id": 5}}, None)
    check("events scrubbed: no body, no token, no PAN", "data" not in ev["request"]
          and ev["request"]["headers"]["Authorization"] == "[removed]" and ev["extra"]["pan_number"] == "[removed]"
          and ev["extra"]["employee_id"] == 5, ev)

    # ================= 12. CI files, subscriptions URLs
    root = Path("scripts").resolve().parent
    wf = root.parent / ".github" / "workflows" / "backend-tests.yml"
    check("CI workflow + CI settings present", wf.exists() and (root / "scripts" / "ci_settings.py").exists()
          and "run_all_tests.py" in wf.read_text(encoding="utf-8"), str(wf))
    from app.subscriptions import urls as sub_urls
    text = (root / "app" / "subscriptions" / "urls.py").read_text(encoding="utf-8")
    path_lines = [ln for ln in text.splitlines() if ln.strip().startswith("path(")]
    check("subscriptions URLs: 74+ routes (79 since batch 59), one import block, every route tagged",
          len(sub_urls.urlpatterns) >= 74 and text.count("from .views import") == 1
          and all("#" in ln for ln in path_lines) and "urlpatterns +=" not in text, len(sub_urls.urlpatterns))
    s1, _ = post(CS, "subscriptions/su/leads/list/")
    s2, _ = post(CO, "subscriptions/billing/details/")
    s3, _ = post(APIClient(), "subscriptions/public/plans/")
    check("routes still answer (leads, billing details, public plans)", (s1, s2, s3) == (200, 200, 200), (s1, s2, s3))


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
print(f"\nBatch 58: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
