"""
Codes and numbers (batch 51). No hyphens, capitals.

  Company letters   2-4 capitals, unique on the platform, set only by the super admin (suggested from initials).
  Company code      letters + creation date            QS261023
  Employee code     letters + counter (3 digits min)   QS001 ... QS999, QS1000
  Document number   KEY + 2-digit year + 4-digit counter, per company, restarting every 1 January
                    EXP260001  RMB  CLT  PR  VEN  APL  TKT  AST  VIS  GP  LN / ADV  BON
  Platform ticket   PT260001 (platform-wide)

Counters live in CodeSequence (row locked), so two people saving at the same moment never get one number.
Existing records keep their old codes. Search: strip hyphens / spaces from the typed text and compare with
the code without hyphens (search_q), so EXP261215 finds EXP-261215-07731.
"""
import re

from django.db import IntegrityError, transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Replace, Upper
from django.utils import timezone

LETTERS_RE = re.compile(r"^[A-Z]{2,4}$")
RESERVED = {"PT", "ORG", "TMP"}
DOC_KEYS = {"EXP", "RMB", "CLT", "PR", "VEN", "APL", "TKT", "AST", "VIS", "GP", "LN", "ADV", "BON"}


class CodeError(ValueError):
    pass


# ---------------------------------------------------------------- company letters
def clean_letters(value):
    return re.sub(r"[^A-Za-z]", "", str(value or "")).upper()


def letters_problem(letters, organization=None):
    """None when the letters can be used, else the reason."""
    from app.accounts.models import Organization
    if not LETTERS_RE.match(letters or ""):
        return "Use 2 to 4 letters (A-Z)."
    if letters in RESERVED:
        return "These letters are reserved."
    qs = Organization.objects.filter(code_prefix=letters)
    if organization is not None and organization.pk:
        qs = qs.exclude(pk=organization.pk)
    if qs.exists():
        return "Another company already uses these letters."
    return None


def suggest_letters(name, organization=None):
    """Initials of the name (2-4); if taken, one more letter of the name, then a letter A-Z."""
    words = [w for w in re.split(r"[^A-Za-z]+", str(name or "")) if w]
    skip = {"PVT", "PRIVATE", "LTD", "LIMITED", "LLP", "INC", "CO", "THE", "AND", "OF"}
    main = [w for w in words if w.upper() not in skip] or words or ["CO"]
    candidates = []
    initials = "".join(w[0] for w in main).upper()[:4]
    if len(initials) >= 2:
        candidates.append(initials)
    first = main[0].upper()
    if len(initials) < 2:
        candidates.append((first + "XX")[:2])
    base = candidates[0] if candidates else (first + "XX")[:2]
    extra = "".join(main).upper()
    for ch in extra[len(base):]:
        if len(base) < 4:
            candidates.append(base + ch)
    for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        if len(base) < 4:
            candidates.append(base + ch)
        candidates.append(base[:3] + ch)
    for c in candidates:
        c = clean_letters(c)
        if letters_problem(c, organization) is None:
            return c
    raise CodeError("No free letters found; set them by hand.")


def company_code(letters, created):
    day = timezone.localtime(created).date() if getattr(created, "tzinfo", None) else created
    return f"{letters}{day:%y%m%d}"


def ensure_letters(organization, save=True):
    """Give a company letters (and the matching company code) if it has none yet."""
    if organization.code_prefix:
        return organization.code_prefix
    letters = suggest_letters(organization.organization_name, organization)
    organization.code_prefix = letters
    created = organization.created_at or timezone.now()
    organization.organization_code = company_code(letters, created)
    if save:
        organization.save(update_fields=["code_prefix", "organization_code"])
    return letters


def set_letters(organization, letters):
    """Super admin: change the letters. Returns how many employees keep their old codes."""
    from app.employees.models import Employee
    letters = clean_letters(letters)
    problem = letters_problem(letters, organization)
    if problem:
        raise CodeError(problem)
    keep = Employee.objects.filter(organization=organization).count()
    organization.code_prefix = letters
    organization.organization_code = company_code(letters, organization.created_at or timezone.now())
    organization.save(update_fields=["code_prefix", "organization_code", "updated_at"])
    return keep


# ---------------------------------------------------------------- counters
def _next(organization, key, year):
    from app.accounts.models import CodeSequence
    with transaction.atomic():
        seq = CodeSequence.objects.select_for_update().filter(organization=organization, key=key, year=year).first()
        if seq is None:
            try:
                with transaction.atomic():
                    seq = CodeSequence.objects.create(organization=organization, key=key, year=year, last_value=0)
            except IntegrityError:
                pass
            seq = CodeSequence.objects.select_for_update().get(organization=organization, key=key, year=year)
        CodeSequence.objects.filter(pk=seq.pk).update(last_value=F("last_value") + 1)
        seq.refresh_from_db(fields=["last_value"])
        return seq.last_value


def document_number(organization, key, model=None, field=None, on=None):
    """EXP260001 for this company; skips a number that is somehow taken already."""
    on = on or timezone.localdate()
    yy = on.year % 100
    for _ in range(50):
        n = _next(organization, key, yy)
        code = f"{key}{yy:02d}{n:04d}"
        if model is None or not model.objects.filter(**({"organization": organization} if organization else {}),
                                                     **{field: code}).exists():
            return code
    raise CodeError(f"Could not allocate a {key} number.")


def employee_code(organization):
    """QS001 for this company (letters assigned first if missing)."""
    from app.employees.models import Employee
    letters = ensure_letters(organization)
    for _ in range(50):
        n = _next(organization, "EMPLOYEE", 0)
        code = f"{letters}{n:03d}"
        if not Employee.objects.filter(employee_code__iexact=code).exists():
            return code
    raise CodeError("Could not allocate an employee code.")


# ---------------------------------------------------------------- search / sort
def search_q(field, term):
    """Q matching the code with or without hyphens / spaces: icontains on the raw field, or on the field with
    hyphens removed (needs annotate_plain on the queryset)."""
    term = str(term or "").strip()
    plain = re.sub(r"[\s\-]", "", term).upper()
    q = Q(**{f"{field}__icontains": term})
    if plain:
        q |= Q(**{f"{_alias(field)}__contains": plain})
    return q


def _alias(field):
    return "_plain_" + field.replace("__", "_")


def annotate_plain(qs, *fields):
    return qs.annotate(**{_alias(f): Upper(Replace(F(f), Value("-"), Value(""))) for f in fields})


def code_sort_key(code):
    """Sort codes by letters then number (QS999 before QS1000)."""
    m = re.match(r"^([A-Za-z]*)(\d*)(.*)$", code or "")
    letters, digits, rest = m.groups() if m else (code or "", "", "")
    return (letters.upper(), int(digits) if digits else -1, rest)
