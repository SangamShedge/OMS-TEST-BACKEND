"""
Batch 63: attendance files from any device or register (fingerprint, face, card machines, Excel registers).

Two shapes cover every export:
  PUNCH_LOG      one row per punch: person, date + time (one column or two), optional IN / OUT
  DAILY_SUMMARY  one row per person per day: person, date, in time, out time, optional status (P / A / HD)
No brand-specific code: the header row is matched against known column names (ZKTeco / eSSL, Matrix, Realtime,
BioMax, Hikvision, plain registers) and HR corrects the matching once; it is saved as an import profile.
A ZKTeco "attlog" text file (no header: id <tab> date time ...) is read as a punch log.

Person -> employee: Employee.biometric_id (device ID) and / or employee code / old staff number (match_by).
Per employee-day (preview first, nothing saved):
  ADD        no record yet -> new record (entry_source DEVICE), first punch = in, last punch = out
  MERGE      the day has app / kiosk punches or an earlier import -> by the company setting device_import_merge:
             MERGE earliest in + latest out | KEEP_APP skipped | DEVICE_WINS the file's times
  ABSENT     summary row with status A and no times, no record yet -> absent day
  skipped    FUTURE, NOT_EMPLOYED (before joining / after leaving), PAYROLL_FINALIZED, ON_LEAVE, PENDING_REQUEST
             (a correction is waiting), ALREADY_MARKED (manual register / bulk day; overwrite + reason to replace),
             APP_PUNCHES (KEEP_APP), NO_CHANGE, NO_TIMES, UNMATCHED (person not found)
One punch only on a past day -> PENDING_REVIEW (HR fixes it with a correction). Work on a weekly off / holiday is
imported and flagged. Duplicate punches (same person, same minute) count once. Every import can be undone.
"""
import csv
import io
import re
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.utils import timezone

MAX_ROWS = 60000
MAX_BYTES = 10 * 1024 * 1024
FIELDS = ("person", "name", "datetime", "date", "time", "in_time", "out_time", "direction", "status")
FIELD_LABELS = {"person": "Person ID / employee code", "name": "Name", "datetime": "Date and time",
                "date": "Date", "time": "Time", "in_time": "In time", "out_time": "Out time",
                "direction": "In / out", "status": "Status"}


def _n(h):
    return re.sub(r"[^a-z0-9]", "", str(h or "").lower())


SYNONYMS = {
    "person": ["employeecode", "empcode", "employeeno", "empno", "code", "employeeid", "empid", "userid", "user",
               "personid", "acno", "no", "badgeno", "badge", "cardno", "card", "enrollno", "enrollid", "enrollnumber",
               "id", "staffid", "staffno", "biometricid", "deviceid", "machineid", "pin", "paycode", "ecode",
               "deviceuserid", "employee"],
    "name": ["name", "employeename", "empname", "username", "personname", "firstname", "fullname"],
    "datetime": ["datetime", "punchtime", "logtime", "checktime", "timestamp", "atttime", "logdate", "logdatetime",
                 "punchdatetime", "eventtime", "recordtime", "verifytime", "attendancetime"],
    "date": ["date", "attdate", "attendancedate", "punchdate", "workdate", "day", "logdate", "shiftdate", "dt"],
    "time": ["time", "punch", "clocktime"],
    "in_time": ["in", "intime", "firstin", "checkin", "clockin", "inpunch", "entry", "entrytime", "timein",
                "punchin", "arrival", "arrivaltime", "login"],
    "out_time": ["out", "outtime", "lastout", "checkout", "clockout", "outpunch", "exit", "exittime", "timeout",
                 "punchout", "departure", "departuretime", "logout"],
    "direction": ["state", "direction", "inout", "event", "punchtype", "type", "iotype", "mode", "inoutmode",
                  "attendancestatus", "checktype", "verifystate"],
    "status": ["status", "attstatus", "attendance", "remark", "remarks", "dayStatus".lower(), "present"],
}
# Known layouts (only to say "looks like ..."; matching is the same for all)
PRESETS = [
    ("ZKTeco / eSSL attendance log", {"acno", "time"}),
    ("ZKTeco / eSSL attendance log", {"enrollno", "datetime"}),
    ("eSSL eTimeTrack daily report", {"empcode", "intime", "outtime"}),
    ("eSSL eTimeTrack daily report", {"employeecode", "intime", "outtime"}),
    ("Matrix COSEC events", {"userid", "date", "time"}),
    ("Hikvision attendance", {"personid", "time"}),
    ("Realtime / BioMax daily report", {"empcode", "in", "out"}),
    ("Register (one row per day)", {"date", "intime", "outtime"}),
]
STATUS_WORDS = {"P": "PRESENT", "PRESENT": "PRESENT", "PR": "PRESENT", "A": "ABSENT", "AB": "ABSENT",
                "ABSENT": "ABSENT", "HD": "HALF_DAY", "H/D": "HALF_DAY", "HALFDAY": "HALF_DAY", "HALF DAY": "HALF_DAY",
                "½P": "HALF_DAY", "P/2": "HALF_DAY", "L": "LEAVE", "LEAVE": "LEAVE", "CL": "LEAVE", "SL": "LEAVE",
                "PL": "LEAVE", "EL": "LEAVE", "WO": "OFF", "W/O": "OFF", "WEEKLYOFF": "OFF", "OFF": "OFF",
                "H": "OFF", "HOL": "OFF", "HOLIDAY": "OFF", "PH": "OFF"}
