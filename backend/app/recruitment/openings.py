"""
Batch 60: job openings, careers page, public application form, employee referral links.

Public URLs (no login)
  /recruitment/careers/<slug>/            careers page: every OPEN opening (company switches it on)
  /recruitment/jobs/<token>/              one opening + application form (GET page, POST multipart)
  ?ref=<code>                             employee referral code: the application counts as that employee's referral
  JSON for own websites / apps: public/careers/ {slug}, public/job/ {token}, public/apply/ (multipart)

An application creates an Applicant (stage APPLICANT, status PENDING, source WEBSITE or REFERRAL,
applied_via_link, job_opening, answers) and saves the resume as an applicant document (RESUME).
Batch 66: every field is checked on the server too (names, Indian mobile, digits-only numbers, LinkedIn link, skills,
resume real file type, consent); question types TEXT (max_length), YESNO, NUMBER (min / max), CHOICE (options).
Spam: hidden field "website" must stay empty, 10 submissions per IP per hour, one application per opening per
email / mobile, no new application while the person is an open applicant or active employee, file type / size checked.
An opening accepts applications while: status OPEN, link on, closing date not passed, the company is active and
its plan includes recruitment (not read-only).
"""
import re
import secrets
from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from .models import Applicant, CareersPage, JobOpening, ReferralLink
from common.links import public_base, public_url  # batch 64

MAX_RESUME = 5 * 1024 * 1024
RESUME_EXT = (".pdf", ".doc", ".docx")
PER_IP_PER_HOUR = 10
QUESTION_TYPES = ("TEXT", "YESNO", "NUMBER", "CHOICE")
MOBILE_RE = re.compile(r"^[6-9]\d{9}$")
NAME_RE = re.compile(r"^[^\W\d_](?:[^\W\d_]|[ .'-])*$")                 # letters (any language), space . ' -
CITY_RE = re.compile(r"^[^\W\d_](?:[^\W\d_]|[ .'()-])*$")
MAX_SKILLS = 20


def clean_url(value):
    """'linkedin.com/in/x' -> 'https://linkedin.com/in/x'; None when it is not a web link."""
    v = str(value or "").strip()
    if not v:
        return None
    if not re.match(r"^https?://", v, re.I):
        v = "https://" + v
    if len(v) > 300 or not re.match(r"^https?://([a-z0-9-]+\.)+[a-z]{2,}(:\d+)?(/[^\s]*)?$", v, re.I):
        return None
    return v


def clean_mobile(value):
    """'+91 98765 43210' / '098765-43210' -> '9876543210'; letters anywhere -> None."""
    v = str(value or "").strip()
    if not v or re.search(r"[^\d+\s()-]", v):
        return None
    d = re.sub(r"\D", "", v)
    if len(d) == 12 and d.startswith("91"):
        d = d[2:]
    elif len(d) == 11 and d.startswith("0"):
        d = d[1:]
    return d if MOBILE_RE.match(d) else None


def clean_number(value, lo, hi, decimals=0):
    """Digits only (commas allowed for money); no minus, no letters. Returns Decimal / int or raises ValueError."""
    v = str(value or "").replace(",", "").replace(" ", "").strip()
    pattern = r"^\d+$" if decimals == 0 else r"^\d+(\.\d{1,%d})?$" % decimals
    if not re.match(pattern, v):
        raise ValueError
    d = Decimal(v)
    if not lo <= d <= hi:
        raise ValueError
    return int(d) if decimals == 0 else d


def resume_type_ok(upload):
    """The file really is a PDF / DOCX / DOC (looks at the first bytes, not only the name)."""
    try:
        pos = upload.tell() if hasattr(upload, "tell") else 0
        head = upload.read(8)
        upload.seek(pos)
    except Exception:
        return False
    name = (upload.name or "").lower()
    if name.endswith(".pdf"):
        return head.startswith(b"%PDF-")
    if name.endswith(".docx"):
        return head.startswith(b"PK\x03\x04")
    if name.endswith(".doc"):
        return head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
    return False
RESERVED_SLUGS = {"settings", "public", "list", "my",
                  # batch 66b: system words never used as a careers address
                  "admin", "api", "jobs", "job", "careers", "career", "login", "logout", "static", "media", "www",
                  "help", "support", "preview", "apply", "slug-check", "recruitment", "superadmin", "console"}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,58}$")


