"""
Location master: super admin edits (batch 43).

save_state / save_district / save_taluka / save_office validate and apply one record. `data` holds only
the keys being set (a missing key = leave as is). They raise Invalid({field: [message]}) and return
(obj, changed_fields, created). Rules match the create / update APIs:
  - no two rows with the same name under one parent (any case / spacing / old spelling, see pincode.key)
  - a row can be re-activated only under an active parent
  - moving a taluka (or district) moves its post offices (and talukas) with it
  - a post office's district and state always follow its taluka

run_import(upload, apply) reads an exported workbook / csv back (corrections import):
  id filled -> update that row, id blank -> add a row; rows are NEVER deleted.
  Parents by id, or by name when the id is blank (so a new district can be used by a new taluka in the
  same file). The whole file is checked in one transaction; preview always rolls back, apply commits
  only when there is no error at all.
"""
import csv
import io
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction

from .models import DistrictMaster, PincodeOffice, StateMaster, TalukaMaster
from .pincode import PIN_RE, key, locality_of

PARTS = ("states", "districts", "talukas", "pincodes")
TYPE_CODES = {"HO": "HO", "PO": "PO", "BO": "BO", "SO": "PO",
              "HEAD OFFICE": "HO", "SUB OFFICE": "PO", "BRANCH OFFICE": "BO"}


class Invalid(Exception):
    def __init__(self, errors):
        super().__init__(str(errors))
        self.errors = errors


def clean_name(v):
    return " ".join(str(v or "").split())


