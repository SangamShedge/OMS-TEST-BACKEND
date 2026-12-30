"""
Batch 66 checks: careers page settings (theme, logo badge / dark logo, header, texts, perks, links, switches, preview),
public pages (theme, share icons, "Resume"), application form validation on the server (names, mobile, numbers,
LinkedIn, skills, consent, real resume type, question types), HR applicant LinkedIn, company expense Excel import
(template, preview checks, duplicates, run, undo, 1000-row limit). Rolled back.

    python manage.py shell -c "exec(open('scripts/test_batch66.py', encoding='utf-8').read())"
"""
import io
import sys
import traceback
from datetime import date, timedelta
from decimal import Decimal as D
from unittest import mock
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.test import Client
from rest_framework.test import APIClient

RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name + ("" if condition else f"  -> {str(detail)[:700]}"))


class Rollback(Exception):
    pass


def post(c, url, data=None, fmt="json"):
    r = c.post("/" + url, data or {}, format=fmt)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, {}


def xlsx(header, rows):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(header)
    for r in rows:
        ws.append(r)
    b = io.BytesIO()
    wb.save(b)
    return SimpleUploadedFile("expenses.xlsx", b.getvalue(),
                              content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def run():
    from app.accounts.models import Organization, OrganizationMembership, Role, User
    from app.accounts.services import seed_organization_defaults
    from app.expenses.models import Expense
    from app.projects.models import Project
    from app.recruitment import openings as op
    from app.recruitment.models import Applicant, CareersPage, JobOpening
    from app.vendors.models import Vendor

    tag = uuid4().hex[:6]
    dg = f"{int(tag, 16) % 1000:03d}"
    role, _ = Role.objects.get_or_create(name="Admin", defaults={"is_active": True})
    owner = User.objects.create(username=f"b66_{tag}", email=f"b66_{tag}@x.test", mobile=f"75{dg}00001", role=role)
    org = Organization.objects.create(organization_name=f"B66 {tag}", owner=owner)
    OrganizationMembership.objects.create(organization=org, user=owner, is_active=True)
    seed_organization_defaults(org)
    A = APIClient()
    A.force_authenticate(owner)

    # ---------------------------------------------------------------- 1. careers settings
    s, b = post(A, "recruitment/careers/settings/", {})
    d = b.get("data") or {}
    check("defaults: Light theme, brand header, logo on badge, filters + posted date on",
          s == 200 and d.get("theme_mode") == "LIGHT" and d.get("header_style") == "BRAND" and d.get("logo_on_badge")
          and d.get("show_filters") and d.get("show_posted_date") and d.get("perks") == [], d)
    s, b = post(A, "recruitment/careers/settings/", {
        "enabled": True, "theme_mode": "dark", "header_style": "LIGHT", "headline": "Build with us",
        "perks": [{"title": "Health cover", "text": "Family too"}, {"title": "Flexible hours"}],
        "contact_email": "Jobs@Example.com", "website_url": "example.com", "linkedin_url": "linkedin.com/company/x",
        "show_filters": False})
    d = b.get("data") or {}
    check("save theme / header / headline / perks / links (links get https, email lowercase)",
          s == 200 and d["theme_mode"] == "DARK" and d["header_style"] == "LIGHT" and d["headline"] == "Build with us"
          and len(d["perks"]) == 2 and d["perks"][1]["text"] == "" and d["website_url"] == "https://example.com"
          and d["contact_email"] == "jobs@example.com" and d["show_filters"] is False and "preview=" in d["preview_link"], d)
    s, b = post(A, "recruitment/careers/settings/", {"theme_mode": "BLUE", "website_url": "not a link",
                                                     "perks": [{"title": "x"}] * 7, "contact_email": "bad"})
    check("bad values refused with field errors", s == 400 and {"theme_mode", "website_url", "perks", "contact_email"}
          <= set((b.get("errors") or {}).keys()), b)
    with mock.patch("common.s3_utils.upload_to_s3", return_value="careers/logos/x/dark.png"):
        logo = SimpleUploadedFile("dark.png", b"\x89PNG\r\n\x1a\n0000", content_type="image/png")
        s, b = post(A, "recruitment/careers/settings/", {"dark_logo": logo}, "multipart")
    page = CareersPage.objects.get(organization=org)
    check("dark-background logo upload", s == 200 and page.dark_logo.name == "careers/logos/x/dark.png", b)
    bad = SimpleUploadedFile("logo.gif", b"GIF89a", content_type="image/gif")
    s, b = post(A, "recruitment/careers/settings/", {"dark_logo": bad}, "multipart")
    check("dark logo: only png / jpg / webp / svg", s == 400 and "dark_logo" in (b.get("errors") or {}), b)
    with mock.patch("common.s3_utils.delete_from_s3"):
        s, b = post(A, "recruitment/careers/settings/", {"remove_dark_logo": True})
    page.refresh_from_db()
    check("remove dark logo", s == 200 and not page.dark_logo, b)

    # ---------------------------------------------------------------- 2. public pages
    qs = [{"label": "Can you join within 30 days?", "type": "YESNO", "required": True},
          {"label": "Preferred shift", "type": "CHOICE", "options": ["Morning", "Evening"], "required": False},
          {"label": "Years with Django", "type": "NUMBER", "min": 0, "max": 30, "required": True},
          {"label": "Why us?", "type": "TEXT", "max_length": 20}]
    errs = {}
    parsed = op._questions(qs, errs)
    check("question types: CHOICE options, NUMBER min/max, TEXT max_length", not errs and parsed[1]["options"]
          == ["Morning", "Evening"] and parsed[2]["max"] == 30 and parsed[3]["max_length"] == 20, (errs, parsed))
    e2 = {}
    op._questions([{"label": "x", "type": "CHOICE", "options": ["only"]}], e2)
    e3 = {}
    op._questions([{"label": "x", "type": "NUMBER", "min": 5, "max": 1}], e3)
    check("CHOICE needs 2-10 options; NUMBER min <= max", "questions" in e2 and "questions" in e3, (e2, e3))
    job = JobOpening.objects.create(organization=org, title="Backend Developer", status="OPEN", token=uuid4().hex,
                                    description="APIs", questions=parsed, closes_on=date.today() + timedelta(days=10))
    C = Client()
    with mock.patch.object(op, "accepting", return_value=(True, "")):
        h = C.get(f"/recruitment/careers/{page.slug}/").content.decode()
        check("careers page: dark theme, light header, headline, perks, no filters", "color-scheme: dark" in h
              and "hero light" in h and "Build with us" in h and "Health cover" in h and 'id="q"' not in h, h[:300])
        CareersPage.objects.filter(pk=page.pk).update(theme_mode="LIGHT", enabled=False)
        r = C.get(f"/recruitment/careers/{page.slug}/")
        check("switched off -> not shown", r.status_code == 404)
        page.refresh_from_db()
        r = C.get(f"/recruitment/careers/{page.slug}/?preview={op.preview_token(page)}")
        check("preview link shows it while off (with a preview banner, not indexed)", r.status_code == 200
              and "Preview" in r.content.decode() and "noindex" in r.content.decode())
        r = C.get(f"/recruitment/careers/{page.slug}/?preview=forged")
        check("forged preview token refused", r.status_code == 404)
        CareersPage.objects.filter(pk=page.pk).update(enabled=True)
        h = C.get(f"/recruitment/careers/{page.slug}/").content.decode()
        check("Light theme: no dark rules", "color-scheme: light" in h and "prefers-color-scheme: dark" not in h)
        h = C.get(f"/recruitment/jobs/{job.token}/").content.decode()
        check("job page: share icons, 'Resume' spelling, required stars, consent, sticky bar",
              'href="#i-wa"' in h and 'href="#i-in"' in h and 'href="#i-fb"' in h and "Résumé" not in h
              and "Resume" in h and 'class="req"' in h and 'name="consent"' in h and 'id="mbar"' in h, h[:200])
        check("number boxes are text with keypads (no type=number)", 'type="number"' not in h
              and 'inputmode="decimal"' in h and 'inputmode="numeric"' in h)

        # ---------------------------------------------------------------- 3. application validation
        good = {"first_name": "Ravi", "last_name": "Tiwari", "email": f"ravi{tag}@mail.com", "mobile": "+91 98765 43210",
                "city": "Pune", "linkedin_url": "linkedin.com/in/ravi", "total_experience_years": "2.5",
                "notice_period_days": "30", "current_ctc": "6,00,000", "expected_ctc": "800000",
                "skills": "Django, MySQL, django", "answer_q1": "yes", "answer_q2": "Morning", "answer_q3": "4",
                "consent": "1"}
        pdf = lambda: SimpleUploadedFile("cv.pdf", b"%PDF-1.4 test", content_type="application/pdf")  # noqa: E731

        def try_apply(data, resume="pdf"):
            files = {"resume": pdf()} if resume == "pdf" else ({"resume": resume} if resume else {})
            try:
                return op.apply(job, data, files, ip=f"10.6.{uuid4().int % 250}.{uuid4().int % 250}"), {}
            except op.OpeningError as exc:
                return None, exc.errors or {"_": exc.message}

        _a, e = try_apply({**good, "first_name": "R4vi", "last_name": ""})
        check("names: digits refused, empty required", "first_name" in e and "last_name" in e, e)
        _a, e = try_apply({**good, "mobile": "98765abc10"})
        _b, e2 = try_apply({**good, "mobile": "5876543210"})
        check("mobile: letters refused, must start 6-9", "mobile" in e and "mobile" in e2, (e, e2))
        _a, e = try_apply({**good, "total_experience_years": "-2", "notice_period_days": "30.5",
                           "current_ctc": "6 lakh", "expected_ctc": "-1"})
        check("numbers: negative / decimal days / text refused",
              e.get("total_experience_years") == ["Can't be negative."] and "notice_period_days" in e
              and "current_ctc" in e and e.get("expected_ctc") == ["Can't be negative."], e)
        _a, e = try_apply({**good, "total_experience_years": "2.55", "linkedin_url": "not a link"})
        check("experience one decimal; bad link refused", "total_experience_years" in e and "linkedin_url" in e, e)
        _a, e = try_apply({**good, "skills": ",".join(f"s{i}" for i in range(21))})
        check("at most 20 skills", "skills" in e, e)
        _a, e = try_apply({**good, "consent": ""})
        check("consent required", "consent" in e, e)
        _a, e = try_apply({**good, "answer_q1": "maybe", "answer_q2": "Night", "answer_q3": "31"})
        check("questions: Yes/No, choice must be an option, number within min/max",
              {"answer_q1", "answer_q2", "answer_q3"} <= set(e), e)
        _a, e = try_apply({**good, "answer_q4": "x" * 21})
        check("text question max length", "answer_q4" in e, e)
        fake = SimpleUploadedFile("cv.pdf", b"MZ\x90\x00 not a pdf", content_type="application/pdf")
        _a, e = try_apply(good, fake)
        check("renamed file refused (real type checked)", "resume" in e, e)
        docx = SimpleUploadedFile("cv.docx", b"PK\x03\x04 docx", content_type="application/octet-stream")
        with mock.patch("common.s3_utils.upload_to_s3", return_value="recruitment/documents/cv.docx"), \
                mock.patch("django.db.transaction.on_commit", lambda f, *a, **k: None):
            a, e = try_apply(good, docx)
        check("good application saved: mobile cleaned, CTC commas ok, LinkedIn https, skills de-duplicated, consent time",
              a is not None and a.mobile == "9876543210" and a.current_ctc == D("600000")
              and a.linkedin_url == "https://linkedin.com/in/ravi" and a.skills == "Django, MySQL"
              and a.consent_at is not None and a.answers["q1"]["answer"] == "YES" and a.total_experience_years == D("2.5"),
              (e, a and (a.mobile, a.current_ctc, a.linkedin_url, a.skills)))

    # ---------------------------------------------------------------- 4. HR applicant form LinkedIn
    s, b = post(A, "recruitment/applicant/create/", {"first_name": "Neha", "last_name": "Joshi", "email": f"n{tag}@x.com",
                                                     "mobile": f"98{dg}11111", "linkedin_url": "not a link"})
    check("HR form: bad LinkedIn refused", s == 400 and "linkedin_url" in (b.get("errors") or {}), b)
    s, b = post(A, "recruitment/applicant/create/", {"first_name": "Neha", "last_name": "Joshi", "email": f"n{tag}@x.com",
                                                     "mobile": f"98{dg}11111", "linkedin_url": "linkedin.com/in/neha"})
    ap = Applicant.objects.filter(organization=org, email=f"n{tag}@x.com").first()
    check("HR form: LinkedIn saved (consent not needed)", s in (200, 201) and ap and ap.linkedin_url
          == "https://linkedin.com/in/neha" and ap.consent_at is None, b)

    # ---------------------------------------------------------------- 5. expense import
    v = Vendor.objects.create(organization=org, vendor_code=f"V{tag}", vendor_name="Airtel Business")
    p = Project.objects.create(organization=org, project_code=f"P{tag}", project_name="Website", client=None) \
        if Project._meta.get_field("client").null else None
    r = A.post("/imports/templates/", {"kind": "EXPENSES"}, format="json")
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(r.content)) if r.status_code == 200 else None
    check("expense template: Data / Help / Lists with categories, methods, vendors",
          wb is not None and "Category" in [c.value for c in wb["Lists"][1]]
          and "Airtel Business" in [c.value for c in wb["Lists"]["D"]] and wb["Data"]["A1"].value == "Expense date *",
          r.status_code)
    Expense.objects.create(organization=org, expense_number=f"EX{tag}", title="Old rent", expense_type="rent",
                           amount=D("15000"), expense_date=date(2026, 11, 1))
    header = ["Expense date", "Title", "Category", "Amount", "Description", "Due date", "Vendor", "Project",
              "Payment status", "Payment date", "Payment method", "Reference number", "Notes"]
    rows = [
        ["05-12-2026", "Internet December", "Utilities", "2,360", "", "", v.vendor_code, "", "Paid", "06-12-2026", "UPI", "UTR1", ""],
        ["2026-12-07", "Printer paper", "office", 540.5, "", "", "", "", "", "", "", "", ""],
        ["07-12-2026", "Taxi", "Food & fun", "300", "", "", "", "", "", "", "", "", ""],
        ["08-12-2026", "Courier", "Other", "-10", "", "", "", "", "", "", "", "", ""],
        ["09-12-2026", "Hosting", "Cloud", "999", "", "", "", "", "Paid", "", "", "", ""],
        ["10-12-2026", "Snacks", "Food", "200", "", "", "", "", "Unpaid", "", "Cash", "", ""],
        ["05-12-2026", "Internet December", "Utilities", "2360", "", "", "Airtel Business", "", "Paid", "06-12-2026", "UPI", "UTR1", ""],
        ["01-11-2026", "Old rent", "Rent", "15000", "", "", "", "", "", "", "", "", ""],
        ["11-12-2026", "Domain", "Software", "800", "", "2026-12-01", "Nobody Ltd", "", "", "", "", "", ""],
    ]
    s, b = post(A, "imports/preview/", {"kind": "EXPENSES", "file": xlsx(header, rows)}, "multipart")
    jd = b.get("data") or {}
    errs = {e["row"]: e["errors"] for e in jd.get("errors", [])} if s in (200, 201) else {}
    check("preview: 2 valid rows, 7 with errors", s in (200, 201) and jd.get("valid_rows") == 2 and jd.get("error_rows") == 7, b)
    check("row checks: category, negative amount, paid needs date+method, unpaid can't have method",
          "category" in errs.get(4, {}) and "amount" in errs.get(5, {}) and {"payment_date", "payment_method"}
          <= set(errs.get(6, {})) and "payment_method" in errs.get(7, {}), errs)
    check("duplicates: same row in file, already saved", "Same expense as row 2" in str(errs.get(8))
          and f"Already saved as EX{tag}" in str(errs.get(9)), (errs.get(8), errs.get(9)))
    check("vendor not found, due date before expense date", "vendor" in errs.get(10, {}) and "due_date" in errs.get(10, {}),
          errs.get(10))
    from app.data_import import views as iv
    with mock.patch.object(iv, "_start", lambda jid: __import__("app.data_import.tasks", fromlist=["x"]).run_import_task(jid)):
        s, b = post(A, "imports/confirm/", {"job_id": jd.get("id")})
    from app.data_import.models import ImportJob
    job_i = ImportJob.objects.get(pk=jd.get("id"))
    made = Expense.objects.filter(organization=org, title__in=["Internet December", "Printer paper"])
    paid = made.filter(title="Internet December").first()
    check("confirm: 2 expenses with numbers, vendor linked, paid fields kept", s == 200 and job_i.status == "DONE"
          and made.count() == 2 and paid and paid.vendor_id == v.id and paid.payment_method == "upi"
          and paid.amount == D("2360") and all(m.expense_number for m in made), (s, job_i.status, job_i.results))
    paper = made.get(title="Printer paper")
    Expense.objects.filter(pk=paper.pk).update(notes="edited", updated_at=job_i.finished_at + timedelta(minutes=5))
    s, b = post(A, "imports/undo/", {"job_id": job_i.id})
    check("undo: removes untouched, keeps edited", s == 200 and not Expense.objects.filter(pk=paid.pk).exists()
          and Expense.objects.filter(pk=paper.pk).exists() and len((b.get("data") or {}).get("undo", {}).get("skipped", []))
          == 1, b)
    s, b = post(A, "imports/undo/", {"job_id": job_i.id})
    check("undo twice refused", s == 400, b)
    big = [["05-12-2026", f"Row {i}", "Other", "10"] + [""] * 9 for i in range(1001)]
    s, b = post(A, "imports/preview/", {"kind": "EXPENSES", "file": xlsx(header, big)}, "multipart")
    check("more than 1000 rows refused", s == 400 and "1000" in b.get("message", ""), b.get("message"))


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
print(f"\nBatch 66: {passed}/{len(RESULTS)} passed (all changes rolled back)")
if passed != len(RESULTS):
    sys.exit(1)
