"""
Batch 43 checks: export_location_master command (xlsx / csv, default folder backend/data/outputs), and the
super admin APIs: post office list / detail / create / update / delete, export download, correction import
(preview, confirm, errors block saving, never deletes, new parents by name). Everything is rolled back;
files go to a temporary folder that is deleted afterwards.

    python manage.py shell -c "exec(open('scripts/test_batch43.py').read())"
"""
import csv
import io
import os
import shutil
import sys
import tempfile
import traceback
from decimal import Decimal
from io import StringIO

from unittest import mock
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from rest_framework.test import APIClient

from app.accounts.models import Role, User
from django.core.management.base import CommandError
from django.db import transaction

from app.location_master.models import DistrictMaster, PincodeOffice, StateMaster, TalukaMaster

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def run(*args):
    out = StringIO()
    call_command("export_location_master", *args, stdout=out)
    return out.getvalue()


def read_csv(path):
    with open(path, encoding="utf-8-sig", newline="") as fh:
        return list(csv.reader(fh))


def post(c, url, data=None, fmt="json"):
    r = c.post("/" + url, data or {}, format=fmt)
    if r.get("Content-Disposition"):
        return r.status_code, r
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def csv_upload(name, rows):
    buf = StringIO()
    csv.writer(buf).writerows(rows)
    return SimpleUploadedFile(name, buf.getvalue().encode("utf-8-sig"), content_type="text/csv")


