"""
Batch 36: keep the State / District / Taluka masters free of duplicates while the pincode import
links every post office to them.

Matching, level by level (state -> district within its state -> taluka within its district):
  1. same name after normalising (case, spaces, punctuation, '&' = 'and', old names: Orissa = Odisha,
     Gurgaon = Gurugram ...)  -> the existing row
  2. names still unmatched: a close spelling of an existing row or of a row created earlier in the run
     ('Kumram Bheem' ~ 'Kumuram Bheem'), never across direction words (East / West Godavari,
     Bengaluru Urban / Rural, Uttara / Dakshina Kannada)
  3. otherwise a new row
Matched rows keep their id; their name is set to the official one (unless rename=False) and an
inactive row is re-activated. Rows already duplicated in the masters (same normalised name under the
same parent) are reported, or merged with merge=True: every link (employees, payroll, branches,
talukas, post offices ...) is moved to the kept row, then the extra row is deleted.
"""
from collections import Counter
from difflib import SequenceMatcher

from .models import DistrictMaster, StateMaster, TalukaMaster
from .pincode import key

DIRECTION_WORDS = {
    "north", "south", "east", "west", "upper", "lower", "central", "middle", "new", "old", "rural", "urban",
    "dakshina", "dakshin", "uttara", "uttar", "purba", "purbi", "paschim", "pashchim", "paschimi", "pashchimi",
    "i", "ii", "iii", "iv", "1", "2", "3", "4", "metropolitan", "city", "cantonment",
}
FUZZY = {"state": 0.9, "district": 0.88, "taluka": 0.9}

# Standard short codes, used only when a state has to be created (state_code is unique in the database).
STATE_CODES = {
    "andhrapradesh": "AP", "arunachalpradesh": "AR", "assam": "AS", "bihar": "BR", "chhattisgarh": "CG",
    "goa": "GA", "gujarat": "GJ", "haryana": "HR", "himachalpradesh": "HP", "jharkhand": "JH",
    "karnataka": "KA", "kerala": "KL", "madhyapradesh": "MP", "maharashtra": "MH", "manipur": "MN",
    "meghalaya": "ML", "mizoram": "MZ", "nagaland": "NL", "odisha": "OD", "punjab": "PB", "rajasthan": "RJ",
    "sikkim": "SK", "tamilnadu": "TN", "telangana": "TG", "tripura": "TR", "uttarpradesh": "UP",
    "uttarakhand": "UK", "westbengal": "WB", "andamanandnicobarislands": "AN", "chandigarh": "CH",
    "dadraandnagarhavelianddamananddiu": "DH", "delhi": "DL", "jammuandkashmir": "JK", "ladakh": "LA",
    "lakshadweep": "LD", "puducherry": "PY",
}


def _words(name):
    import re
    return set(re.findall(r"[a-z0-9]+", (name or "").lower().replace("&", " and ")))


def close_enough(a, b, level):
    ka, kb = key(a), key(b)
    if not ka or not kb or ka[0] != kb[0]:
        return 0.0
    if (_words(a) & DIRECTION_WORDS) != (_words(b) & DIRECTION_WORDS):
        return 0.0
    r = SequenceMatcher(None, ka, kb).ratio()
    return r if r >= FUZZY[level] else 0.0


def repoint(model, dup, keep):
    """Move every foreign key that points at dup to keep, then delete dup."""
    for rel in model._meta.get_fields(include_hidden=True):
        if rel.auto_created and not rel.concrete and (rel.one_to_many or rel.one_to_one):
            rel.related_model._base_manager.filter(**{rel.field.name: dup}).update(**{rel.field.name: keep})
    dup.delete()


