"""
Batch 36 checks: pincode offices linked to the State / District / Taluka masters with no duplicates —
exact / alias / close-spelling matching, direction words never merged, official names, re-activation,
duplicates reported or merged (links moved), dry run, keep-names, re-import adds nothing, lookup ids,
and the create APIs refusing duplicates. Uses made-up names; everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch36.py').read())"
"""
import csv
import os
import random
import string
import sys
import tempfile
import traceback
from io import StringIO

from django.core.management import call_command
from django.db import transaction
from rest_framework.test import APIClient

from app.accounts.models import Branch, Organization, OrganizationMembership, Role, User

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


HEADER = ["circlename", "regionname", "divisionname", "officename", "pincode", "officetype", "delivery",
          "district", "statename", "latitude", "longitude"]
OLD_HEADER = ["officename", "pincode", "officeType", "Deliverystatus", "divisionname", "regionname", "circlename",
              "Taluk", "Districtname", "statename", "Telephone", "relatedSuboffice", "relatedHeadoffice"]


def run(tmp):
    from app.location_master.models import DistrictMaster, PincodeOffice, StateMaster, TalukaMaster

    T = "".join(random.choice(string.ascii_lowercase) for _ in range(7))
    ZED, QOR, NEW = f"ZEDLAND {T.upper()}", f"QORLAND {T.upper()}", f"NEWSTATE {T.upper()}"
    zed_name, qor_name, new_name = f"Zedland {T.capitalize()}", f"Qorland {T.capitalize()}", f"Newstate {T.capitalize()}"
    codes = set(StateMaster.objects.exclude(state_code=None).values_list("state_code", flat=True))

    def code():
        while True:
            c = "Q" + "".join(random.choice(string.ascii_uppercase) for _ in range(3))
            if c not in codes:
                codes.add(c)
                return c

    # ---------- masters as a customer might have them
    zed = StateMaster.objects.create(state_name=f"zedland  {T.upper()}", state_code=code())     # odd case / spaces
    zed_dup = StateMaster.objects.create(state_name=f"Zedland {T}", state_code=code())          # duplicate
    qor = StateMaster.objects.create(state_name=qor_name, state_code=code(), is_active=False)   # inactive
    kum = DistrictMaster.objects.create(state=zed, district_name="Kumram Bheem")              # other spelling
    east = DistrictMaster.objects.create(state=zed, district_name="East Godavari")
    dup_d = DistrictMaster.objects.create(state=zed_dup, district_name="Hilltop")              # under the duplicate
    old_t = TalukaMaster.objects.create(state=zed, district=kum, taluka_name="hasanparthy")

    owner = User.objects.create(username=f"b36_{T}", email=f"b36{T}@x.test", mobile="36" + str(random.randint(10**7, 10**8 - 1)),
                                role=Role.objects.get_or_create(name="Admin", defaults={"is_active": True})[0])
    org = Organization.objects.create(organization_name=f"B36 {T}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    branch = Branch.objects.create(organization=org, name="Main", state=zed_dup)                # link to the duplicate

    rows = [
        # pin, office, type, district, state
        ("981001", "Alpha B.O", "BO", "KUMURAM BHEEM", ZED),
        ("981001", "Beta B.O", "BO", "KUMURAM BHEEM", ZED),
        ("981001", "Gamma S.O", "PO", "KUMURAM BHEEM", ZED),
        ("981002", "Delta B.O", "BO", "WEST GODAVARI", ZED),
        ("981003", "Eps B.O", "BO", "EAST GODAVARI", ZED),
        ("981004", "Zeta B.O", "BO", "HILLTOP", ZED),
        ("982001", "Eta B.O", "BO", "RIVERSIDE", QOR),
        ("983001", "Theta B.O", "BO", "CAPITAL", NEW),
    ]
    old = [
        ("Alpha B.O", "981001", "Sirpur (T)"), ("Beta B.O", "981001", "Sirpur(t)"),
        ("Gamma S.O", "981001", "Hasanaparthy Mandal"), ("Delta B.O", "981002", "Geesugonda Mandal"),
        ("Eps B.O", "981003", "Kakinada Rural"), ("Zeta B.O", "981004", "Peak"),
        ("Eta B.O", "982001", "Riverside"), ("Theta B.O", "983001", "Capital"),
    ]
    new_csv, old_csv = os.path.join(tmp, "new.csv"), os.path.join(tmp, "old.csv")
    with open(new_csv, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(HEADER)
        for pin, off, typ, dist, st in rows:
            w.writerow(["C", "R", "D", off, pin, typ, "Delivery", dist, st, "19.1", "79.1"])
    with open(old_csv, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(OLD_HEADER)
        for off, pin, tal in old:
            w.writerow([off, pin, "B.O", "Delivery", "D", "R", "C", tal, "X", "X", "NA", "NA", "NA"])
    report = os.path.join(tmp, "report.csv")

    def imp(**kw):
        out = StringIO()
        call_command("import_pincodes", offices=new_csv, talukas=old_csv, report=report, stdout=out, **kw)
        rep = list(csv.DictReader(open(report))) if os.path.exists(report) else []
        return out.getvalue(), rep

    # ---------- dry run
    n_states, n_dist, n_tal = StateMaster.objects.count(), DistrictMaster.objects.count(), TalukaMaster.objects.count()
    pins_before = PincodeOffice.objects.count()
    out, rep = imp(dry_run=True)
    check("dry run: report written, masters and pincodes unchanged",
          any(r["action"] == "CREATED" for r in rep) and StateMaster.objects.count() == n_states
          and DistrictMaster.objects.count() == n_dist and TalukaMaster.objects.count() == n_tal
          and PincodeOffice.objects.count() == pins_before
          and StateMaster.objects.get(id=zed.id).state_name == f"zedland  {T.upper()}", out)

    # ---------- real import (duplicates only reported)
    os.remove(report)
    out, rep = imp()
    acts = {(r["action"], r["level"], r["name"]) for r in rep}
    zed.refresh_from_db()
    check("state matched despite case / spaces (same id); not renamed while an unmerged duplicate holds the name",
          zed.state_name == f"zedland  {T.upper()}" and ("RENAME_SKIPPED", "state", zed_name) in acts
          and PincodeOffice.objects.filter(state=zed).exists(), (zed.state_name, rep[:3]))
    check("duplicate state reported, not merged (no --merge-duplicates)",
          StateMaster.objects.filter(id=zed_dup.id).exists() and any(r["action"] == "DUPLICATE" for r in rep))
    qor.refresh_from_db()
    check("inactive state re-activated, not duplicated", qor.is_active and
          StateMaster.objects.filter(state_name__iexact=qor_name).count() == 1)
    new = StateMaster.objects.filter(state_name=new_name).first()
    check("missing state created with a unique code", new is not None and new.state_code
          and StateMaster.objects.filter(state_code=new.state_code).count() == 1, new and new.state_code)
    kum.refresh_from_db()
    check("district close spelling (Kumram ~ Kumuram) matched: same id, official name",
          kum.district_name == "Kumuram Bheem" and DistrictMaster.objects.filter(state=zed).filter(
              district_name__icontains="bheem").count() == 1, kum.district_name)
    check("East / West Godavari never merged: West created, East kept",
          DistrictMaster.objects.filter(state=zed, district_name="West Godavari").exists()
          and DistrictMaster.objects.get(id=east.id).district_name == "East Godavari")
    tal = list(TalukaMaster.objects.filter(district=kum).values_list("taluka_name", flat=True))
    check("talukas: 'Sirpur (T)' / 'Sirpur(t)' one row; 'Mandal' dropped; close spelling joined the old row",
          sorted(tal) == ["Hasanaparthy", "Sirpur (T)"] or sorted(tal) == ["Hasanparthy", "Sirpur (T)"], tal)
    check("existing taluka row reused (same id)", TalukaMaster.objects.filter(id=old_t.id, district=kum).exists())
    o = PincodeOffice.objects.select_related("state", "district", "taluka").get(office_name="Alpha B.O")
    check("post office linked to the master rows", o.state_id == zed.id and o.district_id == kum.id
          and o.taluka.taluka_name == "Sirpur (T)")
    check("taluka created under its current district", PincodeOffice.objects.get(office_name="Delta B.O").taluka.district.district_name
          == "West Godavari")

    # ---------- re-import adds nothing
    out, rep = imp()
    check("re-import: nothing created", not any(r["action"] == "CREATED" for r in rep)
          and StateMaster.objects.count() == n_states + 1 and "Districts:" in out, out)

    # ---------- keep-names
    DistrictMaster.objects.filter(id=kum.id).update(district_name="KUMURAM BHEEM")
    imp(keep_names=True)
    check("--keep-names: matched rows keep their spelling",
          DistrictMaster.objects.get(id=kum.id).district_name == "KUMURAM BHEEM")

    # ---------- merge duplicates
    out, rep = imp(merge_duplicates=True)
    branch.refresh_from_db()
    zed.refresh_from_db()
    check("--merge-duplicates: extra state removed, links (branch, districts) moved, kept row gets the official name",
          not StateMaster.objects.filter(id=zed_dup.id).exists() and branch.state_id == zed.id
          and zed.state_name == zed_name and DistrictMaster.objects.get(id=kum.id).district_name == "Kumuram Bheem"
          and DistrictMaster.objects.get(id=dup_d.id).state_id == zed.id
          and any(r["action"] == "MERGED" for r in rep), rep[:4])
    hill = DistrictMaster.objects.filter(state=zed, district_name__iexact="hilltop")
    check("merged district not duplicated by the import", hill.count() == 1, list(hill.values_list("id", flat=True)))

    # ---------- lookup ids
    c = APIClient()
    c.force_authenticate(owner)
    r = c.post("/location_master/pincode/lookup/", {"pincode": "981001"}, format="json").json()["data"]
    check("lookup: state / district / taluka ids from the masters",
          r["state_id"] == zed.id and r["district_id"] == kum.id
          and r["district_options"] == [{"id": kum.id, "name": "Kumuram Bheem"}]
          and {t["name"] for t in r["taluka_options"]} == set(tal) and all(t["district_id"] == kum.id for t in r["taluka_options"])
          and r["post_offices"][0]["taluka_id"], r)
    r = c.post("/location_master/pincode/search/", {"search": "981", "state_id": zed.id}, format="json").json()
    check("search by state id (foreign key)", {x["pincode"] for x in r["data"]} == {"981001", "981002", "981003", "981004"}
          and r["data"][0]["state_id"] == zed.id, r)

    # ---------- create APIs refuse duplicates
    su = User.objects.create(username=f"b36s_{T}", email=f"b36s{T}@x.test", mobile="37" + str(random.randint(10**7, 10**8 - 1)),
                             role=owner.role, is_superuser=True)
    cs = APIClient()
    cs.force_authenticate(su)
    s = cs.post("/location_master/states/create/", {"state_code": code(), "state_name": f"  ZEDLAND   {T} "}, format="json")
    check("states/create: same name in other case / spacing refused", s.status_code == 400, s.json())
    s = cs.post("/location_master/districts/create/", {"state_id": zed.id, "district_name": "kumuram  bheem"}, format="json")
    check("districts/create: duplicate in the state refused", s.status_code == 400 and "district_name" in s.json()["errors"], s.json())
    s = cs.post("/location_master/districts/create/", {"state_id": zed.id, "district_name": "Fresh District"}, format="json")
    check("districts/create works (state_id now accepted)", s.status_code == 201
          and DistrictMaster.objects.filter(state=zed, district_name="Fresh District").exists(), s.json())
    s = cs.post("/location_master/talukas/create/", {"district_id": kum.id, "taluka_name": "SIRPUR (t)"}, format="json")
    check("talukas/create: duplicate in the district refused", s.status_code == 400 and "taluka_name" in s.json()["errors"], s.json())
    s = cs.post("/location_master/talukas/create/", {"district_id": kum.id, "taluka_name": "Brandnew"}, format="json")
    check("talukas/create works (district_id now accepted, state set from district)", s.status_code == 201
          and TalukaMaster.objects.get(district=kum, taluka_name="Brandnew").state_id == zed.id, s.json())


def main():
    tmp = tempfile.mkdtemp(prefix="b36_")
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
    print(f"\nBatch 36: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
