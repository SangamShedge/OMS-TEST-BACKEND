"""
Batch 65 checks: new one-page payslip, annual salary statement, modules switched off for the platform hidden from
permissions / roles / storage / scheduled posts, remove_module_access (preview / apply / restore), and every
safe-to-repeat management command run twice without creating anything on the second run. Rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch65.py', encoding='utf-8').read())"
"""
import io
import sys
import traceback
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from unittest import mock
from uuid import uuid4

from django.db import transaction
from rest_framework.test import APIClient

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {str(detail)[:700]}"))


class Rollback(Exception):
    pass


def pdf_text(data):
    from pypdf import PdfReader
    r = PdfReader(io.BytesIO(data))
    return len(r.pages), " ".join(" ".join((p.extract_text() or "").split()) for p in r.pages)


def quiet(fn, *a, **k):
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        try:
            fn(*a, **k, stdout=out)
        except TypeError:
            fn(*a, **k)
    return out.getvalue()


def table_counts():
    from django.apps import apps
    skip = {"django_session", "django_celery_beat_periodictask", "django_celery_beat_periodictasks"}
    out = {}
    for m in apps.get_models():
        t = m._meta.db_table
        if m._meta.managed and not m._meta.proxy and t not in skip:
            try:
                out[t] = m.objects.count()
            except Exception:
                pass
    return out


