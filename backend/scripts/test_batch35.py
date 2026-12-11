"""
Batch 35 checks: pincode directory — import (csv + xlsx, taluka / head office from the old file,
blank state filled, bad / swapped lat-long, masters sync, dry run), lookup, search and status APIs.
Uses small sample files written to a temp folder. Everything is rolled back, including the import
(your real pincode data is untouched).

Run after makemigrations location_master + migrate; any database:
    python manage.py shell -c "exec(open('scripts/test_batch35.py').read())"
"""
import csv
import os
import sys
import tempfile
import traceback
from io import StringIO
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from rest_framework.test import APIClient

from app.accounts.models import Role, User

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


NEW_HEADER = ["circlename", "regionname", "divisionname", "officename", "pincode", "officetype", "delivery",
              "district", "statename", "latitude", "longitude"]
NEW_ROWS = [
    ["Telangana Circle", "Hyderabad Region", "Adilabad Division", "Kothimir B.O", "994273", "BO", "Delivery",
     "KUMURAM BHEEM ASIFABAD", "TELANGANA", "19.3638689", "79.5376658"],
    ["Telangana Circle", "Hyderabad Region", "Adilabad Division", "Ainam B.O", "994273", "BO", "Delivery",
     "KUMURAM BHEEM ASIFABAD", "TELANGANA", "NA", "NA"],
    ["Telangana Circle", "Hyderabad Region", "Adilabad Division", "Newplace B.O", "994273", "BO", "Non Delivery",
     "NA", "NA", "79.40", "19.30"],                                  # swapped lat/long, blank state/district
    ["Telangana Circle", "Hyderabad Region", "Adilabad Division", "Rechini S.O", "994273", "PO", "Delivery",
     "KUMURAM BHEEM ASIFABAD", "TELANGANA", "19.40", "79.50"],
    ["Telangana Circle", "Hyderabad Region", "Adilabad Division", "Mancherial H.O", "994209", "HO", "Delivery",
     "MANCHERIAL", "TELANGANA", "18.87", "79.44"],
    ["Odisha Circle", "Bhubaneswar Region", "Puri Division", "Gopalpur B.O", "997001", "BO", "Delivery",
     "PURI", "ODISHA", "1.0", "200.0"],                              # outside India -> no location
    ["Odisha Circle", "Bhubaneswar Region", "Puri Division", "Bad Pin B.O", "12AB", "BO", "Delivery",
     "PURI", "ODISHA", "NA", "NA"],                                  # skipped
]
OLD_HEADER = ["officename", "pincode", "officeType", "Deliverystatus", "divisionname", "regionname", "circlename",
              "Taluk", "Districtname", "statename", "Telephone", "relatedSuboffice", "relatedHeadoffice"]
OLD_ROWS = [
    ["Kothimir B.O", 994273, "B.O", "Delivery", "Adilabad", "Hyderabad", "Andhra Pradesh", "Sirpur (T)",
     "Adilabad", "TELANGANA", "NA", "Rechini S.O", "Mancherial H.O"],
    ["Ainam B.O", 994273, "B.O", "Delivery", "Adilabad", "Hyderabad", "Andhra Pradesh", "Asifabad",
     "Adilabad", "TELANGANA", "NA", "Rechini S.O", "Mancherial H.O"],
    ["Other B.O", 994273, "B.O", "Delivery", "Adilabad", "Hyderabad", "Andhra Pradesh", "Sirpur(t)",
     "Adilabad", "TELANGANA", "NA", "Rechini S.O", "Mancherial H.O"],
    ["Rechini S.O", 994273, "S.O", "Delivery", "Adilabad", "Hyderabad", "Andhra Pradesh", "Sirpur (T)",
     "Adilabad", "TELANGANA", "NA", "NA", "Mancherial H.O"],
    ["Mancherial H.O", 994209, "H.O", "Delivery", "Adilabad", "Hyderabad", "Andhra Pradesh", "Mancherial",
     "Adilabad", "TELANGANA", "NA", "NA", "NA"],
]


