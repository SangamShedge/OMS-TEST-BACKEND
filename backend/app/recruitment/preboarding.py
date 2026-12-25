"""
Batch 46: pre-joining link. HR sends a personal link to a SELECTED applicant (not yet an employee); the
candidate opens a web page (no login), fills personal / address / emergency / ID / bank details and uploads
documents (same document types as employees). Details go on the applicant (and onboarding_data), so they
are copied to the employee on conversion. The link works until the applicant is converted or closed.
"""
import re
import secrets
from datetime import date

from django.utils import timezone

from common.document_types import DOCUMENT_TYPE_CHOICES, DOCUMENT_TYPE_CODES

APPLICANT_FIELDS = ("date_of_birth", "gender", "alternate_mobile", "address", "pincode", "city", "taluka", "district")
DATA_FIELDS = ("pan_number", "pf_uan", "bank_account_number", "bank_ifsc", "bank_name", "upi_id",
               "emergency_contact_name", "emergency_contact_number", "emergency_contact_relation")
MAX_FILE = 10 * 1024 * 1024
MAX_FILES = 10

CHECKS = {
    "pincode": (re.compile(r"^[1-9][0-9]{5}$"), "6 digits, not starting with 0."),
    "pan_number": (re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$"), "PAN looks like ABCDE1234F."),
    "pf_uan": (re.compile(r"^[0-9]{12}$"), "12 digits."),
    "bank_account_number": (re.compile(r"^[0-9]{9,18}$"), "9 to 18 digits."),
    "bank_ifsc": (re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$"), "IFSC looks like SBIN0001234."),
    "upi_id": (re.compile(r"^[A-Za-z0-9.\-_]{2,}@[A-Za-z]{2,}$"), "UPI ID looks like name@bank."),
    "alternate_mobile": (re.compile(r"^\+?[0-9]{10,15}$"), "10 to 15 digits."),
    "emergency_contact_number": (re.compile(r"^\+?[0-9]{10,15}$"), "10 to 15 digits."),
}
UPPER = ("pan_number", "bank_ifsc")
MAXLEN = {"address": 1000, "city": 100, "taluka": 100, "district": 100, "bank_name": 100,
          "emergency_contact_name": 150, "emergency_contact_relation": 50}


class PreboardingError(ValueError):
    def __init__(self, message, errors=None):
        super().__init__(message)
        self.errors = errors or {}


def is_open(applicant):
    return (applicant is not None and applicant.is_active and applicant.status == "SELECTED"
            and applicant.stage not in ("COMPLETED", "CLOSED") and not applicant.employee_id)


def link_url(applicant, base_url):
    return f"{(base_url or '').rstrip('/')}/recruitment/preboarding/{applicant.preboarding_token}/"


def send(applicant, base_url, user=None):
    from common.branding import get_organization_branding
    from common.emails import send_branded_email
    if not is_open(applicant):
        raise PreboardingError("Only a selected applicant who is not an employee yet can get the joining link.")
    if not applicant.email:
        raise PreboardingError("The applicant has no email address.")
    if not applicant.preboarding_token:
        applicant.preboarding_token = secrets.token_urlsafe(32)
    applicant.preboarding_sent_at = timezone.now()
    applicant.save(update_fields=["preboarding_token", "preboarding_sent_at", "updated_at"])
    url = link_url(applicant, base_url)
    branding = get_organization_branding(applicant.organization)
    send_branded_email(
        to=applicant.email, subject=f"{branding.get('company_name') or 'Joining'}: please share your joining details",
        template="preboarding_email.html", organization=applicant.organization,
        context={"applicant": applicant, "link_url": url, "joining_date": applicant.joining_date, **branding})
    return url


def current_values(applicant):
    data = applicant.onboarding_data or {}
    out = {f: getattr(applicant, f) for f in APPLICANT_FIELDS}
    if isinstance(out.get("date_of_birth"), date):
        out["date_of_birth"] = out["date_of_birth"].isoformat()
    out.update({f: data.get(f) for f in DATA_FIELDS})
    return out


def save(applicant, post, files):
    """Validate and store the form. Returns number of documents added; PreboardingError on bad input."""
    from common.s3_utils import upload_to_s3
    from .models import ApplicantDocument
    errors, clean = {}, {}
    for f in APPLICANT_FIELDS + DATA_FIELDS:
        if f not in post:
            continue
        v = " ".join(str(post.get(f) or "").split()) if f != "address" else str(post.get(f) or "").strip()
        if f in UPPER:
            v = v.upper()
        if f in ("bank_account_number", "alternate_mobile", "emergency_contact_number"):
            v = v.replace(" ", "").replace("-", "")
        if not v:
            clean[f] = None
            continue
        if f == "date_of_birth":
            try:
                d = date.fromisoformat(v)
                if d >= timezone.localdate():
                    raise ValueError
                clean[f] = d
            except ValueError:
                errors[f] = ["Use a past date (YYYY-MM-DD)."]
            continue
        if f == "gender":
            if v.upper() not in ("MALE", "FEMALE", "OTHER"):
                errors[f] = ["Choose from the list."]
            clean[f] = v.upper()
            continue
        if f in CHECKS and not CHECKS[f][0].match(v):
            errors[f] = [CHECKS[f][1]]
            continue
        if len(v) > MAXLEN.get(f, 100 if f not in ("address",) else 1000):
            errors[f] = ["Too long."]
            continue
        clean[f] = v
    docs = [x for x in (files.getlist("documents") if hasattr(files, "getlist") else []) if x]
    types = post.getlist("document_types") if hasattr(post, "getlist") else []
    if len(docs) > MAX_FILES:
        errors["documents"] = [f"At most {MAX_FILES} files at a time."]
    for x in docs:
        if x.size > MAX_FILE:
            errors["documents"] = [f"'{x.name}' is larger than 10 MB."]
        elif not x.name.lower().endswith((".pdf", ".jpg", ".jpeg", ".png")):
            errors["documents"] = [f"'{x.name}': PDF, JPG or PNG only."]
    if errors:
        raise PreboardingError("Please correct the highlighted details.", errors)
    data = dict(applicant.onboarding_data or {})
    fields = []
    for f, v in clean.items():
        if f in APPLICANT_FIELDS:
            setattr(applicant, f, v)
            fields.append(f)
        else:
            if v is None:
                data.pop(f, None)
            else:
                data[f] = v
    applicant.onboarding_data = data
    applicant.preboarding_submitted_at = timezone.now()
    applicant.save(update_fields=[*fields, "onboarding_data", "preboarding_submitted_at", "updated_at"])
    for i, x in enumerate(docs):
        t = (types[i] if i < len(types) else "OTHER") or "OTHER"
        t = t.upper() if t.upper() in DOCUMENT_TYPE_CODES else "OTHER"
        ApplicantDocument.objects.create(applicant=applicant, document_type=t, title=x.name[:200],
                                         file=upload_to_s3(file=x, folder="recruitment/documents"))
    return len(docs)


def page_context(applicant, **extra):
    from common.branding import get_organization_branding, load_organization_logo
    from .models import Applicant
    from .openings import theme                                # batch 62: brand colour
    if not is_open(applicant):
        return {"state": "CLOSED", **(get_organization_branding(applicant.organization) if applicant else {}),
                **(theme(applicant.organization) if applicant else theme(None)), **extra}
    logo, _n, mime = load_organization_logo(applicant.organization, as_base64=True)
    return {
        "state": "OPEN", **get_organization_branding(applicant.organization), **theme(applicant.organization),
        "logo_data": logo,
        "logo_mime": mime or "image/png", "applicant": applicant,
        "values": extra.pop("values", None) or current_values(applicant),
        "genders": Applicant.GENDER_CHOICES, "doc_types": DOCUMENT_TYPE_CHOICES, "doc_slots": range(4),
        "uploaded": [d.get_document_type_display() for d in applicant.documents.all()][:20],
        **extra,
    }