def api_tests(st, st_off, di, di_off, ta, po, po2):
    tag = uuid4().hex[:6]
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    su = User.objects.create(username=f"b43su{tag}", email=f"b43su{tag}@x.test", mobile=f"43{tag[:4]}0001"[:10],
                             role=role, is_superuser=True)
    plain = User.objects.create(username=f"b43u{tag}", email=f"b43u{tag}@x.test", mobile=f"43{tag[:4]}0002"[:10],
                                role=role)
    CS, CU = APIClient(), APIClient()
    CS.force_authenticate(su)
    CU.force_authenticate(plain)
    B = "location_master/"
    ta2 = TalukaMaster.objects.create(state=st, district=di, taluka_name="Zz Patan")

    # ---- access
    s, _ = post(CU, B + "pincode/list/", {})
    check("api: non super admin refused", s == 403, s)

    # ---- list
    s, body = post(CS, B + "pincode/list/", {"state_id": st.id})
    check("list: filtered by state, paged", s == 200 and body["pagination"]["total"] == 1
          and body["data"][0]["taluka_name"] == "Zz Karad", body)
    s, body = post(CS, B + "pincode/list/", {"pincode": "9990", "unlinked": "taluka"})
    check("list: unlinked filter", s == 200 and [r["pincode"] for r in body["data"]] == ["999002"], body)
    s, body = post(CS, B + "pincode/list/", {"search": "kodoli"})
    check("list: search locality", s == 200 and any(r["id"] == po.id for r in body["data"]), body)
    s, body = post(CS, B + "pincode/list/", {"unlinked": "village"})
    check("list: bad unlinked value 400", s == 400, body)
    s, body = post(CS, B + "pincode/list/", {"page_size": 999, "pincode": "9990"})
    check("list: page_size capped 200", body.get("pagination", {}).get("page_size") == 200, body)

    # ---- detail
    s, body = post(CS, B + "pincode/detail/", {"id": po.id})
    check("detail", s == 200 and body["data"]["district_name"] == "Zz Satara", body)

    # ---- create
    s, body = post(CS, B + "pincode/create/", {"pincode": "999001", "office_name": "zz kodoli  b.o"})
    check("create: duplicate name in same pincode refused", s == 400 and "office_name" in body.get("errors", {}), body)
    s, body = post(CS, B + "pincode/create/", {"pincode": "099001", "office_name": "X"})
    check("create: bad pincode", s == 400 and "pincode" in body.get("errors", {}), body)
    s, body = post(CS, B + "pincode/create/", {"pincode": "999003", "office_name": "Zz Wadi B.O", "taluka_id": ta2.id,
                                               "latitude": 17.5, "longitude": 74.1, "state_id": st_off.id})
    new = body.get("data") or {}
    check("create: links follow taluka, locality derived", s == 201 and new.get("district_id") == di.id
          and new.get("state_id") == st.id and new.get("locality") == "Zz Wadi" and new.get("office_type") == "BO", body)
    s, body = post(CS, B + "pincode/create/", {"pincode": "999004", "office_name": "Zz Far", "latitude": 95})
    check("create: latitude range", s == 400 and "latitude" in body.get("errors", {}), body)

    # ---- update
    s, body = post(CS, B + "pincode/update/", {"id": po2.id, "taluka_id": ta.id, "locality": "Zz Orphan Village",
                                               "office_type": "Sub office", "is_delivery": False})
    d = body.get("data") or {}
    check("update: link + locality + type label", s == 200 and d.get("taluka_id") == ta.id and d.get("state_id") == st.id
          and d.get("office_type") == "PO" and d.get("is_delivery") is False
          and set(body.get("changed", [])) >= {"taluka", "district", "state", "locality"}, body)
    s, body = post(CS, B + "pincode/update/", {"id": po2.id, "taluka_id": None, "district_id": di.id})
    d = body.get("data") or {}
    check("update: unlink taluka keeps district", s == 200 and d.get("taluka_id") is None and d.get("district_id") == di.id, body)
    s, body = post(CS, B + "pincode/update/", {"id": po2.id, "taluka_id": 99999999})
    check("update: unknown taluka 400", s == 400 and "taluka_id" in body.get("errors", {}), body)
    s, body = post(CS, B + "pincode/update/", {"id": po2.id, "locality": "Zz Orphan Village"})
    check("update: no change", s == 200 and body.get("changed") == [], body)
    s, body = post(CS, B + "pincode/update/", {"id": po2.id})
    check("update: nothing to change 400", s == 400, body)

    # ---- delete
    s, body = post(CS, B + "pincode/delete/", {"id": new.get("id")})
    check("delete", s == 200 and not PincodeOffice.objects.filter(id=new.get("id")).exists(), body)
    s, body = post(CS, B + "pincode/delete/", {"id": new.get("id")})
    check("delete: missing 404", s == 404, body)

    # ---- export
    s, r = post(CS, B + "export/", {"state_id": st.id})
    ok = s == 200 and "spreadsheetml" in r["Content-Type"] and f"state{st.id}" in r["Content-Disposition"]
    check("export: xlsx for a state", ok, getattr(r, "status_code", r))
    if ok:
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(r.content), read_only=True)
        rows = [list(x) for x in wb["Pincodes"].iter_rows(values_only=True)]
        check("export: xlsx rows only that state", len(rows) == 3 and all(x[11] == st.id for x in rows[1:]), rows)
    s, r = post(CS, B + "export/", {"format": "csv", "part": "talukas", "state_id": st.id})
    ok = s == 200 and "text/csv" in r["Content-Type"]
    text_ = b"".join(r.streaming_content).decode("utf-8-sig") if ok else ""
    check("export: csv stream", ok and "Zz Karad" in text_ and "Zz Patan" in text_, text_[:200])
    with mock.patch("django.conf.settings.LOCATION_EXPORT_XLSX_MAX_ROWS", 1, create=True):
        s, body = post(CS, B + "export/", {})
    check("export: xlsx limit refused with hint", s == 400 and "csv" in body.get("message", ""), body)
    s, body = post(CS, B + "export/", {"parts": ["villages"]})
    check("export: bad parts 400", s == 400, body)

    # ---- import: preview (rename taluka, new district + new taluka by name, new post office, unchanged row)
    up = lambda: csv_upload("talukas.csv", [
        ["taluka_id", "taluka_name", "district_id", "district_name", "state_id", "state_name", "is_active"],
        [ta.id, "Zz Karad City", di.id, "Zz Satara", st.id, "Zz Test State", "Yes"],
        [ta2.id, "Zz Patan", di.id, "Zz Satara", st.id, "Zz Test State", "Yes"],
    ])
    s, body = post(CS, B + "import/", {"file": up()}, fmt="multipart")
    rep = body.get("data") or {}
    check("import preview: counts", s == 200 and rep.get("applied") is False
          and rep["counts"]["talukas"] == {"created": 0, "updated": 1, "unchanged": 1, "errors": 0}, body)
    ta.refresh_from_db()
    check("import preview: nothing saved", ta.taluka_name == "Zz Karad")
    s, body = post(CS, B + "import/", {"file": up(), "confirm": "true"}, fmt="multipart")
    ta.refresh_from_db()
    check("import confirm: saved", s == 200 and body["data"]["applied"] and ta.taluka_name == "Zz Karad City", body)

    # ---- xlsx import with several sheets: new district + taluka (by name) + post office (by names)
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws.append(["anything"])
    w2 = wb.create_sheet("Districts")
    w2.append(["district_id", "district_name", "state_id", "state_name", "is_active"])
    w2.append([None, "Zz Kolhapur", None, "zz test state", "Yes"])
    w3 = wb.create_sheet("Talukas")
    w3.append(["taluka_id", "taluka_name", "district_id", "district_name", "state_id", "state_name", "is_active"])
    w3.append([None, "Zz Panhala", None, "Zz Kolhapur", None, "Zz Test State", "Yes"])
    w4 = wb.create_sheet("Pincodes")
    w4.append(exporter_headers())
    w4.append([None, "999010", "Zz Kodoli B.O", "", "BO", "", "Yes", None, "Zz Panhala", None, "Zz Kolhapur", None,
               "Zz Test State", "", "", "", "", 16.9, 74.2])
    buf = io.BytesIO()
    wb.save(buf)
    mk = lambda: SimpleUploadedFile("fix.xlsx", buf.getvalue())
    s, body = post(CS, B + "import/", {"file": mk(), "confirm": True}, fmt="multipart")
    rep = body.get("data") or {}
    nd = DistrictMaster.objects.filter(state=st, district_name="Zz Kolhapur").first()
    npo = PincodeOffice.objects.filter(pincode="999010").select_related("taluka").first()
    check("import xlsx: new district, taluka and office by names", s == 200 and rep.get("applied") and nd is not None
          and npo is not None and npo.taluka.taluka_name == "Zz Panhala" and npo.district_id == nd.id
          and npo.locality == "Zz Kodoli", body)

    # ---- errors block saving; never deletes
    before = PincodeOffice.objects.count()
    bad = csv_upload("pincodes.csv", [
        ["id", "pincode", "office_name", "taluka_id", "taluka_name", "district_id", "district_name", "state_id", "state_name"],
        [po.id, "999001", "Zz Kodoli Renamed B.O", "", "", "", "", "", ""],
        ["", "12345", "Zz Bad", "", "", "", "", "", ""],
        [99999999, "999001", "Zz Ghost", "", "", "", "", "", ""],
        ["", "999011", "Zz New", "", "Zz Nowhere", "", "Zz Satara", "", "Zz Test State"],
    ])
    s, body = post(CS, B + "import/", {"file": bad, "confirm": "true"}, fmt="multipart")
    po.refresh_from_db()
    fields = {(e["row"], e["field"]) for e in body.get("errors", [])}
    check("import errors: 400, listed with row + field", s == 400 and {(3, "pincode"), (4, "id"), (5, "taluka_name")} <= fields, body)
    check("import errors: nothing saved (valid row too)", po.office_name == "Zz Kodoli B.O" and PincodeOffice.objects.count() == before)
    s, body = post(CS, B + "import/", {"file": csv_upload("x.csv", [["a", "b"], [1, 2]])}, fmt="multipart")
    check("import: unknown file layout 400", s == 400, body)
    with mock.patch("django.conf.settings.LOCATION_IMPORT_MAX_ROWS", 1, create=True):
        s, body = post(CS, B + "import/", {"file": up()}, fmt="multipart")
    check("import: row limit", s == 400 and "at most" in body.get("message", ""), body)
    s, body = post(CS, B + "import/", {}, fmt="multipart")
    check("import: file required", s == 400 and "file" in body.get("errors", {}), body)
    # duplicate inside a file: second row with same name in same district
    dup = csv_upload("talukas.csv", [
        ["taluka_id", "taluka_name", "district_id", "district_name", "state_id", "state_name"],
        ["", "Zz Wai", di.id, "", "", ""], ["", "zz  WAI", di.id, "", "", ""]])
    s, body = post(CS, B + "import/", {"file": dup}, fmt="multipart")
    check("import: duplicate within the file caught", s == 400 and body["data"]["counts"]["talukas"]["errors"] == 1, body)