def run():
    from django.core.management import call_command

    import os
    os.environ["PAYSLIP_SAMPLES"] = "0"
    exec(open("scripts/payslip_samples.py", encoding="utf-8").read(), globals())   # make_cases
    cases = make_cases()                                                            # noqa: F821

    # ---------------------------------------------------------------- 1. payslip
    pages_ok = all(pdf_text(pdf)[0] == 1 for _r, pdf in cases.values())
    check("every sample payslip is one page", pages_ok, {k: pdf_text(v[1])[0] for k, v in cases.items()})
    _n, t1 = pdf_text(cases["1_full_pf_logo_overtime"][1])
    check("FULL: net pay, PAN, UAN, masked bank, PF note, company-paid block, overtime note",
          "Net pay" in t1 and "ABCPT1234K" in t1 and "100200300400" in t1 and "6789" in t1
          and "50100123456789" not in t1 and "12% of 15,000" in t1 and "Paid by company" in t1
          and "Overtime" in t1 and "6 h 30 min" in t1, t1[:900])
    _n, t2 = pdf_text(cases["2_full_late_per_minute_offset"][1])
    check("per-minute late after overtime offset: 'Late Deduction · 45 min, after offsetting overtime'",
          "45 min, after offsetting overtime" in t2, t2[:900])
    _n, t3 = pdf_text(cases["3_full_no_logo_late_rule_absent"][1])
    check("late-day rule: LOP note splits absent / half day / late days, no rule wording or dates",
          "1 absent" in t3 and "1 half day" in t3 and "2 late days" in t3 and "Late rule" not in t3
          and "every" not in t3.lower(), t3[:900])
    _n, t4 = pdf_text(cases["4_simple_lop_late_overtime"][1])
    check("SIMPLE: no PF / UAN / company-paid block; LOP and late notes", "UAN" not in t4 and "Provident" not in t4
          and "Paid by company" not in t4 and "1 day (1 absent)" in t4 and "1 h 5 min" in t4, t4[:900])
    _n, t5 = pdf_text(cases["5_simple_clean_month"][1])
    check("clean month: 'No deductions', no PAN / Bank rows", "No deductions" in t5 and "PAN" not in t5
          and "Bank" not in t5, t5[:900])
    _n, t6 = pdf_text(cases["6_full_joined_mid_month"][1])
    check("mid-month joiner: LOP says 'before joining', Joined shown", "before joining" in t6 and "Joined" in t6, t6[:900])
    check("payslip says 'Month days' / 'Paid days' and not paid status", "Month days" in t1 and "Paid days" in t1
          and "Not paid yet" in t1, t1[:900])

    # ---------------------------------------------------------------- 2. annual statement
    from app.payroll.models import PayrollRecord
    from app.payroll.services import salary_statement as ss
    rec4 = cases["4_simple_lop_late_overtime"][0]
    rec1 = cases["1_full_pf_logo_overtime"][0]
    check("financial year parsing", ss.parse_fy("2026-27") == 2026 and ss.parse_fy(2026) == 2026
          and ss.current_fy(date(2027, 3, 31)) == 2026 and ss.current_fy(date(2027, 4, 1)) == 2027)
    data = ss.build(rec1.organization, rec1.employee, 2026)
    nov = data["months"][7]
    check("statement JSON: November filled, other months empty, totals = payslip",
          nov["payroll_record_id"] == rec1.id and data["months"][0]["payroll_record_id"] is None
          and data["totals"]["net"] == str(rec1.net) and data["payslips"] == 1, data["totals"])
    basic = next((c for c in data["components"] if c["name"] == "Basic"), None)
    check("statement components per month", basic and basic["months"][7] == "25000.00" and basic["total"] == "25000.00",
          basic)
    n, st = pdf_text(ss.pdf(rec1.organization, rec1.employee, data))
    check("statement PDF: one page, FY label, Apr..Mar columns", n == 1 and "2026-27" in st and "Apr" in st
          and "Mar" in st and "Net pay" in st, st[:600])
    z = zipfile.ZipFile(io.BytesIO(ss.zip_bytes(rec1.organization, rec1.employee, data)))
    check("statement ZIP: statement + monthly payslip", any(n.startswith("payslip_2026_11") for n in z.namelist())
          and any("salary_statement" in n for n in z.namelist()), z.namelist())

    emp_user_cls = rec4.employee.__class__
    from app.accounts.models import OrganizationMembership, Role, User
    role = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})[0]
    u = User.objects.create(username=f"b65_{uuid4().hex[:6]}", email=f"b65_{uuid4().hex[:6]}@x.test",
                            mobile=f"79{uuid4().int % 10**8:08d}", role=role)
    OrganizationMembership.objects.create(organization=rec4.organization, user=u, is_active=True)
    emp_user_cls.objects.filter(pk=rec4.employee_id).update(user=u)
    E = APIClient()
    E.force_authenticate(u)
    r = E.post("/payroll/my/salary-statement/", {"financial_year": 2026}, format="json")
    check("employee: my/salary-statement JSON", r.status_code == 200 and r.json()["data"]["payslips"] == 1, r.content[:300])
    r = E.post("/payroll/my/salary-statement/", {"financial_year": 2026, "format": "pdf"}, format="json")
    check("employee: statement PDF download", r.status_code == 200 and r["Content-Type"] == "application/pdf"
          and r.content[:5] == b"%PDF-", r.status_code)
    r = E.post("/payroll/my/salary-statement/", {"financial_year": 2025, "format": "pdf"}, format="json")
    check("employee: year without payslips -> 404", r.status_code == 404, r.status_code)
    r = E.post("/payroll/my/payslips/", {"financial_year": 2026}, format="json")
    r2 = E.post("/payroll/my/payslips/", {"financial_year": 2025}, format="json")
    check("my/payslips financial_year filter", r.status_code == 200 and len(r.json()["data"]) == 1
          and len(r2.json()["data"]) == 0, (r.status_code, r2.content[:200]))
    r = E.post("/payroll/salary-statement/", {"employee_id": rec4.employee_id}, format="json")
    check("employee can't use the admin statement API", r.status_code == 403, r.status_code)
    A = APIClient()
    A.force_authenticate(rec4.organization.owner)
    r = A.post("/payroll/salary-statement/", {"employee_id": rec4.employee_id, "financial_year": "2026-27",
                                              "format": "zip"}, format="json")
    check("admin: statement ZIP for an employee", r.status_code == 200 and r["Content-Type"] == "application/zip", r.status_code)
    r = A.post("/payroll/salary-statement/bulk/", {"financial_year": 2026}, format="json")
    names = zipfile.ZipFile(io.BytesIO(r.content)).namelist() if r.status_code == 200 else []
    check("admin: bulk ZIP, one statement per employee with a payslip", r.status_code == 200 and len(names) == 2
          and r["X-Statement-Count"] == "2", (r.status_code, names))
    r = A.post("/payroll/salary-statement/", {"employee_id": rec4.employee_id, "format": "xls"}, format="json")
    check("bad format refused", r.status_code == 400, r.status_code)

    # ---------------------------------------------------------------- 3. modules switched off for the platform
    from app.accounts.models import AccessRole, AccessRolePermission, Permission
    from app.subscriptions.models import Plan, PlatformSubscriptionSettings
    from common.permissions import get_permission_codes, hidden_codes
    plat = PlatformSubscriptionSettings.get()
    PlatformSubscriptionSettings.objects.filter(pk=plat.pk).update(disabled_modules=["social_media"])
    org = rec4.organization
    owner = org.owner
    check("social.manage hidden while the module is off", "social.manage" in hidden_codes()
          and "social.manage" not in get_permission_codes(owner, org), sorted(hidden_codes()))
    r = A.post("/accounts/permission/list/", {}, format="json")
    codes = [p["code"] for p in (r.json().get("data") or [])] if r.status_code == 200 else []
    check("role editor permission list leaves it out", r.status_code == 200 and "social.manage" not in codes
          and "employee.view_all" in codes, r.status_code)
    perm, _ = Permission.objects.get_or_create(code="social.manage", defaults={"group": "Social media", "label": "x"})
    ar = AccessRole.objects.create(organization=org, name=f"Mkt {uuid4().hex[:4]}")
    AccessRolePermission.objects.create(access_role=ar, permission=perm)
    r = A.post("/accounts/access-role/list/", {}, format="json")
    data = r.json().get("data") if r.status_code == 200 else None
    rows = data.get("results", data) if isinstance(data, dict) else (data or [])
    shown = next((x.get("permission_codes") for x in rows if x.get("id") == ar.id), None)
    check("role list hides it", r.status_code == 200 and shown is not None and "social.manage" not in shown,
          r.content[:300])
    from app.accounts.views import _set_role_permissions
    _set_role_permissions(ar, ["employee.view_all"])
    check("saving the role keeps the hidden code (comes back when switched on)",
          set(ar.permissions.values_list("code", flat=True)) == {"employee.view_all", "social.manage"},
          list(ar.permissions.values_list("code", flat=True)))
    from app.storage_manager import services as sm
    check("storage policy list leaves out social media files",
          "SOCIAL_MEDIA_FILES" not in [p.category for p in sm.get_policies()])
    PlatformSubscriptionSettings.objects.filter(pk=plat.pk).update(disabled_modules=[])
    check("module switched on -> code visible again", "social.manage" in get_permission_codes(owner, org)
          and "SOCIAL_MEDIA_FILES" in [p.category for p in sm.get_policies()])
    PlatformSubscriptionSettings.objects.filter(pk=plat.pk).update(disabled_modules=["social_media"])

    from app.social_media.models import SocialAccount, SocialPost
    acc = SocialAccount.objects.create(organization=org, platform="FACEBOOK", account_name="Page", account_id="1",
                                       access_token="t", is_active=True)
    post = SocialPost.objects.create(organization=org, caption="hi", status="SCHEDULED")
    from app.social_media.tasks import publish_scheduled_social_post
    res = publish_scheduled_social_post.run(post.id, ["FACEBOOK"])
    post.refresh_from_db()
    check("scheduled post while module off -> not published, back to draft", post.status == "DRAFT"
          and res["success"] is False, (post.status, res))
    SocialPost.objects.filter(pk=post.pk).update(status="SCHEDULED")
    plan = Plan.objects.create(name=f"P{uuid4().hex[:4]}", code=f"P{uuid4().hex[:6]}", modules=["attendance", "social_media"])

    out = quiet(call_command, "remove_module_access", "--module", "social_media")
    check("remove_module_access preview changes nothing", "Preview only" in out and plan.__class__.objects.get(
        pk=plan.pk).modules == ["attendance", "social_media"], out)
    out = quiet(call_command, "remove_module_access", "--module", "social_media", "--apply")
    acc.refresh_from_db()
    post.refresh_from_db()
    check("--apply removes role code, plan module, deactivates account, scheduled post -> draft",
          not AccessRolePermission.objects.filter(permission__code="social.manage").exists()
          and Plan.objects.get(pk=plan.pk).modules == ["attendance"] and not acc.is_active and post.status == "DRAFT"
          and "Restore record" in out, out)
    from app.audit.models import ActivityLog
    n_rec = ActivityLog.objects.filter(object_type="ModuleAccessRemoval").count()
    out = quiet(call_command, "remove_module_access", "--module", "social_media", "--apply")
    check("--apply again: nothing to remove, no second record", "Nothing to remove" in out
          and ActivityLog.objects.filter(object_type="ModuleAccessRemoval").count() == n_rec, out)
    from app.audit.services import purge_old_entries
    ActivityLog.objects.filter(object_type="ModuleAccessRemoval").update(created_at=date(2000, 1, 1))
    purge_old_entries(30)
    check("audit purge keeps the restore record",
          ActivityLog.objects.filter(object_type="ModuleAccessRemoval").count() == n_rec)
    out = quiet(call_command, "remove_module_access", "--module", "social_media", "--restore")
    acc.refresh_from_db()
    check("--restore puts role code, plan module and account back", AccessRolePermission.objects.filter(
        access_role=ar, permission__code="social.manage").exists() and "social_media" in Plan.objects.get(pk=plan.pk).modules
          and acc.is_active, out)
    n_perm = AccessRolePermission.objects.filter(permission__code="social.manage").count()
    out = quiet(call_command, "remove_module_access", "--module", "social_media", "--restore")
    check("--restore again: already restored, no duplicates", "already restored" in out
          and AccessRolePermission.objects.filter(permission__code="social.manage").count() == n_perm, out)
    PlatformSubscriptionSettings.objects.filter(pk=plat.pk).update(disabled_modules=[])
    try:
        quiet(call_command, "remove_module_access", "--module", "social_media", "--apply")
        refused = False
    except Exception as exc:
        refused = "still switched on" in str(exc)
    check("--apply refused while the module is still on (without --force)", refused)

    # ---------------------------------------------------------------- 4. commands safe to run twice
    from app.accounts.models import Organization
    twice = [
        ("seed_org_access", ["--update-defaults"]),
        ("seed_tax_rules", []),
        ("ensure_memberships", []),
        ("assign_company_codes", []),
        ("set_self_client", ["--apply"]),
        ("backfill_salary_packages", []),
        ("backfill_audit_organization", []),
        ("social_set_organization", []),
        ("encrypt_sensitive_fields", []),
        ("expire_comp_offs", []),
        ("referral_rewards_check", []),
        ("probation_reminders", []),
        ("document_expiry_reminders", []),
        ("employment_end_reminders", []),
        ("close_stale_support_tickets", []),
        ("subscription_daily", []),
        ("recalculate_attendance_status", ["--org", str(org.id), "--from", "2026-11-01", "--to", "2026-11-30"]),
    ]
    bad = {}
    with mock.patch("django.db.transaction.on_commit", lambda f, *a, **k: None):
        for name, args in twice:
            try:
                quiet(call_command, name, *args)
                before = table_counts()
                quiet(call_command, name, *args)
                after = table_counts()
                diff = {t: (before.get(t), after.get(t)) for t in after if before.get(t) != after.get(t)}
                if diff:
                    bad[name] = diff
            except SystemExit:
                pass
            except Exception as exc:
                if "FIELD_ENCRYPTION_KEY is not set" in str(exc):     # no key on this machine: nothing to encrypt
                    continue
                bad[name] = f"error: {exc}"[:200]
    check("every safe-to-repeat command creates nothing on a second run", not bad, bad)
    check("orgs untouched by repeats", Organization.objects.filter(pk=org.pk).exists())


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
print(f"\nBatch 65: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
