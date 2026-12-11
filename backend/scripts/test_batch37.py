"""
Batch 37 checks: rebuild_location_master — refuses without --confirm, dry run changes nothing, rebuild keeps
state ids by default, --with-states recreates states and puts every link (branch, statutory slab ...) back
by name, links to a state missing from the files are left empty and listed. Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch37.py').read())"
"""
import csv
import os
import random
import string
import sys
import tempfile
import traceback
from datetime import date
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction

from app.accounts.models import Branch, Organization, OrganizationMembership, Role, User

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


HEADER = ["circlename", "regionname", "divisionname", "officename", "pincode", "officetype", "delivery",
          "district", "statename", "latitude", "longitude"]


def run(tmp):
    from app.location_master.models import DistrictMaster, PincodeOffice, StateMaster, TalukaMaster
    from app.payroll.models import StatutorySlab

    T = "".join(random.choice(string.ascii_lowercase) for _ in range(6))
    codes = set(StateMaster.objects.exclude(state_code=None).values_list("state_code", flat=True))

    def code():
        while True:
            c = "R" + "".join(random.choice(string.ascii_uppercase) for _ in range(3))
            if c not in codes:
                codes.add(c)
                return c

    alpha = StateMaster.objects.create(state_name=f"Alphastan {T}", state_code=code())
    gone = StateMaster.objects.create(state_name=f"Atlantis {T}", state_code=code())
    old_d = DistrictMaster.objects.create(state=alpha, district_name="Old Messy District")
    TalukaMaster.objects.create(state=alpha, district=old_d, taluka_name="old messy taluka")

    owner = User.objects.create(username=f"b37_{T}", email=f"b37{T}@x.test", mobile="38" + str(random.randint(10**7, 10**8 - 1)),
                                role=Role.objects.get_or_create(name="Admin", defaults={"is_active": True})[0])
    org = Organization.objects.create(organization_name=f"B37 {T}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    b1 = Branch.objects.create(organization=org, name="A", state=alpha)
    b2 = Branch.objects.create(organization=org, name="B", state=gone)
    slab = StatutorySlab.objects.create(slab_type="PT", state=alpha, income_from=Decimal("0"), fixed_amount=Decimal("200"),
                                  effective_from=date(2026, 4, 1))

    new_csv = os.path.join(tmp, "new.csv")
    with open(new_csv, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(HEADER)
        w.writerow(["C", "R", "D", "One B.O", "971001", "BO", "Delivery", "NORTH PART", f"ALPHASTAN {T.upper()}", "19.1", "79.1"])
        w.writerow(["C", "R", "D", "Two B.O", "971002", "BO", "Delivery", "SOUTH PART", f"ALPHASTAN {T.upper()}", "19.2", "79.2"])
    report = os.path.join(tmp, "r.csv")

    def rebuild(**kw):
        out = StringIO()
        call_command("rebuild_location_master", offices=new_csv, report=report, stdout=out, **kw)
        return out.getvalue()

    try:
        rebuild()
        check("refuses without --confirm / --dry-run", False)
    except CommandError:
        check("refuses without --confirm / --dry-run", True)

    before = (StateMaster.objects.count(), DistrictMaster.objects.count(), TalukaMaster.objects.count())
    out = rebuild(dry_run=True, with_states=True)
    check("dry run: nothing changed", (StateMaster.objects.count(), DistrictMaster.objects.count(),
                                        TalukaMaster.objects.count()) == before
          and DistrictMaster.objects.filter(id=old_d.id).exists() and "rolled back" in out, out)

    out = rebuild(confirm=True)
    check("rebuild (states kept): old districts / talukas gone, recreated from the files only",
          not DistrictMaster.objects.filter(id=old_d.id).exists()
          and set(DistrictMaster.objects.values_list("district_name", flat=True)) == {"North Part", "South Part"}
          and TalukaMaster.objects.count() == 0 and PincodeOffice.objects.count() == 2, out)
    check("states kept with the same ids, links untouched", StateMaster.objects.filter(id=alpha.id).exists()
          and Branch.objects.get(id=b1.id).state_id == alpha.id and StatutorySlab.objects.get(id=slab.id).state_id == alpha.id)

    out = rebuild(confirm=True, with_states=True)
    new_alpha = StateMaster.objects.get(state_name__iexact=f"Alphastan {T}")
    check("--with-states: states recreated (new ids), only the states in the files",
          new_alpha.id != alpha.id and not StateMaster.objects.filter(id__in=[alpha.id, gone.id]).exists()
          and StateMaster.objects.count() == 1, out)
    check("--with-states: branch and PT slab links restored by name",
          Branch.objects.get(id=b1.id).state_id == new_alpha.id
          and StatutorySlab.objects.get(id=slab.id).state_id == new_alpha.id and "State links restored" in out, out)
    check("link to a state missing from the files left empty and listed",
          Branch.objects.get(id=b2.id).state_id is None and f"Atlantis {T}" in out, out)
    check("pincode offices linked to the new rows", PincodeOffice.objects.filter(state=new_alpha).count() == 2)


def main():
    tmp = tempfile.mkdtemp(prefix="b37_")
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
    print(f"\nBatch 37: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
