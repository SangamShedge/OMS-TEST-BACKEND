"""
Load the India Post pincode directory (data.gov.in) into pincode_office. Replaces all rows each run.

    python manage.py import_pincodes --offices <file> [--talukas <file>] [--dry-run] [--report <file>]
                                     [--keep-names] [--merge-duplicates]

--offices  current "All India Pincode Directory" (csv or xlsx): circlename, regionname, divisionname,
           officename, pincode, officetype, delivery, district, statename, latitude, longitude
--talukas  older directory that has a "Taluk" column (csv or xlsx). Its taluka is copied onto the
           matching post office (same pincode + office name), else the most common taluka of the
           pincode. Its district names are old, so they are used only where the current file has none.
           A file given to --offices that has a Taluk column is used directly.
State / district / taluka are linked to the masters, with no duplicates (batch 36):
  same name (any case / spacing / old name like Orissa) or a close spelling -> the existing row, which
  keeps its id and gets the official name; otherwise a new row. Every change is listed in the report.
--dry-run           do everything, write the report, then roll back (nothing saved)
--report <file>     where to write the report (default pincode_import_report.csv)
--keep-names        do not rename matched master rows to the official spelling
--merge-duplicates  merge rows already duplicated in the masters (links moved to the kept row)
.xls (old Excel) is not read: save it as .xlsx or .csv first.
"""
import argparse
import csv
import os
import re
from collections import Counter, defaultdict
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from app.location_master.masters import MasterResolver
from app.location_master.models import PincodeOffice
from app.location_master.pincode import PIN_RE, clean, display_name, key, locality_of


class DryRun(Exception):
    pass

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


TALUKA_SUFFIX = re.compile(r"\s*\b(mandal|mandalam|taluka|taluk|tehsil|tahsil|tq|tal|block)\b\.?\s*$", re.I)


def taluka_name(value):
    """'Geesugonda Mandal' -> 'Geesugonda'; 'Haveli Taluka' -> 'Haveli'."""
    s = display_name(value)
    t = TALUKA_SUFFIX.sub("", s).strip(" .,-")
    return t or s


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
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--keep-names", action="store_true")
        parser.add_argument("--merge-duplicates", action="store_true")
        parser.add_argument("--report")
        parser.add_argument("--sync-masters", action="store_true", help=argparse.SUPPRESS)  # batch 35 flag, now always on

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
                "taluka": taluka_name(get(row, "taluk", "taluka", "tehsil"))[:100],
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
                taluk = taluka_name(get(row, "taluk", "taluka", "tehsil"))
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

        resolver = MasterResolver(rename=not opt["keep_names"], merge=opt["merge_duplicates"])
        try:
            with transaction.atomic():
                self.save(offices, resolver)
                for line in resolver.summary():
                    w(line)
                if opt["dry_run"]:
                    raise DryRun()
        except DryRun:
            pass
        path = opt["report"] or "pincode_import_report.csv"
        if resolver.report:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=["action", "level", "name", "existing_name", "id", "parent"])
                writer.writeheader()
                writer.writerows(resolver.report)
            w(f"Master changes listed in {path}")
        if opt["dry_run"]:
            w("Dry run: nothing saved (masters and pincodes unchanged).")
        else:
            w(self.style.SUCCESS("Pincode directory imported."))

    def save(self, offices, resolver):
        states = resolver.states([o["state"] for o in offices])
        dist_names = defaultdict(list)
        for o in offices:
            if o["state"] and o["district"]:
                dist_names[states[o["state"]].id].append(o["district"])
        state_by_id = {s.id: s for s in states.values()}
        districts = {}
        for sid, names in dist_names.items():
            for name, obj in resolver.districts(state_by_id[sid], names).items():
                districts[(sid, name)] = obj
        tal_names, dist_by_id = defaultdict(list), {}
        for o in offices:
            st = states.get(o["state"])
            d = districts.get((st.id, o["district"])) if st else None
            o["_state"], o["_district"] = st, d
            if d and o["taluka"]:
                tal_names[d.id].append(o["taluka"])
                dist_by_id[d.id] = d
        talukas = {}
        for did, names in tal_names.items():
            for name, obj in resolver.talukas(dist_by_id[did], names).items():
                talukas[(did, name)] = obj
        PincodeOffice.objects.all().delete()
        fields = ("pincode", "office_name", "locality", "office_type", "is_delivery", "head_office",
                  "division", "region", "circle", "latitude", "longitude")
        PincodeOffice.objects.bulk_create((PincodeOffice(
            state=o["_state"], district=o["_district"],
            taluka=talukas.get((o["_district"].id, o["taluka"])) if o["_district"] and o["taluka"] else None,
            **{f: o[f] for f in fields}) for o in offices), batch_size=2000)