OUT_WORDS = {"OUT", "O", "1", "CHECKOUT", "C/OUT", "CHECK OUT", "CLOCKOUT", "EXIT", "BREAKOUT"}
SKIP_LABELS = {
    "FUTURE": "The date is in the future.", "NOT_EMPLOYED": "Before joining or after leaving.",
    "PAYROLL_FINALIZED": "Payroll of this period is finalized.", "ON_LEAVE": "On approved leave that day.",
    "PENDING_REQUEST": "An attendance correction is waiting for this day.",
    "ALREADY_MARKED": "Marked in the manual register / bulk present (send overwrite with a reason to replace).",
    "APP_PUNCHES": "The day has app punches (company setting: keep app punches).",
    "NO_CHANGE": "Same times as already saved.", "NO_TIMES": "No times and no usable status.",
    "UNMATCHED": "No employee with this device ID / code.", "LEAVE_IN_FILE": "Leave is applied in Leave, not imported.",
    "OFF_IN_FILE": "Weekly off / holiday with no times.", "BAD_ROW": "Could not read this row.",
}


class DeviceImportError(ValueError):
    def __init__(self, message, errors=None):
        super().__init__(message)
        self.message, self.errors = message, errors or {}


# ---------------------------------------------------------------- reading
def _cells(upload):
    name = (getattr(upload, "name", "") or "").lower()
    if (getattr(upload, "size", 0) or 0) > MAX_BYTES:
        raise DeviceImportError("The file is larger than 10 MB. Export a shorter date range.")
    if name.endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        try:
            wb = load_workbook(upload, read_only=True, data_only=True)
        except Exception:
            raise DeviceImportError("Could not read this Excel file.")
        ws = wb.worksheets[0]
        rows = [list(r) for r in ws.iter_rows(values_only=True)]
    elif name.endswith(".xls"):
        raise DeviceImportError("Old .xls files cannot be read. Open it in Excel and save as .xlsx (or .csv).")
    elif name.endswith((".csv", ".txt", ".dat", ".tsv")):
        raw = upload.read()
        text = raw.decode("utf-8-sig", errors="replace")
        if "\x00" in text[:200]:
            text = raw.decode("utf-16", errors="replace")
        sample = text[:4000]
        if "\t" in sample:
            delim = "\t"
        else:
            try:
                delim = csv.Sniffer().sniff(sample, delimiters=",;|").delimiter
            except csv.Error:
                delim = ","
        rows = [r for r in csv.reader(io.StringIO(text), delimiter=delim)]
    else:
        raise DeviceImportError("Upload the device export as .xlsx, .csv or .txt / .dat.")
    rows = [[(c.strip() if isinstance(c, str) else c) for c in r] for r in rows]
    rows = [r for r in rows if any(c not in (None, "") for c in r)]
    if not rows:
        raise DeviceImportError("The file is empty.")
    return rows


ATTLOG = re.compile(r"^\s*\S+\s*$")


