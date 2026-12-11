"""
Batch 38 checks: applicant address has district + taluka like the employee; create / update / detail
carry them; convert-to-employee copies district and taluka (city when taluka is empty). Offer / salary
steps of the conversion are mocked here (batch 3 tests the full flow). Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch38.py').read())"
"""
import random
import sys
import traceback
from datetime import date
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from django.db import transaction
from rest_framework.test import APIClient

from app.accounts.models import Organization, OrganizationMembership, Role, User
from app.accounts.services import seed_organization_defaults

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def run():
    from app.location_master.models import StateMaster
    from app.payroll.models import PayrollSettings
    from app.recruitment.models import Applicant
    from app.recruitment.services import convert_applicant

    tag = uuid4().hex[:6]
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    owner = User.objects.create(username=f"b38_{tag}", email=f"b38{tag}@x.test",
                                mobile="39" + str(random.randint(10**7, 10**8 - 1)), role=role)
    org = Organization.objects.create(organization_name=f"B38 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    if not PayrollSettings.objects.filter(organization=org).exists():
        PayrollSettings.objects.create(organization=org)
    state = StateMaster.objects.filter(is_active=True).first() or StateMaster.objects.create(state_name=f"S{tag}", state_code=f"S{tag[:3]}")

    c = APIClient()
    c.force_authenticate(owner)

    def post(url, data):
        r = c.post("/recruitment/" + url, data, format="json")
        return r.status_code, r.json()

    base = {"first_name": "Asha", "last_name": "Rao", "email": f"asha{tag}@x.test",
            "mobile": "9" + str(random.randint(10**8, 10**9 - 1)), "address": "12 Main Rd", "city": "Kagaznagar",
            "district": "Kumuram Bheem Asifabad", "taluka": "Sirpur (T)", "state_id": state.id, "pincode": "504296"}
    s, b = post("applicant/create/", base)
    aid = (b.get("data") or {}).get("id") or ((b.get("data") or {}).get("applicant") or {}).get("id")
    check("create accepts district and taluka", s == 201 and aid, b)
    s, b = post("applicant/detail/", {"applicant_id": aid})
    a = (b.get("data") or {}).get("applicant") or b.get("data") or {}
    check("detail returns city, district, taluka, state, pincode",
          a.get("district") == "Kumuram Bheem Asifabad" and a.get("taluka") == "Sirpur (T)"
          and a.get("city") == "Kagaznagar" and a.get("state", {}).get("id") == state.id and a.get("pincode") == "504296", a)
    s, b = post("applicant/update/", {"applicant_id": aid, "taluka": "Asifabad"})
    check("update changes taluka", s == 200 and Applicant.objects.get(id=aid).taluka == "Asifabad", b)

    offer = SimpleNamespace(status="ACCEPTED", salary_structure_id=None, version=1, annual_ctc=None, monthly_gross=None)
    patches = [mock.patch("app.recruitment.services.current_offer", return_value=offer),
               mock.patch("app.recruitment.services._pending_checks", return_value=[]),
               mock.patch("app.payroll.services.bulk_assign_salary", return_value=[None])]
    for p in patches:
        p.start()
    try:
        Applicant.objects.filter(id=aid).update(stage="ONBOARDING", status="SELECTED", joining_date=date(2026, 12, 15))
        res = convert_applicant(Applicant.objects.get(id=aid), owner, create_user=False)
        e = res["employee"]
        check("convert copies address, pincode, state name, district, taluka",
              e.address == "12 Main Rd" and e.pincode == "504296" and e.state == state.state_name
              and e.district == "Kumuram Bheem Asifabad" and e.taluka == "Asifabad", (e.district, e.taluka, e.state))

        b2 = dict(base, email=f"ravi{tag}@x.test", mobile="8" + str(random.randint(10**8, 10**9 - 1)), first_name="Ravi")
        b2.pop("taluka")
        s, b = post("applicant/create/", b2)
        aid2 = (b.get("data") or {}).get("id") or ((b.get("data") or {}).get("applicant") or {}).get("id")
        Applicant.objects.filter(id=aid2).update(stage="ONBOARDING", status="SELECTED", joining_date=date(2026, 12, 15))
        e2 = convert_applicant(Applicant.objects.get(id=aid2), owner, create_user=False)["employee"]
        check("no taluka: employee taluka takes the city (city not lost)", e2.taluka == "Kagaznagar"
              and e2.district == "Kumuram Bheem Asifabad", (e2.taluka, e2.district))
    finally:
        for p in patches:
            p.stop()


def main():
    oc = mock.patch("django.db.transaction.on_commit", side_effect=lambda fn, *a, **k: fn())
    oc.start()
    try:
        with transaction.atomic():
            run()
            raise Rollback()
    except Rollback:
        pass
    except Exception:
        traceback.print_exc()
        RESULTS.append(("unexpected exception", False))
    finally:
        oc.stop()
    passed = sum(1 for _, ok in RESULTS if ok)
    print(f"\nBatch 38: {passed}/{len(RESULTS)} passed (all changes rolled back)")
    if passed != len(RESULTS):
        sys.exit(1)


main()
