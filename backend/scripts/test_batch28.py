"""
Batch 28 checks: approval engine (1 / 2 levels per module) for leave,
reimbursement, attendance corrections, shift swaps, work diary; maker-checker
for payroll finalisation and payouts; inbox, detail, cancel; levels snapshot.

Run after the settings / urls lines, makemigrations approvals disbursements,
migrate, seed_org_access --update-defaults; any database; rolled back:
    python manage.py shell -c "exec(open('scripts/test_batch28.py').read())"
"""
import sys
import traceback
from datetime import date, time, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, AccessRolePermission, Organization, OrganizationMembership, Permission, \
    Role, User
from app.accounts.services import seed_organization_defaults
from app.approvals.models import ApprovalRequest
from app.attendance.models import AttendanceCorrection, AttendanceRecord, Shift, ShiftSwapRequest
from app.communications.models import Notification
from app.disbursements.models import DisbursementAttempt
from app.employees.models import Employee
from app.expenses.models import EmployeeReimbursement, Expense
from app.leave.models import LeaveApplication, LeaveType
from app.payroll.models import PayrollRun
from app.vendors.models import Vendor
from app.worklog.models import WorkEntry

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, key=None):
    kw = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
    r = c.post("/" + url, data or {}, format="json", **kw)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b28_{name}_{tag}", email=f"b28_{name}_{tag}@x.test",
                                   mobile=f"28{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title())

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B28 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def custom_role(name, codes):
        r = AccessRole.objects.create(organization=org, name=name)
        for p in Permission.objects.filter(code__in=codes):
            AccessRolePermission.objects.create(access_role=r, permission=p)
        return r

    def employee(name, role=None, **kw):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B28-{name}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2025, 1, 1), **kw)

    hr = employee("hr", roles["HR Manager"])
    mgr = employee("mgr", roles["Department Manager"], reports_to=hr)
    p1 = employee("p1", roles["Payroll Manager"])
    p2 = employee("p2", roles["Payroll Manager"])
    maker = employee("maker", custom_role("Payout maker", ["disbursement.initiate", "expense.manage"]))
    checker = employee("checker", custom_role("Payout checker", ["disbursement.approve", "expense.manage"]))
    a = employee("a", reports_to=mgr)
    b = employee("b", reports_to=mgr)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CO, CH, CM, CP1, CP2, CMK, CCK, CA = (client(x) for x in (owner, hr.user, mgr.user, p1.user, p2.user,
                                                               maker.user, checker.user, a.user))
    oc = patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
    oc.start()
    try:
        # ================= workflows
        s, body = post(CO, "approvals/workflows/")
        lv = {r["module"]: r["levels"] for r in body.get("data", [])}
        check("all modules default to 1 level", s == 200 and len(lv) >= 7 and set(lv.values()) == {1}, body)
        s, body = post(CA, "approvals/workflows/", {"module": "LEAVE", "levels": 2})
        check("employee cannot change workflows", s == 403, s)
        s, body = post(CO, "approvals/workflows/", {"module": "LEAVE", "levels": 3})
        check("levels must be 1 or 2", s == 400, body)

        # ================= single level unchanged (reimbursement)
        day = date.today() - timedelta(days=2)

        def claim(e, k):
            return EmployeeReimbursement.objects.create(organization=org, employee=e, reimbursement_number=f"B28-{tag}-{k}",
                                                        title="Taxi", expense_type="travel", amount=Decimal("100"),
                                                        expense_date=day)
        r1 = claim(a, 1)
        s, body = post(CH, "expenses/reimbursements/review/", {"reimbursement_id": r1.id, "approve": True})
        r1.refresh_from_db()
        check("1 level: reimbursement approved in one step (unchanged)", s == 200 and r1.status == "APPROVED"
              and not ApprovalRequest.objects.filter(organization=org).exists(), body)
        s, body = post(CP1, "expenses/reimbursements/review/", {"reimbursement_id": claim(b, 2).id, "approve": True})
        check("1 level: final-only approver cannot act as the usual approver", s == 403, (s, body))

        # ================= reimbursement 2 levels
        post(CO, "approvals/workflows/", {"module": "REIMBURSEMENT", "levels": 2})
        r3 = claim(a, 3)
        s, body = post(CH, "expenses/reimbursements/review/", {"reimbursement_id": r3.id, "approve": True})
        r3.refresh_from_db()
        check("2 levels: HR approves stage 1 -> still PENDING, approval stage 2",
              s == 200 and r3.status == "PENDING" and "stage 1" in body.get("message", "")
              and body["data"]["approval"]["current_stage"] == 2, body)
        check("final approver (Payroll Manager) notified",
              Notification.objects.filter(recipient__in=[p1.user, p2.user], event_code="APPROVAL_FINAL_PENDING").exists())
        s, body = post(CH, "expenses/reimbursements/review/", {"reimbursement_id": r3.id, "approve": True})
        check("stage-1 approver cannot do stage 2", s == 403, (s, body))
        s, body = post(CP1, "approvals/inbox/")
        check("inbox of final approver shows it", s == 200 and any(r["module"] == "REIMBURSEMENT"
                                                                     and r["object_key"] == str(r3.id) for r in body["data"]), body)
        s, body = post(CP1, "expenses/reimbursements/review/", {"reimbursement_id": r3.id, "approve": True})
        r3.refresh_from_db()
        check("Payroll Manager final approval -> APPROVED, request closed",
              s == 200 and r3.status == "APPROVED" and ApprovalRequest.objects.get(object_key=str(r3.id),
                                                                                   module="REIMBURSEMENT").status == "APPROVED", body)
        s, body = post(CH, "expenses/reimbursements/detail/", {"reimbursement_id": r3.id})
        stg = (body.get("data") or {}).get("approval", {}).get("stages", [])
        check("detail shows both stages approved", [x["action"] for x in stg] == ["APPROVED", "APPROVED"], body.get("data", {}).get("approval"))

        # ================= leave 2 levels (+ snapshot)
        post(CO, "approvals/workflows/", {"module": "LEAVE", "levels": 2})
        lt = LeaveType.objects.create(organization=org, name="Casual", code=f"CL{tag[:3]}", annual_allocation=12)
        from app.leave.services import create_leave_application
        wd = date.today() + timedelta(days=10)
        while wd.weekday() >= 5:
            wd += timedelta(days=1)
        try:
            la = create_leave_application(a, org, lt, wd, wd, "r", created_by=a.user)
        except ValueError:
            la = LeaveApplication.objects.create(organization=org, employee=a, leave_type=lt, start_date=wd,
                                                 end_date=wd, total_days=1, reason="r")
        s, body = post(CM, "leave/applications/review/", {"application_id": la.id, "decision": "APPROVED"})
        la.refresh_from_db()
        check("leave stage 1 by manager -> PENDING", s == 200 and la.status == "PENDING"
              and body["data"]["approval"]["current_stage"] == 2, body)
        post(CO, "approvals/workflows/", {"module": "LEAVE", "levels": 1})
        s, body = post(CM, "leave/applications/review/", {"application_id": la.id, "decision": "APPROVED"})
        check("levels lowered later: open request still needs the final approver", s == 403, (s, body))
        s, body = post(CH, "leave/applications/review/", {"application_id": la.id, "decision": "REJECTED",
                                                          "review_remarks": "Peak week"})
        la.refresh_from_db()
        check("HR rejects at stage 2 -> REJECTED", s == 200 and la.status == "REJECTED", body)
        s, body = post(CH, "leave/applications/list/")
        row = next((r for r in body.get("data", []) if r["id"] == la.id), {})
        check("leave list carries approval block", row.get("approval", {}).get("status") == "REJECTED"
              and [x["action"] for x in row["approval"]["stages"]] == ["APPROVED", "REJECTED"], row.get("approval"))

        # ================= attendance correction 2 levels (manager -> HR)
        post(CO, "approvals/workflows/", {"module": "ATTENDANCE_REQUEST", "levels": 2})
        rec = AttendanceRecord.objects.create(organization=org, employee=a, work_date=day, status="ABSENT")
        corr = AttendanceCorrection.objects.create(attendance=rec, field_name="STATUS", new_value="PRESENT",
                                                   reason="was there", requested_by=a.user)
        s, body = post(CM, "attendance/corrections/review/", {"correction_id": corr.id, "approve": True})
        corr.refresh_from_db()
        check("correction stage 1 -> PENDING", s == 200 and corr.status == "PENDING", body)
        s, body = post(CH, "attendance/corrections/review/", {"correction_id": corr.id, "approve": True})
        corr.refresh_from_db(); rec.refresh_from_db()
        check("HR final -> approved and applied", s == 200 and corr.status in ("APPROVED", "APPLIED")
              and rec.status == "PRESENT", body)

        # ================= shift swap 2 levels (stage 1, then HR rejects)
        post(CO, "approvals/workflows/", {"module": "SHIFT_SWAP", "levels": 2})
        sh1 = Shift.objects.create(organization=org, name="Day", start_time=time(9), end_time=time(18))
        sh2 = Shift.objects.create(organization=org, name="Late", start_time=time(13), end_time=time(22))
        sw = ShiftSwapRequest.objects.create(organization=org, requester=a, peer=b, swap_date=date.today() + timedelta(days=5),
                                             requester_shift=sh1, peer_shift=sh2, status="PENDING_APPROVAL")
        s, body = post(CM, "attendance/shift-swaps/review/", {"swap_id": sw.id, "approve": True})
        sw.refresh_from_db()
        check("swap stage 1 -> still PENDING_APPROVAL", s == 200 and sw.status == "PENDING_APPROVAL"
              and body["data"]["approval"]["current_stage"] == 2, body)
        s, body = post(CH, "attendance/shift-swaps/review/", {"swap_id": sw.id, "approve": False, "review_note": "no"})
        sw.refresh_from_db()
        check("HR rejects swap at stage 2", s == 200 and sw.status == "REJECTED", body)

        # ================= work diary 2 levels
        post(CO, "approvals/workflows/", {"module": "WORKLOG", "levels": 2})
        we = WorkEntry.objects.create(organization=org, employee=a, work_date=day, title="Report", start_time=time(9),
                                      end_time=time(10), duration_minutes=60, status="SUBMITTED")
        s, body = post(CM, "worklog/review/", {"entry_ids": [we.id], "action": "APPROVE"})
        we.refresh_from_db()
        check("worklog stage 1 -> stage1_approved, still SUBMITTED", s == 200 and body["data"]["stage1_approved"] == [we.id]
              and we.status == "SUBMITTED", body)
        s, body = post(CH, "worklog/list/", {"status": "SUBMITTED"})
        row = next((r for r in body.get("data", []) if r["id"] == we.id), {})
        check("HR sees can_review at final stage", row.get("actions", {}).get("can_review") is True
              and row.get("approval", {}).get("current_stage") == 2, row.get("actions"))
        s, body = post(CH, "worklog/review/", {"entry_ids": [we.id], "action": "APPROVE"})
        we.refresh_from_db()
        check("HR final -> APPROVED", s == 200 and we.status == "APPROVED", body)

        # ================= payroll maker-checker
        post(CO, "approvals/workflows/", {"module": "PAYROLL_FINALIZE", "levels": 2})

        def new_run(m):
            return PayrollRun.objects.create(organization=org, period_start=date(2025, m, 1),
                                             period_end=date(2025, m, 28), status="GENERATED")
        run1 = new_run(1)
        s, body = post(CP1, "payroll/runs/finalize/", {"payroll_run_id": run1.id})
        run1.refresh_from_db()
        check("maker: finalisation requested, run still GENERATED", s == 200 and run1.status == "GENERATED"
              and "Another person" in body.get("message", "") and body["data"]["approval"]["current_stage"] == 2, body)
        s, body = post(CP1, "payroll/runs/finalize/", {"payroll_run_id": run1.id})
        check("maker cannot confirm own request", s == 403 and "another person" in body.get("message", ""), body)
        s, body = post(CP2, "payroll/runs/finalize/", {"payroll_run_id": run1.id})
        run1.refresh_from_db()
        check("checker confirms -> FINALIZED", s == 200 and run1.status == "FINALIZED", body)
        run2 = new_run(2)
        post(CP1, "payroll/runs/finalize/", {"payroll_run_id": run2.id})
        req2 = ApprovalRequest.objects.get(module="PAYROLL_FINALIZE", object_key=str(run2.id))
        s, body = post(CP2, "approvals/review/", {"request_id": req2.id, "approve": False})
        check("checker reject needs a note", s == 400, body)
        s, body = post(CP2, "approvals/review/", {"request_id": req2.id, "approve": False, "note": "Check OT"})
        run2.refresh_from_db()
        check("checker rejects via approvals/review -> run stays GENERATED, maker notified",
              s == 200 and run2.status == "GENERATED"
              and Notification.objects.filter(recipient=p1.user, event_code="APPROVAL_DECIDED").exists(), body)
        post(CP1, "payroll/runs/finalize/", {"payroll_run_id": run2.id})
        req2b = ApprovalRequest.objects.get(module="PAYROLL_FINALIZE", object_key=str(run2.id), status="PENDING")
        s, body = post(CP2, "approvals/review/", {"request_id": req2b.id, "approve": True})
        run2.refresh_from_db()
        check("checker approves via approvals/review -> FINALIZED", s == 200 and run2.status == "FINALIZED", body)
        run3 = new_run(3)
        post(CP1, "payroll/runs/finalize/", {"payroll_run_id": run3.id})
        req3 = ApprovalRequest.objects.get(module="PAYROLL_FINALIZE", object_key=str(run3.id))
        s, body = post(CP2, "approvals/cancel/", {"request_id": req3.id})
        check("only the maker can withdraw", s == 403, body)
        s, body = post(CP1, "approvals/cancel/", {"request_id": req3.id})
        check("maker withdraws", s == 200 and body["data"]["approval"]["status"] == "CANCELLED", body)

        # ================= payout maker-checker
        s, b2 = post(CO, "disbursements/config/save/", {
            "provider": "RAZORPAYX", "api_key": "rzp_live_mock", "api_secret": "x", "webhook_secret": "w",
            "account_number": "123", "sandbox": False})
        check("setup: payout config", s == 200, b2)
        from app.disbursements.models import DirectPaySettings  # batch 33: direct pay is off for new organizations
        DirectPaySettings.objects.update_or_create(organization=org, defaults=dict(
            salary=True, reimbursement=True, expense=True, recurring_expense=True, settlement=True))
        post(CO, "approvals/workflows/", {"module": "PAYOUT", "levels": 2})
        vendor = Vendor.objects.create(organization=org, vendor_name="V", upi_id="v@mock",
                                       bank_account_holder_name="V", bank_account_number="123456789",
                                       bank_ifsc="SBIN0000001")

        def expense(k):
            return Expense.objects.create(organization=org, vendor=vendor, expense_number=f"B28-{tag}-{k}", title=f"E{k}",
                                          expense_type="office", expense_date=date(2026, 11, 1), amount="100.00")
        RZ = "app.disbursements.providers.razorpayx.RazorpayX"
        DP = "app.disbursements.dispatcher"

        def processed(at, ben=None):
            return {"id": f"pout_{at.pk.hex[:10]}", "reference_id": at.pk.hex, "amount": int(at.amount * 100),
                    "currency": "INR", "status": "processed", "utr": "UTR-B28"}
        e1 = expense(1)
        with patch(f"{DP}.broker_available", return_value=False), patch(f"{RZ}.submit", side_effect=processed) as sub:
            s, body = post(CMK, "disbursements/initiate/", {"source_type": "EXPENSE", "source_id": e1.pk,
                                                             "payment_mode": "UPI"}, key=str(uuid4()))
            pid = body.get("data", {}).get("payout_id")
            check("maker initiates -> AWAITING_APPROVAL, nothing sent", s == 202
                  and body["data"]["status"] == "AWAITING_APPROVAL" and sub.call_count == 0
                  and body["data"]["approval"]["current_stage"] == 2, body)
            s, body = post(CMK, "disbursements/initiate/", {"source_type": "EXPENSE", "source_id": e1.pk,
                                                             "payment_mode": "UPI"}, key=str(uuid4()))
            check("held amount blocks a second payout of the same expense", s == 409, (s, body))
            from app.disbursements.dispatcher import reconcile_due
            reconcile_due(organization_id=org.id, force=True)
            check("sweep never sends a held payout", DisbursementAttempt.objects.get(pk=pid).status == "AWAITING_APPROVAL"
                  and sub.call_count == 0)
            req = ApprovalRequest.objects.get(module="PAYOUT", object_key=pid)
            s, body = post(CMK, "approvals/review/", {"request_id": req.id, "approve": True})
            check("maker cannot approve own payout", s == 403, body)
            s, body = post(CCK, "approvals/inbox/")
            check("checker inbox shows the payout", any(r["object_key"] == pid for r in body.get("data", [])), body)
            s, body = post(CCK, "approvals/review/", {"request_id": req.id, "approve": True})
            e1.refresh_from_db()
            check("checker approves -> sent and SUCCEEDED, expense paid", s == 200 and sub.call_count == 1
                  and DisbursementAttempt.objects.get(pk=pid).status == "SUCCEEDED" and e1.payment_status == "paid", body)
        e2 = expense(2)
        s, body = post(CMK, "disbursements/initiate/", {"source_type": "EXPENSE", "source_id": e2.pk,
                                                         "payment_mode": "UPI"}, key=str(uuid4()))
        req = ApprovalRequest.objects.get(module="PAYOUT", object_key=body["data"]["payout_id"])
        s, body = post(CCK, "approvals/review/", {"request_id": req.id, "approve": False, "note": "Wrong vendor"})
        check("checker rejects -> CANCELLED (amount released)", s == 200 and body["data"]["status"] == "CANCELLED", body)
        with patch(f"{DP}.broker_available", return_value=False), patch(f"{RZ}.submit", side_effect=processed):
            post(CO, "approvals/workflows/", {"module": "PAYOUT", "levels": 1})
            s, body = post(CMK, "disbursements/initiate/", {"source_type": "EXPENSE", "source_id": e2.pk,
                                                             "payment_mode": "UPI"}, key=str(uuid4()))
        check("after reject the expense can be paid again; 1 level pays at once",
              s == 202 and body["data"]["status"] == "SUCCEEDED" and body["data"]["approval"] is None, body)

        s, body = post(CO, "approvals/detail/", {"request_id": req.id})
        check("detail with actions", s == 200 and [x["action"] for x in body["data"]["actions"]] == ["REQUESTED", "REJECTED"],
              body)
        s, body = post(CA, "approvals/detail/", {"request_id": req.id})
        check("unrelated employee cannot open it", s == 404, s)
    finally:
        oc.stop()


def main():
    from cryptography.fernet import Fernet
    from django.test import override_settings
    try:
        with override_settings(DISBURSEMENTS_ENCRYPTION_KEY=Fernet.generate_key().decode(),
                               DISBURSEMENTS_LIVE_ENABLED=True), transaction.atomic():
            run()
            raise Rollback()
    except Rollback:
        pass
    except Exception:
        traceback.print_exc()
        RESULTS.append(("unexpected exception", False))
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\nBatch 28: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
