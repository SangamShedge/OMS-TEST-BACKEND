"""
Batch 62 checks: interviews (link, calendar invite, clash rules, reminder, quick result + next step, rounds per
opening, My interviews), bulk actions (shortlist / reject + email / schedule slots / email), applicant export,
rejection email setting, login email (work email) + login conflict, org chart / card / reporting chain (scope),
approval-flow viewer, public pages (brand colour, filters, JobPosting data), recurring expense automation,
legal documents (audience, grace, minor / major change, 428 switch), app version control (426),
Deceased exit type, quarterly / half-yearly plan cycles. Emails mocked; everything rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch62.py', encoding='utf-8').read())"
"""
import sys
import traceback
from datetime import date, timedelta
from decimal import Decimal as D
from unittest import mock
from uuid import uuid4

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Permission, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {str(detail)[:600]}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, fmt="json", **headers):
    r = c.post("/" + url, data or {}, format=fmt, **headers)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from app.accounts.permission_catalog import PERMISSIONS
    from app.recruitment.models import Applicant, ApplicantInterview, CareersPage, JobOpening, RecruitmentSettings

    for code, group, label in PERMISSIONS:
        Permission.objects.get_or_create(code=code, defaults={"group": group, "label": label})
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]

    def user(name, role=emp_role, su=False):
        n[0] += 1
        return User.objects.create(username=f"b62_{name}_{tag}", email=f"b62_{name}_{tag}@x.test",
                                   mobile=f"63{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(),
                                   is_superuser=su)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B62 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)

    def emp(name, reports_to=None, access_role=None, u=None, with_user=True):
        if with_user and u is None:
            u = user(name)
        if u is not None:
            OrganizationMembership.objects.get_or_create(organization=org, user=u, defaults={"is_active": True})
        n[0] += 1
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B62-{name}-{tag}", user=u, employment_status="ACTIVE",
                                       joining_date=date(2024, 1, 1), access_role=access_role, reports_to=reports_to,
                                       personal_email=u.email if u else f"b62_{name}_{tag}@p.test",
                                       mobile=f"64{dg}{n[0]:05d}"[:10])

    sent = []

    def fake_send(**kw):
        sent.append(kw)
        return True

    patches = [mock.patch("django.db.transaction.on_commit", side_effect=lambda f, *a, **k: f()),
               mock.patch("common.emails.send_branded_email", side_effect=fake_send)]
    for p in patches:
        p.start()
    sup = user("su", admin_role, su=True)
    CO, CS = client(owner), client(sup)
    try:
        O = emp("boss", u=owner)
        A = emp("anu", reports_to=O)
        B = emp("bala", reports_to=A)
        C = emp("chetan", reports_to=A)
        Dd = emp("dev", reports_to=B)
        X = emp("xen")
        L1, L2 = emp("loopa"), emp("loopb")
        Employee.objects.filter(id=L1.id).update(reports_to=L2)
        Employee.objects.filter(id=L2.id).update(reports_to=L1)
        IV = emp("ivan")
        CA, CB, CD, CI = client(A.user), client(B.user), client(Dd.user), client(IV.user)

        # ================= 1. small items: Deceased exit type, plan cycles
        from app.exits.models import ExitRequest
        from app.subscriptions import billing
        types = dict(ExitRequest.TYPE_CHOICES)
        check("exit type DECEASED shown as 'Deceased' (no DEATH)", types.get("DECEASED") == "Deceased"
              and "DEATH" not in types, types)
        check("plan cycles: quarterly = 3 months, half-yearly = 6", billing.CYCLE_MONTHS.get("QUARTERLY") == 3
              and billing.CYCLE_MONTHS.get("HALF_YEARLY") == 6, billing.CYCLE_MONTHS)
        start = date(2026, 1, 31)
        per = billing.period_after(start, "HALF_YEARLY")
        per_end = per[-1] if isinstance(per, (tuple, list)) else per
        check("half-yearly period runs six months", per_end in (date(2026, 7, 30), date(2026, 7, 31)), per)

        # ================= 2. interviews
        op = JobOpening.objects.create(organization=org, title="Accountant", token=uuid4().hex[:24], status="OPEN",
                                       link_enabled=True, rounds=["HR round", "Technical", "Final"],
                                       description="Keep the books.\nTally needed.", location="Pune",
                                       created_by=owner)
        today = timezone.localdate()

        def applicant(code, **kw):
            base = dict(organization=org, applicant_code=f"{code}-{tag}", first_name=code.title(), last_name="Q",
                        email=f"{code.lower()}_{tag}@cand.test", mobile=f"65{dg}{len(code):02d}{n[0] % 1000:03d}"[:10],
                        applied_on=today, job_opening=op, status="PENDING", stage="APPLICANT")
            n[0] += 1
            base.update(kw)
            return Applicant.objects.create(**base)

        ap1, ap2 = applicant("ONE"), applicant("TWO")
        when = (timezone.now() + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
        sent.clear()
        s, b = post(CO, "recruitment/applicant/update/", {"applicant_id": ap1.id, "interviews": [
            {"round_name": "HR round", "scheduled_at": when.isoformat(), "mode": "VIDEO", "interviewer_id": IV.id,
             "meeting_link": "https://meet.example.com/abc", "duration_minutes": 45, "instructions": "Keep ID ready"}]})
        iv1 = ApplicantInterview.objects.filter(applicant=ap1).first()
        check("interview saved with link / duration", s == 200 and iv1 and iv1.meeting_link.endswith("/abc")
              and iv1.duration_minutes == 45, b)
        to = sorted(str(x.get("to")) for x in sent)
        ics = [a for x in sent for a in (x.get("attachments") or [])]
        check("emails to the candidate and the interviewer, each with a calendar invite",
              len(sent) == 2 and ap1.email in to and IV.user.email in to and len(ics) == 2
              and "BEGIN:VCALENDAR" in ics[0][1] and "meet.example.com/abc" in ics[0][1], (to, len(ics)))
        s, b = post(CO, "recruitment/applicant/update/", {"applicant_id": ap1.id, "interviews": [
            {"round_name": "hr  ROUND", "scheduled_at": (when + timedelta(days=1)).isoformat()}]})
        check("same round scheduled twice is refused", s == 400 and (b.get("data") or {}).get("reason") ==
              "ROUND_ALREADY_SCHEDULED", b)
        s, b = post(CO, "recruitment/applicant/update/", {"applicant_id": ap2.id, "interviews": [
            {"round_name": "HR round", "scheduled_at": (when + timedelta(minutes=30)).isoformat(),
             "interviewer_id": IV.id}]})
        check("interviewer clash is refused", s == 400 and (b.get("data") or {}).get("reason") == "INTERVIEWER_CLASH", b)
        s, b = post(CO, "recruitment/applicant/update/", {"applicant_id": ap2.id, "allow_clash": True, "send_email": False,
                                                          "interviews": [{"round_name": "HR round", "interviewer_id": IV.id,
                                                                          "scheduled_at": (when + timedelta(minutes=30)).isoformat()}]})
        check("allow_clash saves it with a warning", s == 200 and b.get("warnings"), b)
        s, b = post(CO, "recruitment/applicant/update/", {"applicant_id": ap1.id, "interviews": [
            {"round_name": "Technical", "scheduled_at": (when + timedelta(minutes=15)).isoformat()}]})
        check("the applicant cannot have two interviews at once", s == 400 and (b.get("data") or {}).get("reason") ==
              "APPLICANT_BUSY", b)

        from app.recruitment.interviews import send_reminders
        ApplicantInterview.objects.filter(pk=iv1.pk).update(scheduled_at=timezone.now() + timedelta(minutes=60))
        sent.clear()
        r1, r2 = send_reminders(), send_reminders()
        check("1-hour reminder sent once", r1 >= 1 and r2 == 0 and any(ap1.email == x.get("to") for x in sent), (r1, r2))

        s, b = post(CI, "recruitment/interviews/result/", {"interview_id": iv1.id, "result": "PASSED"})
        check("result cannot be marked before the interview", s == 400, b)
        ApplicantInterview.objects.filter(pk=iv1.pk).update(scheduled_at=timezone.now() - timedelta(minutes=50))
        s, b = post(CI, "recruitment/interviews/result/", {"interview_id": iv1.id, "result": "PASSED",
                                                           "feedback": "Good basics"})
        d = b.get("data") or {}
        check("interviewer marks PASSED -> suggests the next round (status unchanged)", s == 200
              and d.get("next_step", {}).get("action") == "SCHEDULE_NEXT" and d["next_step"].get("round_name") ==
              "Technical" and d.get("rounds", {}).get("done") == 1 and Applicant.objects.get(pk=ap1.pk).status == "PENDING", b)
        s, b = post(CD, "recruitment/interviews/result/", {"interview_id": iv1.id, "result": "FAILED"})
        check("someone else (not interviewer, no perm) cannot mark it", s == 403, b)
        s, b = post(CI, "recruitment/interviews/my/", {"pending_only": False})
        rows = b.get("data") or []
        check("My interviews: when + can_mark_result", s == 200 and rows and all("when" in r for r in rows), b)
        s, b = post(CO, "recruitment/applicant/detail/", {"applicant_id": ap1.id})
        check("detail: rounds progress from the opening", s == 200 and b["data"]["rounds"]["total"] == 3
              and b["data"]["rounds"]["next_round"] == "Technical", b.get("data", {}).get("rounds"))
        s, b = post(CO, "recruitment/applicant/list/", {})
        r1 = next((r for r in b.get("data") or [] if r["id"] == ap1.id), {})
        check("list rows carry rounds_done / last_result", r1.get("rounds_done") == 1 and r1.get("last_result"), r1)
        from app.recruitment import openings as _op
        errs = {}
        check("opening rounds: de-duplicated, in order", _op._rounds(["Screening", "screening", " HR "], errs) ==
              ["Screening", "HR"] and not errs)

        # ================= 3. bulk + rejection email + export
        ap3, ap4, ap5, ap6, ap7 = (applicant(c) for c in ("THREE", "FOUR", "FIVE", "SIX", "SEVEN"))
        s, b = post(CO, "recruitment/applicant/bulk/", {"action": "SHORTLIST", "applicant_ids": [ap3.id, ap4.id, 99999999]})
        check("bulk shortlist: 2 done, 1 skipped", s == 200 and len(b["data"]["done"]) == 2 and len(b["data"]["skipped"]) == 1
              and Applicant.objects.get(pk=ap3.pk).status == "SHORTLISTED", b)
        s, b = post(CO, "recruitment/applicant/bulk/", {"action": "REJECT", "applicant_ids": [ap3.id]})
        check("bulk reject needs a reason", s == 400 and "reason" in b.get("errors", {}), b)
        sent.clear()
        s, b = post(CO, "recruitment/applicant/bulk/", {"action": "REJECT", "applicant_ids": [ap3.id, ap4.id],
                                                        "reason": "Not a fit", "send_email": True})
        check("bulk reject + email to each", s == 200 and len(b["data"]["done"]) == 2 and len(sent) == 2
              and all(x["template"] == "email/candidate_message.html" for x in sent), (b, sent))
        sent.clear()
        s, b = post(CO, "recruitment/applicant/status-update/", {"applicant_id": ap5.id, "status": "REJECTED"})
        check("single reject without the tick: no email (setting off)", s == 200 and not sent, b)
        s, b = post(CO, "recruitment/settings/", {"always_email_rejected": True})
        check("setting saved", s == 200 and b["data"]["always_email_rejected"] is True, b)
        ap5b = applicant("FIVEB")
        sent.clear()
        post(CO, "recruitment/applicant/status-update/", {"applicant_id": ap5b.id, "status": "REJECTED"})
        check("setting on: rejection emails the candidate", len(sent) == 1 and sent[0]["to"] == ap5b.email, sent)
        start_at = (timezone.now() + timedelta(days=3)).replace(hour=11, minute=0, second=0, microsecond=0)
        sent.clear()
        s, b = post(CO, "recruitment/applicant/bulk/", {"action": "SCHEDULE", "applicant_ids": [ap6.id, ap7.id],
                                                        "round_name": "HR round", "mode": "PHONE",
                                                        "start_at": start_at.isoformat(), "gap_minutes": 30,
                                                        "duration_minutes": 30})
        t6 = ApplicantInterview.objects.get(applicant=ap6).scheduled_at
        t7 = ApplicantInterview.objects.get(applicant=ap7).scheduled_at
        check("bulk schedule: back-to-back slots", s == 200 and len(b["data"]["done"]) == 2
              and (t7 - t6) == timedelta(minutes=30), (b, t6, t7))
        s, b = post(CO, "recruitment/applicant/bulk/", {"action": "SCHEDULE", "applicant_ids": [ap6.id],
                                                        "round_name": "HR round", "scheduled_at": start_at.isoformat()})
        check("bulk schedule skips a round already scheduled", s == 200 and len(b["data"]["skipped"]) == 1, b)
        sent.clear()
        s, b = post(CO, "recruitment/applicant/bulk/", {"action": "EMAIL", "applicant_ids": [ap6.id, ap7.id],
                                                        "subject": "Documents", "message": "Bring your ID."})
        check("bulk email", s == 200 and len(sent) == 2, b)
        s, b = post(CD, "recruitment/applicant/bulk/", {"action": "SHORTLIST", "applicant_ids": [ap6.id]})
        check("bulk needs recruitment permission", s == 403, b)
        r = CO.post("/recruitment/applicant/export/", {}, format="json")
        ok = r.status_code == 200 and "spreadsheetml" in r["Content-Type"]
        if ok:
            import io
            from openpyxl import load_workbook
            ws = load_workbook(io.BytesIO(r.content)).active
            head = [c.value for c in ws[1]]
            codes = [row[0].value for row in ws.iter_rows(min_row=2)]
            ok = head[0] == "Code" and ap1.applicant_code in codes
        check("export to Excel", ok, r.status_code)

        # ================= 4. login email + conflict
        from app.employees.services import create_employee_user, login_email_of
        from app.recruitment.services import login_conflict
        apc = applicant("CONF", email=B.user.email, stage="ONBOARDING", status="SELECTED")
        c = login_conflict(apc)
        check("login conflict found (email used by a login), no company named", c and c["email"] is True
              and "My Office HRMS" in c["message"], c)
        apc.onboarding_data = {"work_email": f"conf_{tag}@work.test", "login_email_source": "WORK"}
        apc.save()
        check("work email for the login clears it", login_conflict(apc) is None, login_conflict(apc))
        s, b = post(CO, "recruitment/applicant/detail/", {"applicant_id": apc.id})
        check("detail shows login_conflict", s == 200 and "login_conflict" in b["data"], b)
        W = emp("worky", with_user=False)
        Employee.objects.filter(id=W.id).update(personal_email=B.user.email, work_email=f"worky_{tag}@work.test",
                                                login_email_source="WORK")
        W.refresh_from_db()
        u, _pw = create_employee_user(W)
        check("login created on the work email", u.email == f"worky_{tag}@work.test" and login_email_of(W) == u.email,
              u.email)
        s, b = post(CO, "employees/update/", {"employee_id": X.id, "login_email_source": "WORK"})
        check("WORK without a work email is refused", s == 400 and "work_email" in str(b.get("errors")), b)
        W.refresh_from_db()
        s, b = post(CO, "employees/update/", {"employee_id": W.id, "work_email": f"worky2_{tag}@work.test"})
        u.refresh_from_db()
        check("changing the work email moves the login email", s == 200 and u.email == f"worky2_{tag}@work.test", b)
        s, b = post(CO, "employees/update/", {"employee_id": W.id, "work_email": B.user.email})
        check("work email taken by another login is refused", s == 400, b)

        # ================= 5. org chart
        s, b = post(CO, "employees/org-chart/", {"depth": 3})
        d = b.get("data") or {}
        top = (d.get("roots") or [{}])[0]
        loops = d.get("loops") or []
        check("owner: whole company, owner's tree first", s == 200 and d.get("scope") == "all" and top.get("id") == O.id
              and [c["id"] for c in top["children"]] == [A.id], top)
        a_node = top["children"][0] if top.get("children") else {}
        check("depth 3: A -> B, C with team counts", {c["id"] for c in a_node.get("children", [])} == {B.id, C.id}
              and a_node.get("team_count") == 3, a_node)
        check("unassigned + loops listed", X.id in {u["id"] for u in d.get("unassigned", [])}
              and any({x["id"] for x in lp} == {L1.id, L2.id} for lp in loops), (d.get("unassigned"), loops))
        # batch 63d: the company setting decides what normal employees see; these checks use the line-only view
        from app.approvals.models import ReportingManagerSettings
        ReportingManagerSettings.objects.update_or_create(organization=org,
                                                          defaults={"org_chart_employee_view": "MY_LINE"})
        s, b = post(CA, "employees/org-chart/", {"depth": 4})
        d = b.get("data") or {}

        def flat(nodes):
            for x in nodes:
                yield x["id"]
                yield from flat(x.get("children", []))
        seen_a = set(flat(d.get("roots") or []))
        check("reporting manager (line-only view): my line up, me and my team below",
              s == 200 and d.get("scope") == "MY_LINE" and d["roots"][0]["id"] == O.id
              and seen_a == {O.id, A.id, B.id, C.id, Dd.id}, (d.get("scope"), seen_a))
        s, b = post(CD, "employees/org-chart/", {})
        d = b.get("data") or {}
        seen = set(flat(d.get("roots") or []))
        check("employee: only the people above me", s == 200 and d.get("scope") == "MY_LINE"
              and seen == {O.id, A.id, B.id, Dd.id}, (d.get("scope"), seen))
        s, b = post(CD, "employees/org-chart/card/", {"employee_id": C.id})
        check("employee cannot open someone outside their chain", s == 403, b)
        s, b = post(CD, "employees/org-chart/card/", {"employee_id": B.id})
        d = b.get("data") or {}
        check("card of my manager: no mobile / personal email", s == 200 and "mobile" not in d and "salary" not in str(d)
              and d.get("manager", {}).get("id") == A.id, d)
        s, b = post(CA, "employees/org-chart/card/", {"employee_id": B.id})
        d = b.get("data") or {}
        check("manager sees team member's contact + waiting requests", s == 200 and d.get("mobile") and
              "pending_total" in d and d.get("can_open_profile") is True, d)
        s, b = post(CO, "employees/org-chart/children/", {"employee_id": A.id})
        check("open a node", s == 200 and {c["id"] for c in b["data"]["children"]} == {B.id, C.id}, b)
        s, b = post(CD, "employees/reporting-chain/", {})
        check("my reporting chain, nearest first", s == 200 and [r["id"] for r in b["data"]["chain"]] == [B.id, A.id, O.id], b)

        # ================= 6. approval flows
        s, b = post(CO, "approvals/flows/", {})
        leave = next((f for f in (b.get("data") or {}).get("flows", []) if f["module"] == "LEAVE"), None)
        check("flows: leave with its steps", s == 200 and leave and leave["steps"][0]["reporting_manager"] is True, leave)
        s, b = post(CD, "approvals/flows/preview/", {"module": "LEAVE"})
        people = [p["user_id"] for st in (b.get("data") or {}).get("steps", []) for p in st["people"]]
        check("my leave goes to my manager", s == 200 and B.user_id in people, b)
        s, b = post(CD, "approvals/flows/preview/", {"module": "LEAVE", "employee_id": C.id})
        check("someone else's preview needs permission", s == 403, b)
        s, b = post(CD, "approvals/flows/", {})
        check("flows list needs permission", s == 403, b)

        # ================= 7. public pages
        page = CareersPage.objects.create(organization=org, enabled=True, slug=f"b62-{tag}", brand_color="#ff6600",
                                          tagline="Grow with us")
        r = APIClient().get(f"/recruitment/careers/{page.slug}/")
        html = r.content.decode()
        check("careers page: brand colour, filters, job card, OG", r.status_code == 200 and "#ff6600" in html
              and 'id="f-dept"' in html and "Accountant" in html and 'og:title' in html, r.status_code)
        r = APIClient().get(f"/recruitment/jobs/{op.token}/")
        html = r.content.decode()
        check("job page: JobPosting data, steps, drop zone, share", r.status_code == 200
              and '"@type": "JobPosting"' in html and 'class="step' in html and 'id="drop"' in html       # batch 66
              and "wa.me" in html, r.status_code)
        s, b = post(CO, "recruitment/careers/settings/", {"brand_color": "orange"})
        check("brand colour must be #rrggbb", s == 400, (s, b))

        # ================= 8. recurring expenses
        from app.expenses import recurring
        from app.expenses.models import RecurringExpense, RecurringExpenseEntry
        nxt = (today.replace(day=1) + timedelta(days=40)).replace(day=1)
        due = nxt.replace(day=15)
        fixed = RecurringExpense.objects.create(organization=org, title="Rent", expense_type="rent", start_date=nxt,
                                                default_amount=D("50000"), due_day=15, remind_days_before=3)
        varies = RecurringExpense.objects.create(organization=org, title="Power", expense_type="utilities",
                                                 start_date=nxt, amount_varies=True, due_day=15)
        auto = RecurringExpense.objects.create(organization=org, title="Internet", expense_type="utilities",
                                               start_date=nxt, default_amount=D("999"), due_day=15, auto_debit=True,
                                               frequency="quarterly")
        recurring.create_due_entries(due - timedelta(days=4))
        check("nothing made before the reminder window", not RecurringExpenseEntry.objects.filter(
            recurring_expense__in=[fixed, varies, auto]).exists())
        recurring.create_due_entries(due - timedelta(days=3))
        e_fixed = RecurringExpenseEntry.objects.filter(recurring_expense=fixed).first()
        e_var = RecurringExpenseEntry.objects.filter(recurring_expense=varies).first()
        check("entries made 3 days before: fixed amount / amount needed", e_fixed and e_fixed.amount == D("50000")
              and e_fixed.due_date == due and e_var and e_var.amount is None and e_var.auto_created, (e_fixed, e_var))
        recurring.create_due_entries(due - timedelta(days=2))
        check("never made twice", RecurringExpenseEntry.objects.filter(recurring_expense=fixed).count() == 1)
        recurring.auto_debit(due)
        e_auto = RecurringExpenseEntry.objects.get(recurring_expense=auto)
        check("auto-debit marks it paid on the due date", e_auto.payment_status == "paid" and e_auto.payment_date == due,
              e_auto.payment_status)
        told = recurring.overdue(due + timedelta(days=1))
        told2 = recurring.overdue(due + timedelta(days=2))
        check("overdue notice once a week", told >= 2 and told2 == 0, (told, told2))
        check("quarterly next due 3 months later", recurring.next_due(auto, due + timedelta(days=1))["month"] ==
              (due.month + 2) % 12 + 1, recurring.next_due(auto, due + timedelta(days=1)))

        # ================= 9. legal documents
        from app.subscriptions import legal
        from app.subscriptions.models import PlatformSubscriptionSettings
        s, b = post(CS, "subscriptions/su/legal/publish/", {"kind": "USER_TERMS", "version": f"u1{tag}", "title": "User terms",
                                                            "content": "Use fairly."})
        check("publish user terms (audience ALL by default)", s in (200, 201), b)
        s, b = post(CD, "accounts/my-profile/", {})
        kinds = [r["kind"] for r in (b.get("data") or {}).get("legal") or []]
        check("employee sees user terms to accept (not blocking while switched off)", "USER_TERMS" in kinds
              and not any(r["blocking"] for r in b["data"]["legal"]), b.get("data", {}).get("legal"))
        st = PlatformSubscriptionSettings.get()
        st.enforce_legal_acceptance = True
        st.save()
        s, b = post(CD, "employees/reporting-chain/", {})
        check("switch on: other APIs answer 428 until accepted", s == 428, (s, b))
        s, b = post(CD, "subscriptions/legal/my/", {})
        check("legal/my still works", s == 200, (s, b))
        s, b = post(CD, "subscriptions/legal/accept/", {"kinds": ["USER_TERMS"]})
        s2, b2 = post(CD, "employees/reporting-chain/", {})
        check("after accepting, APIs work again", s == 200 and s2 == 200, (s, b, s2))
        post(CS, "subscriptions/su/legal/publish/", {"kind": "USER_TERMS", "version": f"u2{tag}", "title": "User terms",
                                                     "content": "Use fairly (typo fixed).", "major_change": False})
        s, b = post(CD, "employees/reporting-chain/", {})
        check("minor change: earlier acceptance still counts", s == 200, (s, b))
        post(CS, "subscriptions/su/legal/publish/", {"kind": "USER_TERMS", "version": f"u3{tag}", "title": "User terms",
                                                     "content": "New rules.", "grace_days": 7})
        s, b = post(CD, "employees/reporting-chain/", {})
        s3, b3 = post(CD, "accounts/my-profile/", {})
        lg = [r for r in (b3.get("data") or {}).get("legal") or [] if r["kind"] == "USER_TERMS"]
        check("major change with 7 grace days: shown, not blocking yet", s == 200 and lg and not lg[0]["blocking"], lg)
        doc = legal.effective_documents()["USER_TERMS"]
        s, b = post(CS, "subscriptions/su/legal/report/", {"document_id": doc.id})
        check("SU acceptance report", s == 200, (s, b))
        st.enforce_legal_acceptance = False
        st.save()

        # ================= 10. app version control
        from app.accounts import app_versions
        s, b = post(CS, "accounts/su/app-versions/", {"platform": "EMPLOYEE_ANDROID", "latest_version": "2.0.0",
                                                      "min_supported_version": "1.5.0", "is_active": True})
        check("SU saves app versions", s == 200, b)
        anon = APIClient()
        res = {v: post(anon, "accounts/app-version/check/", {"platform": "EMPLOYEE_ANDROID", "version": v})[1]
               .get("data", {}).get("update") for v in ("1.4.9", "1.6", "2.0.0")}
        check("version check: REQUIRED / OPTIONAL / NONE", res == {"1.4.9": "REQUIRED", "1.6": "OPTIONAL",
                                                                   "2.0.0": "NONE"}, res)
        s, b = post(CD, "employees/reporting-chain/", {}, HTTP_X_APP_PLATFORM="EMPLOYEE_ANDROID", HTTP_X_APP_VERSION="1.4.0")
        check("old app: every API answers 426", s == 426, (s, b))
        s, b = post(CD, "employees/reporting-chain/", {}, HTTP_X_APP_PLATFORM="EMPLOYEE_ANDROID", HTTP_X_APP_VERSION="1.6.0")
        check("supported app works", s == 200, (s, b))
        s, b = post(CD, "employees/reporting-chain/", {})
        check("no app headers (web): never blocked", s == 200, (s, b))
        s, b = post(CS, "accounts/su/app-versions/", {"platform": "EMPLOYEE_ANDROID", "min_supported_version": "3.0"})
        check("minimum newer than latest is refused", s == 400, b)
    finally:
        for p in patches:
            p.stop()
        try:
            from app.accounts import app_versions as _av
            _av.clear()
        except Exception:
            pass


try:
    with transaction.atomic():
        run()
        raise Rollback
except Rollback:
    pass
except Exception:
    traceback.print_exc()
    RESULTS.append(("unexpected error", False))
try:
    from app.accounts import app_versions as _av2
    _av2.clear()
except Exception:
    pass

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\nBatch 62: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