def _looks_attlog(rows):
    """ZKTeco attlog: id, 'YYYY-MM-DD HH:MM:SS', ... (no header)."""
    hits = 0
    for r in rows[:20]:
        if len(r) >= 2 and r[0] not in (None, "") and re.match(r"^\d{4}-\d{2}-\d{2} \d{1,2}:\d{2}", str(r[1] or "")):
            hits += 1
    return hits >= max(1, min(len(rows), 20) // 2)


def _field_of(header_norm, taken):
    for field in ("in_time", "out_time", "datetime", "date", "direction", "status", "name", "time", "person"):
        if field in taken:
            continue
        if header_norm in SYNONYMS[field]:
            return field
    return None


def _header_index(rows):
    best, best_hits = 0, 0
    for i, r in enumerate(rows[:15]):
        hits = sum(1 for c in r if any(_n(c) in SYNONYMS[f] for f in FIELDS))
        if hits > best_hits:
            best, best_hits = i, hits
    return best if best_hits >= 2 else None


def table(upload):
    """(headers [text], data rows, first data row number in the file)."""
    rows = _cells(upload)
    hi = _header_index(rows)
    if hi is None:
        if _looks_attlog(rows):
            width = max(len(r) for r in rows[:50])
            headers = ["Device ID", "Date time", "Verify", "State"] + [f"Column {i}" for i in range(5, width + 1)]
            return headers[:width], rows, 1
        raise DeviceImportError("Could not find the header row (column names). Make sure the first rows of the "
                                "file have names like Code, Date, Time, In, Out.")
    headers = [str(c or "").strip() or f"Column {i + 1}" for i, c in enumerate(rows[hi])]
    return headers, rows[hi + 1:], hi + 2


def guess_mapping(headers, sample):
    mapping = {}
    for i, h in enumerate(headers):
        f = _field_of(_n(h), mapping)
        if f:
            mapping[f] = h
    # a "Time" column that carries a date too is the date-and-time column
    if "time" in mapping and "datetime" not in mapping:
        idx = headers.index(mapping["time"])
        vals = [r[idx] for r in sample if idx < len(r) and r[idx] not in (None, "")]
        if vals and all(isinstance(v, datetime) or re.search(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}", str(v))
                        for v in vals[:10]):
            mapping["datetime"] = mapping.pop("time")
            mapping.pop("date", None) if "date" in mapping and mapping.get("date") == mapping.get("datetime") else None
    if headers[:2] == ["Device ID", "Date time"]:
        mapping = {"person": "Device ID", "datetime": "Date time"}
        if len(headers) > 3:
            mapping["direction"] = "State"
    return mapping


def shape_of(mapping):
    if "in_time" in mapping or "out_time" in mapping:
        return "DAILY_SUMMARY"
    if "datetime" in mapping or ("date" in mapping and "time" in mapping):
        return "PUNCH_LOG"
    if "date" in mapping and "status" in mapping:
        return "DAILY_SUMMARY"
    return None


def preset_of(headers):
    hs = {_n(h) for h in headers}
    if headers[:2] == ["Device ID", "Date time"]:
        return "ZKTeco attendance log (text)"
    for name, need in PRESETS:
        if need <= hs:
            return name
    return None


def date_order_guess(values):
    a_big = b_big = False
    for v in values:
        if isinstance(v, (date, datetime)):
            continue
        m = re.match(r"^\s*(\d{1,4})[-/.](\d{1,2})[-/.](\d{1,4})", str(v or ""))
        if not m:
            continue
        x, y = int(m.group(1)), int(m.group(2))
        if len(m.group(1)) == 4:
            return "YMD"
        if x > 12:
            a_big = True
        if y > 12:
            b_big = True
    if b_big and not a_big:
        return "MDY"
    return "DMY"


def inspect(organization, upload):
    from .models import AttendanceImportProfile
    headers, rows, first = table(upload)
    sample = rows[:10]
    mapping = guess_mapping(headers, sample)
    dcol = mapping.get("datetime") or mapping.get("date")
    dvals = [r[headers.index(dcol)] for r in rows[:200] if dcol and headers.index(dcol) < len(r)] if dcol else []
    profiles = list(AttendanceImportProfile.objects.filter(organization=organization))
    hs = {_n(h) for h in headers}
    fits = [p for p in profiles if {_n(v) for v in (p.mapping or {}).values()} <= hs]
    return {
        "headers": headers, "sample": [[_show(c) for c in r] for r in sample], "rows": len(rows),
        "first_data_row": first, "mapping": mapping, "shape": shape_of(mapping), "preset": preset_of(headers),
        "date_order": date_order_guess(dvals), "fields": FIELD_LABELS,
        "profiles": [profile_row(p) for p in profiles],
        "matching_profile_id": fits[0].id if len(fits) == 1 else None,
    }


def _show(v):
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, (date, time)):
        return v.isoformat()
    return v


def profile_row(p):
    return {"id": p.id, "name": p.name, "shape": p.shape, "mapping": p.mapping, "date_order": p.date_order,
            "match_by": p.match_by, "preset": p.preset or None, "updated_at": p.updated_at}


# ---------------------------------------------------------------- values
def parse_date(v, order="DMY"):
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, (int, float)) and 20000 < float(v) < 80000:           # Excel serial number
        return date(1899, 12, 30) + timedelta(days=int(float(v)))
    s = str(v).strip()
    m = re.match(r"^(\d{1,4})[-/.](\d{1,2}|[A-Za-z]{3})[-/.](\d{2,4})", s)
    if not m:
        m2 = re.match(r"^(\d{1,2})[- ]([A-Za-z]{3,9})[- ,]+(\d{2,4})", s)
        if m2:
            return datetime.strptime(f"{m2.group(1)} {m2.group(2)[:3]} {m2.group(3)[-4:] if len(m2.group(3)) == 4 else '20' + m2.group(3)}",
                                     "%d %b %Y").date()
        raise ValueError(f"'{s}' is not a date.")
    a, b, c = m.group(1), m.group(2), m.group(3)
    if not b.isdigit():
        mon = datetime.strptime(b[:3].title(), "%b").month
        return date(int(c) if len(c) == 4 else 2000 + int(c), mon, int(a))
    if len(a) == 4:
        y, mo, d = int(a), int(b), int(c)
    else:
        y = int(c) if len(c) == 4 else 2000 + int(c)
        mo, d = (int(b), int(a)) if order != "MDY" else (int(a), int(b))
    return date(y, mo, d)


