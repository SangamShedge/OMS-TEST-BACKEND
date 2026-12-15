"""
Batch 39 checks: payroll one-time lines (manual earnings / deductions) and loans / salary advances —
policies, limits, request, approval (1 and 2 levels), payout, schedule with interest, recovery through
payroll (finalise / reopen), skip, prepay, waive, direct pay source, full & final recovery.
Attendance is mocked for payroll. Everything is rolled back.

Run after the settings / urls lines, makemigrations (loans payroll disbursements approvals), migrate,
seed_org_access --update-defaults:
    python manage.py shell -c "exec(open('scripts/test_batch39.py').read())"
"""
import re
import sys
import traceback
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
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
TARGET = "app.payroll.services.computation.compute_attendance_counts"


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


def attendance(days):
    Z = D("0")
    return {"counts": {"working_days": D(days), "present_days": D(days), "half_days": Z, "absent_days": Z,
                       "paid_leave_days": Z, "unpaid_leave_days": Z, "holiday_days": Z, "weekly_off_days": Z,
                       "not_employed_days": Z, "not_employed_working_days": Z},
            "overtime_minutes": 0, "late_minutes": 0, "warnings": [], "notes": [], "requires_review": False,
            "sources": {}}


def line(items, code):
    return next((li for li in items if li["component_code"] == code), None)