class MasterResolver:
    LEVELS = {
        "state": (StateMaster, "state_name"),
        "district": (DistrictMaster, "district_name"),
        "taluka": (TalukaMaster, "taluka_name"),
    }

    def __init__(self, rename=True, merge=False):
        self.rename, self.merge = rename, merge
        self.report = []          # dicts: action, level, name, existing_name, id, parent
        self.counts = {}

    def _log(self, action, level, name, obj=None, existing="", parent=""):
        self.report.append({"action": action, "level": level, "name": name, "existing_name": existing,
                            "id": getattr(obj, "id", "") or "", "parent": parent})
        self.counts[(action, level)] = self.counts.get((action, level), 0) + 1

    def _canonical(self, level, rows, parent_label):
        """key -> kept row; duplicates reported or merged."""
        model, attr = self.LEVELS[level]
        groups = {}
        for r in rows:
            groups.setdefault(key(getattr(r, attr)), []).append(r)
        index = {}
        for k, objs in groups.items():
            objs.sort(key=lambda o: (not o.is_active, o.id))
            keep = objs[0]
            for dup in objs[1:]:
                if self.merge:
                    self._log("MERGED", level, getattr(keep, attr), keep, getattr(dup, attr) + f" (id {dup.id})", parent_label)
                    repoint(model, dup, keep)
                else:
                    self._log("DUPLICATE", level, getattr(keep, attr), dup, getattr(dup, attr), parent_label)
            index[k] = keep
        return index

    def resolve(self, level, names, existing, parent_label="", create=None):
        """names: the names found in the data under one parent (repeats allowed, they set the official
        spelling); existing: that parent's rows. Returns {every given name: row}."""
        model, attr = self.LEVELS[level]
        self._level = level
        index = self._canonical(level, list(existing), parent_label)
        spelled = {}                                   # key -> Counter of spellings
        for n in names:
            if n:
                spelled.setdefault(key(n), Counter())[n] += 1
        official = {k: c.most_common(1)[0][0] for k, c in spelled.items()}
        weight = {k: sum(c.values()) for k, c in spelled.items()}
        by_key, claimed = {}, set()
        for k in official:
            obj = index.get(k)
            if obj is not None:
                by_key[k] = obj
                claimed.add(obj.id)
        # unmatched names, most used first: close spelling of a free existing row or of a row created
        # just before in this run (e.g. 'Kagaznagar' / 'Khagaznagar'), else a new row
        candidates = list(index.values())
        for k in sorted((k for k in official if k not in by_key), key=lambda k: (-weight[k], k)):
            n = official[k]
            best, score = None, 0.0
            for o in candidates:
                sc = close_enough(n, getattr(o, attr), level)
                if sc > score:
                    best, score = o, sc
            if best is not None:
                self._log("CLOSE_MATCH", level, n, best, getattr(best, attr), parent_label)
                by_key[k] = best
                continue
            obj = create(n)
            self._log("CREATED", level, n, obj, "", parent_label)
            by_key[k] = obj
            candidates.append(obj)
            official[k] = getattr(obj, attr)
        done = set()
        for k, obj in by_key.items():
            if obj.id in done or not self._is_primary(k, obj, by_key, weight):
                continue
            done.add(obj.id)
            changed = []
            wanted = official[k]
            if self.rename and getattr(obj, attr) != wanted:
                # another row (an unmerged duplicate) may already hold that name; the database can refuse
                # two equal names (MySQL compares case-insensitively), so leave this row's name as it is
                taken = model.objects.filter(**{attr + "__iexact": wanted}, **self._scope(level, obj)).exclude(id=obj.id)
                if taken.exists():
                    self._log("RENAME_SKIPPED", level, wanted, obj,
                              f"{getattr(obj, attr)} (name used by id {taken.first().id}; use --merge-duplicates)",
                              parent_label)
                else:
                    self._log("RENAMED", level, wanted, obj, getattr(obj, attr), parent_label)
                    setattr(obj, attr, wanted)
                    changed.append(attr)
            if not obj.is_active:
                self._log("REACTIVATED", level, getattr(obj, attr), obj, "", parent_label)
                obj.is_active = True
                changed.append("is_active")
            if changed:
                obj.save(update_fields=changed + ["updated_at"])
        return {n: by_key[key(n)] for n in names if n}

    @staticmethod
    def _scope(level, obj):
        """Rows a name must not clash with: all states; districts of the state; talukas of the district."""
        if level == "district":
            return {"state_id": obj.state_id}
        if level == "taluka":
            return {"district_id": obj.district_id}
        return {}

    def _is_primary(self, k, obj, by_key, weight):
        """When several spellings landed on one row, the most used one names it (ties keep the current name)."""
        attr = self.LEVELS[self._level][1]
        same = [kk for kk, o in by_key.items() if o.id == obj.id]
        return max(same, key=lambda kk: (weight.get(kk, 0), kk == key(getattr(obj, attr)), kk)) == k

    # ---------------- the three levels
    def states(self, names):
        used = set(StateMaster.objects.exclude(state_code=None).values_list("state_code", flat=True))

        def create(n):
            code = STATE_CODES.get(key(n)) or "".join(w[0] for w in n.split() if w[:1].isalnum())[:3].upper() or "ST"
            base, i = code[:4], 1
            while code in used:
                code, i = f"{base}{i}"[:5], i + 1
            used.add(code)
            return StateMaster.objects.create(state_name=n, state_code=code)

        return self.resolve("state", names, StateMaster.objects.all(), create=create)

    def districts(self, state, names):
        return self.resolve("district", names, DistrictMaster.objects.filter(state=state), state.state_name,
                            create=lambda n: DistrictMaster.objects.create(state=state, district_name=n))

    def talukas(self, district, names):
        return self.resolve("taluka", names, TalukaMaster.objects.filter(district=district),
                            f"{district.district_name}, {district.state.state_name}",
                            create=lambda n: TalukaMaster.objects.create(district=district, state_id=district.state_id,
                                                                         taluka_name=n))

    def summary(self):
        out = []
        for level in ("state", "district", "taluka"):
            parts = [f"{a.lower().replace('_', ' ')} {c}" for (a, lv), c in sorted(self.counts.items()) if lv == level]
            out.append(f"{level.title()}s: " + (", ".join(parts) if parts else "all matched, no changes"))
        return out