def parse_time(v):
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.time().replace(microsecond=0)
    if isinstance(v, time):
        return v.replace(microsecond=0)
    if isinstance(v, (int, float)) and 0 <= float(v) < 1:                 # Excel day fraction
        secs = round(float(v) * 86400)
        return time(secs // 3600 % 24, secs // 60 % 60, secs % 60)
    s = str(v).strip().upper().replace(".", ":")
    if s in ("--", "-", "00:00:00", "NA", "N/A") or not s:
        return None
    m = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?$", s)
    if not m:
        raise ValueError(f"'{v}' is not a time.")
    h, mi, se, ap = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0), m.group(4)
    if ap == "PM" and h < 12:
        h += 12
    if ap == "AM" and h == 12:
        h = 0
    return time(h, mi, se)


def parse_datetime(v, order="DMY"):
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.replace(microsecond=0)
    if isinstance(v, (int, float)) and 20000 < float(v) < 80000:
        base = datetime(1899, 12, 30) + timedelta(days=float(v))
        return base.replace(microsecond=0)
    s = str(v).strip()
    m = re.match(r"^(.+?)[ T]+(\d{1,2}[:.]\d{2}(?:[:.]\d{2})?\s*(?:[AaPp][Mm])?)\s*$", s)
    if not m:
        raise ValueError(f"'{s}' is not a date and time.")
    return datetime.combine(parse_date(m.group(1), order), parse_time(m.group(2)))


def _aware(dt):
    return timezone.make_aware(dt) if timezone.is_naive(dt) else dt


# ---------------------------------------------------------------- employees
class People:
    def __init__(self, organization, match_by="AUTO"):
        from app.employees.models import Employee
        self.match_by = match_by
        self.emps = {e.id: e for e in Employee.objects.filter(organization=organization)
                     .only("id", "employee_code", "old_staff_number", "biometric_id", "first_name", "last_name",
                           "joining_date", "resignation_date", "is_active", "employment_status", "reports_to_id",
                           "organization_id")}
        self.by_bio, self.by_code = {}, {}
        for e in self.emps.values():
            if e.biometric_id:
                self.by_bio[self.key(e.biometric_id)] = e.id
            self.by_code[self.key(e.employee_code)] = e.id
            if e.old_staff_number:
                self.by_code.setdefault(self.key(e.old_staff_number), e.id)

    @staticmethod
    def key(v):
        s = str(v).strip().upper()
        if re.fullmatch(r"\d+(\.0)?", s):
            s = str(int(float(s)))                      # 0007 / 7.0 -> 7
        return s

    def find(self, ref):
        if ref in (None, ""):
            return None
        k = self.key(ref)
        if self.match_by in ("AUTO", "DEVICE_ID") and k in self.by_bio:
            return self.emps[self.by_bio[k]]
        if self.match_by in ("AUTO", "EMPLOYEE_CODE") and k in self.by_code:
            return self.emps[self.by_code[k]]
        return None


# ---------------------------------------------------------------- building days
class _Shifts:
    def __init__(self, organization):
        from .services import get_attendance_settings
        self.org = organization
        self.settings = get_attendance_settings(organization)
        self.cache = {}

    def window(self, emp, day):
        key = (emp.id, day)
        if key not in self.cache:
            from .services import get_employee_shift, get_shift_datetimes
            shift = get_employee_shift(emp, self.org, day)
            s, e = get_shift_datetimes(shift, day, self.settings)
            self.cache[key] = (shift, s, e)
        return self.cache[key]

    def work_date(self, emp, dt):
        """An after-midnight punch belongs to yesterday's overnight shift (until the check-out window after it ends;
        batch 67: attendance setting checkout_window_hours, default 4)."""
        day = timezone.localtime(dt).date()
        prev = day - timedelta(days=1)
        shift, s, e = self.window(emp, prev)
        if shift is not None and getattr(shift, "crosses_midnight", False) and s and e and \
                s - timedelta(hours=3) <= dt <= e + timedelta(hours=int(getattr(self.settings, "checkout_window_hours", 4) or 4)):
            return prev
        return day


