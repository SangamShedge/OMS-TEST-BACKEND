from celery import shared_task


@shared_task(name="app.expenses.tasks.recurring_expenses_daily_task")
def recurring_expenses_daily_task():
    """Batch 62, daily ~06:40: create due recurring-expense entries, auto-debit, overdue reminders."""
    from .recurring import run_daily
    return run_daily()