def _slug_clean(text):
    s = re.sub(r"[^a-z0-9-]+", "-", str(text or "").strip().lower())
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s[:52]


def _slug_free(slug, org):
    return SLUG_RE.match(slug) and slug not in RESERVED_SLUGS and not CareersPage.objects.filter(
        slug=slug).exclude(organization=org).exists()


def slug_check(org, value):
    """Batch 66b: can this company use this careers address? -> {slug, available, reason, suggestion}.
    reason TAKEN | RESERVED | BAD_FORMAT; suggestion is always free and valid. Same rules as careers/settings/."""
    slug = str(value or "").strip().lower()
    if SLUG_RE.match(slug) and slug not in RESERVED_SLUGS:
        if not CareersPage.objects.filter(slug=slug).exclude(organization=org).exists():
            return {"slug": slug, "available": True, "reason": None, "suggestion": None}
        reason = "TAKEN"
    elif SLUG_RE.match(slug):
        reason = "RESERVED"
    else:
        reason = "BAD_FORMAT"
    base = _slug_clean(slug)[:52] if reason != "BAD_FORMAT" else _slug_clean(slug)
    if len(base) < 3:
        base = _slug_clean(slugify(getattr(org, "organization_name", "") or "")) or "company"
    candidates = []
    if reason == "RESERVED":
        candidates.append(f"{base}-careers")
    elif reason == "BAD_FORMAT":
        candidates.append(base)
    candidates += [f"{base}-{n}" for n in range(2, 100)]
    suggestion = next((c for c in candidates if _slug_free(c, org)), None)
    if suggestion is None:
        while True:
            c = f"{base[:45]}-{secrets.token_hex(3)}"
            if _slug_free(c, org):
                suggestion = c
                break
    return {"slug": slug, "available": False, "reason": reason, "suggestion": suggestion}


class OpeningError(Exception):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.message, self.errors, self.http_status = message, errors or {}, http_status


def new_token():
    return secrets.token_urlsafe(18)[:24]


# ---------------------------------------------------------------- links
def job_url(request, o, ref=None):
    url = public_url(f"/recruitment/jobs/{o.token}/", request)
    return url + (f"?ref={ref}" if ref else "")


def careers_url(request, page, ref=None):
    path = f"/recruitment/careers/{page.slug}/"
    url = public_url(path, request)
    return url + (f"?ref={ref}" if ref else "")


def careers_page(org):
    page = CareersPage.objects.filter(organization=org).first()
    if page:
        return page
    base = slugify(org.organization_name)[:40] or "company"
    slug = base
    if len(slug) < 3 or slug in RESERVED_SLUGS:
        slug = f"{base}-jobs"
    while CareersPage.objects.filter(slug=slug).exists():
        slug = f"{base}-{secrets.token_hex(2)}"
    return CareersPage.objects.create(organization=org, slug=slug)


# ---------------------------------------------------------------- admin side
def opening_row(o, request=None, counts=None):
    c = counts.get(o.id, 0) if counts is not None else o.applicants.count()
    return {
        "id": o.id, "title": o.title, "status": o.status, "status_label": o.get_status_display(),
        "department": {"id": o.department_id, "name": o.department.name} if o.department_id else None,
        "designation": {"id": o.designation_id, "name": o.designation.name} if o.designation_id else None,
        "branch": {"id": o.branch_id, "name": o.branch.name} if o.branch_id else None,
        "location": o.location, "job_type": o.job_type, "job_type_label": o.get_job_type_display(),
        "work_mode": o.work_mode, "work_mode_label": o.get_work_mode_display(),
        "experience_min": o.experience_min, "experience_max": o.experience_max, "salary_text": o.salary_text,
        "description": o.description, "openings": o.openings, "closes_on": o.closes_on, "questions": o.questions,
        "rounds": o.rounds or [],                                # batch 62
        "resume_required": o.resume_required, "link_enabled": o.link_enabled,
        "accepting": accepting(o)[0], "not_accepting_reason": accepting(o)[1],
        "link": job_url(request, o), "applications": c, "created_at": o.created_at, "updated_at": o.updated_at,
    }