def read_days(organization, upload, cfg):
    """-> (days {(emp_id, date): {...}}, unmatched {ref: {name, rows}}, bad [{row, message}], total rows)."""
    shape, mapping, order = cfg["shape"], cfg["mapping"], cfg.get("date_order") or "DMY"
    headers, rows, first = table(upload)
    if len(rows) > MAX_ROWS:
        raise DeviceImportError(f"At most {MAX_ROWS} rows per file. Export a shorter date range.")
    pos = {}
    hnorm = [_n(h) for h in headers]
    for f, h in (mapping or {}).items():
        if f not in FIELDS or h in (None, ""):
            continue
        if _n(h) not in hnorm:
            raise DeviceImportError("Validation failed.", {"mapping": [f"Column '{h}' is not in this file."]})
        pos[f] = hnorm.index(_n(h))
    errs = {}
    if "person" not in pos:
        errs["person"] = ["Pick the column with the person's ID / employee code."]
    if shape == "PUNCH_LOG" and "datetime" not in pos and not ("date" in pos and "time" in pos):
        errs["datetime"] = ["Pick the date-and-time column, or a date column and a time column."]
    if shape == "DAILY_SUMMARY" and ("date" not in pos or not ({"in_time", "out_time", "status"} & set(pos))):
        errs["date"] = ["Pick the date column and the in / out time (or status) columns."]
    if shape not in ("PUNCH_LOG", "DAILY_SUMMARY"):
        errs["shape"] = ["PUNCH_LOG or DAILY_SUMMARY."]
    if errs:
        raise DeviceImportError("Validation failed.", errs)

    people = People(organization, cfg.get("match_by") or "AUTO")
    shifts = _Shifts(organization)
    days, unmatched, bad = {}, {}, []

    def cell(r, f):
        i = pos.get(f)
        return r[i] if i is not None and i < len(r) else None

    for n, r in enumerate(rows, start=first):
        ref = cell(r, "person")
        if ref in (None, ""):
            continue
        emp = people.find(ref)
        if emp is None:
            u = unmatched.setdefault(People.key(ref), {"ref": str(ref).strip(), "name": "", "rows": 0})
            u["rows"] += 1
            if not u["name"] and cell(r, "name"):
                u["name"] = str(cell(r, "name")).strip()[:100]
            continue
        try:
            if shape == "PUNCH_LOG":
                if "datetime" in pos:
                    dt = parse_datetime(cell(r, "datetime"), order)
                else:
                    d0, t0 = parse_date(cell(r, "date"), order), parse_time(cell(r, "time"))
                    dt = datetime.combine(d0, t0) if d0 and t0 else None
                if dt is None:
                    continue
                dt = _aware(dt)
                wd = shifts.work_date(emp, dt)
                day = days.setdefault((emp.id, wd), {"employee_id": emp.id, "date": wd, "punches": [],
                                                     "status": None, "rows": [], "out_marks": []})
                day["punches"].append(dt)
                direction = str(cell(r, "direction") or "").strip().upper()
                if direction in OUT_WORDS:
                    day["out_marks"].append(dt)
                day["rows"].append(n)
            else:
                d0 = parse_date(cell(r, "date"), order)
                if d0 is None:
                    continue
                ti, to = parse_time(cell(r, "in_time")), parse_time(cell(r, "out_time"))
                st = STATUS_WORDS.get(str(cell(r, "status") or "").strip().upper().replace(" ", ""),
                                      STATUS_WORDS.get(str(cell(r, "status") or "").strip().upper()))
                day = days.setdefault((emp.id, d0), {"employee_id": emp.id, "date": d0, "punches": [],
                                                     "status": None, "rows": [], "out_marks": []})
                if ti:
                    day["punches"].append(_aware(datetime.combine(d0, ti)))
                if to:
                    o = datetime.combine(d0, to)
                    if ti and to <= ti:
                        o += timedelta(days=1)                # overnight
                    day["punches"].append(_aware(o))
                    day["out_marks"].append(_aware(o))
                day["status"] = st or day["status"]
                day["rows"].append(n)
        except (ValueError, TypeError) as exc:
            bad.append({"row": n, "message": str(exc)[:200]})
    for d in days.values():                                     # duplicates: same minute counts once
        seen, uniq = set(), []
        for p in sorted(d["punches"]):
            k = p.replace(second=0, microsecond=0)
            if k not in seen:
                seen.add(k)
                uniq.append(p)
        d["punches"] = uniq
    return days, unmatched, bad, len(rows), people


