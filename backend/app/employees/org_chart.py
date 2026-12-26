"""
Batch 62: org chart (who reports to whom) — read only.

Built from Employee.reports_to for active employees. The whole map is loaded once (id, manager) — cheap even
for thousands — and only the nodes sent are dressed (name, photo, today's status, waiting requests).

Problems shown, not hidden:
  roots       nobody above them, and people report to them (top of a tree)
  unassigned  nobody above them and nobody below them (manager not set)
  loops       A -> B -> A (each member listed once per loop); shown as their own group
  a manager who is no longer active: the person is shown as a root with manager_inactive true
"""
from django.db.models import Count
from django.utils import timezone

from .models import Employee

MAX_DEPTH = 6
MAX_NODES = 1500


def load_map(org):
    """{id: manager_id or None} for active employees; inactive managers count as None (flagged)."""
    rows = list(Employee.objects.filter(organization=org, is_active=True).values_list("id", "reports_to_id"))
    active = {i for i, _m in rows}
    parent, inactive_mgr = {}, set()
    for i, m in rows:
        if m is not None and m not in active:
            inactive_mgr.add(i)
            m = None
        parent[i] = m
    return parent, inactive_mgr


def children_map(parent):
    kids = {}
    for i, m in parent.items():
        if m is not None:
            kids.setdefault(m, []).append(i)
    return kids


def find_loops(parent):
    loops, state = [], {}
    for start in parent:
        if start in state:
            continue
        path, pos, cur = [], {}, start
        while cur is not None and cur not in state:
            state[cur] = 1
            pos[cur] = len(path)
            path.append(cur)
            cur = parent.get(cur)
            if cur in pos:
                loops.append(path[pos[cur]:])
                break
        for p in path:
            state[p] = 2
    return loops


def subtree(kids, root, allowed=None):
    out, frontier, seen = [], [root], {root}
    while frontier:
        nxt = []
        for f in frontier:
            for c in kids.get(f, []):
                if c not in seen and (allowed is None or c in allowed):
                    seen.add(c)
                    out.append(c)
                    nxt.append(c)
        frontier = nxt
    return out


def chain_up(parent, eid, limit=50):
    out, seen, cur = [], {eid}, parent.get(eid)
    while cur is not None and cur not in seen and len(out) < limit:
        out.append(cur)
        seen.add(cur)
        cur = parent.get(cur)
    return out


def _photo(e):
    if not e.profile_photo:
        return None
    try:
        from common.s3_utils import get_s3_file_url
        return get_s3_file_url(e.profile_photo.name)
    except Exception:                                          # noqa: BLE001
        return None


def today_status(org, ids):
    """{id: PRESENT | ON_LEAVE | ABSENT | NOT_IN | HOLIDAY...} — the app shows a coloured dot."""
    from app.attendance.models import AttendanceRecord
    from app.leave.models import LeaveApplication
    today = timezone.localdate()
    ids = list(ids)
    att = {r[0]: r[1] for r in AttendanceRecord.objects.filter(organization=org, employee_id__in=ids,
                                                                work_date=today).values_list("employee_id", "status")}
    leave = set(LeaveApplication.objects.filter(organization=org, employee_id__in=ids, status="APPROVED",
                                                start_date__lte=today, end_date__gte=today)
                .values_list("employee_id", flat=True))
    out = {}
    for i in ids:
        if i in leave:
            out[i] = "ON_LEAVE"
        else:
            out[i] = att.get(i) or "NOT_IN"
    return out


def pending_by_employee(ids):
    """{id: count} of the person's own requests still waiting (leave, corrections, ...)."""
    from django.apps import apps
    from .services import PENDING_SOURCES
    out = {}
    ids = list(ids)
    if not ids:
        return out
    for app_label, model_name, path, statuses, _label in PENDING_SOURCES:
        try:
            model = apps.get_model(app_label, model_name)
        except LookupError:
            continue
        for eid, n in model.objects.filter(**{f"{path}__in": ids, "status__in": statuses}).order_by() \
                .values_list(path).annotate(n=Count("id")):
            out[eid] = out.get(eid, 0) + n
    return out


def dress(org, ids, kids, parent, inactive_mgr, with_pending=False, allowed=None, full=None, matched=None):
    """full: ids that get the detailed card (None = everyone); matched: ids inside the filter (None = all)."""
    ids = list(ids)
    emps = {e.id: e for e in Employee.objects.filter(id__in=ids).select_related("designation_ref", "department_ref",
                                                                                "branch")}
    st = today_status(org, ids)
    pend = pending_by_employee([i for i in ids if full is None or i in full]) if with_pending else {}
    out = {}
    for i in ids:
        e = emps.get(i)
        if e is None:
            continue
        direct = [c for c in kids.get(i, []) if allowed is None or c in allowed]
        out[i] = {
            "id": e.id, "employee_code": e.employee_code,
            "name": " ".join(p for p in (e.first_name, e.middle_name, e.last_name) if p),
            "designation": e.designation_ref.name if e.designation_ref_id else e.designation,
            "department": e.department_ref.name if e.department_ref_id else e.department,
            "branch": e.branch.name if e.branch_id else None,
            "profile_photo": _photo(e), "today": st.get(i),
            "reports_to_id": parent.get(i), "manager_inactive": i in inactive_mgr,
            "direct_count": len(direct), "team_count": len(subtree(kids, i, allowed)) if direct else 0,
            **({"pending_requests": pend.get(i, 0)} if with_pending and (full is None or i in full) else {}),
            "in_filter": matched is None or i in matched,                                     # batch 63d
        }
    return out


