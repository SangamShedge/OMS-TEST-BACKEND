"""
Batch 63d checks: who sees whom in the org chart (company setting COMPANY / BRANCH / DEPARTMENT / LINE_AND_PEERS /
MY_LINE), managers always see their own team below (full cards inside reach, public below it), admins see everything,
filters (branch, department, search) keep managers above as context and never widen the view. Rolled back.

Tree:  O (owner, Pune, Mgmt)
        ├─ A (Pune, Sales)
        │    ├─ B (Pune, Sales)  ── D (Pune, Ops) ── G (Pune, Ops)
        │    │                  └─ P (Pune, Ops)       [D's peer]
        │    └─ C (Mumbai, Sales)
        └─ E (Mumbai, Ops) ── F (Mumbai, Ops)
       X (Pune, no manager, no team)

    python manage.py shell -c "exec(open('scripts/test_batch63d.py', encoding='utf-8').read())"
"""
import sys
import traceback
from datetime import date
from uuid import uuid4

from django.db import transaction
from rest_framework.test import APIClient

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {str(detail)[:600]}"))


class Rollback(Exception):
    pass


def post(c, url, data=None):
    r = c.post("/" + url, data or {}, format="json")
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def flat(nodes):
    for x in nodes:
        yield x
        yield from flat(x.get("children", []))


