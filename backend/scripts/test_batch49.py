"""
Batch 49 checks: payroll variance report (new / left / changed / minor / same, reasons, components, default
earlier run, xlsx), accounting journal (balanced, own ledgers, statutory payables, employer shares, balancing
adjustment, cost centres, csv / Tally XML / xlsx, settings), engagement (polls, surveys, audience, anonymous
results, one answer, closing, recognition give / feed / like / private / limit / hide / leaderboard).
Payroll records are created directly. Everything is rolled back. Codes are kept short (MySQL column limits).

    python manage.py shell -c "exec(open('scripts/test_batch49.py').read())"
"""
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
    from app.communications.models import Notification
    from app.engagement.models import Survey
    from app.payroll.models import PayrollLineItem, PayrollRecord, PayrollRun

    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    n = [0]

    def user(name, role=emp_role):
        n[0] += 1
        return User.objects.create(username=f"b49_{name}_{tag}", email=f"b49_{name}_{tag}@x.test",
                                   mobile=f"49{tag[:4]}{n[0]:04d}"[:10], role=role, first_name=name.title(),
                                   last_name="T")

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B49 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    roles = {r.name: r for r in AccessRole.objects.filter(organization=org)}
    dev = Department.objects.create(organization=org, name="Dev")
    ops = Department.objects.create(organization=org, name="Ops")

    def employee(name, role=None, dept=None):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B49-{n[0]:02d}-{tag}", user=u, access_role=role,
                                       employment_status="ACTIVE", joining_date=date(2024, 1, 1), department_ref=dept)

    hr = employee("hr", roles["HR Manager"], dev)
    pm = employee("pm", roles["Payroll Manager"], ops)
    a = employee("a", None, dev)
    b = employee("b", None, ops)
    c = employee("c", None, dev)
    d_new = employee("d", None, ops)
    e_left = employee("e", None, ops)

    def client(u):
        x = APIClient()
        x.force_authenticate(u)
        return x

    CO, CH, CP, CA, CB, CC = (client(x) for x in (owner, hr.user, pm.user, a.user, b.user, c.user))

    def rec(run, emp, salary, lines, net=None, **stat):
        earn = sum(v for t, _c, v in lines if t == "EARNING")
        lop = sum(v for t, _c, v in lines if t == "LOP")
        ded = sum(v for t, _c, v in lines if t == "DEDUCTION")
        gross = D(earn - lop)
        r = PayrollRecord.objects.create(payroll_run=run, organization=org, employee=emp, monthly_salary=D(salary),
                                         gross_earnings=gross, total_deductions=D(ded),
                                         net=D(net if net is not None else gross - ded),
                                         absent_days=D(stat.pop("absent", 0)), **{k: D(v) for k, v in stat.items()})
        for t, code, v in lines:
            PayrollLineItem.objects.create(payroll_record=r, component_code=code, component_name=code.title(),
                                           component_type=t, amount=D(v))
        return r

    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *x, **k: fn())
    oc.start()
    try:
        # ================= variance
        nov = PayrollRun.objects.create(organization=org, period_start=date(2025, 11, 1),
                                        period_end=date(2025, 11, 30), status="FINALIZED")
        dec = PayrollRun.objects.create(organization=org, period_start=date(2025, 12, 1),
                                        period_end=date(2025, 12, 31), status="GENERATED")
        draft = PayrollRun.objects.create(organization=org, period_start=date(2026, 2, 1),
                                          period_end=date(2026, 2, 28), status="DRAFT")
        rec(nov, a, 30000, [("EARNING", "BASIC", 20000), ("EARNING", "HRA", 10000), ("DEDUCTION", "PF", 1800)],
            pf_employee=1800)
        rec(dec, a, 33000, [("EARNING", "BASIC", 22000), ("EARNING", "HRA", 11000), ("DEDUCTION", "PF", 1800)],
            pf_employee=1800)
        for run in (nov, dec):
            rec(run, b, 20000, [("EARNING", "BASIC", 20000)])
        rec(nov, c, 27000, [("EARNING", "BASIC", 27000)])
        rec(dec, c, 27000, [("EARNING", "BASIC", 27000), ("LOP", "LOP", 1000)], absent=1)
        rec(dec, d_new, 15000, [("EARNING", "BASIC", 15000)])
        rec(nov, e_left, 18000, [("EARNING", "BASIC", 18000)])

        s, body = post(CA, "payroll/reports/variance/", {"run_id": dec.id})
        check("variance: employee without payroll codes refused", s == 403, s)
        s, body = post(CP, "payroll/reports/variance/", {"run_id": draft.id})
        check("variance: draft run refused", s == 400, body)
        s, body = post(CP, "payroll/reports/variance/", {"run_id": dec.id})
        v = body.get("data") or {}
        rows = {r["employee_code"]: r for r in v.get("rows", [])}
        check("variance: compared with the earlier run by default", s == 200 and v["compared_run"]["id"] == nov.id, body)
        check("variance: statuses (changed / same / minor / new / left)",
              rows[a.employee_code]["status"] == "CHANGED" and rows[b.employee_code]["status"] == "SAME"
              and rows[c.employee_code]["status"] == "MINOR" and rows[d_new.employee_code]["status"] == "NEW"
              and rows[e_left.employee_code]["status"] == "LEFT"
              and v["summary"]["counts"] == {"NEW": 1, "LEFT": 1, "CHANGED": 1, "MINOR": 1, "SAME": 1}, v.get("summary"))
        ra = rows[a.employee_code]
        check("variance: reasons (salary revised, component moved) and change",
              ra["net_change"] == 3000 and ra["net_change_percent"] == 10.64
              and any("Salary revised" in x for x in ra["reasons"]) and any("Basic" in x for x in ra["reasons"]), ra)
        check("variance: unpaid days reason", any("Unpaid / absent days" in x for x in rows[c.employee_code]["reasons"]),
              rows[c.employee_code])
        comp = {(x["component_code"], x["component_type"]): x for x in v["components"]}
        check("variance: component totals", comp[("BASIC", "EARNING")]["previous"] == 85000
              and comp[("BASIC", "EARNING")]["current"] == 84000 and comp[("LOP", "LOP")]["current"] == 1000, comp)
        check("variance: summary totals", v["summary"]["previous"]["employees"] == 4
              and v["summary"]["current"]["net"] == 92200 and v["summary"]["change"]["net"] == -1000,
              v["summary"])
        s, body = post(CP, "payroll/reports/variance/", {"run_id": dec.id, "only_changes": True,
                                                          "threshold_percent": 2})
        st = {r["employee_code"]: r["status"] for r in body["data"]["rows"]}
        check("variance: threshold 2% + only changes", c.employee_code in st and st[c.employee_code] == "CHANGED"
              and b.employee_code not in st, st)
        s, body = post(CP, "payroll/reports/variance/", {"run_id": dec.id, "compare_run_id": dec.id})
        check("variance: comparing a run with itself refused", s == 400, body)
        s, body = post(CP, "payroll/reports/variance/", {"run_id": nov.id})
        check("variance: first run -> nothing to compare (warning)", s == 200 and body["data"]["compared_run"] is None
              and body["data"]["warnings"], body)
        r = CP.post("/payroll/reports/variance/", {"run_id": dec.id, "format": "xlsx"}, format="json")
        check("variance: Excel", r.status_code == 200 and "spreadsheetml" in r["Content-Type"], r.status_code)

        # ================= accounting journal
        jan = PayrollRun.objects.create(organization=org, period_start=date(2026, 1, 1),
                                        period_end=date(2026, 1, 31), status="FINALIZED")
        rec(jan, a, 30000, [("EARNING", "BASIC", 20000), ("EARNING", "HRA", 10000), ("EARNING", "OT", 1500),
                            ("LOP", "LOP", 500), ("DEDUCTION", "PF", 1800), ("DEDUCTION", "PT", 200),
                            ("DEDUCTION", "LOAN", 1000), ("DEDUCTION", "TDS", 1000)],
            pf_employee=1800, pt=200, tds=1000, pf_employer=650, eps=1250, edli=75)
        rec(jan, b, 10000, [("EARNING", "BASIC", 9000)], net=10000)          # lines short by 1000
        s, body = post(CH, "payroll/accounting/journal/", {"run_id": jan.id})
        check("journal: HR without payroll codes refused", s == 403, s)
        s, body = post(CP, "payroll/accounting/settings/")
        led = {x["head"]: x["ledger"] for x in body.get("data", {}).get("ledgers", [])}
        check("journal settings: default ledgers", s == 200 and led["SALARY_PAYABLE"] == "Salary Payable"
              and "OT" in body["data"]["known_component_codes"], body)
        s, body = post(CP, "payroll/accounting/settings/", {"ledgers": {"NOPE": "x"}})
        check("journal settings: unknown head refused", s == 400, body)
        s, body = post(CP, "payroll/accounting/settings/", {"component_ledgers": {"ot": "Overtime Wages",
                                                                                  "LOAN": "Staff Loans"},
                                                            "ledgers": {"SALARY_EXPENSE": "Salary A/c"},
                                                            "voucher_prefix": "SAL"})
        check("journal settings saved", s == 200 and body["data"]["component_ledgers"].get("OT") == "Overtime Wages"
              and body["data"]["voucher_prefix"] == "SAL", body)
        s, body = post(CP, "payroll/accounting/journal/", {"run_id": jan.id})
        j = body.get("data") or {}
        ent = {(e["ledger"], e["cost_centre"]): e for e in j.get("entries", [])}
        g = lambda name, side: ent.get((name, None), {}).get(side)
        check("journal: balanced", s == 200 and j["balanced"] and j["total_debit"] == j["total_credit"] == 42975, j)
        check("journal: expense lines (own ledger for OT, LOP reduces salary)",
              g("Salary A/c", "debit") == 38500 and g("Overtime Wages", "debit") == 1500
              and g("Employer Contribution to PF", "debit") == 1975, ent)
        check("journal: payables (net, PF incl. employer, PT, TDS, own loan ledger)",
              g("Salary Payable", "credit") == 37000 and g("PF Payable", "credit") == 3775
              and g("Professional Tax Payable", "credit") == 200 and g("TDS on Salary Payable", "credit") == 1000
              and g("Staff Loans", "credit") == 1000, ent)
        check("journal: balancing adjustment + warning when lines do not add up",
              g("Salary Adjustments", "debit") == 1000 and any("did not add up" in w for w in j["warnings"]), j)
        check("journal: voucher number and narration", j["voucher_no"] == f"SAL/2026-01/{jan.id}"
              and "Jan 2026" in j["narration"], j)
        s, body = post(CP, "payroll/accounting/journal/", {"run_id": jan.id, "group_by": "department"})
        ent2 = {(e["ledger"], e["cost_centre"]): e for e in body["data"]["entries"]}
        check("journal: cost centres by department on expense lines",
              ent2[("Salary A/c", "Dev")]["debit"] == 29500 and ent2[("Salary A/c", "Ops")]["debit"] == 9000
              and ("Salary Payable", None) in ent2 and body["data"]["balanced"], ent2.keys())
        s, body = post(CP, "payroll/accounting/journal/", {"run_id": jan.id, "group_by": "city"})
        check("journal: bad group_by refused", s == 400, body)
        r = CP.post("/payroll/accounting/journal/", {"run_id": jan.id, "format": "csv"}, format="json")
        txt = r.content.decode("utf-8-sig")
        check("journal: CSV", r.status_code == 200 and "Salary Payable" in txt and "42975.00" in txt, txt[:200])
        r = CP.post("/payroll/accounting/journal/", {"run_id": jan.id, "format": "tally"}, format="json")
        xml = r.content.decode()
        check("journal: Tally XML (debit negative, deemed positive)", r.status_code == 200
              and 'VCHTYPE="Journal"' in xml and "<LEDGERNAME>Salary A/c</LEDGERNAME>" in xml
              and "<AMOUNT>-38500.00</AMOUNT>" in xml and "<AMOUNT>37000.00</AMOUNT>" in xml
              and "<DATE>20260131</DATE>" in xml, xml[:300])
        r = CP.post("/payroll/accounting/journal/", {"run_id": jan.id, "format": "xlsx"}, format="json")
        check("journal: Excel", r.status_code == 200 and "spreadsheetml" in r["Content-Type"], r.status_code)
        s, body = post(CP, "payroll/accounting/journal/", {"run_id": dec.id})
        check("journal: not finalised -> warning", s == 200 and any("not finalised" in w
                                                                     for w in body["data"]["warnings"]), body)

        # ================= surveys / polls
        s, body = post(CA, "engagement/surveys/save/", {"kind": "POLL", "title": "x", "questions": []})
        check("survey: employee cannot create", s == 403, s)
        s, body = post(CH, "engagement/surveys/save/", {"kind": "POLL", "title": "Lunch?", "questions": [
            {"text": "A", "qtype": "SINGLE", "options": ["x", "y"]}, {"text": "B", "qtype": "TEXT"}]})
        check("poll: exactly one question", s == 400, body)
        s, body = post(CH, "engagement/surveys/save/", {"kind": "POLL", "title": "Lunch?", "questions": [
            {"text": "Where?", "qtype": "SINGLE", "options": ["Only one"]}]})
        check("poll: at least two options", s == 400, body)
        s, body = post(CH, "engagement/surveys/save/", {"kind": "POLL", "title": "Team lunch?",
                                                        "results_visibility": "AFTER_SUBMIT", "questions": [
                                                            {"text": "Where?", "qtype": "SINGLE",
                                                             "options": ["Pizza", "Thali"]}]})
        poll = body.get("data") or {}
        check("poll created (draft)", s == 201 and poll["status"] == "DRAFT" and poll["kind"] == "POLL", body)
        s, body = post(CH, "engagement/surveys/save/", {
            "kind": "SURVEY", "title": "Pulse", "is_anonymous": True, "audience_type": "DEPARTMENTS",
            "audience_ids": [dev.id], "results_visibility": "AFTER_SUBMIT",
            "closes_at": str(timezone.localdate() + timedelta(days=7)),
            "questions": [{"text": "Happy?", "qtype": "RATING"}, {"text": "Team", "qtype": "YES_NO"},
                          {"text": "Tools", "qtype": "MULTI", "options": ["Laptop", "Chair", "Wifi"]},
                          {"text": "Anything else?", "qtype": "TEXT", "required": False}]})
        sv = body.get("data") or {}
        qs = {q["text"]: q for q in sv.get("questions", [])}
        check("survey created: 4 questions, YES_NO options filled", s == 201 and len(qs) == 4
              and qs["Team"]["options"] == ["Yes", "No"], body)
        s, body = post(CH, "engagement/surveys/publish/", {"survey_id": sv["id"]})
        check("survey published to the Dev department only", s == 200
              and Notification.objects.filter(recipient=a.user, event_code="SURVEY_PUBLISHED").exists()
              and not Notification.objects.filter(recipient=b.user, event_code="SURVEY_PUBLISHED").exists(), body)
        s, body = post(CH, "engagement/surveys/save/", {"survey_id": sv["id"], "questions": []})
        check("survey: questions locked after publishing", s == 400, body)
        s, body = post(CA, "engagement/my/surveys/")
        check("my surveys: A (Dev) sees it", s == 200 and any(x["id"] == sv["id"] and x["answered"] is False
                                                              for x in body["data"]), body)
        s, body = post(CB, "engagement/my/surveys/")
        check("my surveys: B (Ops) does not", s == 200 and not any(x["id"] == sv["id"] for x in body["data"]), body)
        s, body = post(CB, "engagement/surveys/submit/", {"survey_id": sv["id"], "answers": []})
        check("submit: not in the audience -> 403", s == 403, body)
        s, body = post(CA, "engagement/surveys/submit/", {"survey_id": sv["id"], "answers": [
            {"question_id": qs["Happy?"]["id"], "rating": 4}]})
        check("submit: required questions missing", s == 400 and len(body.get("errors", {})) == 2, body)
        s, body = post(CA, "engagement/surveys/submit/", {"survey_id": sv["id"], "answers": [
            {"question_id": qs["Happy?"]["id"], "rating": 4}, {"question_id": qs["Team"]["id"], "choices": [0, 1]},
            {"question_id": qs["Tools"]["id"], "choices": [0, 2]}]})
        check("submit: two choices on a yes / no refused", s == 400, body)
        s, body = post(CA, "engagement/surveys/submit/", {"survey_id": sv["id"], "answers": [
            {"question_id": qs["Happy?"]["id"], "rating": 4}, {"question_id": qs["Team"]["id"], "choices": [0]},
            {"question_id": qs["Tools"]["id"], "choices": [0, 2]},
            {"question_id": qs["Anything else?"]["id"], "text": "More coffee"}]})
        res = (body.get("data") or {}).get("results") or {}
        check("submit ok; results shown after answering, without text answers",
              s == 201 and res.get("responses") == 1
              and all("texts" not in q for q in res.get("questions", [])), body)
        s, body = post(CA, "engagement/surveys/submit/", {"survey_id": sv["id"], "answers": [
            {"question_id": qs["Happy?"]["id"], "rating": 5}]})
        check("submit: only once", s == 400 and "already" in body.get("message", ""), body)
        s, body = post(CC, "engagement/surveys/submit/", {"survey_id": sv["id"], "answers": [
            {"question_id": qs["Happy?"]["id"], "rating": 2}, {"question_id": qs["Team"]["id"], "choices": [1]},
            {"question_id": qs["Tools"]["id"], "choices": [1]}]})
        check("submit: second person", s == 201, body)
        s, body = post(CH, "engagement/surveys/results/", {"survey_id": sv["id"]})
        r = body.get("data") or {}
        rq = {q["text"]: q for q in r.get("questions", [])}
        check("results: counts, rating average, response rate", s == 200 and r["responses"] == 2
              and r["audience"] == 3 and rq["Happy?"]["average"] == 3.0
              and rq["Tools"]["options"][0]["count"] == 1 and rq["Team"]["options"][0]["percent"] == 50.0, r)
        check("results: anonymous -> text without names, no respondents, small groups hidden",
              rq["Anything else?"]["texts"] == [{"text": "More coffee"}] and "respondents" not in r
              and r["by_department"] == [], r)
        rr = CH.post("/engagement/surveys/results/", {"survey_id": sv["id"], "format": "xlsx"}, format="json")
        check("results: Excel", rr.status_code == 200 and "spreadsheetml" in rr["Content-Type"], rr.status_code)
        s, body = post(CH, "engagement/surveys/delete/", {"survey_id": sv["id"]})
        check("delete: only drafts", s == 400, body)
        s, body = post(CH, "engagement/surveys/close/", {"survey_id": sv["id"]})
        check("survey closed", s == 200 and body["data"]["status"] == "CLOSED", body)
        s, body = post(CC, "engagement/surveys/submit/", {"survey_id": sv["id"], "answers": []})
        check("submit after closing refused", s == 400 and "closed" in body.get("message", ""), body)
        post(CH, "engagement/surveys/publish/", {"survey_id": poll["id"]})
        Survey.objects.filter(id=poll["id"]).update(closes_at=timezone.now() - timedelta(minutes=1))
        s, body = post(CB, "engagement/my/surveys/")
        check("past closes_at -> closed automatically", not any(x["id"] == poll["id"] for x in body["data"])
              and Survey.objects.get(id=poll["id"]).status == "CLOSED", body)
        s, body = post(CH, "engagement/surveys/save/", {"kind": "POLL", "title": "Tmp", "questions": [
            {"text": "Q", "qtype": "YES_NO"}]})
        s2, body2 = post(CH, "engagement/surveys/delete/", {"survey_id": body["data"]["id"]})
        check("draft deleted", s2 == 200 and not Survey.objects.filter(id=body["data"]["id"]).exists(), body2)

        # ================= recognition
        s, body = post(CA, "engagement/recognition/give/", {"to_employee_id": a.id, "badge": "THANK_YOU",
                                                            "message": "Me!"})
        check("recognition: not yourself", s == 400, body)
        s, body = post(CA, "engagement/recognition/give/", {"to_employee_id": b.id, "badge": "NOPE", "message": "Hi"})
        check("recognition: badge + message checked", s == 400 and {"badge", "message"} <= set(body.get("errors", {})),
              body)
        s, body = post(CA, "engagement/recognition/give/", {"to_employee_id": b.id, "badge": "TEAM_PLAYER",
                                                            "message": "Thanks for the release help"})
        rid = (body.get("data") or {}).get("id")
        check("recognition given; receiver told", s == 201 and Notification.objects.filter(
            recipient=b.user, event_code="RECOGNITION_RECEIVED").exists(), body)
        s, body = post(CC, "engagement/recognition/give/", {"to_employee_id": b.id, "badge": "MENTOR",
                                                            "message": "Private thanks", "is_public": False})
        pid = body["data"]["id"]
        s, body = post(CC, "engagement/recognition/feed/")
        ids = [x["id"] for x in body["data"]]
        check("feed: public only", rid in ids and pid not in ids, ids)
        s, body = post(CC, "engagement/recognition/like/", {"recognition_id": rid})
        check("like", s == 200 and body["data"]["likes"] == 1 and body["data"]["liked_by_me"], body)
        s, body = post(CC, "engagement/recognition/like/", {"recognition_id": rid})
        check("unlike (toggle)", s == 200 and body["data"]["likes"] == 0, body)
        s, body = post(CA, "engagement/recognition/like/", {"recognition_id": pid})
        check("cannot like someone else's private recognition", s == 404, body)
        s, body = post(CB, "engagement/recognition/my/")
        check("my recognitions: private one included", s == 200 and body["data"]["received_count"] == 2, body)
        s, body = post(CB, "engagement/recognition/leaderboard/")
        top = body["data"]["top_received"]
        check("leaderboard", s == 200 and top and top[0]["employee"]["id"] == b.id and top[0]["count"] == 2, body)
        post(CH, "engagement/settings/", {"recognition_monthly_limit": 1})
        s, body = post(CA, "engagement/recognition/badges/")
        check("badges: limit and left this month", s == 200 and body["data"]["left_this_month"] == 0, body)
        s, body = post(CA, "engagement/recognition/give/", {"to_employee_id": c.id, "badge": "THANK_YOU",
                                                            "message": "Again thanks"})
        check("monthly limit reached", s == 400 and "all 1" in body.get("message", ""), body)
        s, body = post(CH, "engagement/recognition/hide/", {"recognition_id": rid, "reason": "Off topic"})
        s2, feed = post(CC, "engagement/recognition/feed/")
        check("hidden by HR -> out of the feed", s == 200 and body["data"]["is_hidden"]
              and rid not in [x["id"] for x in feed["data"]], body)
        s, body = post(CH, "engagement/recognition/report/")
        check("recognition report (hidden not counted)", s == 200 and body["data"]["total"] == 1
              and body["data"]["by_department"] == [{"department": "Ops", "received": 1}], body)
        post(CH, "engagement/settings/", {"recognition_enabled": False, "recognition_monthly_limit": 0})
        s, body = post(CA, "engagement/recognition/give/", {"to_employee_id": c.id, "badge": "THANK_YOU",
                                                            "message": "Thanks"})
        check("recognition off -> refused", s == 400 and "turned off" in body.get("message", ""), body)
    finally:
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
print(f"\nBatch 49: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
