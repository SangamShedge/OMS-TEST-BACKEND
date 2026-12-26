"""Batch 64: project payment plan (advance + all installments at once), "receive payment" with any amount
(applied oldest first), nightly Overdue and automatic client payment reminders."""
import secrets
from datetime import date, timedelta
from decimal import Decimal, ROUND_DOWN

from dateutil.relativedelta import relativedelta
from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from .models import (PaymentReminderLog, PaymentReminderSettings, ProjectPayment, ProjectPaymentTransaction)
from .utils import recalculate_project_payment

ZERO = Decimal("0")
CENT = Decimal("0.01")
FREQUENCIES = ("MONTHLY", "QUARTERLY", "WEEKLY", "DAYS")
ROUND_TO = {"0.01": Decimal("0.01"), "1": Decimal("1"), "10": Decimal("10"), "100": Decimal("100")}


def D2(v):
    return Decimal(str(v or 0)).quantize(CENT)


class PlanError(Exception):
    def __init__(self, message, errors=None):
        super().__init__(message)
        self.message, self.errors = message, errors or {}


def money(v, field):
    try:
        d = Decimal(str(v)).quantize(CENT)
    except Exception:
        raise PlanError(f"{field} must be a number.", {field: ["Enter a number."]})
    if d < ZERO:
        raise PlanError(f"{field} cannot be negative.", {field: ["Cannot be negative."]})
    return d


def day(v, field, required=True):
    if v in (None, ""):
        if required:
            raise PlanError(f"{field} is required.", {field: ["Required."]})
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        raise PlanError(f"{field} must be a date (YYYY-MM-DD).", {field: ["Use YYYY-MM-DD."]})


def title_of(p):
    if p.title:
        return p.title
    return "Advance" if p.payment_type == "ADVANCE" else f"Installment {p.installment_number}"


def row(p):
    return {"id": p.id, "payment_type": p.payment_type, "installment_number": p.installment_number,
            "title": title_of(p), "amount": str(D2(p.amount)), "paid_amount": str(D2(p.paid_amount)),
            "outstanding_amount": str(D2(p.outstanding_amount)),
            "due_date": str(p.due_date) if p.due_date else None, "status": p.status}


def open_rows(project, lock=False):
    qs = ProjectPayment.objects.filter(project=project, is_active=True).exclude(status="CANCELLED")
    return qs.select_for_update() if lock else qs


def _has_money(p):
    return (p.paid_amount or ZERO) > ZERO or ProjectPaymentTransaction.objects.filter(
        payment=p, status__in=("SUCCESS", "PENDING")).exists()


def _dates(first, count, frequency, interval_days):
    out = []
    for i in range(count):
        if frequency == "MONTHLY":
            out.append(first + relativedelta(months=i))
        elif frequency == "QUARTERLY":
            out.append(first + relativedelta(months=3 * i))
        elif frequency == "WEEKLY":
            out.append(first + timedelta(weeks=i))
        else:
            out.append(first + timedelta(days=interval_days * i))
    return out