def run():
    from app.accounts.models import Branch, Organization, OrganizationMembership, Role, User
    from app.accounts.services import seed_organization_defaults
    from app.approvals.models import ReportingManagerSettings
    from app.employees.models import Department, Employee

    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    n = [0]

    def user(name):
        n[0] += 1
        return User.objects.create(username=f"b63d_{name}_{tag}", email=f"b63d_{name}_{tag}@x.test",
                                   mobile=f"70{dg}{n[0]:05d}"[:10], role=role)

    owner = user("owner")
    org = Organization.objects.create(organization_name=f"B63d {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    pune = Branch.objects.create(organization=org, name=f"Pune {tag}")
    mum = Branch.objects.create(organization=org, name=f"Mumbai {tag}")
    sales = Department.objects.create(organization=org, name=f"Sales {tag}")
    ops = Department.objects.create(organization=org, name=f"Ops {tag}")
    mgmt = Department.objects.create(organization=org, name=f"Mgmt {tag}")

    def emp(code, branch, dept, boss=None, u=None):
        u = u or user(code)
        OrganizationMembership.objects.get_or_create(organization=org, user=u, defaults={"is_active": True})
        n[0] += 1
        return Employee.objects.create(organization=org, first_name=f"{code}name", last_name="T",
                                       employee_code=f"{code}-{tag}", user=u, employment_status="ACTIVE",
                                       joining_date=date(2024, 1, 1), branch=branch, department_ref=dept,
                                       reports_to=boss, mobile=f"71{dg}{n[0]:05d}"[:10])

    O = emp("O", pune, mgmt, u=owner)
    A = emp("A", pune, sales, O)
    B = emp("B", pune, sales, A)
    C = emp("C", mum, sales, A)
    D = emp("D", pune, ops, B)
    P = emp("P", pune, ops, B)
    G = emp("G", pune, ops, D)
    E = emp("E", mum, ops, O)
    F = emp("F", mum, ops, E)
    X = emp("X", pune, ops)

    def cl(e):
        c = APIClient()
        c.force_authenticate(e.user)
        return c
    CO, CD, CB = cl(O), cl(D), cl(B)
    st, _ = ReportingManagerSettings.objects.get_or_create(organization=org)

    def setview(v, **kw):
        ReportingManagerSettings.objects.filter(pk=st.pk).update(org_chart_employee_view=v, **kw)

    def ids_seen(c, body=None):
        s, b = post(c, "employees/org-chart/", body or {})
        d = b.get("data") or {}
        return s, d, {x["id"] for x in flat(d.get("roots") or [])}

    # ---- setting API
    s, b = post(CO, "approvals/manager-settings/", {})
    check("manager-settings shows the org chart setting (default whole company) and its choices",
          s == 200 and b["data"]["org_chart_employee_view"] == "COMPANY"
          and len(b["data"]["org_chart_employee_view_choices"]) == 5, b.get("data"))
    s, b = post(CO, "approvals/manager-settings/", {"org_chart_employee_view": "EVERYONE"})
    check("unknown value refused", s == 400, b)
    s, b = post(CD, "approvals/manager-settings/", {"org_chart_employee_view": "COMPANY"})
    check("only settings.manage can change it", s == 403, s)

    everyone = {O.id, A.id, B.id, C.id, D.id, P.id, G.id, E.id, F.id, X.id}
    # ---- COMPANY
    setview("COMPANY")
    s, d, seen = ids_seen(CD)
    check("whole company: employee sees everyone (incl. someone with no manager)", s == 200 and seen == everyone
          and d.get("scope") == "COMPANY" and d.get("me") == D.id, (d.get("scope"), seen ^ everyone))
    s, b = post(CD, "employees/org-chart/card/", {"employee_id": F.id})
    check("other people: public card (no mobile, no profile link)", s == 200 and "mobile" not in b["data"]
          and b["data"]["can_open_profile"] is False, b.get("data"))
    s, b = post(CD, "employees/org-chart/card/", {"employee_id": D.id})
    check("own card: mobile shown", s == 200 and b["data"].get("mobile") == D.mobile, b.get("data"))
    nodes = {x["id"]: x for x in flat(d.get("roots") or [])}
    check("no waiting-request badges on other people's nodes", "pending_requests" not in nodes[F.id]
          and nodes[F.id]["in_filter"] is True, nodes[F.id])
    check("no cleanup lists for employees", d.get("unassigned") == [] and d.get("loops") == [], d.get("unassigned"))

    # ---- BRANCH
    setview("BRANCH")
    s, d, seen = ids_seen(CD)
    check("branch: Pune people + my line up; not Mumbai", seen == {O.id, A.id, B.id, D.id, P.id, G.id, X.id}, seen)
    s, b = post(CD, "employees/org-chart/card/", {"employee_id": F.id})
    check("branch: card of someone in another branch -> 403", s == 403, s)

    # ---- DEPARTMENT
    setview("DEPARTMENT")
    s, d, seen = ids_seen(CD)
    check("department: Ops people + my line up; not other departments",
          seen == {O.id, A.id, B.id, D.id, P.id, G.id, E.id, F.id, X.id} and C.id not in seen, seen)

    # ---- LINE_AND_PEERS / MY_LINE
    setview("LINE_AND_PEERS")
    s, d, seen = ids_seen(CD)
    check("line + peers: above, peers (same manager), my team below; no other teams",
          seen == {O.id, A.id, B.id, D.id, P.id, G.id}, seen)
    setview("MY_LINE")
    s, d, seen = ids_seen(CD)
    check("line only: above, me, my team below; no peers", seen == {O.id, A.id, B.id, D.id, G.id}, seen)

    # ---- managers
    s, d, seen = ids_seen(CB)
    nodes = {x["id"]: x for x in flat(d.get("roots") or [])}
    check("manager (line only): my line up + my whole team below", seen == {O.id, A.id, B.id, D.id, P.id, G.id}, seen)
    check("manager: badges on own direct team, not below reach", "pending_requests" in nodes[D.id]
          and "pending_requests" not in nodes[G.id], (nodes[D.id].keys(), nodes[G.id].keys()))
    s, b = post(CB, "employees/org-chart/card/", {"employee_id": D.id})
    check("manager: direct report full card", s == 200 and b["data"].get("mobile") and b["data"]["can_open_profile"],
          b.get("data"))
    s, b = post(CB, "employees/org-chart/card/", {"employee_id": G.id})
    check("manager: below reach -> public card", s == 200 and "mobile" not in b["data"], b.get("data"))
    setview("MY_LINE", enabled=False)
    s, d, seen = ids_seen(CB)
    check("reporting managers switched off: still sees own team below", {D.id, P.id, G.id} <= seen, seen)
    s, b = post(CB, "employees/org-chart/card/", {"employee_id": D.id})
    check("... with public cards", s == 200 and "mobile" not in b["data"], b.get("data"))
    setview("COMPANY", enabled=True)
    s, d, seen = ids_seen(CB)
    check("manager with whole-company view: sees everyone", seen == everyone, seen ^ everyone)

    # ---- admin + filters
    s, d, seen = ids_seen(CO, {"branch_id": mum.id})
    nodes = {x["id"]: x for x in flat(d.get("roots") or [])}
    check("admin filter by branch: Mumbai people + their managers as context",
          seen == {O.id, A.id, C.id, E.id, F.id} and nodes[C.id]["in_filter"] and not nodes[A.id]["in_filter"]
          and not nodes[O.id]["in_filter"] and d.get("matched") == 3 and d.get("filtered"), (seen, d.get("matched")))
    s, d, seen = ids_seen(CO, {"department_id": ops.id})
    check("admin filter by department keeps the no-manager list filtered", X.id in {u["id"] for u in d["unassigned"]}
          and C.id not in seen, (seen, d.get("unassigned")))
    s, d, seen = ids_seen(CD, {"search": f"F-{tag}"})
    check("employee search: match + managers above", seen == {O.id, E.id, F.id}, seen)
    setview("BRANCH")
    s, d, seen = ids_seen(CD, {"branch_id": mum.id})
    check("filter never widens the view (branch view + Mumbai filter -> nothing)", seen == set() and d["matched"] == 0,
          seen)
    s, b = post(CO, "employees/org-chart/children/", {"employee_id": A.id, "branch_id": mum.id})
    check("children respects the filter", s == 200 and {c["id"] for c in b["data"]["children"]} == {C.id}, b.get("data"))
    s, b = post(CD, "employees/reporting-chain/", {})
    check("reporting chain unchanged", s == 200 and [r["id"] for r in b["data"]["chain"]] == [B.id, A.id, O.id], b)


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
print(f"\nBatch 63d: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
