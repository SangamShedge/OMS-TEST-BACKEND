"""
Batch 52d checks: platform accounts and roles are super admin only (they were open to any signed-in user, register
was public); user/list status + search; user/deactivate safeguards (not yourself, not the last super admin, signs
out); user/reactivate (refused for a departed employee or a stopped company). Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch52d.py').read())"
"""
import sys
import traceback
from datetime import date
from uuid import uuid4

from django.db import transaction
from rest_framework.test import APIClient

from app.accounts.models import Organization, OrganizationMembership, Role, User
from app.employees.models import Employee

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None):
    r = c.post("/" + url, data or {}, format="json")
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken
    from rest_framework_simplejwt.tokens import RefreshToken

    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    n = [0]

    def user(name, su=False):
        n[0] += 1
        u = User.objects.create(username=f"b52d_{name}_{tag}", email=f"b52d_{name}_{tag}@x.test",
                                mobile=f"53{dg}{n[0]:05d}"[:10], role=emp_role, first_name=name.title(),
                                last_name="T", is_superuser=su)
        u.set_password("Old#pass1")
        u.save()
        return u

    def client(u=None):
        c = APIClient()
        if u:
            c.force_authenticate(u)
        return c

    sup, sup2, plain, target = user("su", True), user("su2", True), user("plain"), user("target")
    CS, CP, anon = client(sup), client(plain), client()

    # ================= closed to everyone but the super admin
    blocked = []
    for url, data in [("accounts/user/list/", {}), ("accounts/user/detail/", {"id": target.id}),
                      ("accounts/user/update/", {"id": target.id, "first_name": "X"}),
                      ("accounts/user/deactivate/", {"id": sup.id}), ("accounts/user/reactivate/", {"id": target.id}),
                      ("accounts/role/list/", {}), ("accounts/role/create/", {"name": f"Hack {tag}"}),
                      ("accounts/role/detail/", {"id": emp_role.id}), ("accounts/role/update/", {"id": emp_role.id}),
                      ("accounts/role/delete/", {"id": emp_role.id}), ("accounts/register/", {"username": "x"})]:
        s, body = post(CP, url, data)
        if s != 403:
            blocked.append((url, s))
    sup.refresh_from_db()
    check("plain employee: user / role / register endpoints all 403", not blocked and sup.is_active, blocked)
    s, _ = post(anon, "accounts/register/", {"username": f"anon_{tag}", "email": f"anon{tag}@x.test"})
    check("register no longer public", s == 401 and not User.objects.filter(username=f"anon_{tag}").exists(), s)
    s, body = post(CS, "accounts/role/list/")
    check("super admin still uses them", s == 200, s)

    # ================= list filter + search
    target.is_active = False
    target.save(update_fields=["is_active"])
    s, body = post(CS, "accounts/user/list/", {"search": f"b52d_target_{tag}"})
    check("default list: active only (inactive hidden, as before)", s == 200 and body["data"] == [], body.get("data"))
    s, body = post(CS, "accounts/user/list/", {"status": "INACTIVE", "search": tag})
    check("status INACTIVE: deactivated accounts listed", [u["id"] for u in body["data"]] == [target.id], body)
    s, body = post(CS, "accounts/user/list/", {"status": "ALL", "search": f"b52d_su"})
    check("status ALL + search", s == 200 and {u["id"] for u in body["data"]} >= {sup.id, sup2.id}, body)
    s, body = post(CS, "accounts/user/list/", {"status": "maybe"})
    check("bad status -> 400", s == 400, s)

    # ================= reactivate
    s, body = post(CS, "accounts/user/reactivate/", {"id": target.id, "reason": "Deactivated by mistake"})
    target.refresh_from_db()
    check("reactivate: account active again", s == 200 and target.is_active, body)
    s, body = post(CS, "accounts/user/reactivate/", {"id": target.id})
    check("reactivate an active account -> 400", s == 400, s)

    org = Organization.objects.create(organization_name=f"B52d Co {tag}", owner=sup2)
    left = user("left")
    OrganizationMembership.objects.create(organization=org, user=left, is_active=False)
    Employee.objects.create(organization=org, first_name="Left", last_name="T", mobile=f"64{dg}00001"[:10],
                            joining_date=date(2025, 1, 1), employee_code=f"L{tag}", user=left, is_active=False)
    left.is_active = False
    left.save(update_fields=["is_active"])
    s, body = post(CS, "accounts/user/reactivate/", {"id": left.id})
    left.refresh_from_db()
    check("departed employee's login: refused, points to employees/reactivate/",
          s == 400 and "employees/reactivate/" in body.get("message", "") and not left.is_active, body)

    closed = Organization.objects.create(organization_name=f"B52d Closed {tag}", owner=sup2, is_active=False)
    owner_x = user("ownerx")
    closed.owner = owner_x
    closed.save(update_fields=["owner"])
    owner_x.is_active = False
    owner_x.save(update_fields=["is_active"])
    s, body = post(CS, "accounts/user/reactivate/", {"id": owner_x.id})
    check("account whose only company is closed: refused (reactivate the company first)",
          s == 400 and "company first" in body.get("message", ""), body)

    # ================= deactivate safeguards
    s, body = post(CS, "accounts/user/deactivate/", {"id": sup.id})
    check("cannot deactivate yourself", s == 400 and "own account" in body.get("message", ""), body)
    others = list(User.objects.filter(is_superuser=True, is_active=True).exclude(id__in=[sup.id, sup2.id])
                  .values_list("id", flat=True))
    User.objects.filter(id__in=others).update(is_active=False)          # rolled back at the end
    s, body = post(client(sup2), "accounts/user/deactivate/", {"id": sup.id})
    check("another super admin can deactivate a super admin while one stays active", s == 200, body)
    sup.is_active = True
    sup.save(update_fields=["is_active"])
    User.objects.filter(id=sup2.id).update(is_active=False)
    s, body = post(CS, "accounts/user/deactivate/", {"id": sup.id})
    check("the last active super admin cannot be deactivated (not even by name)", s == 400, body)
    User.objects.filter(id=sup2.id).update(is_active=True)

    victim = user("victim")
    tok = RefreshToken.for_user(victim)
    s, body = post(CS, "accounts/user/deactivate/", {"id": victim.id})
    check("deactivate signs the account out (refresh tokens blacklisted)",
          s == 200 and BlacklistedToken.objects.filter(token__jti=tok["jti"]).exists(), body)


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
print(f"\nBatch 52d: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