# ---------------------------------------------------------------- planning (preview)
def plan(organization, days, people, *, overwrite=False):
    from .manual import payroll_state
    from .models import AttendanceRecord
    from .services import get_attendance_settings
    if not days:
        return [], []
    st = get_attendance_settings(organization)
    merge_rule = getattr(st, "device_import_merge", "MERGE") or "MERGE"
    dates = [k[1] for k in days]
    lo, hi = min(dates), max(dates)
    locked, drafts = payroll_state(organization, lo, hi)
    emp_ids = {k[0] for k in days}
    recs = {(r.employee_id, r.work_date): r for r in AttendanceRecord.objects.filter(
        organization=organization, employee_id__in=emp_ids, work_date__range=(lo, hi))}
    pending = set(AttendanceRecord.objects.filter(organization=organization, employee_id__in=emp_ids,
                                                  work_date__range=(lo, hi), corrections__status="PENDING")
                  .values_list("employee_id", "work_date"))
    from app.leave.models import LeaveApplication
    leave = set()
    for a in LeaveApplication.objects.filter(employee_id__in=emp_ids, status="APPROVED", start_date__lte=hi,
                                             end_date__gte=lo):
        d = max(a.start_date, lo)
        while d <= min(a.end_date, hi):
            leave.add((a.employee_id, d))
            d += timedelta(days=1)
    today = timezone.localdate()
    items = []
    for key in sorted(days, key=lambda k: (k[1], k[0])):
        d = days[key]
        emp = people.emps[key[0]]
        day = key[1]
        rec = recs.get(key)
        punches = d["punches"]
        first_in = punches[0] if punches else None
        last_out = punches[-1] if len(punches) > 1 else None
        item = {"employee_id": emp.id, "employee_code": emp.employee_code,
                "name": f"{emp.first_name} {emp.last_name or ''}".strip(), "date": day.isoformat(),
                "in": first_in.isoformat() if first_in else None, "out": last_out.isoformat() if last_out else None,
                "punches": len(punches), "status_in_file": d["status"], "rows": d["rows"][:20],
                "action": None, "reason": None, "flags": []}
        reason = None
        if day > today:
            reason = "FUTURE"
        elif (emp.joining_date and day < emp.joining_date) or (emp.resignation_date and day > emp.resignation_date):
            reason = "NOT_EMPLOYED"
        elif day in locked:
            reason = "PAYROLL_FINALIZED"
        elif key in leave or (rec is not None and rec.status == "ON_LEAVE"):
            reason = "ON_LEAVE"
        elif key in pending:
            reason = "PENDING_REQUEST"
        elif not punches:
            reason = {"ABSENT": None, "LEAVE": "LEAVE_IN_FILE", "OFF": "OFF_IN_FILE"}.get(d["status"], "NO_TIMES")
            if reason is None:
                if rec is None:
                    item["action"] = "ABSENT"
                elif rec.entry_source in ("MANUAL", "BULK") and not overwrite:
                    reason = "ALREADY_MARKED"
                elif rec.status == "ABSENT":
                    reason = "NO_CHANGE"
                elif rec.check_in or rec.check_out:
                    reason = "APP_PUNCHES"
                else:
                    item["action"] = "ABSENT"
        if reason is None and item["action"] is None:
            if rec is None or (not rec.check_in and not rec.check_out and rec.entry_source == "PUNCH"
                               and rec.status in ("INCOMPLETE", "ABSENT")):
                item["action"] = "ADD"
            elif rec.entry_source in ("MANUAL", "BULK"):
                if overwrite:
                    item["action"] = "REPLACE"
                else:
                    reason = "ALREADY_MARKED"
            elif merge_rule == "KEEP_APP" and rec.entry_source == "PUNCH":
                reason = "APP_PUNCHES"
            else:
                new_in, new_out = first_in, last_out
                if merge_rule == "MERGE" or rec.entry_source == "DEVICE":
                    cands = [x for x in (rec.check_in, rec.check_out, first_in, last_out) if x]
                    new_in = min(cands)
                    new_out = max(cands) if len(cands) > 1 and max(cands) != new_in else None
                if new_in == rec.check_in and new_out == rec.check_out:
                    reason = "NO_CHANGE"
                else:
                    item["action"] = "MERGE"
                    item["in"] = new_in.isoformat() if new_in else None
                    item["out"] = new_out.isoformat() if new_out else None
                    item["was"] = {"in": rec.check_in.isoformat() if rec.check_in else None,
                                   "out": rec.check_out.isoformat() if rec.check_out else None,
                                   "status": rec.status, "entry_source": rec.entry_source}
        if item["action"] in ("ADD", "MERGE", "REPLACE"):
            if not item["out"]:
                item["flags"].append("ONE_PUNCH")
            if len(punches) > 2:
                item["flags"].append(f"{len(punches)}_PUNCHES_FIRST_AND_LAST_USED")
            if d["status"] == "ABSENT":
                item["flags"].append("STATUS_A_BUT_PUNCHES")
        item["reason"] = reason
        item["reason_label"] = SKIP_LABELS.get(reason) if reason else None
        items.append(item)
    return items, drafts


