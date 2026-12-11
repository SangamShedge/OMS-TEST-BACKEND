"""
Pincode directory helpers (batch 35): name clean-up, matching to the state / district masters,
the lookup used to auto-fill address forms, and the type-ahead search.
"""
import re
from collections import Counter

from django.db.models import Q

from .models import PincodeOffice

PIN_RE = re.compile(r"^[1-9][0-9]{5}$")
SMALL_WORDS = {"and", "of", "the", "in", "on", "at", "by", "for"}
OFFICE_SUFFIX = re.compile(r"\s*\b(?:B\.?\s?O|S\.?\s?O|H\.?\s?O|G\.?\s?P\.?\s?O|P\.?\s?O)\b\.?\s*(?=$|\()", re.I)
OFFICE_MID = re.compile(r"\s(?:B\.?O|S\.?O|H\.?O)\.?\s")   # 'KOTHARIA SO Rajkot' (upper case only)

# Old / alternate spellings -> the key of today's name (states and renamed districts).
ALIASES = {
    "orissa": "odisha",
    "pondicherry": "puducherry",
    "uttaranchal": "uttarakhand",
    "jammukashmir": "jammuandkashmir",
    "nctofdelhi": "delhi",
    "newdelhi": "delhi",
    "andamanandnicobar": "andamanandnicobarislands",
    "dadranagarhavelianddamananddiu": "dadraandnagarhavelianddamananddiu",
    "dnhanddd": "dadraandnagarhavelianddamananddiu",
    "gurgaon": "gurugram", "mewat": "nuh", "allahabad": "prayagraj", "faizabad": "ayodhya",
    "bangaloreurban": "bengaluruurban", "bangalorerural": "bengalururural",
    "belgaum": "belagavi", "bellary": "ballari", "gulbarga": "kalaburagi", "mysore": "mysuru",
    "shimoga": "shivamogga", "tumkur": "tumakuru", "chikmagalur": "chikkamagaluru",
    "hoshangabad": "narmadapuram", "ahmednagar": "ahilyanagar",
    "osmanabad": "dharashiv", "kumrambheemasifabad": "kumurambheemasifabad",
}


def clean(value):
    """Strip a raw cell; 'NA' / '-' / None -> ''."""
    if value is None:
        return ""
    s = " ".join(str(value).split()).strip("*").strip()
    return "" if s.upper() in {"NA", "N/A", "NULL", "NONE", "-"} else s


def _cap(word):
    return "-".join(p[:1].upper() + p[1:].lower() if p else p for p in word.split("-"))


def display_name(value):
    """'KUMURAM BHEEM ASIFABAD' -> 'Kumuram Bheem Asifabad'; mixed-case input is kept."""
    s = clean(value)
    if not s:
        return ""
    if s != s.upper() and s != s.lower():
        return s
    out = []
    for i, w in enumerate(s.split(" ")):
        lw = w.lower()
        if i and lw in SMALL_WORDS:
            out.append(lw)
        elif w.startswith("(") and len(w) > 1:
            out.append("(" + _cap(w[1:]))
        else:
            out.append(_cap(w))
    return " ".join(out)


def locality_of(office_name):
    """'Gumma S.O (Adilabad)' -> 'Gumma (Adilabad)', 'Kothimir B.O' -> 'Kothimir'."""
    s = OFFICE_MID.sub(" ", OFFICE_SUFFIX.sub(" ", clean(office_name)))
    return " ".join(s.split())


def key(value):
    s = clean(value).lower().replace("&", "and")
    s = re.sub(r"[^a-z0-9]", "", s)
    if s.startswith("the"):
        s = s[3:]
    return ALIASES.get(s, s)


def _ordered(values):
    """Distinct non-empty values, most common first; spellings that differ only in case / spaces /
    punctuation ('Sirpur (T)' vs 'Sirpur(t)') count as one, shown in their most common form."""
    groups = {}
    for v in values:
        if v:
            groups.setdefault(key(v), Counter())[v] += 1
    ranked = sorted(groups.values(), key=lambda c: -sum(c.values()))
    return [c.most_common(1)[0][0] for c in ranked]


TYPE_ORDER = {"HO": 0, "PO": 1, "BO": 2}