def text(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return " ".join(str(v).split())


def parse_bool(v, field):
    if isinstance(v, bool):
        return v
    s = text(v).lower()
    if s in ("yes", "y", "true", "1", "active"):
        return True
    if s in ("no", "n", "false", "0", "inactive"):
        return False
    raise Invalid({field: ["Use Yes or No."]})


def parse_id(v, field):
    if v in (None, ""):
        return None
    try:
        f = float(str(v).strip())
        if f != int(f) or f <= 0:
            raise ValueError
        return int(f)
    except (TypeError, ValueError):
        raise Invalid({field: ["Must be a whole number."]})


def parse_coord(v, field, limit):
    if v in (None, ""):
        return None
    try:
        d = Decimal(str(v).strip()).quantize(Decimal("0.000001"))
    except (InvalidOperation, ValueError):
        raise Invalid({field: ["Must be a number."]})
    if abs(d) > limit:
        raise Invalid({field: [f"Must be between -{limit} and {limit}."]})
    return d


def _dup(qs, name_field, name, exclude_id=None):
    k = key(name)
    if exclude_id:
        qs = qs.exclude(id=exclude_id)
    return any(key(n) == k for n in qs.values_list(name_field, flat=True))


def _set(obj, field, value, changed):
    if getattr(obj, field) != value:
        setattr(obj, field, value)
        changed.append(field)


# ------------------------------------------------------------------ states
def save_state(data, obj=None):
    errors, changed = {}, []
    created = obj is None
    obj = obj or StateMaster()
    if "state_name" in data or created:
        name = clean_name(data.get("state_name"))
        if not name:
            errors["state_name"] = ["Required."]
        elif _dup(StateMaster.objects.all(), "state_name", name, obj.id):
            errors["state_name"] = ["A state with this name already exists."]
        else:
            _set(obj, "state_name", name, changed)
    if "state_code" in data or created:
        code = text(data.get("state_code")).upper()
        if not code or len(code) > 5:
            errors["state_code"] = ["1 to 5 characters."]
        elif StateMaster.objects.exclude(id=obj.id).filter(state_code__iexact=code).exists():
            errors["state_code"] = ["This code is used by another state."]
        else:
            _set(obj, "state_code", code, changed)
    if "is_active" in data:
        _set(obj, "is_active", data["is_active"], changed)
    if errors:
        raise Invalid(errors)
    if created or changed:
        obj.save()
    return obj, changed, created


# ------------------------------------------------------------------ districts
def save_district(data, obj=None):
    errors, changed = {}, []
    created = obj is None
    obj = obj or DistrictMaster()
    state = data.get("state", obj.state if obj.state_id else None)
    if created and state is None:
        errors["state"] = ["State is required."]
    name = clean_name(data["district_name"]) if "district_name" in data else obj.district_name
    if "district_name" in data or created:
        if not name:
            errors["district_name"] = ["Required."]
    moving = state is not None and obj.state_id and state.id != obj.state_id
    if not errors and state is not None and ("district_name" in data or created or moving):
        if _dup(DistrictMaster.objects.filter(state=state), "district_name", name, obj.id):
            errors["district_name"] = ["This district already exists in the state."]
    active = data.get("is_active", obj.is_active if not created else True)
    if "is_active" in data and active and not obj.is_active and state is not None and not state.is_active:
        errors["is_active"] = ["Activate the state first."]
    if errors:
        raise Invalid(errors)
    _set(obj, "district_name", name, changed)
    if state is not None and obj.state_id != state.id:
        obj.state = state
        changed.append("state")
    _set(obj, "is_active", active, changed)
    if created or changed:
        obj.save()
    if moving:
        TalukaMaster.objects.filter(district=obj).update(state=state)
        PincodeOffice.objects.filter(district=obj).update(state=state)
    return obj, ([] if created else changed), created


# ------------------------------------------------------------------ talukas
def save_taluka(data, obj=None):
    errors, changed = {}, []
    created = obj is None
    obj = obj or TalukaMaster()
    district = data.get("district", obj.district if obj.district_id else None)
    if created and district is None:
        errors["district"] = ["District is required."]
    name = clean_name(data["taluka_name"]) if "taluka_name" in data else obj.taluka_name
    if ("taluka_name" in data or created) and not name:
        errors["taluka_name"] = ["Required."]
    moving = district is not None and obj.district_id and district.id != obj.district_id
    if not errors and district is not None and ("taluka_name" in data or created or moving):
        if _dup(TalukaMaster.objects.filter(district=district), "taluka_name", name, obj.id):
            errors["taluka_name"] = ["This taluka already exists in the district."]
    active = data.get("is_active", obj.is_active if not created else True)
    if "is_active" in data and active and not obj.is_active and district is not None and not district.is_active:
        errors["is_active"] = ["Activate the district first."]
    if errors:
        raise Invalid(errors)
    _set(obj, "taluka_name", name, changed)
    if district is not None and obj.district_id != district.id:
        obj.district, obj.state_id = district, district.state_id
        changed.append("district")
    _set(obj, "is_active", active, changed)
    if created or changed:
        obj.save()
    if moving:
        PincodeOffice.objects.filter(taluka=obj).update(district=district, state_id=district.state_id)
    return obj, ([] if created else changed), created


# ------------------------------------------------------------------ post offices
OFFICE_TEXT = {"head_office": 120, "division": 80, "region": 80, "circle": 80}


def save_office(data, obj=None):
    """data keys: pincode, office_name, locality, office_type, is_delivery, head_office, division, region,
    circle, latitude, longitude, and 'link' = (taluka, district, state) — taluka wins, then district."""
    errors, changed = {}, []
    created = obj is None
    obj = obj or PincodeOffice()
    pin = text(data["pincode"]) if "pincode" in data else obj.pincode
    if "pincode" in data or created:
        if not PIN_RE.match(pin or ""):
            errors["pincode"] = ["6 digits, not starting with 0."]
    name = clean_name(data["office_name"]) if "office_name" in data else obj.office_name
    if "office_name" in data or created:
        if not name:
            errors["office_name"] = ["Required."]
        elif len(name) > 120:
            errors["office_name"] = ["At most 120 characters."]
    if not errors and ("pincode" in data or "office_name" in data or created):
        if _dup(PincodeOffice.objects.filter(pincode=pin), "office_name", name, obj.id):
            errors["office_name"] = ["This post office already exists for the pincode."]
    if "office_type" in data or created:
        raw = text(data.get("office_type")).upper().replace(".", "")
        code = TYPE_CODES.get(raw) if raw else ("BO" if created else obj.office_type)
        if code is None:
            errors["office_type"] = ["Use HO, PO or BO."]
        else:
            data["office_type"] = code
    for f, n in OFFICE_TEXT.items():
        if f in data and len(text(data[f])) > n:
            errors[f] = [f"At most {n} characters."]
    if "locality" in data and len(clean_name(data["locality"])) > 120:
        errors["locality"] = ["At most 120 characters."]
    if errors:
        raise Invalid(errors)
    _set(obj, "pincode", pin, changed)
    _set(obj, "office_name", name, changed)
    if "locality" in data:
        loc = clean_name(data["locality"]) or locality_of(name)
        _set(obj, "locality", loc, changed)
    elif created:
        obj.locality = locality_of(name)
    if "office_type" in data:
        _set(obj, "office_type", data["office_type"], changed)
    if "is_delivery" in data:
        _set(obj, "is_delivery", data["is_delivery"], changed)
    for f in OFFICE_TEXT:
        if f in data:
            _set(obj, f, text(data[f]), changed)
    for f in ("latitude", "longitude"):
        if f in data:
            _set(obj, f, data[f], changed)
    if "link" in data:
        taluka, district, state = data["link"]
        if taluka is not None:
            district, state = taluka.district, taluka.state
        elif district is not None:
            state = district.state
        for f, v in (("taluka_id", taluka.id if taluka else None), ("district_id", district.id if district else None),
                     ("state_id", state.id if state else None)):
            if getattr(obj, f) != v:
                setattr(obj, f, v)
                changed.append(f[:-3])
    if created or changed:
        obj.save()
    return obj, ([] if created else changed), created


def office_data_from_request(payload):
    """Map an API body to save_office data. Unknown keys are ignored; Invalid on bad values."""
    data, errors = {}, {}
    for f in ("pincode", "office_name", "locality", "office_type", *OFFICE_TEXT):
        if f in payload:
            data[f] = payload.get(f)
    try:
        if "is_delivery" in payload:
            data["is_delivery"] = parse_bool(payload.get("is_delivery"), "is_delivery")
    except Invalid as e:
        errors.update(e.errors)
    for f, lim in (("latitude", 90), ("longitude", 180)):
        if f in payload:
            try:
                data[f] = parse_coord(payload.get(f), f, lim)
            except Invalid as e:
                errors.update(e.errors)
    if any(k in payload for k in ("taluka_id", "district_id", "state_id")):
        objs = []
        for f, model in (("taluka_id", TalukaMaster), ("district_id", DistrictMaster), ("state_id", StateMaster)):
            try:
                pk = parse_id(payload.get(f), f)
            except Invalid as e:
                errors.update(e.errors)
                pk = None
            o = None
            if pk:
                o = model.objects.select_related(*(["district", "state"] if model is TalukaMaster else
                                                   ["state"] if model is DistrictMaster else [])).filter(id=pk).first()
                if o is None:
                    errors[f] = ["Not found."]
            objs.append(o)
        data["link"] = tuple(objs)
    if errors:
        raise Invalid(errors)
    return data


# ================================================================== import
def max_rows():
    return int(getattr(settings, "LOCATION_IMPORT_MAX_ROWS", 5000))


def detect(header):
    h = [text(c).lower() for c in header]
    if not h:
        return None
    if h[0] == "state_id" and "state_name" in h and "district_name" not in h:
        return "states"
    if h[0] == "district_id" and "district_name" in h:
        return "districts"
    if h[0] == "taluka_id" and "taluka_name" in h:
        return "talukas"
    if h[0] == "id" and "pincode" in h and "office_name" in h:
        return "pincodes"
    return None


def read_upload(upload):
    """[(sheet_label, part, header, [(row_no, {col: value})])]; ValueError on unreadable files."""
    name = (getattr(upload, "name", "") or "").lower()
    tables = []
    if name.endswith(".xlsx"):
        from openpyxl import load_workbook
        try:
            wb = load_workbook(upload, read_only=True, data_only=True)
        except Exception:
            raise ValueError("The file could not be read as an Excel workbook.")
        for ws in wb.worksheets:
            it = ws.iter_rows(values_only=True)
            header = next(it, None)
            part = detect(header or [])
            if not part:
                continue
            cols = [text(c).lower() for c in header]
            data = []
            for i, r in enumerate(it, start=2):
                if r is None or all(v in (None, "") for v in r):
                    continue
                data.append((i, {c: r[j] if j < len(r) else None for j, c in enumerate(cols) if c}))
            tables.append((ws.title, part, cols, data))
        wb.close()
    elif name.endswith(".csv"):
        raw = upload.read()
        try:
            content = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            content = raw.decode("cp1252", errors="replace")
        rows = list(csv.reader(io.StringIO(content)))
        if rows:
            part = detect(rows[0])
            if part:
                cols = [text(c).lower() for c in rows[0]]
                data = [(i, {c: (r[j] if j < len(r) else "") for j, c in enumerate(cols) if c})
                        for i, r in enumerate(rows[1:], start=2) if any(str(v).strip() for v in r)]
                tables.append((name.rsplit("/", 1)[-1], part, cols, data))
    else:
        raise ValueError("Upload an .xlsx or .csv file exported from the location master.")
    if not tables:
        raise ValueError("No States, Districts, Talukas or Pincodes sheet found. Use the exported file and keep "
                         "its header row.")
    return tables


def _find_state(row):
    sid = parse_id(row.get("state_id"), "state_id")
    if sid:
        st = StateMaster.objects.filter(id=sid).first()
        if st is None:
            raise Invalid({"state_id": ["State not found."]})
        return st
    nm = text(row.get("state_name"))
    if not nm:
        return None
    k = key(nm)
    for st in StateMaster.objects.all():
        if key(st.state_name) == k:
            return st
    raise Invalid({"state_name": [f"State '{nm}' not found."]})


def _find_district(row, need_state=True):
    did = parse_id(row.get("district_id"), "district_id")
    if did:
        d = DistrictMaster.objects.select_related("state").filter(id=did).first()
        if d is None:
            raise Invalid({"district_id": ["District not found."]})
        return d
    nm = text(row.get("district_name"))
    if not nm:
        return None
    st = _find_state(row)
    if st is None:
        raise Invalid({"state_name": ["Give the state to find district '%s'." % nm]})
    k = key(nm)
    for d in DistrictMaster.objects.filter(state=st).select_related("state"):
        if key(d.district_name) == k:
            return d
    raise Invalid({"district_name": [f"District '{nm}' not found in {st.state_name}."]})


def _find_taluka(row):
    tid = parse_id(row.get("taluka_id"), "taluka_id")
    if tid:
        t = TalukaMaster.objects.select_related("district", "state").filter(id=tid).first()
        if t is None:
            raise Invalid({"taluka_id": ["Taluka not found."]})
        return t
    nm = text(row.get("taluka_name"))
    if not nm:
        return None
    d = _find_district(row)
    if d is None:
        raise Invalid({"district_name": ["Give the district to find taluka '%s'." % nm]})
    k = key(nm)
    for t in TalukaMaster.objects.filter(district=d).select_related("district", "state"):
        if key(t.taluka_name) == k:
            return t
    raise Invalid({"taluka_name": [f"Taluka '{nm}' not found in {d.district_name}."]})


def _apply_row(part, cols, row):
    """Returns (action, obj, changed) with action created / updated / unchanged."""
    def has(*names):
        return any(n in cols for n in names)

    if part == "states":
        pk = parse_id(row.get("state_id"), "state_id")
        obj = StateMaster.objects.filter(id=pk).first() if pk else None
        if pk and obj is None:
            raise Invalid({"state_id": ["State not found. Leave it blank to add a new state."]})
        data = {f: row.get(f) for f in ("state_name", "state_code") if f in cols}
        if "is_active" in cols and text(row.get("is_active")):
            data["is_active"] = parse_bool(row.get("is_active"), "is_active")
        obj, changed, created = save_state(data, obj)
    elif part == "districts":
        pk = parse_id(row.get("district_id"), "district_id")
        obj = DistrictMaster.objects.select_related("state").filter(id=pk).first() if pk else None
        if pk and obj is None:
            raise Invalid({"district_id": ["District not found. Leave it blank to add a new district."]})
        data = {}
        if "district_name" in cols:
            data["district_name"] = row.get("district_name")
        if has("state_id", "state_name"):
            st = _find_state(row)
            if st is not None:
                data["state"] = st
        if "is_active" in cols and text(row.get("is_active")):
            data["is_active"] = parse_bool(row.get("is_active"), "is_active")
        obj, changed, created = save_district(data, obj)
    elif part == "talukas":
        pk = parse_id(row.get("taluka_id"), "taluka_id")
        obj = TalukaMaster.objects.select_related("district", "state").filter(id=pk).first() if pk else None
        if pk and obj is None:
            raise Invalid({"taluka_id": ["Taluka not found. Leave it blank to add a new taluka."]})
        data = {}
        if "taluka_name" in cols:
            data["taluka_name"] = row.get("taluka_name")
        if has("district_id", "district_name"):
            d = _find_district(row)
            if d is not None:
                data["district"] = d
        if "is_active" in cols and text(row.get("is_active")):
            data["is_active"] = parse_bool(row.get("is_active"), "is_active")
        obj, changed, created = save_taluka(data, obj)
    else:
        pk = parse_id(row.get("id"), "id")
        obj = PincodeOffice.objects.filter(id=pk).first() if pk else None
        if pk and obj is None:
            raise Invalid({"id": ["Post office not found. Leave id blank to add a new one."]})
        data = {f: row.get(f) for f in ("pincode", "office_name", "locality", "office_type", *OFFICE_TEXT) if f in cols}
        if "is_delivery" in cols and text(row.get("is_delivery")):
            data["is_delivery"] = parse_bool(row.get("is_delivery"), "is_delivery")
        for f, lim in (("latitude", 90), ("longitude", 180)):
            if f in cols:
                data[f] = parse_coord(row.get(f), f, lim)
        if has("taluka_id", "taluka_name", "district_id", "district_name", "state_id", "state_name"):
            t = _find_taluka(row) if has("taluka_id", "taluka_name") else None
            d = None if t else (_find_district(row) if has("district_id", "district_name") else None)
            s = None if (t or d) else _find_state(row)
            data["link"] = (t, d, s)
        obj, changed, created = save_office(data, obj)
    return ("created" if created else "updated" if changed else "unchanged"), obj, changed


def _label(part, obj):
    return {"states": lambda o: o.state_name, "districts": lambda o: o.district_name,
            "talukas": lambda o: o.taluka_name, "pincodes": lambda o: f"{o.pincode} {o.office_name}"}[part](obj)


class _Preview(Exception):
    pass


def run_import(upload, apply=False, list_limit=200):
    """Check (and with apply, save) an uploaded export file. Returns the report dict.
    ValueError for an unreadable file or too many rows."""
    tables = read_upload(upload)
    total = sum(len(t[3]) for t in tables)
    if total > max_rows():
        raise ValueError(f"The file has {total:,} rows; at most {max_rows():,} per upload. Upload only the rows "
                         "you changed, or use the import_pincodes / rebuild_location_master command.")
    order = {p: i for i, p in enumerate(PARTS)}
    tables.sort(key=lambda t: order[t[1]])
    counts = {p: {"created": 0, "updated": 0, "unchanged": 0, "errors": 0} for p in PARTS if any(t[1] == p for t in tables)}
    errors, changes = [], []
    report = {"applied": False, "rows": total, "counts": counts, "errors": errors, "changes": changes,
              "errors_total": 0, "changes_total": 0}
    try:
        with transaction.atomic():
            for sheet, part, cols, data in tables:
                for row_no, row in data:
                    try:
                        with transaction.atomic():
                            action, obj, changed = _apply_row(part, cols, row)
                    except Invalid as e:
                        counts[part]["errors"] += 1
                        report["errors_total"] += 1
                        if len(errors) < list_limit:
                            for field, msgs in e.errors.items():
                                errors.append({"sheet": sheet, "row": row_no, "field": field,
                                               "message": "; ".join(msgs)})
                        continue
                    counts[part][action] += 1
                    if action != "unchanged":
                        report["changes_total"] += 1
                        if len(changes) < list_limit:
                            changes.append({"sheet": sheet, "row": row_no, "action": action, "id": obj.id,
                                            "name": _label(part, obj), "fields": changed})
            if not apply or report["errors_total"]:
                raise _Preview
            report["applied"] = True
    except _Preview:
        pass
    return report