def preview(organization, upload, user, cfg):
    from app.data_import.models import ImportJob
    if cfg.get("overwrite") and not str(cfg.get("reason") or "").strip():
        raise DeviceImportError("Validation failed.", {"reason": ["Give a reason to overwrite manual days."]})
    days, unmatched, bad, total, people = read_days(organization, upload, cfg)
    items, drafts = plan(organization, days, people, overwrite=bool(cfg.get("overwrite")))
    rows = []
    for it in items:
        label = f"{it['employee_code']} {it['name']} {it['date']}"
        errors = {"skip": [it["reason_label"]], "reason": [it["reason"]]} if it["reason"] else {}
        rows.append({"row": (it["rows"] or [0])[0], "label": label, "data": it, "errors": errors})
    counts = {}
    for it in items:
        k = it["action"] or it["reason"]
        counts[k] = counts.get(k, 0) + 1
    if unmatched:
        counts["UNMATCHED"] = sum(u["rows"] for u in unmatched.values())
    options = {"source": "DEVICE", "shape": cfg["shape"], "mapping": cfg["mapping"],
               "date_order": cfg.get("date_order") or "DMY", "match_by": cfg.get("match_by") or "AUTO",
               "overwrite": bool(cfg.get("overwrite")), "reason": str(cfg.get("reason") or "")[:255],
               "profile_id": cfg.get("profile_id"), "summary": counts,
               "unmatched": sorted(unmatched.values(), key=lambda u: -u["rows"])[:500], "bad_rows": bad[:500],
               "file_rows": total, "draft_payrolls": [{**d, "period_start": str(d["period_start"]),
                                                      "period_end": str(d["period_end"])} for d in drafts],
               "date_from": min((i["date"] for i in items), default=None),
               "date_to": max((i["date"] for i in items), default=None)}
    ok = sum(1 for r in rows if not r["errors"])
    return ImportJob.objects.create(
        organization=organization, kind="ATTENDANCE", file_name=(getattr(upload, "name", "") or "")[:255],
        options=options, rows=rows, total_rows=len(rows), valid_rows=ok, error_rows=len(rows) - ok, created_by=user)


# ---------------------------------------------------------------- running (one employee-day, in a savepoint)
SNAP = ("check_in", "check_out", "status", "entry_source", "manual_note", "net_work_minutes", "late_minutes",
        "early_departure_minutes", "overtime_minutes", "break_minutes_deducted")


def _snap(rec):
    out = {}
    for f in SNAP:
        v = getattr(rec, f)
        out[f] = v.isoformat() if isinstance(v, datetime) else v
    return out


def run_item(job, item, user):
    """Called by data_import.services.run for kind ATTENDANCE."""
    from app.employees.models import Employee
    from .models import AttendancePunch, AttendanceRecord
    from .services import calculate_attendance, get_or_create_attendance
    d = item["data"]
    emp = Employee.objects.get(id=d["employee_id"], organization=job.organization)
    day = date.fromisoformat(d["date"])
    rec = AttendanceRecord.objects.select_for_update().filter(organization=job.organization, employee=emp,
                                                              work_date=day).first()
    if rec is not None and rec.corrections.filter(status="PENDING").exists():
        raise ValueError(SKIP_LABELS["PENDING_REQUEST"])
    created = rec is None
    before = None if created else _snap(rec)
    if created:
        rec = get_or_create_attendance(emp, job.organization, day)
    note = f"Imported from {job.file_name or 'file'} (import #{job.id})."
    if job.options.get("overwrite") and d["action"] == "REPLACE":
        note += f" Replaced manual entry: {job.options.get('reason')}"
    if d["action"] == "ABSENT":
        rec.check_in = rec.check_out = None
        rec.net_work_minutes = rec.late_minutes = rec.early_departure_minutes = 0
        rec.overtime_minutes = rec.break_minutes_deducted = 0
        rec.status, rec.entry_source, rec.manual_note, rec.updated_by = "ABSENT", "DEVICE", note[:255], user
        rec.save()
        return {"record_id": rec.id, "created": created, "before": before, "punch_ids": [], "action": "ABSENT"}
    new_in = datetime.fromisoformat(d["in"]) if d.get("in") else None
    new_out = datetime.fromisoformat(d["out"]) if d.get("out") else None
    if new_out is not None and new_in is not None and new_out <= new_in:
        new_out = None
    # Keep the app's punch rows; add the device's only where that punch type is missing.
    made = []
    have = set(rec.punches.values_list("punch_type", flat=True)) if not created else set()
    for ptype, when in (("CHECK_IN", new_in), ("CHECK_OUT", new_out)):
        if when is None:
            continue
        if ptype in have:                       # one punch row per type: the app's row stays, the day's time moves
            continue
        p = AttendancePunch.objects.create(
            attendance=rec, punch_type=ptype, punched_at=when, verification_status="VERIFIED",
            verification_details={"source": "DEVICE", "import_job": job.id, "file": job.file_name}, recorded_by=user)
        made.append(p.id)
    rec.check_in, rec.check_out = new_in, new_out
    rec.entry_source = "DEVICE" if (created or rec.entry_source in ("MANUAL", "BULK", "DEVICE")
                                    or before and not before.get("check_in")) else rec.entry_source
    rec.manual_note, rec.updated_by = (note if rec.entry_source == "DEVICE" else
                                       f"Times merged from import #{job.id}.")[:255], user
    if new_out is None and day < timezone.localdate():
        rec.status = "PENDING_REVIEW"                          # one punch only on a past day: HR fixes it
        rec.net_work_minutes = rec.overtime_minutes = rec.late_minutes = rec.early_departure_minutes = 0
        rec.save()
    else:
        if rec.status == "PENDING_REVIEW":
            rec.status = "INCOMPLETE"
        rec.save()
        calculate_attendance(rec)
    return {"record_id": rec.id, "created": created, "before": before, "punch_ids": made, "action": d["action"],
            "status": rec.status}