def _first(rows, attr):
    """Most common related row (state / district) among the offices."""
    c = Counter(getattr(r, attr + "_id") for r in rows if getattr(r, attr + "_id"))
    if not c:
        return None
    wanted = c.most_common(1)[0][0]
    return next(getattr(r, attr) for r in rows if getattr(r, attr + "_id") == wanted)


def lookup(pincode):
    """Everything known for one pincode, or None when it is not in the directory."""
    rows = list(PincodeOffice.objects.filter(pincode=pincode).select_related("state", "district", "taluka"))
    if not rows:
        return None
    rows.sort(key=lambda r: (TYPE_ORDER.get(r.office_type, 3), not r.is_delivery, r.locality))
    state, district = _first(rows, "state"), _first(rows, "district")
    lat = lon = None
    for r in rows:
        if r.latitude is not None and r.longitude is not None:
            lat, lon = float(r.latitude), float(r.longitude)
            break
    talukas = {}
    for r in rows:
        if r.taluka_id:
            t = talukas.setdefault(r.taluka_id, [r.taluka, 0])
            t[1] += 1
    taluka_rows = [t for t, _ in sorted(talukas.values(), key=lambda x: (-x[1], x[0].taluka_name))]
    districts = {}
    for r in rows:
        if r.district_id:
            districts.setdefault(r.district_id, [r.district, 0])[1] += 1
    district_rows = [d for d, _ in sorted(districts.values(), key=lambda x: -x[1])]
    localities = []
    for r in sorted(rows, key=lambda r: (not r.is_delivery, r.locality)):
        if r.locality and r.locality not in localities:
            localities.append(r.locality)
    return {
        "found": True,
        "pincode": pincode,
        "state": state.state_name if state else "",
        "state_id": state.id if state else None,
        "district": district.district_name if district else "",
        "district_id": district.id if district else None,
        "districts": [d.district_name for d in district_rows],
        "district_options": [{"id": d.id, "name": d.district_name} for d in district_rows],
        "talukas": [t.taluka_name for t in taluka_rows],
        "taluka_options": [{"id": t.id, "name": t.taluka_name, "district_id": t.district_id} for t in taluka_rows],
        "cities": _ordered([r.head_office for r in rows] + [r.locality for r in rows if r.office_type == "HO"]),
        "localities": localities,
        "post_offices": [{
            "name": r.office_name, "locality": r.locality, "office_type": r.office_type,
            "office_type_label": r.get_office_type_display(), "is_delivery": r.is_delivery,
            "taluka": r.taluka.taluka_name if r.taluka_id else "", "taluka_id": r.taluka_id,
            "head_office": r.head_office,
            "district": r.district.district_name if r.district_id else "", "district_id": r.district_id,
        } for r in rows],
        "latitude": lat,
        "longitude": lon,
    }


FIELDS = {"pincode": "pincode", "locality": "locality", "taluka__taluka_name": "taluka",
          "district__district_name": "district", "state__state_name": "state",
          "taluka_id": "taluka_id", "district_id": "district_id", "state_id": "state_id"}


def _rows(qs, order, limit):
    out = []
    for r in qs.values(*FIELDS).order_by(*order).distinct()[:limit]:
        out.append({FIELDS[k]: (v if v is not None or k.endswith("_id") else "") for k, v in r.items()})
    return out


def search(term, state_obj=None, limit=20):
    qs = PincodeOffice.objects.all()
    if state_obj is not None:
        qs = qs.filter(state=state_obj)
    if term.isdigit():
        return "pincode", _rows(qs.filter(pincode__startswith=term), ("pincode", "locality"), limit)
    found = _rows(qs.filter(locality__istartswith=term), ("locality", "pincode"), limit)
    if len(found) < limit:
        seen = {tuple(r.values()) for r in found}
        more = _rows(qs.filter(Q(locality__icontains=term) | Q(taluka__taluka_name__icontains=term))
                     .exclude(locality__istartswith=term), ("locality", "pincode"), limit * 2)
        for r in more:
            t = tuple(r.values())
            if t not in seen:
                found.append(r)
                seen.add(t)
            if len(found) >= limit:
                break
    return "name", found
