"""
Batch 61b checks: remove the login profile picture (own / super admin), remove the employee photo in
employees/update/, photo reset deletes the old file, and the Google link is disconnected when the login email
changes (new Google account then works at once; a stale link never blocks). Storage and Google are mocked;
everything is rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch61b.py', encoding='utf-8').read())"
"""
import sys
import traceback
from datetime import date
from unittest import mock
from uuid import uuid4

from django.core import mail
from django.db import transaction
from django.test import override_settings
from rest_framework.test import APIClient

from app.accounts.models import AccessRole, Organization, OrganizationMembership, Permission, Role, User
from app.accounts.services import seed_organization_defaults
from app.employees.models import Employee

RESULTS = []
LOCMEM = "django.core.mail.backends.locmem.EmailBackend"
WEB_ID = "web-111.apps.googleusercontent.com"


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {detail}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, fmt="json"):
    r = c.post("/" + url, data or {}, format=fmt)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def run():
    from app.accounts import google_auth
    from app.accounts.models import PlatformSecuritySettings, SocialLogin
    from app.accounts.permission_catalog import PERMISSIONS
    from app.accounts.views import LoginRateThrottle

    for code, group, label in PERMISSIONS:
        Permission.objects.get_or_create(code=code, defaults={"group": group, "label": label})
    plat = PlatformSecuritySettings.get()
    plat.google_login_enabled = True
    plat.superadmin_2fa = plat.force_admin_2fa = False
    plat.save()
    admin_role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    emp_role, _ = Role.objects.get_or_create(name="Employee", defaults={"is_active": True})
    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    n = [0]

    def user(name, role=emp_role, su=False):
        n[0] += 1
        return User.objects.create(username=f"b61b_{name}_{tag}", email=f"b61b_{name}_{tag}@x.test",
                                   mobile=f"62{dg}{n[0]:05d}"[:10], role=role, first_name=name.title(),
                                   is_superuser=su)

    def client(u):
        c = APIClient()
        c.force_authenticate(u)
        return c

    owner = user("owner", admin_role)
    org = Organization.objects.create(organization_name=f"B61b {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    hr_role = AccessRole.objects.create(organization=org, name=f"HR {tag}")
    hr_role.permissions.add(Permission.objects.get(code="employee.update"))

    def emp(name, access_role=None):
        u = user(name)
        OrganizationMembership.objects.create(organization=org, user=u, is_active=True)
        return Employee.objects.create(organization=org, first_name=name.title(), last_name="T",
                                       employee_code=f"B61B-{name}-{tag}", user=u, employment_status="ACTIVE",
                                       joining_date=date(2024, 1, 1), access_role=access_role)

    hr, staff = emp("hr", hr_role), emp("staff")
    sup = user("su", admin_role, su=True)
    CO, CH, CS = client(owner), client(hr.user), client(sup)
    deleted = []
    del_patch = [mock.patch("app.accounts.views.delete_from_s3", side_effect=lambda p: deleted.append(str(p))),
                 mock.patch("app.employees.views.delete_from_s3", side_effect=lambda p: deleted.append(str(p))),
                 mock.patch("app.accounts.views.upload_to_s3", side_effect=lambda file, folder: f"{folder}/{file.name}"),
                 mock.patch("django.db.transaction.on_commit", side_effect=lambda f, *a, **k: f()),
                 mock.patch.object(LoginRateThrottle, "allow_request", return_value=True)]
    for p in del_patch:
        p.start()
    try:
        # ================= 1. login profile picture
        User.objects.filter(id=owner.id).update(profile_photo="users/profile/owner.jpg")
        owner.refresh_from_db()            # the client holds this object (a real request loads it fresh)
        s, b = post(CO, "accounts/my-profile/update/", {"first_name": "Owner"})
        owner.refresh_from_db()
        check("profile update without the flag keeps the picture", s == 200 and owner.profile_photo.name ==
              "users/profile/owner.jpg" and not deleted, b)
        s, b = post(CO, "accounts/my-profile/update/", {"remove_profile_photo": True})
        owner.refresh_from_db()
        check("own picture removed + file deleted", s == 200 and not owner.profile_photo
              and "users/profile/owner.jpg" in deleted and b["data"].get("profile_photo") in (None, ""), b)
        s, b = post(CO, "accounts/my-profile/update/", {"remove_profile_photo": True})
        check("removing again (no picture) is harmless", s == 200, b)
        from django.core.files.uploadedfile import SimpleUploadedFile
        User.objects.filter(id=owner.id).update(profile_photo="users/profile/old2.jpg")
        owner.refresh_from_db()
        img = SimpleUploadedFile("new.png", b"\x89PNG\r\n\x1a\n" + b"0" * 50, "image/png")
        s, b = post(CO, "accounts/my-profile/update/", {"remove_profile_photo": "true", "profile_photo": img},
                    fmt="multipart")
        owner.refresh_from_db()
        check("new file + remove flag: the new file wins, old file deleted", s == 200
              and owner.profile_photo.name == "users/profile/new.png" and "users/profile/old2.jpg" in deleted, b)
        User.objects.filter(id=staff.user_id).update(profile_photo="users/profile/staff.jpg")
        s, b = post(CS, "accounts/user/update/", {"id": staff.user_id, "remove_profile_photo": True})
        check("super admin removes a login's picture", s == 200 and not User.objects.get(id=staff.user_id)
              .profile_photo and "users/profile/staff.jpg" in deleted, b)

        # ================= 2. employee photo
        Employee.objects.filter(id=staff.id).update(profile_photo="employees/profile/face.jpg")
        s, b = post(CH, "employees/update/", {"employee_id": staff.id, "remove_profile_photo": True})
        staff.refresh_from_db()
        check("employees/update remove_profile_photo: photo gone, file deleted, no one-time self-set reopened",
              s == 200 and not staff.profile_photo and "employees/profile/face.jpg" in deleted
              and staff.photo_self_set_at is None, b)
        Employee.objects.filter(id=staff.id).update(profile_photo="employees/profile/face2.jpg")
        s, b = post(CH, "employees/photo/reset/", {"employee_id": staff.id})
        check("photo reset now deletes the old file", s == 200 and "employees/profile/face2.jpg" in deleted, b)

        # ================= 3. Google link vs email change
        def gtoken(email, sub):
            return {"iss": "accounts.google.com", "aud": WEB_ID, "sub": sub, "email": email, "email_verified": True}

        def glogin(info):
            with mock.patch.object(google_auth, "_decode", return_value=info):
                return post(APIClient(), "accounts/login/google/", {"id_token": "x"})

        with override_settings(GOOGLE_CLIENT_IDS=WEB_ID, EMAIL_BACKEND=LOCMEM):
            old_email = staff.user.email
            s, b = glogin(gtoken(old_email, "g-old"))
            check("Google linked with the old email", s == 200 and SocialLogin.objects.filter(user=staff.user).exists(),
                  b)
            mail.outbox = []
            u = User.objects.get(id=staff.user_id)
            u.email = f"b61b_new_{tag}@x.test"
            u.save()
            check("email changed (any path that saves the login): Google link removed at once",
                  not SocialLogin.objects.filter(user=u).exists())
            check("the person is told at the new email", any("Google sign-in disconnected" in m.subject
                                                             and u.email in m.to for m in mail.outbox),
                  [(m.subject, m.to) for m in mail.outbox])
            s, b = glogin(gtoken(u.email, "g-new"))
            check("Google with the NEW email works straight away (no 403)", s == 200 and b["data"].get("access"), b)
            s, b = glogin(gtoken(old_email, "g-old"))
            check("old Google account cannot sign in", s == 404, b)
            # a stale link left by a bulk update (save() not called) never blocks
            SocialLogin.objects.filter(user=u).update(email=old_email, subject="g-stale")
            s, b = glogin(gtoken(u.email, "g-new"))
            check("stale link (old email) is cleared instead of 403", s == 200
                  and SocialLogin.objects.get(user=u).subject == "g-new", b)
            mail.outbox = []
            u.first_name = "Renamed"
            u.save()
            u.last_login = None
            u.save(update_fields=["last_login"])
            check("other saves keep the Google link and send nothing", SocialLogin.objects.filter(user=u).exists()
                  and not mail.outbox)
            # employee change request path: HR approves an email change
            u2 = User.objects.get(id=hr.user_id)
            SocialLogin.objects.create(user=u2, provider="GOOGLE", subject="g-hr", email=u2.email)
            Employee.objects.filter(id=hr.id).update(personal_email=u2.email)
            s, b = post(CO, "employees/update/", {"employee_id": hr.id, "personal_email": f"b61b_hr2_{tag}@x.test"})
            u2.refresh_from_db()
            moved = u2.email == f"b61b_hr2_{tag}@x.test"
            check("HR edit that changes the login email also disconnects Google",
                  s == 200 and moved and not SocialLogin.objects.filter(user=u2).exists(),
                  (s, b.get("message"), u2.email))
    finally:
        for p in del_patch:
            p.stop()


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
print(f"\nBatch 61b: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