def month_end(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def run():
    from app.approvals.models import ApprovalWorkflow
    from app.loans import services as lsvc
    from app.loans.models import EmployeeLoan, LoanInstallment
    from app.payroll.models import (EmployeeSalaryAssignment, PayrollAdjustment, PayrollRun, PayrollSettings,
                                    SalaryComponent, SalaryStructure, SalaryStructureComponent)
    from app.payroll.services.computation import compute_payslip_data
    from app.payroll.services.processing import finalize_payroll, generate_payroll
    from app.payroll.services.adjustments import on_run_reopened

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b39_{name}_{tag}", email=f"b39_{name}_{tag}@x.test",
                                   mobile=f"39{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B39 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None, joined=date(2024, 1, 1)):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B39-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=joined)

    hr = employee("hr", roles["HR Manager"])
    pm = employee("pm", roles["Payroll Manager"])
    a = employee("a")
    b = employee("b")
    newbie = employee("new", joined=timezone.localdate() - timedelta(days=20))

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CO, CH, CP, CA, CB, CN = (client(x) for x in (owner, hr.user, pm.user, a.user, b.user, newbie.user))

    # ---- salary: 30000 flat for a, b, newbie
    PayrollSettings.objects.filter(organization=org).delete()
    PayrollSettings.objects.create(organization=org, cycle_start_day=1, payslip_mode="SIMPLE", salary_basis="CALENDAR_DAYS")
    basic = SalaryComponent.objects.create(organization=org, name="Basic", code="BASIC", component_type="EARNING",
                                           calculation_type="FIXED", component_role="BASIC")
    st = SalaryStructure.objects.create(organization=org, name="Flat", code="FLAT")
    SalaryStructureComponent.objects.create(salary_structure=st, salary_component=basic, amount=D("30000"))
    for e in (a, b, newbie):
        EmployeeSalaryAssignment.objects.create(organization=org, employee=e, salary_structure=st,
                                                effective_from=date(2024, 1, 1))
    today = timezone.localdate()
    m1 = lsvc.add_months(today.replace(day=1), 1)        # next month: first recovery month by default
    m1_end = month_end(m1)

    def payslip(emp, start, end):
        with mock.patch(TARGET, side_effect=lambda *x, **k: attendance((end - start).days + 1)):
            return compute_payslip_data(emp, org, start, end)

    def run_month(start, end):
        with mock.patch(TARGET, side_effect=lambda *x, **k: attendance((end - start).days + 1)):
            r = PayrollRun.objects.create(organization=org, period_start=start, period_end=end)
            generate_payroll(r)
            finalize_payroll(r)
        return r

    # ================= one-time payroll lines
    s, body = post(CP, "payroll/adjustments/create/", {"employee_id": b.id, "adjustment_type": "BONUS", "amount": "5"})
    check("adjustment: type / name validated", s == 400 and {"adjustment_type", "name"} <= set(body["errors"]), body)
    s, body = post(CP, "payroll/adjustments/create/", {"employee_id": b.id, "adjustment_type": "EARNING",
                                                       "name": "x", "amount": "5", "code": "TDS"})
    check("adjustment: payroll codes reserved", s == 400 and "code" in body["errors"], body)
    s, body = post(CA, "payroll/adjustments/create/", {"employee_id": b.id})
    check("adjustment: plain employee 403", s == 403, s)
    s, body = post(CP, "payroll/adjustments/create/", {"employee_id": b.id, "adjustment_type": "EARNING",
                                                       "name": "Performance incentive", "amount": "2500",
                                                       "due_on": str(m1)})
    inc = body.get("data") or {}
    check("adjustment: taxable earning created (201)", s == 201 and inc["is_taxable"] and inc["code"] == "ADJ_EARN", body)
    s, body = post(CP, "payroll/adjustments/create/", {"employee_id": b.id, "adjustment_type": "DEDUCTION",
                                                       "name": "Canteen recovery", "amount": "400", "due_on": str(m1)})
    can = body["data"]
    post(CP, "payroll/adjustments/create/", {"employee_id": b.id, "adjustment_type": "DEDUCTION", "name": "Too big",
                                             "amount": "99999", "due_on": str(m1)})
    post(CP, "payroll/adjustments/create/", {"employee_id": b.id, "adjustment_type": "EARNING", "name": "Later",
                                             "amount": "100", "due_on": str(lsvc.add_months(m1, 1))})
    data = payslip(b, m1, m1_end)
    check("payslip: incentive + canteen in the due month, later line not yet",
          line(data["line_items"], "ADJ_EARN")["amount"] == D("2500.00")
          and line(data["line_items"], "ADJ_DED")["amount"] == D("400.00")
          and not any(li["component_name"] == "Later" for li in data["line_items"]), data["line_items"])
    notes = data["breakdown"]["attendance_notes"]
    check("payslip: deduction bigger than net pay waits (a note, not deducted, no review flag)",
          not any(li["component_name"] == "Too big" for li in data["line_items"])
          and any("Too big" in w for w in notes) and data["net"] == D("32100.00") and not data["requires_review"],
          (data["net"], notes, data.get("warnings")))

    r1 = run_month(m1, m1_end)
    adj = {x.name: x for x in PayrollAdjustment.objects.filter(employee=b)}
    check("finalise: lines APPLIED (record linked), oversized deduction still PENDING",
          adj["Performance incentive"].status == "APPLIED" and adj["Performance incentive"].applied_in_record.payroll_run_id == r1.id
          and adj["Canteen recovery"].status == "APPLIED" and adj["Too big"].status == "PENDING"
          and adj["Later"].status == "PENDING")
    on_run_reopened(r1)
    check("reopen: lines back to PENDING", PayrollAdjustment.objects.get(id=inc["id"]).status == "PENDING")
    s, body = post(CP, "payroll/adjustments/cancel/", {"adjustment_id": can["id"]})
    check("cancel a pending manual line", s == 200 and body["data"]["status"] == "CANCELLED", body)
    PayrollRun.objects.filter(id=r1.id).update(status="GENERATED")      # as after a reopen
    try:
        finalize_payroll(PayrollRun.objects.get(id=r1.id))
        check("finalise blocked when a line was cancelled after generation", False)
    except ValueError as exc:
        check("finalise blocked when a line was cancelled after generation", "Recompute" in str(exc), str(exc))
    s, body = post(CP, "payroll/adjustments/list/", {"employee_id": b.id, "status": "PENDING", "page": 1})
    check("list with filters + paging", s == 200 and body["pagination"]["total"] >= 2, body)
    PayrollAdjustment.objects.filter(employee=b, status="PENDING").update(status="CANCELLED")
    PayrollRun.objects.filter(id=r1.id).delete()

    # ================= loan policies
    s, body = post(CH, "loans/policies/create/", {"name": "x", "loan_type": "ADVANCE"})
    check("HR Manager cannot manage policies (loan.manage is Payroll)", s == 403, s)
    s, body = post(CP, "loans/policies/create/", {"name": "Advance", "loan_type": "ADVANCE", "interest_rate": 5})
    check("advance with interest refused", s == 400 and "interest_rate" in body["errors"], body)
    s, body = post(CP, "loans/policies/create/", {"name": "Salary advance", "loan_type": "ADVANCE",
                                                  "max_salary_multiple": "1", "max_installments": 3, "min_service_months": 3})
    adv_pol = body["data"]
    s, body = post(CP, "loans/policies/create/", {"name": "Personal loan", "loan_type": "LOAN", "max_amount": "100000",
                                                  "max_installments": 12, "interest_rate": "10", "max_active": 1})
    loan_pol = body["data"]
    check("policies created", s == 201 and adv_pol["loan_type"] == "ADVANCE" and loan_pol["interest_rate"] == "10.00", body)

    # ================= employee side
    s, body = post(CA, "loans/my/options/")
    lim = {p["name"]: p["limits"] for p in body["data"]["policies"]}
    check("my options: limits from salary (1 x 30000) and policy", s == 200
          and lim["Salary advance"]["max_amount"] == "30000.00" and lim["Personal loan"]["max_amount"] == "100000.00", body)
    s, body = post(CA, "loans/my/preview/", {"policy_id": loan_pol["id"], "amount": "60000", "installments": 12})
    pv = body["data"]
    check("preview: 10% reducing EMI ≈ 5275, interest > 0, eligible", s == 200 and pv["eligible"]
          and D(pv["emi"]) == D("5274.95") and D(pv["total_interest"]) > 0 and len(pv["schedule"]) == 12, pv)
    s, body = post(CA, "loans/my/apply/", {"policy_id": adv_pol["id"], "amount": "35000", "installments": 3})
    check("apply above the salary limit -> 400", s == 400 and "amount" in body["errors"], body)
    s, body = post(CN, "loans/my/apply/", {"policy_id": adv_pol["id"], "amount": "1000", "installments": 1})
    check("apply before minimum service -> 400", s == 400 and "policy_id" in body["errors"], body)
    s, body = post(CA, "loans/my/apply/", {"policy_id": adv_pol["id"], "amount": "15000", "installments": 3,
                                           "reason": "Medical"})
    adv = body.get("data") or {}
    check("advance requested: ADV number, PENDING, approval block", s == 201 and re.match(r"^ADV\d{6}$", adv["number"])
          and adv["status"] == "PENDING" and adv["approval"]["levels"] == 1, body)
    s, body = post(CA, "loans/my/apply/", {"policy_id": adv_pol["id"], "amount": "1000", "installments": 1})
    check("second open request under the same policy -> 400 (max_active 1)", s == 400, body)

    # ================= review (1 level)
    s, body = post(CA, "loans/review/", {"loan_id": adv["id"], "approve": True})
    check("employee cannot review", s == 403, s)
    s, body = post(CH, "loans/review/", {"loan_id": adv["id"], "approve": True, "amount": "12000",
                                         "review_note": "Approved 12k"})
    check("HR approves with a lower amount", s == 200 and body["data"]["status"] == "APPROVED"
          and body["data"]["amount"] == "12000.00" and body["data"]["emi"] == "4000.00", body)
    s, body = post(CA, "loans/my/cancel/", {"loan_id": adv["id"]})
    check("employee cannot cancel once approved", s == 400, body)

    # ================= payout + schedule
    s, body = post(CP, "loans/disburse/", {"loan_id": adv["id"], "mode": "CASH", "reference": "V-1"})
    d = body.get("data") or {}
    check("paid out: ACTIVE, 3 x 4000 from next month, payroll deductions created",
          s == 200 and d["status"] == "ACTIVE" and d["outstanding"] == "12000.00" and d["first_due_on"] == str(m1)
          and [x["amount"] for x in d["schedule"]] == ["4000.00"] * 3
          and PayrollAdjustment.objects.filter(source_type="LOAN", source_id=adv["id"], status="PENDING").count() == 3, d)
    s, body = post(CP, "loans/disburse/", {"loan_id": adv["id"]})
    check("cannot pay out twice", s == 400, body)

    # ================= recovery through payroll
    data = payslip(a, m1, m1_end)
    rec = line(data["line_items"], "ADV_REC")
    check("payslip: advance recovery 4000 in the first month", rec and rec["amount"] == D("4000.00")
          and data["net"] == D("26000.00"), data["line_items"])
    r2 = run_month(m1, m1_end)
    loan = EmployeeLoan.objects.get(id=adv["id"])
    check("finalise: installment 1 recovered, outstanding 8000",
          loan.outstanding == D("8000.00") and loan.schedule.get(sequence=1).status == "PAID"
          and loan.schedule.get(sequence=1).paid_via == "PAYROLL", loan.outstanding)
    on_run_reopened(r2)
    loan.refresh_from_db()
    check("reopen: installment back to pending, outstanding 12000",
          loan.outstanding == D("12000.00") and loan.schedule.get(sequence=1).status == "PENDING")
    PayrollRun.objects.filter(id=r2.id).update(status="GENERATED")
    finalize_payroll(PayrollRun.objects.get(id=r2.id))
    loan.refresh_from_db()

    # ================= skip, prepay
    i2 = loan.schedule.get(sequence=2)
    s, body = post(CP, "loans/skip/", {"loan_id": loan.id, "installment_id": i2.id, "note": "Festival month"})
    check("skip: installment 2 skipped, a 4th added a month after the last", s == 200
          and [(x["sequence"], x["status"]) for x in body["data"]["schedule"]][1:] == [(2, "SKIPPED"), (3, "PENDING"), (4, "PENDING")]
          and body["data"]["schedule"][3]["due_on"] == str(lsvc.add_months(m1, 3)), body)
    s, body = post(CP, "loans/prepay/", {"loan_id": loan.id, "amount": "9000"})
    check("prepay more than outstanding -> 400", s == 400, body)
    s, body = post(CP, "loans/prepay/", {"loan_id": loan.id, "amount": "2000", "mode": "UPI"})
    pend = [x for x in body["data"]["schedule"] if x["status"] == "PENDING"]
    check("part prepayment: 6000 left over the 2 remaining installments (3000 each)", s == 200
          and body["data"]["outstanding"] == "6000.00" and [x["amount"] for x in pend] == ["3000.00", "3000.00"], body)
    s, body = post(CP, "loans/prepay/", {"loan_id": loan.id, "amount": "6000"})
    check("full prepayment closes the advance (PREPAID), no pending deductions", s == 200
          and body["data"]["status"] == "CLOSED" and body["data"]["closed_reason"] == "PREPAID"
          and not PayrollAdjustment.objects.filter(source_type="LOAN", source_id=loan.id, status="PENDING").exists(), body)

    # ================= 2-level approval + interest loan
    ApprovalWorkflow.objects.update_or_create(organization=org, module="LOAN", defaults={"levels": 2})
    s, body = post(CB, "loans/my/apply/", {"policy_id": loan_pol["id"], "amount": "60000", "installments": 12})
    ln = body["data"]
    s, body = post(CH, "loans/review/", {"loan_id": ln["id"], "approve": True})
    check("2 levels: HR approves stage 1, waits for Finance", s == 200 and body["data"]["status"] == "PENDING"
          and body["data"]["approval"]["current_stage"] == 2, body)
    s, body = post(CH, "loans/review/", {"loan_id": ln["id"], "approve": True})
    check("stage 2 needs loan.approve_final", s == 403, body)
    s, body = post(CP, "loans/review/", {"loan_id": ln["id"], "approve": True})
    check("Payroll Manager gives final approval", s == 200 and body["data"]["status"] == "APPROVED", body)
    s, body = post(CP, "loans/disburse/", {"loan_id": ln["id"], "first_due_on": str(lsvc.add_months(m1, 1))})
    d = body["data"]
    sched = d["schedule"]
    check("interest loan: 12 EMIs of 5274.95 (last absorbs rounding), principal adds up to 60000",
          len(sched) == 12 and all(x["amount"] == "5274.95" for x in sched[:-1])
          and sum(D(x["principal"]) for x in sched) == D("60000.00") and D(sched[0]["interest"]) == D("500.00")
          and d["perquisite_note"], sched[:2])

    # ================= direct pay source LOAN
    from app.disbursements import services as dsvc
    s, body = post(CB, "loans/my/apply/", {"policy_id": adv_pol["id"], "amount": "3000", "installments": 1})
    adv_b = EmployeeLoan.objects.get(id=body["data"]["id"])
    ApprovalWorkflow.objects.filter(organization=org, module="LOAN").update(levels=1)
    post(CH, "loans/review/", {"loan_id": adv_b.id, "approve": True})
    adv_b.refresh_from_db()
    try:
        dsvc.require_direct_pay(org, "LOAN")
        check("direct pay for loans is off by default", False)
    except dsvc.DirectPayDisabled:
        check("direct pay for loans is off by default", True)
    attempt = SimpleNamespace(organization_id=org.id, source_type="LOAN", source_id=adv_b.id, amount=adv_b.amount,
                              requested_by=pm.user, payment_mode="BANK_TRANSFER")
    dsvc.settle(attempt, "UTR123", today)
    adv_b.refresh_from_db()
    check("direct payout settles the loan: ACTIVE, mode DIRECT, schedule made",
          adv_b.status == "ACTIVE" and adv_b.disbursement_mode == "DIRECT" and adv_b.schedule.count() == 1)
    dsvc._undo_settlement(attempt, None, pm.user, "Bounced")
    adv_b.refresh_from_db()
    check("failed payout undone: APPROVED again, deductions removed", adv_b.status == "APPROVED"
          and not PayrollAdjustment.objects.filter(source_type="LOAN", source_id=adv_b.id, status="PENDING").exists())
    s, body = post(CP, "loans/cancel/", {"loan_id": adv_b.id})
    check("HR cancels the approved, unpaid advance", s == 200 and body["data"]["status"] == "CANCELLED", body)

    # ================= full & final: outstanding recovered
    from app.exits import fnf as fnf_svc
    from app.exits import services as exit_svc
    lwd = lsvc.add_months(m1, 1)
    ex = exit_svc.create_exit(org, b, {"exit_type": "RESIGNATION", "last_working_day": str(lwd), "notice_days": 0},
                              hr.user, by_admin=True)
    exit_svc.approve_exit(ex, hr.user, "")
    ex.refresh_from_db()
    with mock.patch(TARGET, side_effect=lambda *x, **k: attendance(lwd.day)):
        s_ = fnf_svc.calculate(ex, pm.user)
    rec = next((l for l in s_.lines.all() if l.code == "LOAN_REC"), None)
    check("F&F: loan outstanding 60000 recovered as a deduction", rec and rec.amount == D("60000.00")
          and rec.line_type == "DEDUCTION", [(l.code, l.amount) for l in s_.lines.all()])
    s_.lines.filter(code="TDS").delete()
    fnf_svc._totals(s_)
    s_.save()
    fnf_svc.approve(s_, pm.user)
    fnf_svc.mark_paid(s_, pm.user, today, "BANK", "FNF-1")
    ln_obj = EmployeeLoan.objects.get(id=ln["id"])
    check("F&F paid: loan CLOSED (FNF), outstanding 0, EMIs stopped", ln_obj.status == "CLOSED"
          and ln_obj.closed_reason == "FNF" and ln_obj.outstanding == 0
          and not PayrollAdjustment.objects.filter(source_type="LOAN", source_id=ln_obj.id, status="PENDING").exists())
    fnf_svc.unmark_paid(s_, pm.user, "payout failed")
    ln_obj.refresh_from_db()
    check("F&F payout failed: loan ACTIVE again with its EMIs back", ln_obj.status == "ACTIVE"
          and ln_obj.outstanding == D("60000.00")
          and PayrollAdjustment.objects.filter(source_type="LOAN", source_id=ln_obj.id, status="PENDING").count() == 12)

    # ================= waive, lists, summary
    s, body = post(CP, "loans/waive/", {"loan_id": ln_obj.id})
    check("waive needs a note", s == 400 and "note" in body["errors"], body)
    s, body = post(CP, "loans/waive/", {"loan_id": ln_obj.id, "note": "Hardship"})
    check("waive closes the loan (WAIVED)", s == 200 and body["data"]["closed_reason"] == "WAIVED", body)
    s, body = post(CA, "loans/my/list/")
    check("my list: only my own", s == 200 and {l["employee"]["id"] for l in body["data"]["loans"]} == {a.id}, body)
    s, body = post(CA, "loans/detail/", {"loan_id": ln_obj.id})
    check("employee cannot open the admin detail", s == 403, s)
    s, body = post(CB, "loans/my/detail/", {"loan_id": adv["id"]})
    check("employee cannot open someone else's loan", s == 404, s)
    s, body = post(CH, "loans/list/", {"status": "CLOSED", "page": 1})
    check("admin list with filter + paging", s == 200 and body["pagination"]["total"] == 2, body)
    s, body = post(CP, "loans/summary/")
    check("summary counts", s == 200 and body["data"]["by_status"].get("CLOSED") == 2
          and body["data"]["by_status"].get("CANCELLED") == 1, body)
    s, body = post(CO, "approvals/workflows/", {"module": "LOAN", "levels": 2})
    check("LOAN is a configurable approval workflow", s == 200, body)


def main():
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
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
        oc.stop()
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\nBatch 39: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
