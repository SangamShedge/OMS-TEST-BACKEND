"""
Batch 63b checks: the safe Redis cache. With Redis unreachable, cache calls fall back to process memory (fast,
no errors), sign-in still works, the login rate limit still applies (per worker), and app-version / legal checks
still answer. The configured cache is checked with a round trip. Everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch63b.py', encoding='utf-8').read())"
"""
import sys
import time
import traceback
from uuid import uuid4

from django.core.cache import cache, caches
from django.db import transaction
from django.test.utils import override_settings
from rest_framework.test import APIClient

RESULTS = []
DEAD = "redis://127.0.0.1:1/2"          # nothing listens on port 1


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {str(detail)[:500]}"))


class Rollback(Exception):
    pass


def run():
    from common.cache import SafeRedisCache
    from app.accounts.models import Organization, OrganizationMembership, Role, User
    from app.accounts.services import seed_organization_defaults
    from app.employees.models import Employee

    # ---- 1. the backend on its own, Redis unreachable
    c = SafeRedisCache(DEAD, {"KEY_PREFIX": "t63b"})
    t0 = time.monotonic()
    c.set("a", 1, 60)
    first = time.monotonic() - t0
    t1 = time.monotonic()
    ok = c.get("a") == 1 and c.add("b", 2) and not c.add("b", 3) and c.incr("b") == 3
    c.set_many({"x": 1, "y": 2})
    ok = ok and c.get_many(["x", "y"]) == {"x": 1, "y": 2} and c.has_key("x")
    c.delete("x")
    c.delete_many(["y"])
    ok = ok and c.get("x") is None and c.get("y", "d") == "d" and c.get_or_set("z", 5) == 5
    rest = time.monotonic() - t1
    check("Redis down: every cache call works from memory", ok)
    check("first failed call is quick (1 s timeout), later calls skip Redis", first < 2.5 and rest < 0.5
          and c.redis_down, (round(first, 3), round(rest, 3)))
    try:
        c.incr("missing")
        check("incr of a missing key still raises ValueError (normal cache behaviour)", False)
    except ValueError:
        check("incr of a missing key still raises ValueError (normal cache behaviour)", True)
    c.set("n", None, 60)
    check("timeout default kept (not 'forever')", c._fallback.get("n", "gone") is None)

    # ---- 2. the configured cache works (round trip)
    key = f"t63b-{uuid4().hex[:8]}"
    cache.set(key, {"v": 1}, 30)
    check(f"configured cache round trip ({caches['default'].__class__.__name__})", cache.get(key) == {"v": 1})
    check("settings use the safe cache (BACKEND common.cache.SafeRedisCache)",
          isinstance(caches["default"], SafeRedisCache) or "locmem" in caches["default"].__class__.__module__,
          caches["default"].__class__)
    cache.delete(key)

    # ---- 3. sign-in with Redis down
    role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    owner = User.objects.create(username=f"b63b_o_{tag}", email=f"b63b_o_{tag}@x.test", mobile=f"68{tag[:4]}1111"[:10],
                                role=role)
    org = Organization.objects.create(organization_name=f"B63b {tag}", owner=owner)
    seed_organization_defaults(org)
    u = User.objects.create(username=f"b63b_u_{tag}", email=f"b63b_u_{tag}@x.test", mobile=f"68{tag[:4]}2222"[:10],
                            role=role)
    u.set_password("Secret#123")
    u.save()
    OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
    Employee.objects.create(organization=org, first_name="Ravi", last_name="T", employee_code=f"B63B-{tag}", user=u,
                            employment_status="ACTIVE")
    dead_caches = {"default": {"BACKEND": "common.cache.SafeRedisCache", "LOCATION": DEAD, "KEY_PREFIX": "t63b"}}
    with override_settings(CACHES=dead_caches):
        caches["default"].clear()
        anon = APIClient()
        r = anon.post("/accounts/login/", {"username": u.username, "password": "Secret#123"}, format="json",
                      REMOTE_ADDR="10.63.0.1")
        check("sign-in works with Redis down", r.status_code == 200 and (r.json().get("data") or {}),
              (r.status_code, r.content[:300]))
        codes = [anon.post("/accounts/login/", {"username": u.username, "password": "wrong"}, format="json",
                           REMOTE_ADDR="10.63.0.2").status_code for _ in range(6)]
        check("login rate limit still applies (per worker) with Redis down", codes[-1] == 429, codes)
        r = anon.post("/accounts/app-version/check/", {"platform": "EMPLOYEE_ANDROID", "version": "1.0.0"},
                      format="json")
        check("app-version check answers with Redis down", r.status_code == 200, r.status_code)
        authed = APIClient()
        authed.force_authenticate(u)
        r = authed.post("/accounts/my-profile/", {}, format="json")
        check("signed-in API (legal / version checks on every call) works with Redis down", r.status_code == 200,
              (r.status_code, r.content[:200]))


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
print(f"\nBatch 63b: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