def exporter_headers():
    from app.location_master.exporter import HEADERS
    return HEADERS["pincodes"]


tmp = tempfile.mkdtemp(prefix="b43_")
try:
    with transaction.atomic():
        code = uuid4().hex[:4].upper()
        # the live MySQL table has state_code NOT NULL + UNIQUE
        st = StateMaster.objects.create(state_name="Zz Test State", state_code="Z" + code)
        st_off = StateMaster.objects.create(state_name="Zz Old State", state_code="Y" + code, is_active=False)
        di = DistrictMaster.objects.create(state=st, district_name="Zz Satara")
        di_off = DistrictMaster.objects.create(state=st, district_name="Zz Closed", is_active=False)
        ta = TalukaMaster.objects.create(state=st, district=di, taluka_name="Zz Karad")
        po = PincodeOffice.objects.create(pincode="999001", office_name="Zz Kodoli B.O", locality="Zz Kodoli",
                                          office_type="BO", state=st, district=di, taluka=ta,
                                          latitude=Decimal("17.700001"), longitude=Decimal("74.000002"))
        po2 = PincodeOffice.objects.create(pincode="999002", office_name="Zz Orphan S.O", office_type="PO")

        # ---- CSV, all parts, active only
        folder = os.path.join(tmp, "csv")
        out = run("--format", "csv", "--out", folder)
        files = sorted(os.listdir(folder))
        check("csv: 4 files", files == ["districts.csv", "pincodes.csv", "states.csv", "talukas.csv"], files)
        states = read_csv(os.path.join(folder, "states.csv"))
        names = [r[2] for r in states[1:]]
        check("csv: header", states[0][:3] == ["state_id", "state_code", "state_name"], states[0])
        check("csv: active state exported", "Zz Test State" in names)
        check("csv: inactive state skipped by default", "Zz Old State" not in names)
        dis = read_csv(os.path.join(folder, "districts.csv"))
        row = next(r for r in dis if r[1] == "Zz Satara")
        check("csv: district carries state id + name", row[2] == str(st.id) and row[3] == "Zz Test State", row)
        check("csv: inactive district skipped", not any(r[1] == "Zz Closed" for r in dis))
        tal = read_csv(os.path.join(folder, "talukas.csv"))
        row = next(r for r in tal if r[1] == "Zz Karad")
        check("csv: taluka carries district + state", row[2:6] == [str(di.id), "Zz Satara", str(st.id), "Zz Test State"], row)
        pin = read_csv(os.path.join(folder, "pincodes.csv"))
        h = pin[0]
        row = next(r for r in pin if r[1] == "999001")
        check("csv: pincode linked names", row[h.index("taluka_name")] == "Zz Karad"
              and row[h.index("district_name")] == "Zz Satara" and row[h.index("state_name")] == "Zz Test State", row)
        check("csv: office type label", row[h.index("office_type_label")] == "Branch office", row)
        check("csv: lat/long", row[h.index("latitude")] == "17.700001" and row[h.index("longitude")] == "74.000002", row)
        row2 = next(r for r in pin if r[1] == "999002")
        check("csv: unlinked pincode blanks", row2[h.index("state_name")] == "" and row2[h.index("taluka_id")] == "", row2)
        check("csv: row counts printed", "pincodes" in out and "rows" in out, out)
        with open(os.path.join(folder, "states.csv"), "rb") as fh:
            check("csv: utf-8 BOM for Excel", fh.read(3) == b"\xef\xbb\xbf")

        # ---- CSV include inactive + only
        folder2 = os.path.join(tmp, "csv2")
        run("--format", "csv", "--out", folder2, "--only", "states,districts", "--include-inactive")
        check("only: 2 files", sorted(os.listdir(folder2)) == ["districts.csv", "states.csv"], os.listdir(folder2))
        names = [r[2] for r in read_csv(os.path.join(folder2, "states.csv"))[1:]]
        check("include-inactive: inactive state present", "Zz Old State" in names)
        dis = read_csv(os.path.join(folder2, "districts.csv"))
        r = next((r for r in dis if r[1] == "Zz Closed"), None)
        check("include-inactive: is_active No", r is not None and r[4] == "No", r)

        # ---- bad part
        try:
            run("--only", "villages")
            check("bad part refused", False, "no error")
        except CommandError as e:
            check("bad part refused", "villages" in str(e), str(e))

        # ---- XLSX
        try:
            from openpyxl import load_workbook
            path = os.path.join(tmp, "x", "loc")      # no extension, missing folder
            out = run("--out", path)
            real = path + ".xlsx"
            check("xlsx: file created (.xlsx added, folder made)", os.path.isfile(real), out)
            wb = load_workbook(real, read_only=True)
            check("xlsx: sheets", wb.sheetnames == ["Summary", "States", "Districts", "Talukas", "Pincodes"], wb.sheetnames)
            prow = [list(r) for r in wb["Pincodes"].iter_rows(values_only=True)]
            hh = prow[0]
            r = next(r for r in prow if r[1] == "999001")
            check("xlsx: pincode row", r[hh.index("taluka_name")] == "Zz Karad" and r[hh.index("latitude")] == 17.700001, r)
            srow = [list(r) for r in wb["Summary"].iter_rows(values_only=True)]
            pc = next(r for r in srow if r and r[0] == "Pincodes")
            check("xlsx: summary count", pc[1] == PincodeOffice.objects.count(), pc)
            check("xlsx: header styled row first", hh[0] == "id" and hh[1] == "pincode", hh)
            wb.close()
        except ImportError:
            check("xlsx: openpyxl installed", False, "openpyxl missing")

        check("db unchanged by export", PincodeOffice.objects.filter(pincode__startswith="9990").count() == 2)

        # ---- default folder backend/data/outputs (BASE_DIR patched to tmp)
        from django.conf import settings as dj
        with mock.patch.object(dj, "BASE_DIR", tmp):
            run("--only", "states")
            outdir = os.path.join(tmp, "data", "outputs")
            made = os.listdir(outdir) if os.path.isdir(outdir) else []
            check("default output in data/outputs", any(f.startswith("location_master_") and f.endswith(".xlsx")
                                                         for f in made), made)
            run("--only", "states", "--out", "named.xlsx")
            check("relative --out goes under data/outputs", os.path.isfile(os.path.join(outdir, "named.xlsx")))

        api_tests(st, st_off, di, di_off, ta, po, po2)
        raise Rollback
except Rollback:
    pass
except Exception:
    traceback.print_exc()
    RESULTS.append(("unexpected error", False))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\nBatch 43: {passed}/{len(RESULTS)} passed")
if passed != len(RESULTS):
    sys.exit(1)
