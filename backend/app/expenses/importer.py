"""Batch 66: company expense import (data_import kind EXPENSES, perm expense.manage).

Template -> preview (every row checked, nothing saved) -> confirm (background, row by row) -> results; undo removes
the expenses of one import that nobody changed afterwards. Max 1000 rows. Reimbursements and recurring expenses are
not imported (they need receipts / approvals, or are few and set up by hand).
"""
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Expense

MAX_ROWS = 1000

# key, label, required, help, example
COLUMNS = [
    ("expense_date", "Expense date", True, "DD-MM-YYYY or YYYY-MM-DD", "05-12-2026"),
    ("title", "Title", True, "Short name of the bill", "Office internet December"),
    ("category", "Category", True, "From the Lists sheet", "Utilities"),
    ("amount", "Amount", True, "More than 0, no currency sign", "2360"),
    ("description", "Description", False, "", ""),
    ("due_date", "Due date", False, "Not before the expense date", ""),
    ("vendor", "Vendor", False, "Vendor name or code (Lists sheet)", ""),
    ("project", "Project", False, "Project name or code (Lists sheet)", ""),
    ("payment_status", "Payment status", False, "Paid / Unpaid (default Unpaid)", "Paid"),
    ("payment_date", "Payment date", False, "Needed when Paid", "06-12-2026"),
    ("payment_method", "Payment method", False, "Needed when Paid (Lists sheet)", "UPI"),
    ("reference_number", "Reference number", False, "UTR / cheque no. (only when Paid)", "UTR123456"),
    ("notes", "Notes", False, "", ""),
]


def _choice(value, choices):
    """'Bank Transfer' / 'bank_transfer' / 'BANK TRANSFER' -> 'bank_transfer'."""
    v = str(value or "").strip().lower().replace("-", " ").replace("_", " ")
    for code, label in choices:
        if v in (code.replace("_", " "), label.lower()):
            return code
    return None


def lists(organization):
    from app.projects.models import Project
    from app.vendors.models import Vendor
    return {
        "Category": [label for _c, label in Expense.EXPENSE_TYPE_CHOICES],
        "Payment status": ["Paid", "Unpaid"],
        "Payment method": [label for _c, label in Expense.PAYMENT_METHOD_CHOICES],
        "Vendor": list(Vendor.objects.filter(organization=organization, is_active=True)
                       .order_by("vendor_name").values_list("vendor_name", flat=True)[:500]),
        "Project": list(Project.objects.filter(organization=organization, is_active=True)
                        .order_by("project_name").values_list("project_name", flat=True)[:500]),
    }