def build(org, *, root_ids, depth, allowed=None, with_pending=False, full=None, matched=None):
    """Nested nodes from root_ids down `depth` levels (children beyond it: has_more true)."""
    parent, inactive_mgr = load_map(org)
    kids = children_map(parent)
    depth = max(1, min(MAX_DEPTH, depth))
    levels, frontier, picked = [], list(root_ids), []
    for _d in range(depth):
        if not frontier:
            break
        picked.extend(frontier)
        nxt = []
        for f in frontier:
            nxt.extend(c for c in kids.get(f, []) if allowed is None or c in allowed)
        frontier = nxt
        if len(picked) > MAX_NODES:
            break
    nodes = dress(org, picked, kids, parent, inactive_mgr, with_pending, allowed, full=full, matched=matched)
    picked_set = set(nodes)

    def nest(i, d):
        n = dict(nodes[i])
        ch = [c for c in kids.get(i, []) if (allowed is None or c in allowed) and c in picked_set]
        n["children"] = [nest(c, d + 1) for c in sorted(ch, key=lambda c: nodes[c]["name"].lower())] \
            if d < depth else []
        n["has_more"] = n["direct_count"] > len(n["children"])
        return n

    return [nest(r, 1) for r in root_ids if r in nodes], parent, kids, inactive_mgr


def whole(org, depth=2, with_pending=True):
    parent, inactive_mgr = load_map(org)
    kids = children_map(parent)
    loops = find_loops(parent)
    in_loop = {i for lp in loops for i in lp}
    tops = [i for i, m in parent.items() if m is None and i not in in_loop]
    roots = [i for i in tops if kids.get(i)]
    alone = [i for i in tops if not kids.get(i)]
    owner_emp = None
    if org.owner_id:
        owner_emp = Employee.objects.filter(organization=org, user_id=org.owner_id, is_active=True) \
            .values_list("id", flat=True).first()
    roots.sort(key=lambda i: (i != owner_emp, -len(subtree(kids, i))))
    tree, *_ = build(org, root_ids=roots, depth=depth, with_pending=with_pending)
    extra = dress(org, alone + list(in_loop), kids, parent, inactive_mgr, with_pending)
    return {
        "roots": tree,
        "unassigned": sorted((extra[i] for i in alone if i in extra), key=lambda n: n["name"].lower()),
        "loops": [[extra[i] for i in lp if i in extra] for lp in loops],
        "total": len(parent),
    }


# =========================================================
# Batch 63d: what each person may see, filters
# =========================================================
EMPLOYEE_VIEWS = ("COMPANY", "BRANCH", "DEPARTMENT", "LINE_AND_PEERS", "MY_LINE")


def employee_view(org):
    try:
        from app.approvals.models import ReportingManagerSettings
        st = ReportingManagerSettings.objects.filter(organization=org).only("org_chart_employee_view").first()
    except Exception:                                          # noqa: BLE001
        st = None
    v = getattr(st, "org_chart_employee_view", "COMPANY") if st else "COMPANY"
    return v if v in EMPLOYEE_VIEWS else "COMPANY"


def visible_ids(org, me, view, parent, kids, team_ids=()):
    """Set of employee ids a non-admin may see (None = everyone).
    Always: own line up, self, own team below (all levels), plus team ids from role / reporting manager."""
    if me is None:
        return set(team_ids)
    base = set(chain_up(parent, me)) | {me} | set(subtree(kids, me)) | set(team_ids)
    if view == "COMPANY":
        return None
    if view in ("BRANCH", "DEPARTMENT"):
        field = "branch_id" if view == "BRANCH" else "department_ref_id"
        mine = Employee.objects.filter(pk=me).values_list(field, flat=True).first()
        if mine:
            base |= set(Employee.objects.filter(organization=org, is_active=True, **{field: mine})
                        .values_list("id", flat=True))
    elif view == "LINE_AND_PEERS":
        mgr = parent.get(me)
        if mgr is not None:
            base |= set(kids.get(mgr, []))
    return {i for i in base if i in parent}


def filtered(org, allowed, *, branch_id=None, department_id=None, search=None):
    """(matched ids, ids to show = matched + their managers inside allowed) or (None, None) without filters."""
    if not (branch_id or department_id or search):
        return None, None
    from django.db.models import Q
    qs = Employee.objects.filter(organization=org, is_active=True)
    if branch_id:
        qs = qs.filter(branch_id=branch_id)
    if department_id:
        qs = qs.filter(department_ref_id=department_id)
    if search:
        t = str(search).strip()[:60]
        qs = qs.filter(Q(first_name__icontains=t) | Q(last_name__icontains=t) | Q(employee_code__icontains=t)
                       | Q(designation__icontains=t) | Q(designation_ref__name__icontains=t))
    matched = set(qs.values_list("id", flat=True))
    if allowed is not None:
        matched &= allowed
    parent, _x = load_map(org)
    show = set(matched)
    for i in matched:
        for up in chain_up(parent, i):
            if allowed is not None and up not in allowed:
                break
            show.add(up)
    return matched, show


def forest_roots(parent, kids, ids, me=None, loops=()):
    """Top people of a sub-forest (manager not in ids), largest teams first, my own top first."""
    in_loop = {i for lp in loops for i in lp}
    roots = [i for i in ids if (parent.get(i) is None or parent.get(i) not in ids) and i not in in_loop]
    my_top = None
    if me is not None and me in ids:
        my_top = me
        for up in chain_up(parent, me):
            if up in ids:
                my_top = up
    roots.sort(key=lambda i: (i != my_top, -len([c for c in subtree(kids, i) if c in ids]), i))
    return roots
