"""
Payroll variance report (batch 49): this run against an earlier one (default: the latest generated /
finalised run that ended before this one starts).

Per employee: gross, deductions, net (both runs), change in net (amount and %), status
  NEW        in this run only            LEFT     in the earlier run only
  CHANGED    net moved by threshold % or more (or from / to zero)
  MINOR      moved, below the threshold   SAME     no change
and plain reasons: salary revised, unpaid / absent days, paid days, and the components that moved.
Per component: totals of both runs. Summary: employees, gross, deductions, net, employer cost.
"""
from decimal import ROUND_HALF_UP, Decimal

from ..models import PayrollRecord, PayrollRun

ZERO = Decimal("0")
HUNDRED = Decimal("100")


def q2(v):
    return Decimal(v or 0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def num(v):
    return float(q2(v))


def _name(e):
    return " ".join(p for p in (e.first_name, getattr(e, "middle_name", None), e.last_name) if p)


def _dept(e):
    ref = getattr(e, "department_ref", None)
    return ref.name if ref else (getattr(e, "department", None) or None)


def _records(run):
    return {r.employee_id: r for r in PayrollRecord.objects.filter(payroll_run=run, generation_status="GENERATED")
            .select_related("employee", "employee__department_ref").prefetch_related("line_items")}


def _employer(r):
    return r.pf_employer + r.eps + r.edli + r.esi_employer + r.lwf_employer


def _unpaid(r):
    return (r.absent_days or ZERO) + (r.unpaid_leave_days or ZERO)


def _lines(r):
    out = {}
    for li in r.line_items.all():
        k = (li.component_code, li.component_type)
        cur = out.get(k)
        out[k] = (li.component_name, (cur[1] if cur else ZERO) + li.amount)
    return out


def _pct(new, old):
    if not old:
        return None
    return num((new - old) * HUNDRED / old)


def previous_run(run):
    return (PayrollRun.objects.filter(organization=run.organization, status__in=("GENERATED", "FINALIZED"),
                                      period_end__lt=run.period_start)
            .order_by("-period_end", "-id").first())


def _fmt(v):
    return f"{q2(v):,.2f}"


def build(run, base_run, threshold=Decimal("10"), only_changes=False):
    cur, prev = _records(run), _records(base_run) if base_run else {}
    rows, comp = [], {}
    counts = {"NEW": 0, "LEFT": 0, "CHANGED": 0, "MINOR": 0, "SAME": 0}
    for eid in set(cur) | set(prev):
        c, p = cur.get(eid), prev.get(eid)
        e = (c or p).employee
        cl, pl = (_lines(c) if c else {}), (_lines(p) if p else {})
        for k in set(cl) | set(pl):
            name = (cl.get(k) or pl.get(k))[0]
            row = comp.setdefault(k, {"component_code": k[0], "component_name": name, "component_type": k[1],
                                      "previous": ZERO, "current": ZERO})
            row["current"] += cl.get(k, (None, ZERO))[1]
            row["previous"] += pl.get(k, (None, ZERO))[1]
        net_c, net_p = (c.net if c else ZERO), (p.net if p else ZERO)
        diff = net_c - net_p
        pct = _pct(net_c, net_p)
        reasons = []
        if c is None:
            status = "LEFT"
            reasons.append("Not in this run (left / not processed)")
        elif p is None:
            status = "NEW"
            reasons.append("Not in the earlier run (new joiner / first salary)")
        else:
            if diff == 0:
                status = "SAME"
            elif net_p == 0 or net_c == 0 or abs(diff) * HUNDRED >= abs(net_p) * threshold:
                status = "CHANGED"
            else:
                status = "MINOR"
            if c.monthly_salary != p.monthly_salary:
                reasons.append(f"Salary revised {_fmt(p.monthly_salary)} -> {_fmt(c.monthly_salary)}")
            if _unpaid(c) != _unpaid(p):
                reasons.append(f"Unpaid / absent days {q2(_unpaid(p))} -> {q2(_unpaid(c))}")
            moved = []
            for k in set(cl) | set(pl):
                a, b = pl.get(k, (None, ZERO))[1], cl.get(k, (None, ZERO))[1]
                if a != b and k[0] != "GROSS":
                    moved.append((abs(b - a), k, a, b))
            for _d, k, a, b in sorted(moved, key=lambda x: -x[0])[:5]:
                name = (cl.get(k) or pl.get(k))[0]
                if a == 0:
                    reasons.append(f"{name} added {_fmt(b)}")
                elif b == 0:
                    reasons.append(f"{name} removed (was {_fmt(a)})")
                else:
                    reasons.append(f"{name} {_fmt(a)} -> {_fmt(b)}")
        counts[status] += 1
        if only_changes and status in ("SAME", "MINOR"):
            continue
        rows.append({
            "employee_id": e.id, "employee_code": e.employee_code, "name": _name(e), "department": _dept(e),
            "status": status,
            "previous_gross": num(p.gross_earnings) if p else None, "current_gross": num(c.gross_earnings) if c else None,
            "previous_deductions": num(p.total_deductions) if p else None,
            "current_deductions": num(c.total_deductions) if c else None,
            "previous_net": num(net_p) if p else None, "current_net": num(net_c) if c else None,
            "net_change": num(diff), "net_change_percent": pct,
            "previous_unpaid_days": num(_unpaid(p)) if p else None,
            "current_unpaid_days": num(_unpaid(c)) if c else None,
            "reasons": reasons, "reasons_text": "; ".join(reasons),
        })
    order = {"CHANGED": 0, "NEW": 1, "LEFT": 2, "MINOR": 3, "SAME": 4}
    from common.numbering import code_sort_key
    rows.sort(key=lambda r: (order[r["status"]], -abs(r["net_change"]), code_sort_key(r["employee_code"])))

    def totals(recs):
        vals = list(recs.values())
        return {"employees": len(vals), "gross": num(sum((r.gross_earnings for r in vals), ZERO)),
                "deductions": num(sum((r.total_deductions for r in vals), ZERO)),
                "net": num(sum((r.net for r in vals), ZERO)),
                "employer_cost": num(sum((r.gross_earnings + _employer(r) for r in vals), ZERO))}

    a, b = totals(prev), totals(cur)
    summary = {"previous": a, "current": b,
               "change": {k: (b[k] - a[k]) if k == "employees" else round(b[k] - a[k], 2) for k in a},
               "change_percent": {k: (round((b[k] - a[k]) * 100 / a[k], 2) if a[k] else None) for k in a},
               "counts": counts}
    components = sorted(({**v, "previous": num(v["previous"]), "current": num(v["current"]),
                          "change": num(v["current"] - v["previous"]),
                          "change_percent": _pct(v["current"], v["previous"])}
                         for v in comp.values()), key=lambda r: (r["component_type"], -abs(r["change"])))

    def run_info(r):
        return {"id": r.id, "period_start": r.period_start, "period_end": r.period_end, "status": r.status} \
            if r else None

    columns = [
        {"key": "employee_code", "label": "Code", "type": "text"}, {"key": "name", "label": "Employee", "type": "text"},
        {"key": "department", "label": "Department", "type": "text"}, {"key": "status", "label": "Change", "type": "text"},
        {"key": "previous_gross", "label": "Gross (earlier)", "type": "money"},
        {"key": "current_gross", "label": "Gross (this run)", "type": "money"},
        {"key": "previous_net", "label": "Net (earlier)", "type": "money"},
        {"key": "current_net", "label": "Net (this run)", "type": "money"},
        {"key": "net_change", "label": "Net change", "type": "money"},
        {"key": "net_change_percent", "label": "Change %", "type": "number"},
        {"key": "reasons_text", "label": "Why", "type": "text"},
    ]
    return {
        "report": "payroll_variance", "title": "Payroll variance",
        "filters": {"period_start": str(run.period_start), "period_end": str(run.period_end),
                    "compared_with": f"{base_run.period_start} to {base_run.period_end}" if base_run else "none",
                    "threshold_percent": str(threshold)},
        "run": run_info(run), "compared_run": run_info(base_run), "threshold_percent": float(threshold),
        "summary": summary, "components": components, "columns": columns, "rows": rows,
        "totals": {"previous_net": a["net"], "current_net": b["net"], "net_change": round(b["net"] - a["net"], 2),
                   "previous_gross": a["gross"], "current_gross": b["gross"]},
        "warnings": ([] if base_run else ["No earlier generated / finalised run to compare with."]),
    }
