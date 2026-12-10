"""
Batch 30 checks: income tax on salary — tax rules and slabs, regime choice and
windows, declarations, proofs and review, automatic TDS in payroll (AUTO mode)
with manual override, worksheet old vs new, previous employer, annual statement
PDF, Form 138 (old 24Q) data, super-admin rules.
The clock is fixed at 10 June 2026 (tax year 2026-27).

Run after the settings / urls lines, makemigrations tax payroll, migrate,
seed_org_access --update-defaults; any database; everything is rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch30.py').read())"
"""
import sys
import traceback
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest import mock
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

D = Decimal
RESULTS = []
TODAY = date(2026, 6, 10)
NOW = timezone.make_aware(datetime.combine(TODAY, time(10, 0)))
TARGET = "app.payroll.services.computation.compute_attendance_counts"


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, fmt="json"):
    r = c.post("/" + url, data or {}, format=fmt)
    ctype = r.get("Content-Type", "")
    if ctype.startswith("application/pdf"):
        return r.status_code, {"pdf": r.content[:5]}
    if ctype.startswith("application/vnd.openxmlformats"):
        return r.status_code, {"xlsx": True}
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def attendance(days):
    Z = D("0")
    return {
        "counts": {"working_days": D(days), "present_days": D(days), "half_days": Z, "absent_days": Z,
                   "paid_leave_days": Z, "unpaid_leave_days": Z, "holiday_days": Z, "weekly_off_days": Z,
                   "not_employed_days": Z, "not_employed_working_days": Z},
        "overtime_minutes": 0, "late_minutes": 0, "warnings": [], "notes": [],
        "requires_review": False, "sources": {},
    }


