"""
Batch 66b checks: recruitment/careers/slug-check/ (free / own address / TAKEN / RESERVED / BAD_FORMAT, suggestions free
and valid, same rules as careers/settings/ save, permission) and the Follow-device dark logo without the white badge.
Rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch66b.py', encoding='utf-8').read())"
"""
import sys
import traceback
from unittest import mock
from uuid import uuid4

from django.db import transaction
from django.test import Client
from rest_framework.test import APIClient

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {str(detail)[:600]}"))


class Rollback(Exception):
    pass


def run():
    from app.accounts.models import Organization, OrganizationMembership, Role, User
    from app.accounts.services import seed_organization_defaults
    from app.employees.models import Employee
    from app.recruitment import openings as op
    from app.recruitment.models import CareersPage

    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})

    def company(n):
        u = User.objects.create(username=f"b66b_{tag}{n}", email=f"b66b_{tag}{n}@x.test", mobile=f"76{dg}0000{n}", role=role)
        o = Organization.objects.create(organization_name=f"Acme Tech {tag}{n}", owner=u)
        OrganizationMembership.objects.create(organization=o, user=u, is_active=True)
        seed_organization_defaults(o)
        c = APIClient()
        c.force_authenticate(u)
        return o, c

    org1, c1 = company(1)
    org2, c2 = company(2)
    mine = op.careers_page(org1)
    CareersPage.objects.filter(pk=mine.pk).update(slug=f"acme-{tag}")
    other = op.careers_page(org2)
    CareersPage.objects.filter(pk=other.pk).update(slug=f"globex-{tag}")
    CareersPage.objects.filter(pk=other.pk).update(slug=f"globex-{tag}")

    def chk(c, slug):
        r = c.post("/recruitment/careers/slug-check/", {"slug": slug}, format="json")
        return r.status_code, (r.json().get("data") if r.status_code == 200 else r.json())

    s, d = chk(c1, f"  New-Name-{tag} ")
    check("free address (trimmed + lowercase)", s == 200 and d["available"] and d["slug"] == f"new-name-{tag}"
          and d["reason"] is None and d["suggestion"] is None, d)
    s, d = chk(c1, f"acme-{tag}")
    check("own current address counts as available", s == 200 and d["available"], d)
    s, d = chk(c1, f"globex-{tag}")
    check("used by another company -> TAKEN + '-2' suggestion", s == 200 and not d["available"]
          and d["reason"] == "TAKEN" and d["suggestion"] == f"globex-{tag}-2", d)
    CareersPage.objects.filter(pk=mine.pk).update(slug=f"globex-{tag}-2")   # make -2 mine -> still offered? (own = free)
    s, d = chk(c2, f"globex-{tag}-2")
    check("suggestion skips addresses that are taken", s == 200 and d["reason"] == "TAKEN"
          and d["suggestion"] == f"globex-{tag}-2-2", d)
    s, d = chk(c1, "admin")
    check("system word -> RESERVED + '<word>-careers'", s == 200 and d["reason"] == "RESERVED"
          and d["suggestion"] == "admin-careers", d)
    s, d = chk(c1, "Acme Tech!!")
    check("bad format -> BAD_FORMAT + cleaned suggestion", s == 200 and d["reason"] == "BAD_FORMAT"
          and d["suggestion"] == "acme-tech", d)
    s, d = chk(c1, "a")
    check("too short -> suggestion from the company name", s == 200 and d["reason"] == "BAD_FORMAT"
          and d["suggestion"].startswith("acme-tech-"), d)
    s, d = chk(c1, "")
    check("empty -> BAD_FORMAT with a suggestion", s == 200 and d["reason"] == "BAD_FORMAT" and d["suggestion"], d)
    sug = d["suggestion"]
    r = c1.post("/recruitment/careers/settings/", {"slug": sug}, format="json")
    check("a suggestion saves through careers/settings/", r.status_code == 200 and r.json()["data"]["slug"] == sug, r.content[:300])
    r = c1.post("/recruitment/careers/settings/", {"slug": "api"}, format="json")
    check("settings save refuses the new system words too", r.status_code == 400)
    check("slug-check changes nothing", CareersPage.objects.get(pk=other.pk).slug == f"globex-{tag}")

    plain = User.objects.create(username=f"b66b_p{tag}", email=f"b66b_p{tag}@x.test", mobile=f"77{dg}00009", role=role)
    OrganizationMembership.objects.create(organization=org1, user=plain, is_active=True)
    Employee.objects.create(organization=org1, first_name="P", last_name="Q", employee_code=f"P{tag}", user=plain,
                            employment_status="ACTIVE", mobile=f"78{dg}00009")
    cp = APIClient()
    cp.force_authenticate(plain)
    r = cp.post("/recruitment/careers/slug-check/", {"slug": "abc-def"}, format="json")
    check("needs applicant.view or applicant.update", r.status_code == 403, r.status_code)

    # Follow device + dark logo: badge class marked so it drops the white box in dark mode
    CareersPage.objects.filter(pk=mine.pk).update(theme_mode="AUTO", logo_on_badge=True, enabled=True)
    mine.refresh_from_db()
    with mock.patch("common.branding.load_organization_logo", return_value=("aGk=", "l.png", "image/png")), \
            mock.patch.object(op, "_dark_logo", return_value=("aGk=", "image/png")):
        h = Client().get(f"/recruitment/careers/{mine.slug}/").content.decode()
    check("Follow device + dark logo: badge has 'has-dark' and the dark-mode rule drops the white box",
          "logo badge has-dark" in h and ".logo.badge.has-dark" in h and "prefers-color-scheme: dark" in h, h[:300])
    CareersPage.objects.filter(pk=mine.pk).update(theme_mode="DARK")
    with mock.patch("common.branding.load_organization_logo", return_value=("aGk=", "l.png", "image/png")), \
            mock.patch.object(op, "_dark_logo", return_value=(None, None)):
        h = Client().get(f"/recruitment/careers/{mine.slug}/").content.decode()
    check("Dark without a dark logo: normal logo on the white badge", 'class="logo badge"' in h)


try:
    with transaction.atomic():
        run()
        raise Rollback
except Rollback:
    pass
except Exception:
    traceback.print_exc()
    RESULTS.append(("unexpected error", False))

passed = sum(1 for _, ok in RESULTS if ok)
print(f"\nBatch 66b: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