def _dec(v, field, errors):
    if v in (None, ""):
        return None
    try:
        d = Decimal(str(v))
        if d < 0 or d > 60:
            raise InvalidOperation
        return d
    except (InvalidOperation, ValueError):
        errors[field] = ["0 to 60 years."]
        return None


def _questions(value, errors):
    if value in (None, ""):
        return []
    if not isinstance(value, list) or len(value) > 15:
        errors["questions"] = ["A list of up to 15 questions."]
        return []
    out = []
    for i, q in enumerate(value):
        if not isinstance(q, dict) or not str(q.get("label") or "").strip():
            errors["questions"] = [f"Question {i + 1}: label is required."]
            return []
        t = str(q.get("type") or "TEXT").upper()
        if t not in QUESTION_TYPES:
            errors["questions"] = [f"Question {i + 1}: type TEXT, YESNO, NUMBER or CHOICE."]
            return []
        row = {"id": f"q{i + 1}", "label": str(q["label"]).strip()[:200], "type": t,
               "required": bool(q.get("required"))}
        if t == "CHOICE":                                                         # batch 66
            opts = q.get("options")
            if isinstance(opts, str):
                opts = [x for x in opts.split(",")]
            opts = [str(x).strip()[:80] for x in (opts or []) if str(x).strip()]
            opts = list(dict.fromkeys(opts))
            if not 2 <= len(opts) <= 10:
                errors["questions"] = [f"Question {i + 1}: a choice needs 2 to 10 options."]
                return []
            row["options"] = opts
        elif t == "NUMBER":
            for k in ("min", "max"):
                if q.get(k) not in (None, ""):
                    try:
                        row[k] = float(Decimal(str(q[k])))
                    except (InvalidOperation, ValueError):
                        errors["questions"] = [f"Question {i + 1}: {k} must be a number."]
                        return []
            if "min" in row and "max" in row and row["min"] > row["max"]:
                errors["questions"] = [f"Question {i + 1}: min is more than max."]
                return []
        elif t == "TEXT":
            try:
                ml = int(q.get("max_length") or 1000)
            except (TypeError, ValueError):
                ml = 1000
            row["max_length"] = max(10, min(ml, 3000))
        out.append(row)
    return out


def _rounds(value, errors):
    if isinstance(value, str):
        import json
        try:
            value = json.loads(value) if value.strip().startswith("[") else [x for x in value.split(",")]
        except ValueError:
            value = None
    if value in (None, ""):
        return []
    if not isinstance(value, list) or len(value) > 10:
        errors["rounds"] = ["A list of up to 10 round names, in order."]
        return []
    out, seen = [], set()
    for v in value:
        name = str((v.get("name") if isinstance(v, dict) else v) or "").strip()[:100]
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


