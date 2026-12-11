"""
Load the India Post pincode directory (data.gov.in) into pincode_office. Replaces all rows each run.

    python manage.py import_pincodes --offices <file> [--talukas <file>] [--sync-masters] [--dry-run]

--offices  current "All India Pincode Directory" (csv or xlsx): circlename, regionname, divisionname,
           officename, pincode, officetype, delivery, district, statename, latitude, longitude
--talukas  older directory that has a "Taluk" column (csv or xlsx). Its taluka is copied onto the
           matching post office (same pincode + office name), else the most common taluka of the
           pincode. Its district names are old, so they are used only where the current file has none.
           A file given to --offices that has a Taluk column is used directly.
--sync-masters  also add states / districts missing from the State / District masters (never renames
           or removes anything).
.xls (old Excel) is not read: save it as .xlsx or .csv first.
"""
import csv
import os
import re
from collections import Counter, defaultdict
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from app.location_master.models import DistrictMaster, PincodeOffice, StateMaster
from app.location_master.pincode import PIN_RE, clean, display_name, key, locality_of, state_index

TYPES = {"BO": "BO", "B.O": "BO", "SO": "PO", "S.O": "PO", "PO": "PO", "P.O": "PO",
         "HO": "HO", "H.O": "HO", "GPO": "HO", "G.P.O": "HO"}


def read_rows(path):
    if not os.path.exists(path):
        raise CommandError(f"File not found: {path}")
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        with open(path, encoding="utf-8-sig", newline="") as fh:
            for row in csv.DictReader(fh):
                yield {(k or "").strip().lower(): v for k, v in row.items()}
    elif ext in (".xlsx", ".xlsm"):
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            it = wb.worksheets[0].iter_rows(values_only=True)
            header = [str(h or "").strip().lower() for h in next(it, [])]
            for values in it:
                yield dict(zip(header, values))
        finally:
            wb.close()
    else:
        raise CommandError(f"Unsupported file type {ext!r}: use .csv or .xlsx")


def get(row, *names):
    for n in names:
        if n in row and row[n] not in (None, ""):
            return row[n]
    return ""


def pin_of(row):
    v = get(row, "pincode", "pin", "pin code")
    if isinstance(v, float):
        v = int(v)
    v = clean(v)
    return v if PIN_RE.match(v) else ""


DMS = re.compile(r"^(\d+(?:\.\d+)?)\s*°\s*(?:(\d+(?:\.\d+)?)\s*['′]\s*)?(?:(\d+(?:\.\d+)?)\s*[\"″]?)?")


def to_degrees(value):
    """19.36 | '28.430354° N' | 17°57'17.7 -> float."""
    s = clean(value).upper().replace(" ", "")
    s = s.rstrip("NSEW")
    m = DMS.match(s)
    if m and "°" in s:
        d, mi, se = (float(x) if x else 0.0 for x in m.groups())
        return d + mi / 60 + se / 3600
    return float(s)


def coords(row):
    try:
        lat = to_degrees(get(row, "latitude", "lat"))
        lon = to_degrees(get(row, "longitude", "long", "lng"))
    except (TypeError, ValueError):
        return None, None
    ok = lambda a, b: 6 <= a <= 38 and 68 <= b <= 98
    if not ok(lat, lon):
        if ok(lon, lat):
            lat, lon = lon, lat
        else:
            return None, None
    return Decimal(f"{lat:.6f}"), Decimal(f"{lon:.6f}")


def delivery_of(row):
    v = clean(get(row, "delivery", "deliverystatus", "delivery status")).lower()
    return not v.startswith("non")