def check(ctx, index, rows):
    from app.data_import.services import _date, _dec, _text
    from app.projects.models import Project
    from app.vendors.models import Vendor
    org = ctx.org
    vendors = {}
    for v in Vendor.objects.filter(organization=org, is_active=True).values("id", "vendor_name", "vendor_code"):
        vendors[v["vendor_name"].strip().lower()] = v["id"]
        if v["vendor_code"]:
            vendors[v["vendor_code"].strip().lower()] = v["id"]
    projects = {}
    for p in Project.objects.filter(organization=org, is_active=True).values("id", "project_name", "project_code"):
        projects[p["project_name"].strip().lower()] = p["id"]
        if p["project_code"]:
            projects[p["project_code"].strip().lower()] = p["id"]
    out, seen = [], {}
    for n, raw in enumerate(rows, start=2):
        get = lambda k: raw[index[k]] if k in index and index[k] < len(raw) else None     # noqa: E731
        errs, data = {}, {}

        def need_date(key, required):
            try:
                d = _date(get(key))
                if d is None and required:
                    raise ValueError("Required.")
                return d
            except ValueError as exc:
                errs[key] = [str(exc) if str(exc) == "Required." else "Use DD-MM-YYYY or YYYY-MM-DD."]
                return None

        d = need_date("expense_date", True)
        if d and d > timezone.localdate() + timedelta(days=366):
            errs["expense_date"] = ["More than a year ahead."]
        title = _text(get("title"))
        if not title:
            errs["title"] = ["Required."]
        elif len(title) > 255:
            errs["title"] = ["At most 255 characters."]
        cat = _choice(get("category"), Expense.EXPENSE_TYPE_CHOICES)
        if not cat:
            errs["category"] = [f"'{_text(get('category'))}' is not a category (see Lists)." if _text(get("category"))
                                else "Required."]
        try:
            amt = _dec(str(get("amount") or "").replace(",", "").replace("₹", "").strip() or None)
            if amt is None:
                raise ValueError("Required.")
            if amt <= 0:
                raise ValueError("Must be more than 0.")
            if amt >= Decimal("10000000000000"):
                raise ValueError("Too large.")
        except ValueError as exc:
            amt = None
            errs["amount"] = [str(exc) if str(exc) in ("Required.", "Must be more than 0.", "Too large.")
                              else "A number, e.g. 2360 or 2360.50."]
        due = need_date("due_date", False)
        if d and due and due < d:
            errs["due_date"] = ["Before the expense date."]
        vid = pid = None
        if _text(get("vendor")):
            vid = vendors.get(_text(get("vendor")).lower())
            if not vid:
                errs["vendor"] = [f"'{_text(get('vendor'))}' not found (active vendors in Lists)."]
        if _text(get("project")):
            pid = projects.get(_text(get("project")).lower())
            if not pid:
                errs["project"] = [f"'{_text(get('project'))}' not found (active projects in Lists)."]
        status = "unpaid"
        if _text(get("payment_status")):
            status = _choice(get("payment_status"), Expense.PAYMENT_STATUS_CHOICES)
            if not status:
                errs["payment_status"] = ["Paid or Unpaid."]
                status = "unpaid"
        pdate = need_date("payment_date", False)
        method = _choice(get("payment_method"), Expense.PAYMENT_METHOD_CHOICES) if _text(get("payment_method")) else None
        if _text(get("payment_method")) and not method:
            errs["payment_method"] = [f"'{_text(get('payment_method'))}' is not a payment method (see Lists)."]
        ref = _text(get("reference_number"))[:100]
        if status == "paid":
            if not pdate and "payment_date" not in errs:
                errs["payment_date"] = ["Needed when Paid."]
            if not method and "payment_method" not in errs:
                errs["payment_method"] = ["Needed when Paid."]
        else:
            for key, val in (("payment_date", pdate), ("payment_method", method), ("reference_number", ref)):
                if val:
                    errs[key] = ["Only when Paid."]
        # duplicates: same date + amount + vendor + (reference or title), in the file or already saved
        if d and amt and not errs:
            key = (d, amt, vid, (ref or title).lower())
            if key in seen:
                errs["title"] = [f"Same expense as row {seen[key]}."]
            else:
                seen[key] = n
                dup = Expense.objects.filter(organization=org, is_active=True, expense_date=d, amount=amt,
                                             vendor_id=vid)
                dup = dup.filter(reference_number__iexact=ref) if ref else dup.filter(title__iexact=title)
                hit = dup.values_list("expense_number", flat=True).first()
                if hit:
                    errs["title"] = [f"Already saved as {hit}."]
        data.update({
            "expense_date": d.isoformat() if d else None, "title": title[:255], "expense_type": cat,
            "amount": str(amt) if amt is not None else None, "description": _text(get("description"))[:5000] or None,
            "due_date": due.isoformat() if due else None, "vendor": vid, "project": pid, "payment_status": status,
            "payment_date": pdate.isoformat() if pdate else None, "payment_method": method,
            "reference_number": ref or None, "notes": _text(get("notes"))[:5000] or None,
        })
        out.append({"row": n, "data": data, "refs": {}, "errors": errs,
                    "label": f"{title[:60]} · {amt if amt is not None else ''}"})
    return out


def run_item(job, item, user):
    from common.code_generators import generate_expense_code
    from .serializers import ExpenseCreateSerializer
    s = ExpenseCreateSerializer(data={k: v for k, v in item["data"].items() if v is not None})
    if not s.is_valid():
        raise ValueError("; ".join(f"{k}: {' '.join(str(x) for x in (v if isinstance(v, list) else [v]))}"
                                   for k, v in s.errors.items()))
    for key in ("vendor", "project"):
        obj = s.validated_data.get(key)
        if obj is not None and obj.organization_id != job.organization_id:
            raise ValueError(f"{key} belongs to another company.")
    e = s.save(organization=job.organization, created_by=user, updated_by=user,
               expense_number=generate_expense_code(job.organization))
    return {"expense_id": e.id, "expense_number": e.expense_number}


def undo(job, user):
    """Remove this import's expenses that nobody changed (no edit, no documents) afterwards."""
    from app.data_import.services import ImportError_
    if job.kind != "EXPENSES" or job.status != "DONE":
        raise ImportError_("Only a finished expense import can be undone.")
    ids = [r["ref"]["expense_id"] for r in job.results or [] if r.get("status") == "DONE" and r.get("ref")]
    out = {"undone": 0, "skipped": []}
    cutoff = (job.finished_at or timezone.now()) + timedelta(seconds=5)
    with transaction.atomic():
        for e in Expense.objects.filter(id__in=ids, organization=job.organization).select_for_update():
            if e.updated_at > cutoff:
                out["skipped"].append({"expense_number": e.expense_number, "reason": "Changed after the import."})
            elif e.documents.exists():
                out["skipped"].append({"expense_number": e.expense_number, "reason": "Has documents attached."})
            else:
                e.delete()
                out["undone"] += 1
        job.status = "UNDONE"
        job.options = {**(job.options or {}), "undo": {**out, "by": user.id if user else None,
                                                       "at": timezone.now().isoformat()}}
        job.save(update_fields=["status", "options"])
    return out
