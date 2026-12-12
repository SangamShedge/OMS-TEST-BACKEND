"""
Location master export (batch 43), shared by the export_location_master command and the #SU export API.

Each part yields a header row then data rows. Every row carries its own id and the ids AND names of its
parents, so an exported file can be edited and sent back to the correction import (admin_ops.run_import).
Filters (state_id / district_id / taluka_id) narrow every part to that area.
"""
import csv
import io
from datetime import datetime

from django.utils import timezone

from .models import DistrictMaster, PincodeOffice, StateMaster, TalukaMaster

PARTS = ("states", "districts", "talukas", "pincodes")
CHUNK = 5000

HEADERS = {
    "states": ["state_id", "state_code", "state_name", "is_active", "created_at", "updated_at"],
    "districts": ["district_id", "district_name", "state_id", "state_name", "is_active", "created_at", "updated_at"],
    "talukas": ["taluka_id", "taluka_name", "district_id", "district_name", "state_id", "state_name",
                "is_active", "created_at", "updated_at"],
    "pincodes": ["id", "pincode", "office_name", "locality", "office_type", "office_type_label", "is_delivery",
                 "taluka_id", "taluka_name", "district_id", "district_name", "state_id", "state_name",
                 "head_office", "division", "region", "circle", "latitude", "longitude"],
}
WIDTHS = {"states": [9, 10, 28, 9, 17, 17],
          "districts": [11, 28, 9, 26, 9, 17, 17],
          "talukas": [10, 28, 11, 26, 9, 26, 9, 17, 17],
          "pincodes": [9, 8, 32, 28, 6, 14, 9, 9, 24, 11, 24, 8, 22, 22, 20, 18, 18, 11, 11]}


def _yn(v):
    return "Yes" if v else "No"


def _dt(v):
    return timezone.localtime(v).strftime("%Y-%m-%d %H:%M") if v else ""


def querysets(include_inactive=False, state_id=None, district_id=None, taluka_id=None):
    st = StateMaster.objects.all()
    di = DistrictMaster.objects.select_related("state")
    ta = TalukaMaster.objects.select_related("district", "state")
    po = PincodeOffice.objects.select_related("state", "district", "taluka")
    if not include_inactive:
        st, di, ta = st.filter(is_active=True), di.filter(is_active=True), ta.filter(is_active=True)
    if state_id:
        st, di, ta, po = (st.filter(id=state_id), di.filter(state_id=state_id),
                          ta.filter(state_id=state_id), po.filter(state_id=state_id))
    if district_id:
        di, ta, po = di.filter(id=district_id), ta.filter(district_id=district_id), po.filter(district_id=district_id)
        st = st.filter(id__in=DistrictMaster.objects.filter(id=district_id).values("state_id"))
    if taluka_id:
        ta, po = ta.filter(id=taluka_id), po.filter(taluka_id=taluka_id)
        di = di.filter(id__in=TalukaMaster.objects.filter(id=taluka_id).values("district_id"))
        st = st.filter(id__in=TalukaMaster.objects.filter(id=taluka_id).values("state_id"))
    return {
        "states": st.order_by("state_name"),
        "districts": di.order_by("state__state_name", "district_name"),
        "talukas": ta.order_by("state__state_name", "district__district_name", "taluka_name"),
        "pincodes": po.order_by("pincode", "office_name"),
    }


def _row(part, o, types):
    if part == "states":
        return [o.id, o.state_code or "", o.state_name, _yn(o.is_active), _dt(o.created_at), _dt(o.updated_at)]
    if part == "districts":
        return [o.id, o.district_name, o.state_id, o.state.state_name if o.state_id else "",
                _yn(o.is_active), _dt(o.created_at), _dt(o.updated_at)]
    if part == "talukas":
        return [o.id, o.taluka_name, o.district_id, o.district.district_name if o.district_id else "",
                o.state_id, o.state.state_name if o.state_id else "",
                _yn(o.is_active), _dt(o.created_at), _dt(o.updated_at)]
    return [o.id, o.pincode, o.office_name, o.locality, o.office_type, types.get(o.office_type, ""),
            _yn(o.is_delivery),
            o.taluka_id or "", o.taluka.taluka_name if o.taluka_id else "",
            o.district_id or "", o.district.district_name if o.district_id else "",
            o.state_id or "", o.state.state_name if o.state_id else "",
            o.head_office, o.division, o.region, o.circle,
            float(o.latitude) if o.latitude is not None else "",
            float(o.longitude) if o.longitude is not None else ""]


def rows(part, qs):
    """Header row, then one list per record."""
    types = dict(PincodeOffice.OfficeType.choices)
    yield list(HEADERS[part])
    for o in qs.iterator(chunk_size=CHUNK):
        yield _row(part, o, types)


def write_csv(fh, part, qs):
    w = csv.writer(fh)
    n = -1
    for r in rows(part, qs):
        w.writerow(r)
        n += 1
    return n


class _Echo:
    def write(self, value):
        return value


def stream_csv(part, qs):
    """Generator of CSV text chunks (UTF-8 BOM first) for a StreamingHttpResponse."""
    yield "﻿"
    w = csv.writer(_Echo())
    for r in rows(part, qs):
        yield w.writerow(r)


def write_xlsx(target, parts, qsets, note=""):
    """Write a workbook (Summary + one sheet per part) to a path or file object. Returns {part: count}."""
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook(write_only=True)
    bold, fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="0B2A5B")
    summary = wb.create_sheet("Summary")
    counts = {}
    for part in parts:
        ws = wb.create_sheet(part.capitalize())
        for i, wdt in enumerate(WIDTHS[part], start=1):
            ws.column_dimensions[get_column_letter(i)].width = wdt
        ws.freeze_panes = "A2"
        it = rows(part, qsets[part])
        header = []
        for h in next(it):
            c = WriteOnlyCell(ws, value=h)
            c.font, c.fill = bold, fill
            header.append(c)
        ws.append(header)
        n = 0
        for r in it:
            ws.append(r)
            n += 1
        counts[part] = n
    summary.column_dimensions["A"].width = 22
    summary.column_dimensions["B"].width = 34
    summary.append(["My Office HRMS — location master export"])
    summary.append(["Exported at", timezone.localtime().strftime("%Y-%m-%d %H:%M")])
    if note:
        summary.append(["Rows", note])
    summary.append([])
    for part in parts:
        summary.append([part.capitalize(), counts[part]])
    summary.append([])
    summary.append(["Re-import", "Edit cells and upload to import/ (super admin). Leave id blank to add a row. "
                                 "Rows are never deleted by an import."])
    wb.save(target)
    return counts


def xlsx_bytes(parts, qsets, note=""):
    buf = io.BytesIO()
    counts = write_xlsx(buf, parts, qsets, note)
    return buf.getvalue(), counts


def stamp():
    return datetime.now().strftime("%Y%m%d")