def save_opening(org, data, user, opening=None):
    from app.employees.services import resolve_org_assignments
    errors = {}
    o = opening or JobOpening(organization=org, created_by=user, token=new_token())

    def has(k):
        return opening is None or k in data

    if has("title"):
        title = str(data.get("title") or "").strip()
        if not title:
            errors["title"] = ["Required."]
        o.title = title[:150]
    refs = {k: data.get(k) for k in ("department_id", "designation_id", "branch_id") if k in data}
    if refs:
        changes, errs = resolve_org_assignments(refs, org)
        errors.update(errs or {})
        o.department = changes.get("department_ref", o.department if "department_id" not in refs else None)
        o.designation = changes.get("designation_ref", o.designation if "designation_id" not in refs else None)
        o.branch = changes.get("branch", o.branch if "branch_id" not in refs else None)
    for k, n in (("location", 150), ("salary_text", 100)):
        if k in data:
            setattr(o, k, str(data.get(k) or "").strip()[:n])
    if "description" in data:
        o.description = str(data.get("description") or "").strip()[:20000]
    for k, choices in (("job_type", JobOpening.JOB_TYPE_CHOICES), ("work_mode", JobOpening.WORK_MODE_CHOICES)):
        if k in data:
            v = str(data.get(k) or "").upper()
            if v not in dict(choices):
                errors[k] = [" | ".join(dict(choices))]
            else:
                setattr(o, k, v)
    if "experience_min" in data:
        o.experience_min = _dec(data.get("experience_min"), "experience_min", errors)
    if "experience_max" in data:
        o.experience_max = _dec(data.get("experience_max"), "experience_max", errors)
    if o.experience_min is not None and o.experience_max is not None and o.experience_min > o.experience_max:
        errors["experience_max"] = ["Must be at least experience_min."]
    if "openings" in data:
        try:
            o.openings = int(data.get("openings"))
            if not 1 <= o.openings <= 1000:
                raise ValueError
        except (TypeError, ValueError):
            errors["openings"] = ["1 to 1000."]
    if "closes_on" in data:
        v = data.get("closes_on")
        try:
            o.closes_on = date.fromisoformat(str(v)) if v else None
        except ValueError:
            errors["closes_on"] = ["YYYY-MM-DD."]
    if "questions" in data:
        o.questions = _questions(data.get("questions"), errors)
    if "rounds" in data:                                       # batch 62: interview rounds in order
        o.rounds = _rounds(data.get("rounds"), errors)
    for k in ("resume_required", "link_enabled"):
        if k in data:
            v = data.get(k)
            setattr(o, k, v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes"))
    if "status" in data:
        v = str(data.get("status") or "").upper()
        if v not in dict(JobOpening.STATUS_CHOICES):
            errors["status"] = ["DRAFT, OPEN or CLOSED."]
        else:
            o.status = v
    if errors:
        raise OpeningError("Validation failed.", errors)
    o.updated_by = user
    o.save()
    return o


# ---------------------------------------------------------------- public side
def accepting(o):
    """(True, None) or (False, reason)."""
    if o.status != "OPEN":
        return False, "This job is not open."
    if not o.link_enabled:
        return False, "This link is switched off."
    if o.closes_on and o.closes_on < timezone.localdate():
        return False, "Applications for this job are closed."
    org = o.organization
    if not org.is_active:
        return False, "This company is not hiring right now."
    try:
        from app.subscriptions.services import entitlement
        ent = entitlement(org)
        if "recruitment" not in ent["modules"] or ent["read_only"]:
            return False, "This company is not hiring right now."
    except Exception:                                          # noqa: BLE001
        pass
    return True, None


def public_job(o, request=None, ref=None):
    return {
        "token": o.token, "title": o.title, "company": o.organization.organization_name,
        "department": o.department.name if o.department_id else None,
        "location": o.location or (o.branch.name if o.branch_id else ""), "job_type": o.get_job_type_display(),
        "work_mode": o.get_work_mode_display(), "experience_min": o.experience_min,
        "experience_max": o.experience_max, "salary_text": o.salary_text, "description": o.description,
        "openings": o.openings, "closes_on": o.closes_on, "questions": o.questions,
        "resume_required": o.resume_required, "accepting": accepting(o)[0], "link": job_url(request, o, ref),
        "job_type_code": o.job_type, "work_mode_code": o.work_mode,                       # batch 62: filters
        "posted_on": o.created_at, "summary": " ".join((o.description or "").split())[:180],
    }


def open_openings(org):
    rows = JobOpening.objects.filter(organization=org, status="OPEN", link_enabled=True).select_related(
        "department", "branch", "organization").order_by("-created_at")
    return [o for o in rows if accepting(o)[0]]


def referrer(org, code):
    if not code:
        return None
    link = ReferralLink.objects.select_related("employee").filter(organization=org, code=str(code)[:24]).first()
    if link and link.employee.is_active and link.employee.employment_status in ("ACTIVE", "ON_LEAVE"):
        return link.employee
    return None


def referral_link(employee):
    link = ReferralLink.objects.filter(employee=employee).first()
    if link:
        return link
    return ReferralLink.objects.create(organization=employee.organization, employee=employee,
                                       code=secrets.token_urlsafe(9)[:12])


def _limit(ip):
    key = f"recruit-apply:{ip or 'unknown'}"
    n = cache.get(key, 0)
    if n >= PER_IP_PER_HOUR:
        raise OpeningError("Too many applications from this connection. Please try again later.", http_status=429)
    cache.set(key, n + 1, 3600)


def _val(data, k):
    v = data.get(k)
    return str(v).strip() if v is not None else ""


@transaction.atomic
def apply(o, data, files, ref_code=None, ip=None):
    ok, why = accepting(o)
    if not ok:
        raise OpeningError(why, http_status=410)
    if _val(data, "website"):                       # honeypot: people never fill it
        raise OpeningError("Your application could not be sent.", http_status=400)
    _limit(ip)
    errors = {}
    first, last = " ".join(_val(data, "first_name").split()), " ".join(_val(data, "last_name").split())
    email = _val(data, "email").lower()
    for key, v, label in (("first_name", first, "First name"), ("last_name", last, "Last name")):
        if not v:
            errors[key] = [f"{label} is required."]
        elif not 2 <= len(v) <= 50 or not NAME_RE.match(v):
            errors[key] = [f"{label}: letters only (2 to 50)."]
    if not email:
        errors["email"] = ["Email is required."]
    elif len(email) > 254 or not re.match(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", email):
        errors["email"] = ["Enter a valid email, e.g. name@mail.com."]
    mobile = clean_mobile(_val(data, "mobile"))
    if not _val(data, "mobile"):
        errors["mobile"] = ["Mobile number is required."]
    elif not mobile:
        errors["mobile"] = ["Enter a 10-digit mobile number starting 6-9."]
    city = " ".join(_val(data, "city").split())
    if city and (len(city) > 100 or not CITY_RE.match(city)):
        errors["city"] = ["City: letters only."]
    linkedin = None
    if _val(data, "linkedin_url"):
        linkedin = clean_url(_val(data, "linkedin_url"))
        if not linkedin:
            errors["linkedin_url"] = ["Enter a link like linkedin.com/in/your-name."]
    nums = {}
    for k, lo, hi, dec, msg in (
            ("total_experience_years", 0, 60, 1, "Years from 0 to 60, e.g. 2 or 2.5."),
            ("notice_period_days", 0, 365, 0, "Whole days from 0 to 365."),
            ("current_ctc", 0, 10 ** 10, 2, "Numbers only, e.g. 600000."),
            ("expected_ctc", 0, 10 ** 10, 2, "Numbers only, e.g. 800000.")):
        v = _val(data, k)
        if v:
            try:
                nums[k] = clean_number(v, lo, hi, dec)
            except (ValueError, InvalidOperation):
                errors[k] = [("Can't be negative." if v.lstrip().startswith("-") else msg)]
    skills = [x.strip() for x in re.split(r"[,\n]", _val(data, "skills")) if x.strip()]
    seen_sk, uniq = set(), []
    for x in skills:                                  # same skill once (any case), first spelling kept
        if x[:60].lower() not in seen_sk:
            seen_sk.add(x[:60].lower())
            uniq.append(x[:60])
    skills = uniq
    if len(skills) > MAX_SKILLS:
        errors["skills"] = [f"At most {MAX_SKILLS} skills."]
    if str(data.get("consent") or "").lower() not in ("1", "true", "on", "yes"):
        errors["consent"] = ["Please agree so we can use your details for hiring."]
    answers = {}
    for q in o.questions or []:
        key = f"answer_{q['id']}"
        v = _val(data, key)
        if q.get("required") and not v:
            errors[key] = ["This question is required."]
            continue
        if not v:
            continue
        t = q.get("type")
        if t == "YESNO" and v.upper() not in ("YES", "NO"):
            errors[key] = ["Choose Yes or No."]
        elif t == "CHOICE" and v not in (q.get("options") or []):
            errors[key] = ["Choose one of the options."]
        elif t == "NUMBER":
            lo, hi = q.get("min"), q.get("max")
            if not re.match(r"^\d+(\.\d+)?$", v.replace(",", "")):
                errors[key] = ["Numbers only."]
            else:
                n = float(v.replace(",", ""))
                if lo is not None and n < lo or hi is not None and n > hi:
                    errors[key] = [f"Between {lo if lo is not None else 0:g} and {hi:g}." if hi is not None
                                   else f"At least {lo:g}."]
        elif t == "TEXT" and len(v) > int(q.get("max_length") or 1000):
            errors[key] = [f"At most {int(q.get('max_length') or 1000)} characters."]
        if key not in errors:
            answers[q["id"]] = {"question": q["label"], "answer": (v.upper() if t == "YESNO" else v)[:3000]}
    resume = files.get("resume") if files else None
    if resume:
        if resume.size > MAX_RESUME:
            errors["resume"] = ["The resume is over 5 MB."]
        elif not resume.name.lower().endswith(RESUME_EXT) or not resume_type_ok(resume):
            errors["resume"] = ["Upload a real PDF, DOC or DOCX file."]
    elif o.resume_required:
        errors["resume"] = ["Please attach your resume."]
    if errors:
        raise OpeningError("Please correct the highlighted details.", errors)
    org = o.organization
    if Applicant.objects.filter(organization=org, job_opening=o, is_active=True).filter(
            models_q(email, mobile)).exists():
        raise OpeningError("You have already applied for this job. We will contact you.", http_status=409)
    from .services import add_documents, create_applicant, find_duplicate, RecruitmentError
    dup = find_duplicate(org, email, mobile)
    if dup:
        raise OpeningError("We already have an application from you. Our team will contact you.", http_status=409)
    ref = referrer(org, ref_code)
    validated = {
        "first_name": first[:100], "last_name": last[:100], "email": email, "mobile": mobile,
        "current_company": _val(data, "current_company")[:150] or None,
        "current_designation": _val(data, "current_designation")[:150] or None,
        "city": city[:100] or None, "skills": ", ".join(skills)[:3000] or None,
        "linkedin_url": linkedin, "consent_at": timezone.now(),                                  # batch 66
        "remarks": (_val(data, "cover_note")[:3000] or None),
        "position_title": o.title[:150], "source": "REFERRAL" if ref else "WEBSITE", "referred_by": ref,
        "applied_on": timezone.localdate(), "job_opening": o, "applied_via_link": True, "answers": answers,
        **nums,
    }
    position = {k: v for k, v in (("department", o.department), ("designation", o.designation),
                                  ("branch", o.branch)) if v is not None}
    try:
        applicant = create_applicant(org, validated, position, None)
    except RecruitmentError:
        raise OpeningError("We already have an application from you. Our team will contact you.", http_status=409)
    if resume:
        from common.s3_utils import upload_to_s3
        add_documents(applicant, [("RESUME", resume.name[:200], upload_to_s3(file=resume,
                                                                             folder="recruitment/documents"))], None)
    transaction.on_commit(lambda: _tell_hr(applicant, o, ref))
    return applicant


def models_q(email, mobile):
    from django.db.models import Q
    return Q(email__iexact=email) | Q(mobile=mobile)


def _tell_hr(applicant, o, ref):
    try:
        from app.approvals.engine import _users_with_code
        from app.communications.notification_service import notify
        org = o.organization
        users = set(_users_with_code(org, "applicant.update"))
        if org.owner_id:
            users.add(org.owner)
        if users:
            notify(users=list(users), event_code="APPLICATION_RECEIVED", title=f"New application: {o.title}",
                   body=f"{applicant.full_name} ({applicant.applicant_code}) applied"
                        + (f", referred by {ref.first_name} {ref.last_name or ''}".rstrip() if ref else "") + ".",
                   reference_type="applicant", reference_id=applicant.id)
    except Exception:                                          # noqa: BLE001
        import logging
        logging.getLogger(__name__).exception("Application notice failed")


def _rgb(color):
    try:
        return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
    except (ValueError, TypeError, IndexError):
        return None


def _luma(rgb):
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def theme(org):
    """Batch 62 / 66: look of every public page of the company (careers page settings)."""
    page = CareersPage.objects.filter(organization=org).first() if org else None
    color = (page.brand_color if page and page.brand_color else "#173b67").lower()
    rgb = _rgb(color)
    if rgb is None:
        color, rgb = "#173b67", (0x17, 0x3b, 0x67)
    light = _luma(rgb) > 170
    # a readable brand colour for links / text on white: very light brand colours are darkened
    k = 1.0 if _luma(rgb) <= 150 else 150 / max(_luma(rgb), 1)
    ink = "#%02x%02x%02x" % tuple(int(c * k) for c in rgb)
    # and a readable one on dark backgrounds: dark brand colours are lightened towards white
    t = 0.0 if _luma(rgb) >= 170 else min(1.0, (170 - _luma(rgb)) / (255 - _luma(rgb)) + 0.15)
    ink_dark = "#%02x%02x%02x" % tuple(int(c + (255 - c) * t) for c in rgb)
    return {"brand": color, "brand_rgb": "%d,%d,%d" % rgb, "brand_text": "#111827" if light else "#ffffff",
            "brand_ink": ink, "brand_ink_dark": ink_dark, "tagline": page.tagline if page else "",
            "theme_mode": page.theme_mode if page else "LIGHT",
            "header_style": page.header_style if page else "BRAND",
            "logo_on_badge": page.logo_on_badge if page else True}


def _dark_logo(page):
    if not page or not page.dark_logo:
        return None, None
    try:
        import base64
        with page.dark_logo.open("rb") as f:
            raw = f.read()
        name = page.dark_logo.name.lower()
        mime = "image/svg+xml" if name.endswith(".svg") else "image/jpeg" if name.endswith((".jpg", ".jpeg")) \
            else "image/webp" if name.endswith(".webp") else "image/png"
        return base64.b64encode(raw).decode(), mime
    except Exception:
        return None, None


def page_context(org, **extra):
    from common.branding import get_organization_branding, load_organization_logo
    logo, _n, mime = load_organization_logo(org, as_base64=True)
    page = CareersPage.objects.filter(organization=org).first() if org else None
    dark, dark_mime = _dark_logo(page)
    ctx = {**get_organization_branding(org), "logo_data": logo, "logo_mime": mime or "image/png",
           "dark_logo_data": dark, "dark_logo_mime": dark_mime, **theme(org)}
    if page:
        ctx.update({"headline": page.headline, "perks": page.perks or [], "contact_email": page.contact_email,
                    "website_url": page.website_url, "linkedin_url": page.linkedin_url,
                    "instagram_url": page.instagram_url, "show_filters": page.show_filters,
                    "show_posted_date": page.show_posted_date})
    else:
        ctx.update({"show_filters": True, "show_posted_date": True, "perks": []})
    ctx.update(extra)
    return ctx


def preview_token(page):
    from django.core import signing
    return signing.dumps({"p": page.id}, salt="careers-preview")


def preview_ok(page, token):
    from django.core import signing
    try:
        return signing.loads(token or "", salt="careers-preview", max_age=24 * 3600).get("p") == page.id
    except signing.BadSignature:
        return False


EMPLOYMENT_TYPE_LD = {"FULL_TIME": "FULL_TIME", "PART_TIME": "PART_TIME", "CONTRACT": "CONTRACTOR",
                      "INTERN": "INTERN", "INTERNSHIP": "INTERN", "TEMPORARY": "TEMPORARY"}


def job_jsonld(o, request=None):
    """Batch 62: schema.org JobPosting (Google job search). Safe inside <script>."""
    import json
    from django.utils.html import strip_tags
    org = o.organization
    data = {
        "@context": "https://schema.org/", "@type": "JobPosting", "title": o.title,
        "description": (o.description or o.title).replace("\n", "<br>"),
        "datePosted": o.created_at.date().isoformat() if o.created_at else None,
        "employmentType": EMPLOYMENT_TYPE_LD.get(o.job_type, "OTHER"),
        "hiringOrganization": {"@type": "Organization", "name": org.organization_name,
                               **({"sameAs": org.website} if getattr(org, "website", None) else {})},
        "directApply": True, "url": job_url(request, o),
    }
    if o.closes_on:
        data["validThrough"] = f"{o.closes_on.isoformat()}T23:59:59+05:30"
    loc = o.location or (o.branch.name if o.branch_id else "") or getattr(org, "city", "") or ""
    if o.work_mode == "REMOTE":
        data["jobLocationType"] = "TELECOMMUTE"
        data["applicantLocationRequirements"] = {"@type": "Country", "name": "India"}
    if loc or o.work_mode != "REMOTE":
        data["jobLocation"] = {"@type": "Place", "address": {"@type": "PostalAddress",
                                                             "addressLocality": strip_tags(loc)[:100],
                                                             "addressCountry": "IN"}}
    if o.experience_min is not None:
        data["experienceRequirements"] = {"@type": "OccupationalExperienceRequirements",
                                          "monthsOfExperience": int(float(o.experience_min) * 12)}
    data = {k: v for k, v in data.items() if v is not None}
    return json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
