"""
Batch 40 checks: bonus — accrual plans (fixed / % of basic, prorated) written from finalised payroll,
opening-balance adjustment, payouts (accrual %, statutory, one-time) on the approval engine, paid as a
taxable payroll one-time earning, reopen, statutory working (Payment of Bonus Act), exit: balance paid
or forfeited in the final settlement, employee view. Attendance is mocked. Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch40.py').read())"
"""
import re
import sys
import traceback
from datetime import date, timedelta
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
TARGET = "app.payroll.services.computation.compute_attendance_counts"
ABSENT = {}          # employee_id -> absent days in the month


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
        return r.status_code, {}


def attendance(employee, organization, start, end, settings):
    Z = D("0")
    days = D((end - start).days + 1)
    absent = D(ABSENT.get(employee.id, 0))
    return {"counts": {"working_days": days, "present_days": days - absent, "half_days": Z, "absent_days": absent,
                       "paid_leave_days": Z, "unpaid_leave_days": Z, "holiday_days": Z, "weekly_off_days": Z,
                       "not_employed_days": Z, "not_employed_working_days": Z},
            "overtime_minutes": 0, "late_minutes": 0, "warnings": [], "notes": [], "requires_review": False,
            "sources": {}}


def month_end(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def add_month(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def run():
    from app.approvals.models import ApprovalWorkflow
    from app.bonus.models import BonusLedger, BonusPayout, BonusPayoutLine
    from app.bonus import services as bsvc
    from app.payroll.models import (EmployeeSalaryAssignment, PayrollAdjustment, PayrollRun, PayrollSettings,
                                    SalaryComponent, SalaryStructure, SalaryStructureComponent)
    from app.payroll.services.adjustments import on_run_reopened
    from app.payroll.services.computation import compute_payslip_data
    from app.payroll.services.processing import finalize_payroll, generate_payroll

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b40_{name}_{tag}", email=f"b40_{name}_{tag}@x.test",
                                   mobile=f"40{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B40 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B40-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2024, 1, 1))

    hr = employee("hr", roles["HR Manager"])
    pm = employee("pm", roles["Payroll Manager"])
    a, b, c = employee("a"), employee("b"), employee("c")

    def client(u):
        cl = APIClient()
        cl.force_authenticate(u)
        return cl

    CO, CH, CP, CA = (client(x) for x in (owner, hr.user, pm.user, a.user))

    PayrollSettings.objects.filter(organization=org).delete()
    PayrollSettings.objects.create(organization=org, cycle_start_day=1, payslip_mode="SIMPLE", salary_basis="CALENDAR_DAYS")
    basic = SalaryComponent.objects.create(organization=org, name="Basic", code="BASIC", component_type="EARNING",
                                           calculation_type="FIXED", component_role="BASIC")

    def structure(code, amount):
        st = SalaryStructure.objects.create(organization=org, name=code, code=code)
        SalaryStructureComponent.objects.create(salary_structure=st, salary_component=basic, amount=D(amount))
        return st

    s30, s15 = structure("S30", "30000"), structure("S15", "15000")
    for e, st in ((a, s30), (b, s30), (c, s15)):
        EmployeeSalaryAssignment.objects.create(organization=org, employee=e, salary_structure=st,
                                                effective_from=date(2024, 1, 1))
    today = timezone.localdate()
    m1 = add_month(today.replace(day=1))
    m2 = add_month(m1)
    m3 = add_month(m2)

    def run_month(start):
        end = month_end(start)
        with mock.patch(TARGET, side_effect=attendance):
            r = PayrollRun.objects.create(organization=org, period_start=start, period_end=end)
            generate_payroll(r)
            finalize_payroll(r)
        return r

    # ================= plans
    s, body = post(CH, "bonus/plans/create/", {"name": "x", "bonus_type": "ONE_TIME"})
    check("HR Manager cannot create plans (bonus.manage is Payroll)", s == 403, s)
    s, body = post(CP, "bonus/plans/create/", {"name": "Stat", "bonus_type": "STATUTORY", "rate_percent": "25"})
    check("statutory rate above 20% refused", s == 400 and "rate_percent" in body["errors"], body)
    s, body = post(CP, "bonus/plans/create/", {"name": "Diwali", "bonus_type": "ACCRUAL"})
    check("accrual plan needs a monthly amount", s == 400 and "accrual_value" in body["errors"], body)
    s, body = post(CP, "bonus/plans/create/", {"name": "Diwali fund", "bonus_type": "ACCRUAL", "accrual_value": "1000",
                                               "payout_month": 10, "on_exit": "PAY"})
    diwali = body["data"]
    s, body = post(CP, "bonus/plans/create/", {"name": "Retention", "bonus_type": "ACCRUAL",
                                               "accrual_mode": "PERCENT_BASIC", "accrual_value": "10", "on_exit": "FORFEIT"})
    retain = body["data"]
    s, body = post(CP, "bonus/plans/create/", {"name": "Statutory bonus", "bonus_type": "STATUTORY",
                                               "rate_percent": "8.33"})
    stat = body["data"]
    s, body = post(CP, "bonus/plans/create/", {"name": "Spot award", "bonus_type": "ONE_TIME"})
    spot = body["data"]
    check("plans created (accrual fixed / %, statutory, one-time)", s == 201 and diwali["accrual_value"] == "1000.00"
          and retain["accrual_mode"] == "PERCENT_BASIC" and stat["rate_percent"] == "8.33", body)
    s, body = post(CP, "bonus/members/assign/", {"plan_id": diwali["id"], "employee_ids": [a.id, b.id],
                                                 "joined_on": str(m1)})
    check("members assigned", s == 200 and body["data"]["added"] == 2, body)
    post(CP, "bonus/members/assign/", {"plan_id": retain["id"], "employee_ids": [b.id], "joined_on": str(m1)})

    # ================= accrual from payroll
    ABSENT.clear()
    ABSENT[b.id] = 0
    r1 = run_month(m1)
    led = {(e.plan_id, e.employee_id): e for e in BonusLedger.objects.filter(payroll_run=r1)}
    check("finalise: Rs 1000 accrued for a and b; 10% of basic (3000) for b in the retention plan",
          led[(diwali["id"], a.id)].amount == D("1000.00") and led[(diwali["id"], b.id)].amount == D("1000.00")
          and led[(retain["id"], b.id)].amount == D("3000.00") and (diwali["id"], c.id) not in led, led)
    on_run_reopened(r1)
    check("reopen removes that month's accrual", not BonusLedger.objects.filter(payroll_run=r1).exists())
    PayrollRun.objects.filter(id=r1.id).update(status="GENERATED")
    finalize_payroll(PayrollRun.objects.get(id=r1.id))
    ABSENT[a.id] = (month_end(m2) - m2).days + 1 - 15        # a is paid 15 days in month 2
    r2 = run_month(m2)
    acc_a = BonusLedger.objects.get(payroll_run=r2, plan_id=diwali["id"], employee=a).amount
    days2 = (month_end(m2) - m2).days + 1
    check("prorated by paid days (15 of the month)", acc_a == bsvc.q2(D("1000") * 15 / days2), acc_a)
    ABSENT.clear()

    # ================= balances, adjust
    s, body = post(CP, "bonus/ledger/adjust/", {"plan_id": diwali["id"], "employee_id": a.id, "amount": "5000"})
    check("adjust needs a note", s == 400 and "note" in body["errors"], body)
    s, body = post(CP, "bonus/ledger/adjust/", {"plan_id": diwali["id"], "employee_id": a.id, "amount": "5000",
                                                "note": "Opening balance from old system"})
    s, body = post(CP, "bonus/ledger/adjust/", {"plan_id": diwali["id"], "employee_id": a.id, "amount": "-99999",
                                                "note": "x"})
    check("cannot reduce below zero", s == 400, body)
    s, body = post(CH, "bonus/balances/", {"plan_id": diwali["id"]})
    bal = {r["employee"]["id"]: r for r in body["data"]}
    a_bal = D("1000") + acc_a + D("5000")
    check("balances: a = 1000 + prorated + 5000 opening; b = 2000", s == 200
          and D(bal[a.id]["balance"]) == a_bal and bal[b.id]["balance"] == "2000.00", bal)

    # ================= accrual payout (Diwali)
    s, body = post(CP, "bonus/payouts/prepare/", {"plan_id": diwali["id"], "title": "Diwali bonus", "due_on": str(m3),
                                                  "dry_run": True})
    check("preview: full balances, nothing saved", s == 200 and D(body["data"]["total"]) == a_bal + 2000
          and not BonusPayout.objects.filter(plan_id=diwali["id"]).exists(), body)
    s, body = post(CP, "bonus/payouts/prepare/", {"plan_id": diwali["id"], "title": "Diwali bonus", "due_on": str(m3)})
    pay = body.get("data") or {}
    check("payout created: BON number, PENDING, 2 employees", s == 201 and re.match(r"^BON\d{6}$", pay["number"])
          and pay["status"] == "PENDING" and pay["employees"] == 2, body)
    s, body = post(CH, "bonus/balances/", {"plan_id": diwali["id"]})
    bal = {r["employee"]["id"]: r for r in body["data"]}
    check("balance reserved while the payout is open (available 0)", bal[a.id]["available"] == "0.00"
          and D(bal[a.id]["reserved"]) == a_bal, bal[a.id])
    s, body = post(CP, "bonus/payouts/prepare/", {"plan_id": diwali["id"], "title": "Again", "due_on": str(m3)})
    check("second payout: nothing left to pay", s == 400, body)
    s, body = post(CA, "bonus/payouts/review/", {"payout_id": pay["id"], "approve": True})
    check("employee cannot approve", s == 403, s)
    s, body = post(CH, "bonus/payouts/review/", {"payout_id": pay["id"], "approve": True})
    check("HR approves: lines go into payroll as taxable BONUS earnings", s == 200 and body["data"]["status"] == "APPROVED"
          and PayrollAdjustment.objects.filter(source_type="BONUS", code="BONUS", is_taxable=True,
                                               due_on=m3, status="PENDING").count() == 2, body)
    with mock.patch(TARGET, side_effect=attendance):
        data = compute_payslip_data(b, org, m3, month_end(m3))
    li = next((x for x in data["line_items"] if x["component_code"] == "BONUS"), None)
    check("payslip of the due month has the bonus", li and li["amount"] == D("2000.00")
          and li["component_type"] == "EARNING", data["line_items"])
    r3 = run_month(m3)
    p = BonusPayout.objects.get(id=pay["id"])
    check("finalise: payout PAID, ledger PAYOUT, balance = only the new month's accrual",
          p.status == "PAID" and BonusLedger.objects.filter(plan_id=diwali["id"], employee=b, entry_type="PAYOUT").exists()
          and D(bsvc.balance_rows(p.plan, [b.id])[b.id]["balance"]) == D("1000.00"), bsvc.balance_rows(p.plan, [b.id]))
    on_run_reopened(r3)
    p.refresh_from_db()
    check("reopen: payout back to APPROVED, payout entries removed", p.status == "APPROVED"
          and not BonusLedger.objects.filter(plan_id=diwali["id"], entry_type="PAYOUT").exists())
    PayrollRun.objects.filter(id=r3.id).update(status="GENERATED")
    finalize_payroll(PayrollRun.objects.get(id=r3.id))
    p.refresh_from_db()
    s, body = post(CP, "bonus/payouts/cancel/", {"payout_id": p.id})
    check("a paid payout cannot be cancelled", s == 400 and p.status == "PAID", body)

    # ================= one-time payout, 2 levels
    ApprovalWorkflow.objects.update_or_create(organization=org, module="BONUS", defaults={"levels": 2})
    s, body = post(CP, "bonus/payouts/prepare/", {"plan_id": spot["id"], "title": "Spot award Q3",
                                                  "lines": [{"employee_id": c.id, "amount": "2500"}], "due_on": str(m3)})
    one = body["data"]
    s, body = post(CH, "bonus/payouts/review/", {"payout_id": one["id"], "approve": True})
    check("2 levels: stage 1 by HR, waits for Finance", s == 200 and body["data"]["status"] == "PENDING"
          and body["data"]["approval"]["current_stage"] == 2, body)
    s, body = post(CP, "bonus/payouts/review/", {"payout_id": one["id"], "approve": True})
    check("Payroll Manager gives final approval", s == 200 and body["data"]["status"] == "APPROVED", body)
    s, body = post(CP, "bonus/payouts/cancel/", {"payout_id": one["id"], "note": "Wrong person"})
    check("approved, unpaid payout can be cancelled (payroll line cancelled)", s == 200
          and body["data"]["status"] == "CANCELLED"
          and not PayrollAdjustment.objects.filter(source_type="BONUS", employee=c, status="PENDING").exists(), body)
    ApprovalWorkflow.objects.filter(organization=org, module="BONUS").update(levels=1)

    # ================= statutory
    fy = m1.year if m1.month >= 4 else m1.year - 1
    months = [m for m in (m1, m2, m3) if (m.year if m.month >= 4 else m.year - 1) == fy]
    s, body = post(CH, "bonus/statutory/preview/", {"plan_id": stat["id"], "employee_id": c.id, "financial_year": fy})
    w = body.get("data") or {}
    expected = bsvc.q2(D("7000") * len(months) * D("8.33") / 100)
    check("statutory: basic 15000 is under 21000, counted at the 7000 ceiling, 8.33%", s == 200 and w["eligible"]
          and D(w["amount"]) == expected and len(w["months"]) == len(months), w)
    s, body = post(CH, "bonus/statutory/preview/", {"plan_id": stat["id"], "employee_id": a.id, "financial_year": fy})
    check("statutory: basic 30000 is above the wage ceiling -> not eligible", not body["data"]["eligible"]
          and "above" in " ".join(body["data"]["reasons"]), body)
    s, body = post(CP, "bonus/payouts/prepare/", {"plan_id": stat["id"], "financial_year": fy, "dry_run": True})
    names = {l["employee_id"] for l in body["data"]["lines"]}
    check("statutory payout: only eligible employees, others skipped with a reason", names == {c.id}
          and any(x["employee_id"] == a.id for x in body["data"]["skipped"]), body)

    # ================= exit: balances paid / forfeited in F&F
    from app.exits import fnf as fnf_svc
    from app.exits import services as exit_svc
    lwd = month_end(add_month(m3))
    ex = exit_svc.create_exit(org, b, {"exit_type": "RESIGNATION", "last_working_day": str(lwd), "notice_days": 0},
                              hr.user, by_admin=True)
    exit_svc.approve_exit(ex, hr.user, "")
    ex.refresh_from_db()
    with mock.patch(TARGET, side_effect=attendance):
        st_ = fnf_svc.calculate(ex, pm.user)
    acc = [l for l in st_.lines.all() if l.code == "BONUS_ACC"]
    check("F&F: Diwali fund balance (1000) paid; retention plan (FORFEIT) not paid",
          len(acc) == 1 and acc[0].amount == D("1000.00") and acc[0].line_type == "EARNING",
          [(l.code, l.name, l.amount) for l in st_.lines.all()])
    st_.lines.filter(code="TDS").delete()
    fnf_svc._totals(st_)
    st_.save()
    fnf_svc.approve(st_, pm.user)
    fnf_svc.mark_paid(st_, pm.user, today, "BANK", "FNF-B")
    from app.bonus.models import BonusPlan
    dp, rp = BonusPlan.objects.get(id=diwali["id"]), BonusPlan.objects.get(id=retain["id"])
    check("F&F paid: Diwali balance 0 (PAYOUT), retention balance forfeited (FORFEIT)",
          bsvc.balance_rows(dp, [b.id])[b.id]["balance"] == "0.00"
          and bsvc.balance_rows(rp, [b.id])[b.id]["balance"] == "0.00"
          and BonusLedger.objects.filter(plan=rp, employee=b, entry_type="FORFEIT", fnf_settlement_id=st_.id).exists())
    fnf_svc.unmark_paid(st_, pm.user, "failed")
    check("F&F payout failed: balances back", bsvc.balance_rows(dp, [b.id])[b.id]["balance"] == "1000.00"
          and not BonusLedger.objects.filter(fnf_settlement_id=st_.id).exists())

    # ================= employee view, summary, workflow
    s, body = post(CA, "bonus/my/")
    my = body.get("data") or {}
    check("my bonus: Diwali balance with entries, paid payout listed", s == 200
          and my["accrued"][0]["plan"]["name"] == "Diwali fund" and len(my["accrued"][0]["entries"]) >= 3
          and any(x["title"] == "Diwali bonus" and x["status"] == "PAID" for x in my["payouts"]), my)
    s, body = post(CA, "bonus/balances/", {"plan_id": diwali["id"]})
    check("employee cannot see everyone's balances", s == 403, s)
    s, body = post(CH, "bonus/summary/")
    check("summary", s == 200 and body["data"]["plans"] == 4 and body["data"]["payouts_by_status"].get("PAID") == 1, body)
    s, body = post(CO, "approvals/workflows/", {"module": "BONUS", "levels": 2})
    check("BONUS is a configurable approval workflow", s == 200, body)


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
    print(f"\nBatch 40: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