# ---------------------------------------------------------------- undo
def undo(job, user):
    from .manual import payroll_state
    from .models import AttendancePunch, AttendanceRecord
    if job.kind != "ATTENDANCE" or job.status != "DONE":
        raise DeviceImportError("Only a finished attendance import can be undone.")
    done = [r for r in (job.results or []) if r.get("status") == "DONE" and r.get("ref")]
    dates = []
    for r in done:
        it = next((x for x in job.rows if x["row"] == r["row"] and x.get("label") == r.get("label")), None)
        if it:
            dates.append(date.fromisoformat(it["data"]["date"]))
    locked = payroll_state(job.organization, min(dates), max(dates))[0] if dates else set()
    out = {"undone": 0, "skipped": []}
    for r in reversed(done):
        ref = r["ref"]
        with transaction.atomic():
            rec = AttendanceRecord.objects.select_for_update().filter(pk=ref.get("record_id"),
                                                                      organization=job.organization).first()
            if rec is None:
                out["skipped"].append({"label": r.get("label"), "reason": "The day was deleted."})
                continue
            if rec.work_date in locked:
                out["skipped"].append({"label": r.get("label"), "reason": SKIP_LABELS["PAYROLL_FINALIZED"]})
                continue
            if rec.corrections.filter(status="PENDING").exists():
                out["skipped"].append({"label": r.get("label"), "reason": SKIP_LABELS["PENDING_REQUEST"]})
                continue
            mine = set(ref.get("punch_ids") or [])
            others = rec.punches.exclude(id__in=mine).exists()
            if ref.get("created") and not others:
                rec.delete()
                out["undone"] += 1
                continue
            AttendancePunch.objects.filter(id__in=mine, attendance=rec).delete()
            b = ref.get("before")
            if b:
                for f in SNAP:
                    v = b.get(f)
                    if f in ("check_in", "check_out") and v:
                        v = datetime.fromisoformat(v)
                    setattr(rec, f, v)
            else:
                first = rec.punches.filter(punch_type="CHECK_IN").first()
                last = rec.punches.filter(punch_type="CHECK_OUT").first()
                rec.check_in = first.punched_at if first else None
                rec.check_out = last.punched_at if last else None
                rec.entry_source, rec.manual_note = "PUNCH", ""
            rec.updated_by = user
            rec.save()
            if not b:
                from .services import calculate_attendance
                calculate_attendance(rec)
            out["undone"] += 1
    job.status = "UNDONE"
    job.options = {**(job.options or {}), "undo": {"by": user.id if user else None,
                                                   "at": timezone.now().isoformat(), **out}}
    job.save(update_fields=["status", "options"])
    return out


def link_ids(organization, links):
    """[{device_id, employee_id}] -> sets Employee.biometric_id. Returns (done, errors)."""
    from app.employees.models import Employee
    done, errors = [], []
    for i, l in enumerate(links or []):
        bid = str((l or {}).get("device_id") or "").strip()[:30]
        emp = Employee.objects.filter(organization=organization, id=(l or {}).get("employee_id") or 0).first()
        if not bid or emp is None:
            errors.append({"index": i, "message": "device_id and a valid employee_id are needed."})
            continue
        clash = Employee.objects.filter(organization=organization, biometric_id__iexact=bid).exclude(pk=emp.pk).first()
        if clash:
            errors.append({"index": i, "message": f"{bid} already belongs to {clash.employee_code}."})
            continue
        emp.biometric_id = bid
        emp.save(update_fields=["biometric_id", "updated_at"])
        done.append({"employee_id": emp.id, "employee_code": emp.employee_code, "device_id": bid})
    return done, errors