class Command(BaseCommand):
    help = "Import the India Post pincode directory (replaces existing rows)."

    def add_arguments(self, parser):
        parser.add_argument("--offices", required=True)
        parser.add_argument("--talukas")
        parser.add_argument("--sync-masters", action="store_true")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opt):
        offices, skipped = [], 0
        for row in read_rows(opt["offices"]):
            pin = pin_of(row)
            name = clean(get(row, "officename", "office name", "office"))
            if not pin or not name:
                skipped += 1
                continue
            lat, lon = coords(row)
            offices.append({
                "pincode": pin, "office_name": name[:120], "locality": display_name(locality_of(name))[:120],
                "office_type": TYPES.get(clean(get(row, "officetype", "office type")).upper(), "BO"),
                "is_delivery": delivery_of(row),
                "taluka": display_name(get(row, "taluk", "taluka", "tehsil"))[:100],
                "head_office": display_name(locality_of(get(row, "relatedheadoffice", "head office")))[:120],
                "district": display_name(get(row, "district", "districtname"))[:100],
                "state": display_name(get(row, "statename", "state"))[:100],
                "division": display_name(get(row, "divisionname"))[:80],
                "region": display_name(get(row, "regionname"))[:80],
                "circle": display_name(get(row, "circlename"))[:80],
                "latitude": lat, "longitude": lon,
            })
        if not offices:
            raise CommandError("No usable rows (need pincode and officename columns).")

        # blanks in state / district: take the most common value of the same pincode
        by_pin_state, by_pin_district = defaultdict(Counter), defaultdict(Counter)
        for o in offices:
            if o["state"]:
                by_pin_state[o["pincode"]][o["state"]] += 1
            if o["district"]:
                by_pin_district[o["pincode"]][o["district"]] += 1

        old_by_office, old_by_pin = {}, defaultdict(Counter)
        head_by_office, head_by_pin = {}, defaultdict(Counter)
        old_state, old_district = {}, {}
        if opt.get("talukas"):
            for row in read_rows(opt["talukas"]):
                pin = pin_of(row)
                if not pin:
                    continue
                loc = locality_of(get(row, "officename", "office name"))
                taluk = display_name(get(row, "taluk", "taluka", "tehsil"))
                if taluk:
                    old_by_office[(pin, key(loc))] = taluk
                    old_by_pin[pin][taluk] += 1
                otype = TYPES.get(clean(get(row, "officetype", "office type")).upper(), "BO")
                head = display_name(loc) if otype == "HO" else display_name(locality_of(get(row, "relatedheadoffice")))
                if head:
                    head_by_office[(pin, key(loc))] = head
                    head_by_pin[pin][head] += 1
                st = display_name(get(row, "statename", "state"))
                if st:
                    old_state.setdefault(pin, st)
                ds = display_name(get(row, "districtname", "district"))
                if ds:
                    old_district.setdefault(pin, ds)

        filled_state = filled_district = taluka_office = taluka_pin = 0
        for o in offices:
            p = o["pincode"]
            if o["office_type"] == "HO":
                o["head_office"] = o["locality"]
            elif not o["head_office"]:
                h = head_by_office.get((p, key(o["locality"])))
                if not h and head_by_pin.get(p):
                    h = head_by_pin[p].most_common(1)[0][0]
                o["head_office"] = (h or "")[:120]
            if not o["state"]:
                st = (by_pin_state[p].most_common(1) or [(old_state.get(p, ""),)])[0][0]
                if st:
                    o["state"] = st
                    filled_state += 1
            if not o["district"]:
                ds = (by_pin_district[p].most_common(1) or [(old_district.get(p, ""),)])[0][0]
                if ds:
                    o["district"] = ds
                    filled_district += 1
            if not o["taluka"] and old_by_pin:
                t = old_by_office.get((p, key(o["locality"])))
                if t:
                    taluka_office += 1
                elif old_by_pin.get(p):
                    t = old_by_pin[p].most_common(1)[0][0]
                    taluka_pin += 1
                o["taluka"] = (t or "")[:100]

        pins = {o["pincode"] for o in offices}
        pins_taluka = {o["pincode"] for o in offices if o["taluka"]}
        pins_head = {o["pincode"] for o in offices if o["head_office"]}
        with_coords = sum(1 for o in offices if o["latitude"] is not None)
        w = self.stdout.write
        w(f"Post offices: {len(offices)} (skipped {skipped}), pincodes: {len(pins)}")
        w(f"State filled from same pincode / old file: {filled_state}, district: {filled_district}")
        if old_by_pin:
            w(f"Taluka matched by office: {taluka_office}, by pincode: {taluka_pin}")
        w(f"Pincodes with a taluka: {len(pins_taluka)}/{len(pins)}, with a head office town: {len(pins_head)}, "
          f"offices with lat/long: {with_coords}")

        if opt["dry_run"]:
            w("Dry run: nothing saved.")
            return

        with transaction.atomic():
            PincodeOffice.objects.all().delete()
            PincodeOffice.objects.bulk_create((PincodeOffice(**o) for o in offices), batch_size=2000)
            if opt["sync_masters"]:
                self.sync_masters(offices)
        w(self.style.SUCCESS("Pincode directory imported."))

    def sync_masters(self, offices):
        index = state_index()
        new_states = new_districts = 0
        pairs = defaultdict(set)
        for o in offices:
            if o["state"]:
                pairs[o["state"]].add(o["district"])
        for st_name, districts in sorted(pairs.items()):
            st = index.get(key(st_name))
            if st is None:
                st = StateMaster.objects.create(state_name=st_name)
                index[key(st_name)] = st
                new_states += 1
            have = {key(d.district_name) for d in DistrictMaster.objects.filter(state=st)}
            for ds in sorted(d for d in districts if d):
                if key(ds) not in have:
                    DistrictMaster.objects.create(state=st, district_name=ds)
                    have.add(key(ds))
                    new_districts += 1
        self.stdout.write(f"Masters: states +{new_states}, districts +{new_districts}")
