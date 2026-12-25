"""
Batch 60: job openings, careers page, public application form, employee referral links.

Public URLs (no login)
  /recruitment/careers/<slug>/            careers page: every OPEN opening (company switches it on)
  /recruitment/jobs/<token>/              one opening + application form (GET page, POST multipart)
  ?ref=<code>                             employee referral code: the application counts as that employee's referral
  JSON for own websites / apps: public/careers/ {slug}, public/job/ {token}, public/apply/ (multipart)

An application creates an Applicant (stage APPLICANT, status PENDING, source WEBSITE or REFERRAL,
applied_via_link, job_opening, answers) and saves the résumé as an applicant document (RESUME).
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

MAX_RESUME = 5 * 1024 * 1024
RESUME_EXT = (".pdf", ".doc", ".docx")
PER_IP_PER_HOUR = 10
QUESTION_TYPES = ("TEXT", "YESNO", "NUMBER")
MOBILE_RE = re.compile(r"^[6-9]\d{9}$")
RESERVED_SLUGS = {"settings", "public", "list", "my"}


class OpeningError(Exception):
    def __init__(self, message, errors=None, http_status=400):
        super().__init__(message)
        self.message, self.errors, self.http_status = message, errors or {}, http_status


def new_token():
    return secrets.token_urlsafe(18)[:24]


# ---------------------------------------------------------------- links
def job_url(request, o, ref=None):
    url = request.build_absolute_uri(f"/recruitment/jobs/{o.token}/") if request else f"/recruitment/jobs/{o.token}/"
    return url + (f"?ref={ref}" if ref else "")


def careers_url(request, page, ref=None):
    path = f"/recruitment/careers/{page.slug}/"
    url = request.build_absolute_uri(path) if request else path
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
            errors["questions"] = [f"Question {i + 1}: type TEXT, YESNO or NUMBER."]
            return []
        out.append({"id": f"q{i + 1}", "label": str(q["label"]).strip()[:200], "type": t,
                    "required": bool(q.get("required"))})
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
    first, last = _val(data, "first_name"), _val(data, "last_name")
    email, mobile = _val(data, "email").lower(), re.sub(r"\D", "", _val(data, "mobile"))[-10:]
    if not first:
        errors["first_name"] = ["Required."]
    if not last:
        errors["last_name"] = ["Required."]
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        errors["email"] = ["Enter a valid email."]
    if not MOBILE_RE.match(mobile):
        errors["mobile"] = ["Enter a 10-digit mobile number."]
    nums = {}
    for k, lo, hi in (("total_experience_years", 0, 60), ("current_ctc", 0, 10 ** 9), ("expected_ctc", 0, 10 ** 9),
                      ("notice_period_days", 0, 365)):
        v = _val(data, k)
        if v:
            try:
                d = Decimal(v)
                if not lo <= d <= hi:
                    raise InvalidOperation
                nums[k] = int(d) if k == "notice_period_days" else d
            except (InvalidOperation, ValueError):
                errors[k] = [f"A number from {lo} to {hi}."]
    answers = {}
    for q in o.questions or []:
        v = _val(data, f"answer_{q['id']}")
        if q["required"] and not v:
            errors[f"answer_{q['id']}"] = [f"{q['label']}: required."]
            continue
        if v and q["type"] == "YESNO" and v.upper() not in ("YES", "NO"):
            errors[f"answer_{q['id']}"] = ["Yes or No."]
        elif v and q["type"] == "NUMBER":
            try:
                Decimal(v)
            except InvalidOperation:
                errors[f"answer_{q['id']}"] = ["A number."]
        if v:
            answers[q["id"]] = {"question": q["label"], "answer": v[:1000]}
    resume = files.get("resume") if files else None
    if resume:
        if resume.size > MAX_RESUME:
            errors["resume"] = ["At most 5 MB."]
        elif not resume.name.lower().endswith(RESUME_EXT):
            errors["resume"] = ["PDF, DOC or DOCX."]
    elif o.resume_required:
        errors["resume"] = ["Attach your résumé."]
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
        "city": _val(data, "city")[:100] or None, "skills": _val(data, "skills")[:3000] or None,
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


def theme(org):
    """Batch 62: brand colour (careers page setting) for every public page of the company."""
    page = CareersPage.objects.filter(organization=org).only("brand_color", "tagline").first() if org else None
    color = (page.brand_color if page and page.brand_color else "#173b67").lower()
    try:
        r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    except ValueError:
        color, (r, g, b) = "#173b67", (0x17, 0x3b, 0x67)
    light = (0.299 * r + 0.587 * g + 0.114 * b) > 170
    return {"brand": color, "brand_rgb": f"{r},{g},{b}", "brand_text": "#111827" if light else "#ffffff",
            "tagline": page.tagline if page else ""}


def page_context(org, **extra):
    from common.branding import get_organization_branding, load_organization_logo
    logo, _n, mime = load_organization_logo(org, as_base64=True)
    return {**get_organization_branding(org), "logo_data": logo, "logo_mime": mime or "image/png",
            **theme(org), **extra}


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
