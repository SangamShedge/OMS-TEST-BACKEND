"""
Fix 49b checks: income tax slab loading (tax/engine.get_slabs) — only the latest slab set in force is used
(an older year's set left without an end date is ignored), identical rows count once, overlapping bands are
refused. Uses tax year 2030 so real slabs are not involved. Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch49b.py').read())"
"""
import sys
import traceback
from datetime import date
from decimal import Decimal

from django.db import transaction

D = Decimal
RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def run():
    from app.payroll.models import StatutorySlab
    from app.tax.engine import TaxError, get_slabs, slab_tax

    def slab(lo, hi, rate, start, end=None):
        return StatutorySlab.objects.create(slab_type="TDS_NEW_REGIME", income_from=D(lo),
                                            income_to=D(hi) if hi is not None else None, rate_percentage=D(rate),
                                            frequency="ANNUAL", effective_from=start, effective_to=end, notes="b49b")

    y29, y30 = date(2029, 4, 1), date(2030, 4, 1)
    for lo, hi, r in ((0, 300000, 0), (300000, 700000, 5), (700000, None, 10)):
        slab(lo, hi, r, y29)                                   # older set, never ended
    for lo, hi, r in ((0, 400000, 0), (400000, 800000, 5), (800000, None, 20)):
        slab(lo, hi, r, y30)
    s = get_slabs(2030, "NEW")
    check("only the latest set in force is used (older set without end date ignored)",
          [(x[0], x[1], x[2]) for x in s] == [(D(0), D(400000), D(0)), (D(400000), D(800000), D(5)),
                                             (D(800000), None, D(20))], s)
    tax, _rows = slab_tax(D(1000000), s)
    check("tax on 10 lakh = 20,000 + 40,000 = 60,000 (not doubled)", tax == D("60000.00"), tax)
    slab(400000, 800000, 5, y30)                               # exact duplicate row
    tax2, _rows = slab_tax(D(1000000), get_slabs(2030, "NEW"))
    check("identical duplicate row counted once", tax2 == D("60000.00"), tax2)
    slab(500000, 900000, 5, y30)                               # overlapping band
    try:
        get_slabs(2030, "NEW")
        check("overlapping bands refused", False, "no error")
    except TaxError as exc:
        check("overlapping bands refused with a clear message", "overlap" in str(exc), str(exc))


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
print(f"\nBatch 49b: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
