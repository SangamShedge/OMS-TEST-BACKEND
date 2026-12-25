"""
Batch 62: recurring expense automation.

Each template (RecurringExpense) repeats every FREQUENCY_MONTHS[frequency] months from its start date. A period's
entry (year / month = the period's first month) is due on due_day of that month (clamped to the month's last day;
blank due_day = the start date's day).

Nightly (run_daily, beat "recurring-expenses-daily"):
  - creates the entry `remind_days_before` days before it is due (unpaid; default_amount filled in, or blank =
    "amount needed" when amount_varies / no default) — only for periods due on or after the day the template was
    made (never back-fills old months), from start_date to end_date, never twice;
  - auto_debit (fixed amount only): marks it paid on the due date;
  - tells expense.manage holders + the owner: due soon / amount needed (once, when made) and overdue (the day after
    the due date, then every 7 days while unpaid).
Manual entries keep working; a manual entry for a period stops the automatic one.
"""
import calendar
import logging
from datetime import date, timedelta

from dateutil.relativedelta import relativedelta
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import RecurringExpense, RecurringExpenseEntry

logger = logging.getLogger(__name__)
MAX_PERIODS = 240


def _due_in(year, month, day):
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(max(int(day or 1), 1), last))


def periods(template, until):
    """[(year, month, due_date)] from the start date up to `until` (inclusive by due date)."""
    step = RecurringExpense.FREQUENCY_MONTHS.get(template.frequency, 1)
    first = date(template.start_date.year, template.start_date.month, 1)
    day = template.due_day or template.start_date.day
    out = []
    for i in range(MAX_PERIODS):
        p = first + relativedelta(months=step * i)
        due = _due_in(p.year, p.month, day)
        if template.end_date and p > template.end_date:
            break
        if due > until:
            break
        out.append((p.year, p.month, due))
    return out


def next_due(template, today=None):
    """The first period not yet entered, from today on: {year, month, due_date} or None."""
    today = today or timezone.localdate()
    have = set(template.entries.values_list("year", "month"))
    for y, m, due in periods(template, today + relativedelta(years=2)):
        if due >= today and (y, m) not in have:
            return {"year": y, "month": m, "due_date": due}
    return None


def _people(org):
    from app.approvals.engine import _users_with_code
    return _users_with_code(org, "expense.manage")


def _tell(org, code, title, body, entry):
    try:
        from app.communications.notification_service import notify
        users = _people(org)
        if users:
            notify(users=users, event_code=code, title=title, body=body,
                   reference_type="recurring_expense_entry", reference_id=entry.id)
    except Exception:                                          # noqa: BLE001
        logger.exception("Recurring expense notice failed")


def _label(t, y, m):
    return f"{t.title} ({calendar.month_abbr[m]} {y})"


def create_due_entries(today=None):
    today = today or timezone.localdate()
    made = []
    qs = RecurringExpense.objects.filter(is_active=True, auto_create_entries=True, organization__isnull=False,
                                         organization__is_active=True).select_related("organization")
    for t in qs:
        since = max(t.start_date, timezone.localtime(t.created_at).date() if t.created_at else t.start_date)
        have = set(t.entries.values_list("year", "month"))
        lead = timedelta(days=t.remind_days_before or 0)
        for y, m, due in periods(t, today + lead):
            if due < since or (y, m) in have:
                continue
            amount = None if (t.amount_varies or t.default_amount is None) else t.default_amount
            try:
                with transaction.atomic():
                    e = RecurringExpenseEntry.objects.create(recurring_expense=t, year=y, month=m, amount=amount,
                                                             due_date=due, auto_created=True,
                                                             due_notified_at=timezone.now())
            except IntegrityError:
                continue
            made.append(e.id)
            if amount is None:
                _tell(t.organization, "RECURRING_EXPENSE_AMOUNT_NEEDED", f"Amount needed: {_label(t, y, m)}",
                      f"Enter the bill amount; it is due on {due:%d %b %Y}.", e)
            elif not t.auto_debit:
                _tell(t.organization, "RECURRING_EXPENSE_DUE", f"Due soon: {_label(t, y, m)}",
                      f"₹{amount} is due on {due:%d %b %Y}.", e)
    return made


def auto_debit(today=None):
    today = today or timezone.localdate()
    done = 0
    qs = RecurringExpenseEntry.objects.filter(
        payment_status="unpaid", is_active=True, amount__isnull=False, due_date__lte=today,
        recurring_expense__auto_debit=True, recurring_expense__is_active=True).select_related("recurring_expense")
    for e in qs:
        method = e.recurring_expense.auto_debit_method or "bank_transfer"
        valid = dict(RecurringExpenseEntry.PAYMENT_METHOD_CHOICES)
        e.payment_status, e.payment_date = "paid", e.due_date
        e.payment_method = method if method in valid else "bank_transfer"
        e.notes = ((e.notes or "") + "\nMarked paid automatically (auto-debit).").strip()
        e.save(update_fields=["payment_status", "payment_date", "payment_method", "notes", "updated_at"])
        done += 1
    return done


def overdue(today=None):
    today = today or timezone.localdate()
    week_ago = timezone.now() - timedelta(days=7)
    told = 0
    qs = RecurringExpenseEntry.objects.filter(
        payment_status="unpaid", is_active=True, due_date__lt=today, recurring_expense__is_active=True,
        recurring_expense__organization__isnull=False).select_related("recurring_expense__organization")
    for e in qs:
        if e.overdue_notified_at and e.overdue_notified_at > week_ago:
            continue
        t = e.recurring_expense
        _tell(t.organization, "RECURRING_EXPENSE_OVERDUE", f"Overdue: {_label(t, e.year, e.month)}",
              f"Not paid since {e.due_date:%d %b %Y}" + (f" (₹{e.amount})." if e.amount is not None
                                                         else " — the amount is still missing."), e)
        e.overdue_notified_at = timezone.now()
        e.save(update_fields=["overdue_notified_at"])
        told += 1
    return told


def run_daily(today=None):
    return {"created": len(create_due_entries(today)), "auto_paid": auto_debit(today), "overdue_told": overdue(today)}