def run(tmp):
    from app.location_master.models import DistrictMaster, PincodeOffice, StateMaster

    new_csv = os.path.join(tmp, "new.csv")
    with open(new_csv, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(NEW_HEADER)
        w.writerows(NEW_ROWS)
    import openpyxl
    old_xlsx = os.path.join(tmp, "old.xlsx")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(OLD_HEADER)
    for r in OLD_ROWS:
        ws.append(r)
    wb.save(old_xlsx)
    xls = os.path.join(tmp, "old.xls")
    open(xls, "wb").write(b"x")

    # existing masters: names in other spellings must be matched, not duplicated
    tg = StateMaster.objects.filter(state_name__iexact="telangana").first() or StateMaster.objects.create(state_name="Telangana")
    od = (StateMaster.objects.filter(state_name__iexact="odisha").first()
          or StateMaster.objects.filter(state_name__iexact="orissa").first()
          or StateMaster.objects.create(state_name="Orissa"))
    kb = (DistrictMaster.objects.filter(state=tg, district_name__iexact="kumuram bheem asifabad").first()
          or DistrictMaster.objects.create(state=tg, district_name="Kumuram Bheem Asifabad"))
    states_before = StateMaster.objects.count()

    # ---------- import
    try:
        call_command("import_pincodes", offices=xls, report=os.path.join(tmp, "r.csv"), stdout=StringIO())
        check(".xls refused (save as xlsx / csv)", False)
    except CommandError:
        check(".xls refused (save as xlsx / csv)", True)
    before = PincodeOffice.objects.count()
    out = StringIO()
    call_command("import_pincodes", offices=new_csv, talukas=old_xlsx, dry_run=True, report=os.path.join(tmp, "r.csv"), stdout=out)
    check("dry run saves nothing, prints the summary", PincodeOffice.objects.count() == before
          and "Post offices: 6 (skipped 1)" in out.getvalue(), out.getvalue())
    out = StringIO()
    call_command("import_pincodes", offices=new_csv, talukas=old_xlsx, report=os.path.join(tmp, "r.csv"), stdout=out)
    rows = {o.office_name: o for o in PincodeOffice.objects.all()}
    check("import replaces everything: 6 offices, bad pincode skipped", PincodeOffice.objects.count() == 6
          and "Bad Pin B.O" not in rows, out.getvalue())
    k = rows["Kothimir B.O"]
    check("names cleaned: locality without B.O, state / district in normal case",
          k.locality == "Kothimir" and k.state.state_name == "Telangana"
          and k.district.district_name == "Kumuram Bheem Asifabad" and k.office_type == "BO",
          (k.locality, k.state, k.district))
    check("taluka from the old file matched by office", k.taluka.taluka_name == "Sirpur (T)"
          and rows["Ainam B.O"].taluka.taluka_name == "Asifabad", (k.taluka, rows["Ainam B.O"].taluka))
    n = rows["Newplace B.O"]
    check("office missing in old file: most common taluka of the pincode", n.taluka_id == k.taluka_id, n.taluka)
    check("blank state / district filled from the same pincode", n.state_id == k.state_id
          and n.district_id == k.district_id, (n.state, n.district))
    check("swapped lat/long fixed, not-delivery kept", float(n.latitude) == 19.3 and float(n.longitude) == 79.4
          and n.is_delivery is False, (n.latitude, n.longitude))
    check("location outside India dropped; NA -> empty", rows["Gopalpur B.O"].latitude is None
          and rows["Ainam B.O"].latitude is None)
    check("head office town: related H.O for others, itself for an H.O",
          k.head_office == "Mancherial" and rows["Mancherial H.O"].head_office == "Mancherial"
          and rows["Mancherial H.O"].office_type == "HO" and rows["Rechini S.O"].office_type == "PO")
    check("masters: Orissa matched as Odisha, Telangana not duplicated; new district added",
          StateMaster.objects.count() == states_before
          and DistrictMaster.objects.filter(state=tg, district_name="Mancherial").exists()
          and DistrictMaster.objects.filter(state=od, district_name="Puri").exists()
          and DistrictMaster.objects.filter(state=tg, district_name__iexact="kumuram bheem asifabad").count() == 1,
          out.getvalue())

    # ---------- APIs
    role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    plain = User.objects.create(username=f"b35_u_{tag}", email=f"b35u{tag}@x.test", mobile=f"35{tag[:4]}0001"[:10],
                                role=role)
    su = User.objects.create(username=f"b35_s_{tag}", email=f"b35s{tag}@x.test", mobile=f"35{tag[:4]}0002"[:10],
                             role=role, is_superuser=True)
    c, cs, anon = APIClient(), APIClient(), APIClient()
    c.force_authenticate(plain)
    cs.force_authenticate(su)

    def post(cl, url, data=None):
        r = cl.post("/location_master/" + url, data or {}, format="json")
        return r.status_code, r.json()

    s, _ = post(anon, "pincode/lookup/", {"pincode": "994273"})
    check("login required", s == 401, s)
    s, b = post(c, "pincode/lookup/", {"pincode": "12345"})
    check("invalid pincode -> 400", s == 400 and "pincode" in b["errors"], b)
    s, b = post(c, "pincode/lookup/", {"pincode": "899999"})
    check("unknown pincode -> 200 found=false (fill manually)", s == 200 and b["data"] == {"found": False, "pincode": "899999"}, b)
    s, b = post(c, "pincode/lookup/", {"pincode": "994273"})
    d = b.get("data") or {}
    check("lookup: state / district with master ids", s == 200 and d["found"] and d["state"] == "Telangana"
          and d["state_id"] == tg.id and d["district_id"] == kb.id, d)
    check("lookup: talukas de-duplicated ('Sirpur (T)' / 'Sirpur(t)' one), most common first",
          d["talukas"] == ["Sirpur (T)", "Asifabad"], d.get("talukas"))
    check("lookup: city = head office town; localities delivery first",
          d["cities"] == ["Mancherial"] and d["localities"][-1] == "Newplace" and len(d["post_offices"]) == 4, d)
    check("lookup: lat/long from the sub office first", d["latitude"] == 19.4 and d["longitude"] == 79.5, d)
    s, b = post(c, "pincode/lookup/", {"pincode": "997001"})
    check("Odisha pincode matched to the 'Orissa' master; no location", b["data"]["state_id"] == od.id
          and b["data"]["latitude"] is None, b["data"])

    s, b = post(c, "pincode/search/", {"search": "99"})
    check("search needs 3 characters", s == 400, b)
    s, b = post(c, "pincode/search/", {"search": "9942"})
    check("search by pincode prefix", s == 200 and b["match"] == "pincode"
          and {r["pincode"] for r in b["data"]} == {"994273", "994209"}, b)
    s, b = post(c, "pincode/search/", {"search": "mancher"})
    check("search by area name", b["match"] == "name" and b["data"][0]["locality"] == "Mancherial"
          and b["data"][0]["pincode"] == "994209", b)
    s, b = post(c, "pincode/search/", {"search": "asifab"})
    check("search also matches taluka", {r["locality"] for r in b["data"]} == {"Ainam"}, b)
    s, b = post(c, "pincode/search/", {"search": "997", "state_id": tg.id})
    check("search filtered by state", s == 200 and b["data"] == [], b)
    s, b = post(c, "pincode/search/", {"search": "9942", "limit": 1})
    check("search limit", len(b["data"]) == 1, b)
    s, b = post(c, "pincode/search/", {"search": "9942", "state_id": 999999})
    check("unknown state -> 404", s == 404, s)

    s, b = post(c, "pincode/status/")
    check("status: super admin only", s == 403, s)
    s, b = post(cs, "pincode/status/")
    d = b.get("data") or {}
    check("status: loaded, counts", s == 200 and d["loaded"] and d["offices"] == 6 and d["pincodes"] == 3
          and d["pincodes_with_taluka"] == 2 and d["offices_with_location"] == 4, d)


def main():
    tmp = tempfile.mkdtemp(prefix="b35_")
    try:
        with transaction.atomic():
            run(tmp)
            raise Rollback()
    except Rollback:
        pass
    except Exception:
        traceback.print_exc()
        RESULTS.append(("unexpected exception", False))
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\nBatch 35: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
