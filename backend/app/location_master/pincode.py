"""
Pincode directory helpers (batch 35): name clean-up, matching to the state / district masters,
the lookup used to auto-fill address forms, and the type-ahead search.
"""
import re
from collections import Counter

from django.db.models import Q

from .models import DistrictMaster, PincodeOffice, StateMaster

PIN_RE = re.compile(r"^[1-9][0-9]{5}$")
SMALL_WORDS = {"and", "of", "the", "in", "on", "at", "by", "for"}
OFFICE_SUFFIX = re.compile(r"\s*\b(?:B\.?\s?O|S\.?\s?O|H\.?\s?O|G\.?\s?P\.?\s?O|P\.?\s?O)\b\.?\s*(?=$|\()", re.I)
OFFICE_MID = re.compile(r"\s(?:B\.?O|S\.?O|H\.?O)\.?\s")   # 'KOTHARIA SO Rajkot' (upper case only)

# Old / alternate spellings -> the key of today's name.
STATE_ALIASES = {
    "orissa": "odisha",
    "pondicherry": "puducherry",
    "uttaranchal": "uttarakhand",
    "jammukashmir": "jammuandkashmir",
    "nctofdelhi": "delhi",
    "newdelhi": "delhi",
    "andamanandnicobar": "andamanandnicobarislands",
    "dadranagarhavelianddamananddiu": "dadraandnagarhavelianddamananddiu",
    "dnhanddd": "dadraandnagarhavelianddamananddiu",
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
    return STATE_ALIASES.get(s, s)


def state_index():
    return {key(s.state_name): s for s in StateMaster.objects.filter(is_active=True)}


def match_state(name, index=None):
    index = state_index() if index is None else index
    return index.get(key(name))


def match_district(state, name):
    if not state or not name:
        return None
    k = key(name)
    for d in DistrictMaster.objects.filter(state=state, is_active=True):
        if key(d.district_name) == k:
            return d
    return None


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


def lookup(pincode):
    """Everything known for one pincode, or None when it is not in the directory."""
    rows = list(PincodeOffice.objects.filter(pincode=pincode))
    if not rows:
        return None
    rows.sort(key=lambda r: (TYPE_ORDER.get(r.office_type, 3), not r.is_delivery, r.locality))
    states = _ordered(r.state for r in rows)
    districts = _ordered(r.district for r in rows)
    state_name = states[0] if states else ""
    district_name = districts[0] if districts else ""
    state = match_state(state_name) if state_name else None
    district = match_district(state, district_name)
    lat = lon = None
    for r in rows:
        if r.latitude is not None and r.longitude is not None:
            lat, lon = float(r.latitude), float(r.longitude)
            break
    cities = _ordered([r.head_office for r in rows] + [r.locality for r in rows if r.office_type == "HO"])
    localities = []
    for r in sorted(rows, key=lambda r: (not r.is_delivery, r.locality)):
        if r.locality and r.locality not in localities:
            localities.append(r.locality)
    return {
        "found": True,
        "pincode": pincode,
        "state": state_name,
        "state_id": state.id if state else None,
        "district": district_name,
        "district_id": district.id if district else None,
        "districts": districts,
        "talukas": _ordered(r.taluka for r in rows),
        "cities": cities,
        "localities": localities,
        "post_offices": [{
            "name": r.office_name, "locality": r.locality, "office_type": r.office_type,
            "office_type_label": r.get_office_type_display(), "is_delivery": r.is_delivery,
            "taluka": r.taluka, "head_office": r.head_office, "district": r.district,
        } for r in rows],
        "latitude": lat,
        "longitude": lon,
    }


def states_matching(state_obj):
    """Directory state names that mean the same as a StateMaster row."""
    k = key(state_obj.state_name)
    names = PincodeOffice.objects.values_list("state", flat=True).distinct()
    return [n for n in names if key(n) == k]


FIELDS = ("pincode", "locality", "taluka", "district", "state")


def search(term, state_obj=None, limit=20):
    qs = PincodeOffice.objects.all()
    if state_obj is not None:
        qs = qs.filter(state__in=states_matching(state_obj))
    if term.isdigit():
        found = list(qs.filter(pincode__startswith=term).values(*FIELDS)
                     .order_by("pincode", "locality").distinct()[:limit])
        match = "pincode"
    else:
        found = list(qs.filter(locality__istartswith=term).values(*FIELDS)
                     .order_by("locality", "pincode").distinct()[:limit])
        if len(found) < limit:
            seen = {tuple(r.values()) for r in found}
            more = (qs.filter(Q(locality__icontains=term) | Q(taluka__icontains=term))
                    .exclude(locality__istartswith=term).values(*FIELDS)
                    .order_by("locality", "pincode").distinct()[:limit * 2])
            for r in more:
                t = tuple(r.values())
                if t not in seen:
                    found.append(r)
                    seen.add(t)
                if len(found) >= limit:
                    break
        match = "name"
    return match, found
