"""
Run every scripts/test_batch*.py and print one line per batch (details hidden).
Each batch rolls its own changes back, as when run alone.

    python manage.py shell -c "exec(open('scripts/run_all_tests.py').read())"

Only some batches (PowerShell / cmd):
    set TEST_BATCHES=44,45,48b
    python manage.py shell -c "exec(open('scripts/run_all_tests.py').read())"
    set TEST_BATCHES=

A failed batch lists its FAIL lines under it; run that batch alone for the full output:
    python manage.py shell -c "exec(open('scripts/test_batch44.py').read())"
"""
import contextlib
import glob
import io
import logging
import os
import re
import time as _time


def _run_all_batches():
    here = "scripts"
    files = glob.glob(os.path.join(here, "test_batch*.py"))

    def key(path):
        m = re.match(r"test_batch(\d+)(.*)\.py$", os.path.basename(path))
        return (int(m.group(1)), m.group(2)) if m else (10 ** 6, path)

    files = sorted(files, key=key)
    only = [x.strip().lower() for x in os.environ.get("TEST_BATCHES", "").split(",") if x.strip()]
    if only:
        files = [f for f in files if os.path.basename(f)[len("test_batch"):-3].lower() in only]

    # keep "Bad Request: ..." / "Forbidden: ..." request logs out of the summary
    quiet = [logging.getLogger(n) for n in ("django.request", "django.server", "app", "common")]
    old_levels = [lg.level for lg in quiet]
    for lg in quiet:
        lg.setLevel(logging.CRITICAL)

    rows, total_ok, total_all, started = [], 0, 0, _time.time()
    print(f"Running {len(files)} test file(s)...\n")
    try:
        for path in files:
            name = os.path.basename(path)[:-3]
            out = io.StringIO()
            t0 = _time.time()
            crashed = None
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    code = open(path, encoding="utf-8").read()
                    exec(compile(code, path, "exec"), {"__name__": "__main__", "__file__": path})
            except SystemExit:
                pass
            except BaseException as exc:          # noqa: BLE001 - report and continue with the next batch
                crashed = f"{type(exc).__name__}: {exc}"
            secs = _time.time() - t0
            text = out.getvalue()
            fails = [l[5:].split("  -> ")[0].strip() for l in text.splitlines() if l.startswith("FAIL ")]
            m = None
            for m in re.finditer(r"(\d+)\s*/\s*(\d+)\s*(?:checks\s+)?passed", text):
                pass
            if m:
                ok, all_ = int(m.group(1)), int(m.group(2))
            else:
                ok = sum(1 for l in text.splitlines() if l.startswith("PASS "))
                all_ = ok + len(fails)
            if "Traceback" in text and not crashed and ok != all_:
                crashed = "error (see full output)"
            good = ok == all_ and not fails and not crashed and all_ > 0
            total_ok += ok
            total_all += all_
            rows.append((name, good))
            status = "OK  " if good else "FAIL"
            print(f"{status} {name:<16} {ok:>4}/{all_:<4} {secs:6.1f}s")
            for f in fails[:15]:
                print(f"       - {f}")
            if len(fails) > 15:
                print(f"       ... {len(fails) - 15} more")
            if crashed:
                print(f"       ! {crashed[:200]}")
    finally:
        for lg, lvl in zip(quiet, old_levels):
            lg.setLevel(lvl)

    bad = [n for n, g in rows if not g]
    print("\n" + "-" * 44)
    print(f"Files: {len(rows) - len(bad)}/{len(rows)} OK   Checks: {total_ok}/{total_all}   "
          f"Time: {_time.time() - started:.0f}s")
    print("ALL PASSED" if not bad else "FAILED: " + ", ".join(bad))
    import os as _os
    if bad and _os.environ.get("CI"):      # batch 58: GitHub Actions marks the run as failed
        raise SystemExit(1)


_run_all_batches()