# ---------------------------------------------------------------- plan
def build_plan(project, data):
    """What the plan would do: rows kept (money received), rows cancelled (nothing received), new rows.
    New rows + kept rows add up to the project's total cost exactly; rounding goes on the last installment."""
    total = (project.total_cost or ZERO).quantize(CENT)
    if total <= ZERO:
        raise PlanError("Set the project's total cost first.", {"total_cost": ["Must be more than 0."]})

    existing = list(open_rows(project).order_by("payment_type", "installment_number", "due_date", "id"))
    kept = [p for p in existing if _has_money(p)]
    cancel = [p for p in existing if p not in kept]
    kept_total = sum((p.amount for p in kept), ZERO).quantize(CENT)
    remaining = total - kept_total
    if remaining <= ZERO:
        raise PlanError("Payments already received cover the whole project cost. Nothing left to plan.")

    new = []
    advance = money(data.get("advance_amount") or 0, "advance_amount")
    if advance > ZERO:
        if any(p.payment_type == "ADVANCE" for p in kept):
            raise PlanError("This project already has an advance with money received. Leave advance_amount empty.",
                            {"advance_amount": ["Advance already received."]})
        if advance > remaining:
            raise PlanError(f"Advance can't be more than {remaining}.", {"advance_amount": [f"Max {remaining}."]})
        new.append({"payment_type": "ADVANCE", "installment_number": None, "title": "Advance", "amount": advance,
                    "due_date": day(data.get("advance_due_date"), "advance_due_date", required=False)})
    left = remaining - advance

    start_no = max([p.installment_number or 0 for p in kept if p.payment_type == "INSTALLMENT"] or [0]) + 1
    prefix = (str(data.get("title_prefix") or "").strip() or "Installment")[:150]
    rows_in = data.get("rows")
    if rows_in:
        if not isinstance(rows_in, list):
            raise PlanError("rows must be a list.", {"rows": ["Send a list of {amount, due_date, title?}."]})
        got = ZERO
        for i, r in enumerate(rows_in):
            if not isinstance(r, dict):
                raise PlanError("Each row needs amount and due_date.", {"rows": [f"Row {i + 1} is not valid."]})
            amt = money(r.get("amount"), f"rows[{i + 1}].amount")
            if amt <= ZERO:
                raise PlanError(f"Row {i + 1}: amount must be more than 0.", {"rows": [f"Row {i + 1}: amount."]})
            got += amt
            new.append({"payment_type": "INSTALLMENT", "installment_number": start_no + i,
                        "title": (str(r.get("title") or "").strip() or f"{prefix} {start_no + i}")[:200],
                        "amount": amt, "due_date": day(r.get("due_date"), f"rows[{i + 1}].due_date")})
        if got != left:
            raise PlanError(f"Installments add up to {got} but {left} is left to plan (total cost {total}"
                            f"{', advance ' + str(advance) if advance else ''}"
                            f"{', already received rows ' + str(kept_total) if kept_total else ''}).",
                            {"rows": [f"Must add up to {left}."]})
    else:
        try:
            count = int(data.get("installment_count") or 0)
        except (TypeError, ValueError):
            raise PlanError("installment_count must be a whole number.", {"installment_count": ["Whole number."]})
        if count < 0 or count > 120:
            raise PlanError("installment_count must be between 0 and 120.", {"installment_count": ["0 to 120."]})
        if left > ZERO and count == 0:
            raise PlanError(f"{left} is still left after the advance. Add installments.",
                            {"installment_count": ["At least 1."]})
        if count:
            frequency = str(data.get("frequency") or "MONTHLY").upper()
            if frequency not in FREQUENCIES:
                raise PlanError("frequency must be MONTHLY, QUARTERLY, WEEKLY or DAYS.",
                                {"frequency": [", ".join(FREQUENCIES)]})
            interval = 0
            if frequency == "DAYS":
                try:
                    interval = int(data.get("interval_days") or 0)
                except (TypeError, ValueError):
                    interval = 0
                if interval < 1:
                    raise PlanError("interval_days is required for DAYS.", {"interval_days": ["At least 1."]})
            first = day(data.get("first_due_date"), "first_due_date")
            step = ROUND_TO.get(str(data.get("round_to") or "1"), Decimal("1"))
            each = (((left / count) / step).to_integral_value(rounding=ROUND_DOWN) * step).quantize(CENT)
            last = (left - each * (count - 1)).quantize(CENT)
            if each <= ZERO or last <= ZERO:
                raise PlanError("The amount is too small for that many installments.",
                                {"installment_count": ["Use fewer installments."]})
            for i, d in enumerate(_dates(first, count, frequency, interval)):
                new.append({"payment_type": "INSTALLMENT", "installment_number": start_no + i,
                            "title": f"{prefix} {start_no + i}", "amount": last if i == count - 1 else each,
                            "due_date": d})

    planned = kept_total + sum((r["amount"] for r in new), ZERO)
    return {
        "total_cost": str(total), "kept_total": str(kept_total), "planned_total": str(planned),
        "kept": [row(p) for p in kept], "cancel": [row(p) for p in cancel],
        "new": [{**r, "amount": str(r["amount"]), "due_date": str(r["due_date"]) if r["due_date"] else None}
                for r in new],
        "_new": new, "_cancel": cancel,
    }


def apply_plan(project, plan, user):
    org = project.organization
    with transaction.atomic():
        for p in plan["_cancel"]:
            p.is_active, p.status, p.updated_by = False, "CANCELLED", user
            p.save(update_fields=["is_active", "status", "updated_by", "updated_at"])
        made = []
        for r in plan["_new"]:
            p = ProjectPayment.objects.create(
                project=project, organization=org, payment_type=r["payment_type"],
                installment_number=r["installment_number"], title=r["title"], amount=r["amount"],
                paid_amount=ZERO, outstanding_amount=r["amount"], due_date=r["due_date"],
                status="PENDING", created_by=user, updated_by=user)
            made.append(recalculate_project_payment(p))   # due date already past -> OVERDUE
    return made


def public_plan(plan):
    return {k: v for k, v in plan.items() if not k.startswith("_")}