def run():
    from app.payroll.models import (
        CompanyStatutorySettings, EmployeeSalaryAssignment, PayrollRun, PayrollSettings, SalaryComponent,
        SalaryStructure, SalaryStructureComponent,
    )
    from app.payroll.services.processing import (
        finalize_payroll, generate_payroll, recompute_payroll_record, update_payroll_record_deductions,
    )
    from app.tax.models import TaxDeclarationItem, TaxRule

    import io
    call_command("seed_tax_rules", year=2026, stdout=io.StringIO())
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role, **kw):
        n[0] += 1
        return User.objects.create(username=f"b30_{name}_{tag}", email=f"b30_{name}_{tag}@x.test",
                                   mobile=f"30{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title(), **kw)

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B30 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        kw.setdefault("joining_date", date(2025, 1, 1))
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B30-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", **kw)

    hr = employee("hr", roles["HR Manager"])
    pm = employee("pm", roles["Payroll Manager"])
    a = employee("a", pan_number="ABCDE1234F")
    b = employee("b", pan_number="BBCDE1234F")
    c = employee("c", joining_date=date(2026, 11, 1))

    def client(u):
        x = APIClient()
        x.force_authenticate(u)
        return x

    CO, CH, CP, CA, CB, CC = (client(x) for x in (owner, hr.user, pm.user, a.user, b.user, c.user))

    # ---- payroll fixture: 2,00,000 a month (basic 1,00,000, HRA 40,000, special 60,000)
    PayrollSettings.objects.filter(organization=org).delete()
    PayrollSettings.objects.create(organization=org, cycle_start_day=1, payslip_mode="FULL",
                                   salary_basis="CALENDAR_DAYS")
    CompanyStatutorySettings.objects.filter(organization=org).delete()
    CompanyStatutorySettings.objects.create(organization=org, is_tds_applicable=True, tan_number="PNEA12345B")
    comps = {}
    for code, role in (("BASIC", "BASIC"), ("HRA", "HRA"), ("SPECIAL", "ALLOWANCE")):
        comps[code] = SalaryComponent.objects.create(organization=org, name=code.title(), code=code,
                                                     component_type="EARNING", calculation_type="FIXED",
                                                     component_role=role)
    st_ = SalaryStructure.objects.create(organization=org, name="Two lakh", code="S200")
    for code, amt in (("BASIC", 100000), ("HRA", 40000), ("SPECIAL", 60000)):
        SalaryStructureComponent.objects.create(salary_structure=st_, salary_component=comps[code], amount=D(amt))
    for e, frm in ((a, date(2026, 1, 1)), (b, date(2026, 1, 1)), (c, date(2026, 11, 1))):
        EmployeeSalaryAssignment.objects.create(organization=org, employee=e, salary_structure=st_, effective_from=frm)

    # ================= rules (super admin)
    s, body = post(CO, "tax/rules/list/", {"tax_year": 2026})
    check("rules list needs super admin", s == 403, s)
    su = user("su", admin_role, is_superuser=True)
    CS = client(su)
    s, body = post(CS, "tax/rules/list/", {"tax_year": 2026})
    rules = {r["regime"]: r for r in body.get("data", [])}
    check("seeded 2026-27 rules: new std 75000 / rebate 60000 at 12 lakh; old std 50000",
          s == 200 and rules["NEW"]["standard_deduction"] == "75000.00" and rules["NEW"]["rebate_max"] == "60000.00"
          and rules["NEW"]["rebate_income_limit"] == "1200000.00" and rules["OLD"]["standard_deduction"] == "50000.00",
          rules)
    s, body = post(CS, "tax/rules/save/", {"tax_year": 2026, "regime": "NEW", "surcharge_slabs": [{"x": 1}]})
    check("bad surcharge slabs refused", s == 400 and "surcharge_slabs" in body.get("errors", {}), body)
    s, body = post(CS, "tax/rules/save/", {"tax_year": 2026, "regime": "NEW", "notes": "checked"})
    check("rule saved (partial)", s == 200 and body["data"]["notes"] == "checked"
          and TaxRule.objects.get(tax_year=2026, regime="NEW").standard_deduction == 75000, body)

    # ================= settings
    s, body = post(CA, "tax/settings/")
    check("employee cannot open tax settings", s == 403, s)
    s, body = post(CP, "tax/settings/")
    check("settings default: MANUAL, windows open", s == 200 and body["data"]["tds_mode"] == "MANUAL"
          and body["data"]["windows"]["regime"]["state"] == "OPEN", body)
    s, body = post(CP, "tax/settings/", {"tds_mode": "AUTO", "proof_window_start": "2026-07-01",
                                         "proof_window_end": "2026-06-30"})
    check("window end before start refused", s == 400 and "proof_window_end" in body.get("errors", {}), body)
    s, body = post(CP, "tax/settings/", {"tds_mode": "AUTO"})
    check("tds_mode AUTO saved (payroll setting)", s == 200 and body["data"]["tds_mode"] == "AUTO"
          and PayrollSettings.objects.get(organization=org).tds_mode == "AUTO", body)

    # ================= employee: regime + declaration
    s, body = post(CA, "tax/my/overview/")
    check("overview: 2026-27, NEW by default, sections listed", s == 200 and body["data"]["tax_year"] == "2026-27"
          and body["data"]["regime"] == "NEW" and len(body["data"]["sections"]) == 7
          and body["data"]["tds_mode"] == "AUTO", body)
    s, body = post(CB, "tax/my/regime/", {"regime": "OLD"})
    b.refresh_from_db()
    check("b chooses OLD (employee.tax_regime synced)", s == 200 and body["data"]["regime"] == "OLD"
          and b.tax_regime == "OLD", body)
    s, body = post(CB, "tax/my/declaration/save/", {"landlord_pan": "BAD", "items": [{"section": "X",
                                                                                     "declared_amount": "1"}]})
    check("bad section / PAN refused", s == 400 and "landlord_pan" in body["errors"]
          and "section" in body["errors"]["items"]["0"], body)
    s, body = post(CB, "tax/my/declaration/save/", {
        "metro_city": True, "landlord_name": "R Rao", "landlord_pan": "RRRRR1234R",
        "items": [{"section": "SEC_123", "declared_amount": "150000", "description": "PPF + ELSS"},
                  {"section": "SEC_126_SELF", "declared_amount": "30000"},
                  {"section": "RENT", "declared_amount": "240000"}],
        "submit": True})
    items = {i["section"]: i for i in body.get("data", {}).get("items", [])}
    check("declaration submitted with 3 items", s == 200 and body["data"]["status"] == "SUBMITTED"
          and len(items) == 3 and body["data"]["metro_city"] is True, body)

    # ================= payroll April (AUTO)
    P = lambda y, m: (date(y, m, 1), (date(y, m + 1, 1) if m < 12 else date(y + 1, 1, 1)) - timedelta(days=1))  # noqa
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(30)):
        s1, e1 = P(2026, 4)
        apr = PayrollRun.objects.create(organization=org, period_start=s1, period_end=e1)
        generate_payroll(apr)
    ra, rb = apr.records.get(employee=a), apr.records.get(employee=b)
    check("NEW regime 24 lakh: yearly tax 2,92,500 -> April TDS 24,375", ra.tds == D("24375.00"), ra.tds)
    tl = ra.line_items.filter(component_code="TDS").first()
    check("TDS line explains the working", tl and tl.calculation_details.get("source") == "auto"
          and tl.calculation_details.get("annual_tax") == "292500" and "New regime" in tl.calculation_details["explanation"],
          tl.calculation_details if tl else None)
    check("OLD regime with HRA 1,20,000, 123: 1.5L, 126: 25k -> yearly 4,46,160 -> April 37,180",
          rb.tds == D("37180.00"), (rb.tds, rb.line_items.filter(component_code="TDS").first().calculation_details))
    check("net = gross - TDS", ra.net == ra.gross_earnings - ra.tds, (ra.net, ra.gross_earnings))
    check("joiner (from November) skipped in April", not apr.records.filter(employee=c, generation_status="GENERATED").exists())
    finalize_payroll(apr)

    # ================= May: deducted so far is taken into account
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(31)):
        s2, e2 = P(2026, 5)
        may = PayrollRun.objects.create(organization=org, period_start=s2, period_end=e2)
        generate_payroll(may)
    ma, mb = may.records.get(employee=a), may.records.get(employee=b)
    check("May: (2,92,500 - 24,375) / 11 = 24,375", ma.tds == D("24375.00"), ma.tds)
    check("May OLD: (4,46,160 - 37,180) / 11 = 37,180", mb.tds == D("37180.00"), mb.tds)

    # manual override wins and survives regenerate / recompute
    update_payroll_record_deductions(ma, tds=D("5000"))
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(31)):
        generate_payroll(may)
        ma = may.records.get(employee=a)
        mb = may.records.get(employee=b)
        check("typed TDS 5,000 kept after regenerate; auto TDS recalculated for others",
              ma.tds == D("5000.00") and ma.line_items.filter(component_code="TDS").count() == 1
              and ma.line_items.get(component_code="TDS").calculation_details.get("source") == "manual"
              and mb.tds == D("37180.00"), (ma.tds, mb.tds))
        recompute_payroll_record(ma)
        recompute_payroll_record(mb)
    ma.refresh_from_db()
    mb.refresh_from_db()
    check("recompute: manual stays, auto recalculated (one TDS line each)",
          ma.tds == D("5000.00") and mb.tds == D("37180.00")
          and mb.line_items.filter(component_code="TDS").count() == 1, (ma.tds, mb.tds))
    finalize_payroll(may)

    # ================= worksheet (view mode): paid Apr + May, projected Jun-Mar
    s, body = post(CA, "tax/my/worksheet/")
    w = body.get("data") or {}
    new = w.get("new") or {}
    check("worksheet: both regimes, 2 paid + 10 projected months, recommended NEW",
          s == 200 and new["income"]["projected_months"] == 10 and len(new["income"]["paid_months"]) == 2
          and new["income"]["gross_salary"] == "2400000.00" and w["recommended_regime"] == "NEW", w)
    check("a: after a 5,000 manual month, TDS left = 2,92,500 - 29,375 over 10 months",
          new["tds"]["deducted_so_far"] == "29375.00" and new["tds"]["remaining"] == "263125.00"
          and new["tds"]["monthly_estimate"] == "26313", new["tds"])
    s, body = post(CB, "tax/my/worksheet/")
    old = body["data"]["old"]
    check("b worksheet OLD: HRA exempt 1,20,000, taxable 20,55,000, tax 4,46,160",
          old["exemptions"]["hra"] == "120000.00" and old["taxable_income"] == "2055000"
          and old["tax"]["total_tax"] == "446160" and body["data"]["selected_regime"] == "OLD"
          and body["data"]["saving_with_recommended"] == "153660", (old["exemptions"], old["taxable_income"],
                                                                    old["tax"]["total_tax"]))
    s126 = next(x for x in old["deductions"]["chapter"] if x["section"] == "SEC_126_SELF")
    check("section 126 capped at 25,000", s126["allowed"] == "25000.00" and s126["limit"] == "25000.00", s126)

    # ================= proofs
    pdf = lambda name="proof.pdf": SimpleUploadedFile(name, b"%PDF-1.4 x", content_type="application/pdf")  # noqa
    with mock.patch("common.s3_utils.upload_to_s3", side_effect=lambda file, folder: f"{folder}/{file.name}"), \
            mock.patch("common.s3_utils.get_s3_file_url", side_effect=lambda k: f"https://cdn.test/{k}"), \
            mock.patch("common.s3_utils.delete_from_s3", return_value=True):
        s, body = post(CB, "tax/my/proof/upload/", {"item_id": items["SEC_123"]["id"],
                                                    "file": SimpleUploadedFile("x.exe", b"MZ")}, fmt="multipart")
        check("proof: wrong file type refused", s == 400 and "file" in body.get("errors", {}), body)
        s, body = post(CA, "tax/my/proof/upload/", {"item_id": items["SEC_123"]["id"], "file": pdf()}, fmt="multipart")
        check("proof: someone else's item -> 404", s == 404, s)
        s, body = post(CB, "tax/my/proof/upload/", {"item_id": items["SEC_123"]["id"], "file": pdf(),
                                                    "proof_amount": "120000"}, fmt="multipart")
        check("proof uploaded -> PENDING with url", s == 200 and body["data"]["proof_status"] == "PENDING"
              and body["data"]["proof_url"].startswith("https://cdn.test/tax/"), body)
        s, body = post(CB, "tax/my/proof/upload/", {"item_id": items["SEC_126_SELF"]["id"], "file": pdf()},
                       fmt="multipart")
        s, body = post(CH, "tax/declarations/list/", {"proof_status": "PENDING"})
        check("HR list: b has 2 pending proofs", s == 200 and len(body["data"]) == 1
              and body["data"][0]["pending_proofs"] == 2, body)
        s, body = post(CB, "tax/proofs/review/", {"item_id": items["SEC_123"]["id"], "approve": True})
        check("employee cannot review proofs", s == 403, s)
        s, body = post(CH, "tax/proofs/review/", {"item_id": items["SEC_123"]["id"], "approve": True,
                                                  "approved_amount": "130000"})
        check("approve more than the proof refused", s == 400, body)
        s, body = post(CH, "tax/proofs/review/", {"item_id": items["SEC_123"]["id"], "approve": True,
                                                  "approved_amount": "100000"})
        check("HR approves 1,00,000", s == 200 and body["data"]["proof_status"] == "APPROVED"
              and body["data"]["approved_amount"] == "100000.00", body)
        s, body = post(CH, "tax/proofs/review/", {"item_id": items["SEC_126_SELF"]["id"], "approve": False})
        check("reject needs a note", s == 400, body)
        s, body = post(CH, "tax/proofs/review/", {"item_id": items["SEC_126_SELF"]["id"], "approve": False,
                                                  "review_note": "Policy in father's name"})
        check("HR rejects", s == 200 and body["data"]["proof_status"] == "REJECTED", body)
        s, body = post(CB, "tax/my/declaration/save/", {"delete_item_ids": [items["SEC_123"]["id"]]})
        check("approved item cannot be deleted by the employee", s == 400, body)

    s, body = post(CB, "tax/my/worksheet/")
    old = body["data"]["old"]
    sec = {x["section"]: x for x in old["deductions"]["chapter"]}
    check("proofs open: 123 approved 1,00,000, 126 rejected -> 0, rent still declared",
          sec["SEC_123"]["allowed"] == "100000.00" and sec["SEC_126_SELF"]["allowed"] == "0.00"
          and old["exemptions"]["hra"] == "120000.00", (sec, old["exemptions"]["hra"]))
    post(CP, "tax/settings/", {"proof_window_start": "2026-05-01", "proof_window_end": "2026-06-09"})
    s, body = post(CB, "tax/my/worksheet/")
    old = body["data"]["old"]
    check("proofs closed: only approved counts (rent unproved -> no HRA): taxable 22,50,000, tax 5,07,000",
          old["exemptions"]["hra"] == "0.00" and old["taxable_income"] == "2250000"
          and old["tax"]["total_tax"] == "507000" and old["basis"] == "approved proofs", (old["taxable_income"],
                                                                                           old["tax"]["total_tax"]))
    with mock.patch("common.s3_utils.upload_to_s3", side_effect=lambda file, folder: f"{folder}/{file.name}"):
        s, body = post(CB, "tax/my/proof/upload/", {"item_id": items["RENT"]["id"], "file": pdf()}, fmt="multipart")
    check("upload after the proof window refused", s == 400, body)

    # ================= regime window + admin override
    post(CP, "tax/settings/", {"regime_window_start": "2026-04-01", "regime_window_end": "2026-04-30"})
    s, body = post(CA, "tax/my/regime/", {"regime": "OLD"})
    check("regime change after the window refused", s == 400, body)
    s, body = post(CP, "tax/regime/set/", {"employee_id": a.id, "regime": "OLD", "locked": False})
    check("admin sets OLD and unlocks", s == 200 and body["data"]["regime"] == "OLD"
          and body["data"]["regime_locked"] is False, body)
    s, body = post(CA, "tax/my/regime/", {"regime": "NEW"})
    check("unlocked employee can switch back", s == 200 and body["data"]["regime"] == "NEW", body)

    # ================= joiner with previous employer
    s, body = post(CC, "tax/my/declaration/save/", {"prev_employer_name": "Old Co", "prev_taxable_salary": "600000",
                                                    "prev_tds": "20000"})
    s, body = post(CP, "tax/worksheet/", {"employee_id": c.id})
    new = body["data"]["new"]
    check("joiner: 5 projected months (Nov-Mar) + previous 6 lakh -> tax 1,13,100, 93,100 left over 5",
          s == 200 and new["income"]["projected_months"] == 5 and new["income"]["gross_salary"] == "1600000.00"
          and new["tax"]["total_tax"] == "113100" and new["tds"]["remaining"] == "93100.00"
          and new["tds"]["monthly_estimate"] == "18620", (new["income"], new["tax"]["total_tax"], new["tds"]))

    # ================= statement, Form 138
    s, body = post(CA, "tax/my/statement/")
    check("employee statement PDF", s == 200 and body.get("pdf") == b"%PDF-", (s, body))
    s, body = post(CA, "tax/statement/", {"employee_id": b.id})
    check("employee cannot download another's statement", s == 403, s)
    s, body = post(CP, "tax/form138/", {"tax_year": 2026, "quarter": 1})
    d = body.get("data") or {}
    check("Form 138 Q1: 4 rows (Apr + May x 2), TDS total 1,03,735, TAN shown",
          s == 200 and len(d["rows"]) == 4 and d["totals"]["tds"] == "103735.00"
          and d["filters"]["TAN"] == "PNEA12345B", d)
    s, body = post(CP, "tax/form138/", {"tax_year": 2026, "quarter": 1, "format": "xlsx"})
    check("Form 138 Excel", s == 200 and body.get("xlsx"), s)
    s, body = post(CP, "tax/form138/", {"tax_year": 2026, "quarter": 4})
    check("Q4 carries the annual salary details", s == 200 and len(body["data"]["annual_salary_details"]) == 2, body)
    s, body = post(CP, "tax/form138/", {"quarter": 5})
    check("bad quarter refused", s == 400, body)

    # ================= MANUAL mode: nothing automatic
    post(CP, "tax/settings/", {"tds_mode": "MANUAL"})
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(30)):
        s3, e3 = P(2026, 6)
        jun = PayrollRun.objects.create(organization=org, period_start=s3, period_end=e3)
        generate_payroll(jun)
    check("MANUAL mode: no TDS on generated records",
          not jun.records.filter(tds__gt=0).exists()
          and not jun.records.filter(line_items__component_code="TDS").exists())
    check("permission seeding: Payroll Manager has tax.manage, HR Manager tax.review_proofs",
          roles["Payroll Manager"].permissions.filter(code="tax.manage").exists()
          and roles["HR Manager"].permissions.filter(code="tax.review_proofs").exists())
    check("item rows exist", TaxDeclarationItem.objects.filter(declaration__employee=b).count() == 3)


def main():
    clock = mock.patch("django.utils.timezone.now", side_effect=lambda: NOW)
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
    print(f"\nBatch 30: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
