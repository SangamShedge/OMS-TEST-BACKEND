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


def dress(org, ids, kids, parent, inactive_mgr, with_pending=False, allowed=None):
    ids = list(ids)
    emps = {e.id: e for e in Employee.objects.filter(id__in=ids).select_related("designation_ref", "department_ref",
                                                                                "branch")}
    st = today_status(org, ids)
    pend = pending_by_employee(ids) if with_pending else {}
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
            **({"pending_requests": pend.get(i, 0)} if with_pending else {}),
        }
    return out


def build(org, *, root_ids, depth, allowed=None, with_pending=False):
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
    nodes = dress(org, picked, kids, parent, inactive_mgr, with_pending, allowed)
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