# ---------------------------------------------------------------- receive payment
def allocation(project, amount, lock=False):
    """[(payment, part)] oldest first: advance, then by due date. Refuses more than the project's outstanding."""
    rows = []
    for p in open_rows(project, lock=lock).order_by("payment_type", "due_date", "installment_number", "id"):
        got = (ProjectPaymentTransaction.objects.filter(payment=p, status="SUCCESS")
               .aggregate(t=Sum("amount"))["t"] or ZERO)
        out = p.amount - got
        if out > ZERO:
            rows.append((p, out))
    # ADVANCE sorts before INSTALLMENT alphabetically; no due date goes last within each type
    rows.sort(key=lambda x: (x[0].payment_type != "ADVANCE", x[0].due_date is None, x[0].due_date or date.max,
                             x[0].installment_number or 0, x[0].id))
    total_out = sum((o for _, o in rows), ZERO)
    if not rows:
        raise PlanError("Nothing is due on this project. Set up the payment plan first, or everything is paid.")
    if amount > total_out:
        raise PlanError(f"Amount is more than this project's outstanding {total_out}.",
                        {"amount": [f"Max {total_out}."]})
    parts, left = [], amount
    for p, out in rows:
        if left <= ZERO:
            break
        part = min(out, left)
        parts.append((p, part, out))
        left -= part
    return parts, total_out


def project_outstanding(project):
    return D2(sum((p.outstanding_amount or ZERO for p in open_rows(project)), ZERO))


def new_receipt():
    return "RCPT-" + timezone.localtime().strftime("%y%m%d") + "-" + secrets.token_hex(3).upper()


# ---------------------------------------------------------------- nightly
def reminder_settings(org):
    return PaymentReminderSettings.objects.get_or_create(organization=org)[0]


def mark_overdue(today=None, org=None):
    """Rows past their due date with money still due -> OVERDUE (recalculate decides). Returns how many changed."""
    today = today or timezone.localdate()
    qs = ProjectPayment.objects.filter(is_active=True, due_date__lt=today, status__in=("PENDING", "PARTIALLY_PAID"))
    if org is not None:
        qs = qs.filter(organization=org)
    n = 0
    for p in qs.iterator():
        recalculate_project_payment(p)
        n += p.status == "OVERDUE"
    return n


def triggers_for(p, st, today):
    if not p.due_date or (p.outstanding_amount or ZERO) <= ZERO:
        return None
    diff = (p.due_date - today).days
    if st.days_before and diff == st.days_before:
        return "BEFORE_DUE"
    if diff == 0 and st.on_due_date:
        return "DUE_TODAY"
    if diff < 0 and st.overdue_every_days and (-diff) % st.overdue_every_days == 0:
        return "OVERDUE"
    return None


def run_reminders(org, today=None, send=None):
    """Automatic reminders for one company. One email per project per day, listing all its payments.
    Skips: switched off, project switched off, the Self client, clients without email."""
    from app.projects.models import Project
    from .services import send_project_payment_reminder_emails

    today = today or timezone.localdate()
    send = send or send_project_payment_reminder_emails
    st = reminder_settings(org)
    out = {"sent": 0, "failed": 0, "skipped": 0}
    if not st.auto_reminders:
        return out
    projects = (Project.objects.filter(organization=org, is_active=True, payment_reminders=True)
                .exclude(client__is_self=True).select_related("client", "organization"))
    for project in projects:
        hits = [(p, t) for p in open_rows(project) for t in [triggers_for(p, st, today)] if t]
        if not hits:
            continue
        if PaymentReminderLog.objects.filter(project=project, run_date=today, status="SENT").exclude(
                trigger="MANUAL").exists():
            continue
        email = (project.client.email or "").strip() if project.client_id else ""
        if not email:
            status, reason = "SKIPPED", "Client has no email address."
        else:
            try:
                res = send([project], include_transaction_history=st.include_transaction_history)
                if res.get("total_emails_sent"):
                    status, reason = "SENT", ""
                else:
                    status = "FAILED"
                    reason = "; ".join(str(f.get("reason") or "") for f in res.get("failed_clients", [])) or "Not sent."
            except Exception as exc:          # one bad project never stops the others
                status, reason = "FAILED", str(exc)[:500]
        for p, t in hits:
            PaymentReminderLog.objects.create(organization=org, project=project, payment=p, trigger=t,
                                              run_date=today, email=email, status=status, reason=reason)
        out[status.lower()] += 1
    return out


def log_manual(projects, result, user=None):
    """Log the reminders sent by hand (payment-reminder/)."""
    today = timezone.localdate()
    ok = {c.get("client_id") for c in result.get("successful_clients", [])}
    for project in projects:
        sent = project.client_id in ok
        reason = ""
        if not sent:
            reason = next((str(f.get("reason") or "") for f in result.get("failed_clients", [])
                           if f.get("client_id") == project.client_id), "")
        PaymentReminderLog.objects.create(
            organization=project.organization, project=project, trigger="MANUAL", run_date=today,
            email=(project.client.email or "") if project.client_id else "",
            status="SENT" if sent else "FAILED", reason=reason)
