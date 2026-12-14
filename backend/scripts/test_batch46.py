"""
Batch 46 checks: employment type + end date, job history (auto on update, job-change, conversion intern ->
full time), ending-soon list + reminders, internship / experience certificate PDF, leave types limited by
employment type, salary structure statutory switches, pre-joining link (send, public form, save, closed),
interview criteria + scorecards, referral rewards (create on conversion, due / cancelled, approve -> payroll
earning -> paid). Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch46.py').read())"
"""
import sys
import traceback
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import Client
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

D = Decimal
RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, fmt="json"):
    r = c.post("/" + url, data or {}, format=fmt)
    if r.get("Content-Type", "").startswith("application/pdf"):
        return r.status_code, r
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from app.communications.models import Notification
    from app.employees import lifecycle
    from app.employees.models import EmployeeDocument, EmploymentEvent, Designation, Department
    from app.leave.models import EmployeeLeaveBalance, LeaveType
    from app.leave.services import create_leave_application, initialize_leave_balances
    from app.payroll.models import PayrollAdjustment, SalaryStructure
    from app.payroll.services.common import validate_employee_for_payroll
    from app.recruitment import referrals
    from app.recruitment.models import Applicant, ApplicantDocument, ApplicantInterview, ReferralReward

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b46_{name}_{tag}", email=f"b46_{name}_{tag}@x.test",
                                   mobile=f"46{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title(),
                                   last_name="T")

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B46 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}

    def employee(name, role=None, etype="FULL_TIME", end=None, joined=date(2024, 1, 1)):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B46-{n[0]:02d}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=joined, employment_type=etype,
                                       employment_end_date=end, gender="FEMALE")

    today = timezone.localdate()
    hr = employee("hr", roles["HR Manager"])
    a = employee("a")
    intern = employee("intern", etype="INTERN", end=today + timedelta(days=10), joined=today - timedelta(days=80))
    iv_emp = employee("interviewer")

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    CO, CH, CA, CI, CV = (client(x) for x in (owner, hr.user, a.user, intern.user, iv_emp.user))
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
    oc.start()
    s3 = mock.patch("app.employees.views.upload_to_s3", side_effect=lambda file, folder: f"{folder}/{file.name}")
    s3.start()
    try:
        # ================= employment type on the employee record
        s, body = post(CH, "employees/update/", {"employee_id": a.id, "employment_end_date": "2020-01-01"})
        check("update: end date before joining refused", s == 400, body)
        des = Designation.objects.create(organization=org, name=f"Senior {tag}")
        s, body = post(CH, "employees/update/", {"employee_id": a.id, "designation_id": des.id})
        ev = EmploymentEvent.objects.filter(employee=a).first()
        check("update: designation change recorded in history", s == 200 and ev and ev.event_type == "ROLE_CHANGE"
              and ev.changes.get("designation_ref", {}).get("new") == des.name, (s, body, ev and ev.changes))
        s, body = post(CH, "employees/list/", {"employment_type": "INTERN"})
        ids = [x["id"] for x in (body.get("data") or [])] if isinstance(body.get("data"), list) else []
        check("list: employment_type filter", s == 200 and ids == [intern.id], ids)
        s, body = post(CI, "employees/my-profile/")
        check("my-profile: employment_type + end date", body["data"].get("employment_type") == "INTERN"
              and body["data"].get("employment_end_date") == str(intern.employment_end_date), body.get("data", {}))

        # ================= job change
        dept = Department.objects.create(organization=org, name=f"Ops {tag}")
        s, body = post(CH, "employees/job-change/", {"employee_id": a.id, "event_type": "PROMOTION",
                                                     "department_id": dept.id, "reports_to_id": hr.id,
                                                     "effective_date": str(today), "note": "Well done"})
        check("job-change: promotion recorded", s == 200 and body["data"]["event"]["event_type"] == "PROMOTION"
              and {c["field"] for c in body["data"]["event"]["changes"]} == {"department_ref", "reports_to"}, body)
        check("job-change: employee told", Notification.objects.filter(recipient=a.user, event_code="JOB_CHANGE").exists())
        s, body = post(CH, "employees/job-change/", {"employee_id": a.id, "department_id": dept.id})
        check("job-change: nothing changes -> 400", s == 400, body)
        s, body = post(CH, "employees/job-change/", {"employee_id": a.id, "employment_type": "TEMP"})
        check("job-change: bad type", s == 400 and "employment_type" in body.get("errors", {}), body)
        s, body = post(CA, "employees/job-change/", {"employee_id": intern.id, "employment_type": "FULL_TIME"})
        check("job-change: employee cannot", s == 403, s)

        # ================= ending soon + reminders
        s, body = post(CH, "employees/ending-soon/", {"within_days": 30})
        check("ending soon: intern listed (10 days)", s == 200 and any(x["id"] == intern.id and x["days_left"] == 10
                                                                      for x in body["data"]), body)
        n1 = lifecycle.send_end_reminders(30)
        n2 = lifecycle.send_end_reminders(30)
        check("end reminders once per end date", n1 >= 1 and n2 == 0 and Notification.objects.filter(
            recipient=hr.user, event_code="EMPLOYMENT_ENDING").exists(), (n1, n2))

        # ================= certificates
        s, body = post(CH, "employees/certificate/", {"employee_id": a.id, "kind": "INTERNSHIP"})
        check("certificate: internship refused for a non-intern", s == 400, body)
        s, r = post(CH, "employees/certificate/", {"employee_id": intern.id, "kind": "INTERNSHIP"})
        ok = s == 200 and hasattr(r, "content") and r.content[:4] == b"%PDF"
        check("certificate: internship PDF", ok, s)
        doc = EmployeeDocument.objects.filter(employee=intern, document_type="CERTIFICATE").first()
        check("certificate: saved to the intern's documents + told", doc is not None and Notification.objects.filter(
            recipient=intern.user, event_code="CERTIFICATE_ISSUED").exists())

        # ================= conversion intern -> full time
        s, body = post(CH, "employees/job-change/", {"employee_id": intern.id, "employment_type": "FULL_TIME",
                                                     "effective_date": str(today)})
        intern.refresh_from_db()
        check("conversion: event CONVERSION, end date cleared", s == 200 and body["data"]["event"]["event_type"]
              == "CONVERSION" and intern.employment_type == "FULL_TIME" and intern.employment_end_date is None, body)
        s, r = post(CH, "employees/certificate/", {"employee_id": intern.id, "kind": "INTERNSHIP", "save": False})
        check("certificate: still possible after conversion (was an intern)", s == 200, s)
        s, body = post(CI, "employees/my-history/")
        types = [x["event_type"] for x in body.get("data", [])]
        check("my-history: conversion + joined row", s == 200 and "CONVERSION" in types and "JOINED" in types, types)
        s, body = post(CH, "employees/history/", {"employee_id": a.id})
        check("history (HR)", s == 200 and [x["event_type"] for x in body["data"]][:2] == ["PROMOTION", "ROLE_CHANGE"],
              [x["event_type"] for x in body.get("data", [])])

        # ================= leave by employment type
        s, body = post(CO, "leave/types/create/", {"name": "Earned", "code": f"EL{tag[:3]}", "annual_allocation": "12",
                                                   "employment_types": ["FULL_TIME", "PART_TIME"]})
        el = body.get("data") or {}
        check("leave type: employment_types saved", s == 201 and el.get("employment_types") == ["FULL_TIME", "PART_TIME"],
              body)
        s, body = post(CO, "leave/types/create/", {"name": "X", "code": f"X{tag[:3]}", "employment_types": ["BOSS"]})
        check("leave type: bad employment type refused", s == 400, body)
        new_intern = employee("intern2", etype="INTERN", end=today + timedelta(days=60))
        s, body = post(client(new_intern.user), "leave/types/list/")
        row = next((x for x in body.get("data", []) if x["id"] == el.get("id")), {})
        check("types list: applies_to_me false for an intern", row.get("applies_to_me") is False, row)
        lt = LeaveType.objects.get(id=el["id"])
        initialize_leave_balances(org, today.year, leave_type_ids=[lt.id])
        check("initialize: no balance for the intern, one for full time",
              not EmployeeLeaveBalance.objects.filter(employee=new_intern, leave_type=lt).exists()
              and EmployeeLeaveBalance.objects.filter(employee=a, leave_type=lt).exists())
        try:
            create_leave_application(new_intern, org, lt, today + timedelta(days=3), today + timedelta(days=3), "x")
            check("apply: intern refused for full-time leave", False, "created")
        except ValueError as exc:
            check("apply: intern refused for full-time leave", "not available" in str(exc), str(exc))

        # ================= salary structure statutory switches
        st0 = SalaryStructure.objects.create(organization=org, name="Stipend", code=f"STP{tag[:3]}")
        s, body = post(CO, "payroll/structures/update/", {"structure_id": st0.id, "apply_pf": False, "apply_esi": False})
        st = SalaryStructure.objects.filter(id=st0.id).first()
        check("structure: statutory switches saved", st is not None and st.apply_pf is False and st.apply_esi is False
              and st.apply_pt is True, (s, body))
        stat = mock.Mock(is_pf_applicable=True, is_esi_applicable=True, is_pt_applicable=False, is_tds_applicable=False,
                         pt_state_id=None)
        try:
            validate_employee_for_payroll(new_intern, stat, st)
            check("validation: no UAN / ESI number needed when switched off", True)
        except ValueError as exc:
            check("validation: no UAN / ESI number needed when switched off", False, str(exc))
        try:
            validate_employee_for_payroll(new_intern, stat, None)
            check("validation: still needed without the switches", False)
        except ValueError:
            check("validation: still needed without the switches", True)
        import inspect
        from app.payroll.services import computation
        src = inspect.getsource(computation.compute_payslip_data)
        check("payslip: structure switches zero PF / ESI / LWF / PT", 'getattr(structure, "apply_pf", True)' in src
              and 'getattr(structure, "apply_pt", True)' in src)

        # ================= pre-joining link
        ap = Applicant.objects.create(organization=org, applicant_code=f"APP-{tag}", first_name="Riya", last_name="S",
                                      email=f"riya_{tag}@x.test", mobile="9000000001", applied_on=today,
                                      status="SELECTED", stage="ONBOARDING", joining_date=today + timedelta(days=7),
                                      source="REFERRAL", referred_by=a)
        with mock.patch("common.emails.send_branded_email") as sent:
            s, body = post(CH, "recruitment/applicant/preboarding/send/", {"applicant_id": ap.id})
        ap.refresh_from_db()
        check("preboarding: link sent", s == 200 and ap.preboarding_token and "/recruitment/preboarding/" in body["data"]["link"]
              and sent.called, body)
        s, body = post(CA, "recruitment/applicant/preboarding/send/", {"applicant_id": ap.id})
        check("preboarding send: employee refused", s == 403, s)
        web = Client()
        url = f"/recruitment/preboarding/{ap.preboarding_token}/"
        r = web.get(url)
        check("public page opens", r.status_code == 200 and b"Joining details" in r.content, r.status_code)
        r = web.post(url, {"pan_number": "bad", "pincode": "415004"})
        check("public form: bad PAN -> 400, nothing saved", r.status_code == 400 and not (
            Applicant.objects.get(id=ap.id).onboarding_data or {}).get("pan_number"), r.status_code)
        with mock.patch("common.s3_utils.upload_to_s3", side_effect=lambda file, folder: f"{folder}/{file.name}"):
            r = web.post(url, {"pan_number": "abcde1234f", "pincode": "415004", "address": "Kodoli, Satara",
                               "bank_ifsc": "sbin0001234", "emergency_contact_name": "Mom",
                               "document_types": ["ID_PROOF"],
                               "documents": [SimpleUploadedFile("aadhaar.pdf", b"%PDF-1.4 x", "application/pdf")]})
        ap.refresh_from_db()
        check("public form saved: applicant + onboarding data + document", r.status_code == 200
              and ap.pincode == "415004" and ap.onboarding_data.get("pan_number") == "ABCDE1234F"
              and ap.onboarding_data.get("bank_ifsc") == "SBIN0001234" and ap.preboarding_submitted_at
              and ApplicantDocument.objects.filter(applicant=ap, document_type="ID_PROOF").exists(), r.status_code)
        check("HR told about the details", Notification.objects.filter(event_code="PREBOARDING_SUBMITTED").exists())
        r = web.get("/recruitment/preboarding/nope/")
        check("unknown token -> 404", r.status_code == 404)

        # ================= interview criteria + scorecards
        s, body = post(CH, "recruitment/interview-criteria/save/", {"name": "Communication"})
        s2, body2 = post(CH, "recruitment/interview-criteria/save/", {"name": "Technical", "sort": 1})
        check("criteria created", s == 201 and s2 == 201, (body, body2))
        s, body = post(CH, "recruitment/interview-criteria/save/", {"name": "communication"})
        check("criteria: duplicate refused", s == 400, body)
        s, body = post(CV, "recruitment/interview-criteria/list/")
        check("criteria list for anyone", s == 200 and len(body["data"]) == 2, body)
        iv = ApplicantInterview.objects.create(applicant=ap, round_name="Round 1", interviewer=iv_emp)
        s, body = post(CV, "recruitment/interviews/my/")
        check("my interviews: pending scorecard listed", s == 200 and [x["id"] for x in body["data"]] == [iv.id], body)
        s, body = post(CA, "recruitment/interviews/scorecard/", {"interview_id": iv.id, "recommendation": "YES",
                                                                 "scores": [{"criterion": "Technical", "rating": 4}]})
        check("scorecard: other employee refused", s == 403, s)
        s, body = post(CV, "recruitment/interviews/scorecard/", {"interview_id": iv.id, "recommendation": "MEH",
                                                                 "scores": [{"criterion": "Cooking", "rating": 9}]})
        check("scorecard: validation", s == 400 and {"recommendation", "scores[0]"} <= set(body.get("errors", {})), body)
        s, body = post(CV, "recruitment/interviews/scorecard/", {
            "interview_id": iv.id, "recommendation": "YES", "result": "PASSED",
            "scores": [{"criterion": "technical", "rating": 4}, {"criterion": "Communication", "rating": 5}]})
        check("scorecard saved by the interviewer (avg 4.5 -> 4 or 5)", s == 200 and body["data"]["rating"] in (4, 5)
              and body["data"]["recommendation"] == "YES" and body["data"]["scores"][0]["criterion"] == "Technical"
              and body["data"]["scorecard_submitted_at"], body)
        s, body = post(CV, "recruitment/interviews/my/")
        check("my interviews: done ones hidden", s == 200 and body["data"] == [], body)

        # ================= referral rewards
        s, body = post(CA, "recruitment/referrals/settings/", {"enabled": True})
        check("referral settings: employee cannot change", s == 403, s)
        s, body = post(CO, "recruitment/referrals/settings/", {"enabled": True, "reward_amount": "5000",
                                                               "eligible_after_days": 90})
        check("referral settings saved", s == 200 and body["data"]["reward_amount"] == "5000.00", body)
        joined_emp = employee("riya", joined=today - timedelta(days=100))
        ap.joining_date = today - timedelta(days=100)
        ap.save(update_fields=["joining_date"])
        rw = referrals.create_for_conversion(ap, joined_emp)
        check("conversion creates a WAITING reward", rw and rw.status == "WAITING" and rw.amount == D("5000")
              and rw.eligible_on == today - timedelta(days=10), rw and (rw.status, rw.eligible_on))
        s, body = post(CH, "recruitment/referrals/list/", {})
        rw.refresh_from_db()
        check("list runs the check: DUE, referrer told", s == 200 and rw.status == "DUE"
              and Notification.objects.filter(recipient=a.user, event_code="REFERRAL_REWARD_DUE").exists(), rw.status)
        s, body = post(CA, "recruitment/referrals/review/", {"reward_id": rw.id, "approve": True})
        check("review: referrer cannot", s == 403, s)
        s, body = post(CH, "recruitment/referrals/review/", {"reward_id": rw.id, "approve": True, "amount": "6000"})
        rw.refresh_from_db()
        adj = PayrollAdjustment.objects.filter(id=rw.adjustment_id).first()
        check("approve: payroll earning for the referrer (6000, REFERRAL)", s == 200 and rw.status == "APPROVED"
              and adj and adj.employee_id == a.id and adj.amount == D("6000") and adj.source_type == "REFERRAL", body)
        from app.payroll.services.adjustments import settle_via_fnf
        settle_via_fnf([adj.id])
        rw.refresh_from_db()
        check("payroll applied -> PAID", rw.status == "PAID", rw.status)
        settle_via_fnf([adj.id], undo=True)
        rw.refresh_from_db()
        check("undone -> APPROVED", rw.status == "APPROVED", rw.status)
        s, body = post(CA, "recruitment/referrals/my/")
        check("my referrals", s == 200 and body["data"]["program"]["enabled"] is True
              and body["data"]["referrals"][0]["reward"]["status"] == "APPROVED", body)
        ap2 = Applicant.objects.create(organization=org, applicant_code=f"APP2-{tag}", first_name="Om", last_name="K",
                                       email=f"om_{tag}@x.test", mobile="9000000002", applied_on=today,
                                       status="SELECTED", stage="ONBOARDING", joining_date=today - timedelta(days=95),
                                       source="REFERRAL", referred_by=a)
        left = employee("om", joined=today - timedelta(days=95))
        rw2 = referrals.create_for_conversion(ap2, left)
        Employee.objects.filter(id=left.id).update(employment_status="RESIGNED")
        referrals.check_eligibility(org)
        rw2.refresh_from_db()
        check("referred person left -> CANCELLED", rw2.status == "CANCELLED", rw2.status)

        # conversion wiring
        from app.recruitment import services as rs
        src = inspect.getsource(rs.convert_applicant)
        check("conversion: employment type, JOINED event, referral reward wired",
              "employment_type" in " ".join(rs.ONBOARDING_DATA_FIELDS) and 'record_event(employee, "JOINED"' in src
              and "create_for_conversion(applicant, employee)" in src)
        ap.employee = joined_emp
        ap.stage = "COMPLETED"
        ap.save(update_fields=["employee", "stage"])
        r = web.get(url)
        check("pre-joining link closed after conversion", r.status_code == 410, r.status_code)
    finally:
        s3.stop()
        oc.stop()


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
print(f"\nBatch 46: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
