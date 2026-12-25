"""
Batch 56: public sign-up (company + owner, email code, trial) and Terms / Privacy acceptance.
Public sign-up is OFF until the super admin turns it on (su/settings public_signup_enabled).
"""
import logging
import re
import secrets
from datetime import timedelta

from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone

from .models import LegalAcceptance, LegalDocument, PlatformSubscriptionSettings, SignupRequest
from .services import SubscriptionError, event

logger = logging.getLogger(__name__)
OTP_MINUTES = 10
MAX_ATTEMPTS = 5
MAX_RESENDS = 5
RESEND_GAP_SECONDS = 60
PENDING_HOURS = 24


def _client(request):
    ip = (request.META.get("HTTP_X_FORWARDED_FOR") or request.META.get("REMOTE_ADDR") or "").split(",")[0].strip()
    return ip[:45], (request.META.get("HTTP_USER_AGENT") or "")[:300]


# ---------------------------------------------------------------- legal
def current_documents():
    """Batch 62: the documents in force now (effective_from passed), one per kind."""
    from .legal import effective_documents
    return effective_documents()


def document_row(d, full=False):
    row = {"id": d.id, "kind": d.kind, "kind_label": d.get_kind_display(), "version": d.version, "title": d.title,
           "url": d.url or None, "published_at": d.published_at, "is_current": d.is_current,
           # batch 62
           "audience": d.audience, "requires_acceptance": d.requires_acceptance,
           "effective_from": d.effective_from or d.published_at, "grace_days": d.grace_days,
           "major_change": d.major_change, "change_summary": d.change_summary or None}
    if full:
        row["content"] = d.content
    return row


def pending_for(user, organization=None):
    """Kinds of documents in force that this user still has to accept (by audience; batch 62)."""
    if user is None or not user.is_authenticated:
        return []
    from .legal import status_for
    return [r["kind"] for r in status_for(user, organization)]


def accept_current(user, organization, request=None, kinds=None):
    from .legal import accept
    return accept(user, organization, request, kinds)


@transaction.atomic
def publish(kind, version, title, content, url, user, audience=None, requires_acceptance=True, effective_from=None,
            grace_days=0, major_change=True, change_summary=""):
    errors = {}
    if kind not in dict(LegalDocument.KIND_CHOICES):
        errors["kind"] = [" | ".join(dict(LegalDocument.KIND_CHOICES))]
    audience = (audience or LegalDocument.DEFAULT_AUDIENCE.get(kind, "OWNER")).upper()
    if audience not in dict(LegalDocument.AUDIENCE_CHOICES):
        errors["audience"] = ["OWNER, ADMINS or ALL."]
    if effective_from is not None and effective_from < timezone.now() - timedelta(minutes=5):
        errors["effective_from"] = ["Cannot be in the past."]
    if grace_days is not None and not 0 <= int(grace_days) <= 60:
        errors["grace_days"] = ["0 to 60 days."]
    if not (version or "").strip() or len(version) > 20:
        errors["version"] = ["Required, up to 20 characters (e.g. 2026-12)."]
    if not (title or "").strip():
        errors["title"] = ["Required."]
    if not (content or "").strip() and not (url or "").strip():
        errors["content"] = ["Give the text or a URL."]
    if not errors and LegalDocument.objects.filter(kind=kind, version=version.strip()).exists():
        errors["version"] = ["This version already exists."]
    if errors:
        raise SubscriptionError("Validation failed.", errors)
    LegalDocument.objects.filter(kind=kind, is_current=True).update(is_current=False)
    return LegalDocument.objects.create(kind=kind, version=version.strip(), title=title.strip(),
                                        content=content or "", url=(url or "").strip(), is_current=True,
                                        published_by=user, audience=audience,
                                        requires_acceptance=bool(requires_acceptance), effective_from=effective_from,
                                        grace_days=int(grace_days or 0), major_change=bool(major_change),
                                        change_summary=(change_summary or "").strip()[:5000])


# ---------------------------------------------------------------- sign-up
def _check_open():
    from .models import Plan
    cfg = PlatformSubscriptionSettings.get()
    if cfg.signup_mode != "OPEN":           # batch 57: CLOSED / REQUEST / OPEN
        raise SubscriptionError("Sign-up is not open. Contact us to create your company account.", http_status=403)
    if cfg.default_plan_id is None or not Plan.objects.filter(id=cfg.default_plan_id, is_active=True).exists():
        raise SubscriptionError("Sign-up is not available right now. Please try again later.", http_status=503)
    return cfg


def _send_code(email, code):
    from app.accounts.services import send_otp_email
    send_otp_email(email, code, purpose="EMAIL_VERIFICATION", minutes=OTP_MINUTES)


def start(data, request):
    """Validate, keep the request (password hashed) and email a 6-digit code. Returns the SignupRequest."""
    from app.accounts.models import Organization, User
    _check_open()
    d = {k: str(data.get(k) or "").strip() for k in ("organization_name", "first_name", "last_name", "email",
                                                    "mobile", "password")}
    d["email"] = d["email"].lower()
    d["mobile"] = re.sub(r"\D", "", d["mobile"])
    if len(d["mobile"]) == 12 and d["mobile"].startswith("91"):
        d["mobile"] = d["mobile"][2:]
    errors = {}
    if len(d["organization_name"]) < 2 or len(d["organization_name"]) > 200:
        errors["organization_name"] = ["2 to 200 characters."]
    elif Organization.objects.filter(organization_name__iexact=d["organization_name"]).exists():
        errors["organization_name"] = ["A company with this name already exists."]
    if not d["first_name"]:
        errors["first_name"] = ["Required."]
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", d["email"]):
        errors["email"] = ["Enter a valid email."]
    elif User.objects.filter(email__iexact=d["email"]).exists():
        errors["email"] = ["An account with this email already exists. Sign in instead."]
    if len(d["mobile"]) != 10:
        errors["mobile"] = ["Enter a 10-digit mobile number."]
    elif User.objects.filter(mobile__in=[d["mobile"], f"+91{d['mobile']}"]).exists():
        errors["mobile"] = ["An account with this mobile number already exists."]
    try:
        validate_password(d["password"])
    except DjangoValidationError as exc:
        errors["password"] = list(exc.messages)
    from app.accounts.security import password_errors          # batch 57: platform minimum length
    extra = [e for e in password_errors(None, d["password"]) if e not in errors.get("password", [])]
    if extra:
        errors.setdefault("password", []).extend(extra)
    accept = str(data.get("accept_terms") or "").lower() in ("1", "true", "yes")
    if not accept:
        errors["accept_terms"] = ["Please accept the Terms of Service and Privacy Policy."]
    if errors:
        raise SubscriptionError("Validation failed.", errors)
    docs = current_documents()
    ip, ua = _client(request)
    code = f"{secrets.randbelow(1000000):06d}"
    now = timezone.now()
    with transaction.atomic():
        SignupRequest.objects.filter(email__iexact=d["email"], status="PENDING").update(status="EXPIRED")
        req = SignupRequest.objects.create(
            token=secrets.token_urlsafe(32), organization_name=d["organization_name"], first_name=d["first_name"],
            last_name=d["last_name"], email=d["email"], mobile=d["mobile"], password_hash=make_password(d["password"]),
            otp_hash=make_password(code), otp_expires_at=now + timedelta(minutes=OTP_MINUTES), last_sent_at=now,
            accepted={k: v.version for k, v in docs.items()}, ip=ip, user_agent=ua)
        transaction.on_commit(lambda: _safe_send(d["email"], code))
    return req


def _safe_send(email, code):
    try:
        _send_code(email, code)
    except Exception:
        logger.exception("Sign-up code email failed for %s", email)


def _pending(token):
    req = SignupRequest.objects.select_for_update().filter(token=str(token or ""), status="PENDING").first()
    if req is None or req.created_at < timezone.now() - timedelta(hours=PENDING_HOURS):
        raise SubscriptionError("This sign-up has expired. Please start again.", http_status=410)
    return req


@transaction.atomic
def resend(token):
    _check_open()
    req = _pending(token)
    now = timezone.now()
    if req.resends >= MAX_RESENDS:
        raise SubscriptionError("Too many codes sent. Please start again later.", http_status=429)
    if (now - req.last_sent_at).total_seconds() < RESEND_GAP_SECONDS:
        raise SubscriptionError("Please wait a minute before asking for a new code.", http_status=429)
    code = f"{secrets.randbelow(1000000):06d}"
    req.otp_hash, req.otp_expires_at = make_password(code), now + timedelta(minutes=OTP_MINUTES)
    req.resends, req.last_sent_at, req.attempts = req.resends + 1, now, 0
    req.save(update_fields=["otp_hash", "otp_expires_at", "resends", "last_sent_at", "attempts"])
    email = req.email
    transaction.on_commit(lambda: _safe_send(email, code))
    return req


def verify(token, code, request):
    """Right code -> owner login + company + trial + accepted terms; returns (user, organization)."""
    from app.accounts.models import Organization, OrganizationMembership, Role, User
    from app.accounts.serializers import OrganizationSerializer
    from app.accounts.services import seed_organization_defaults
    from common.code_generators import generate_organization_code
    cfg = _check_open()
    with transaction.atomic():
        req = _pending(token)
        if req.attempts >= MAX_ATTEMPTS:
            raise SubscriptionError("Too many wrong codes. Ask for a new code.", http_status=429)
        if timezone.now() > req.otp_expires_at:
            raise SubscriptionError("The code has expired. Ask for a new code.")
        if not check_password(str(code or "").strip(), req.otp_hash):
            req.attempts += 1
            req.save(update_fields=["attempts"])
            left = MAX_ATTEMPTS - req.attempts
            raise SubscriptionError(f"Wrong code. {left} tries left." if left else "Wrong code. Ask for a new code.")
    # create everything in one transaction; a clash found now (someone took the email / name) is reported
    with transaction.atomic():
        req = _pending(token)
        return _complete(req, request)


def _complete(req, request, how="public sign-up"):
    """Company + owner login + accepted terms + trial (or unpaid) for a checked sign-up request."""
    with transaction.atomic():
        user, org = create_company(req.organization_name, req.first_name, req.last_name, req.email, req.mobile,
                                   req.password_hash or None, request=request)
        ip, ua = _client(request)
        for kind, version in (req.accepted or {}).items():
            doc = LegalDocument.objects.filter(kind=kind, version=version).first()
            if doc:
                LegalAcceptance.objects.create(document=doc, user=user, organization=org, ip=ip, user_agent=ua)
        from .models import Subscription
        if not Subscription.objects.filter(organization=org).exists():     # batch 57: trial off -> pay first
            from .services import start_unpaid
            start_unpaid(org, user=user, reason="Open sign-up without a trial")
        req.status, req.organization, req.user, req.finished_at = "DONE", org, user, timezone.now()
        req.save(update_fields=["status", "organization", "user", "finished_at"])
        event(org, "SIGNED_UP", f"Company created by {how} ({req.email}).", user,
              {"signup_id": req.id}, visible=False)
        try:                                                    # batch 59: tell the platform team
            from app.platform_support.alerts import platform_alert
            platform_alert("COMPANY_SIGNUP", f"New company signed up: {org.organization_name}",
                           f"{req.first_name} {req.last_name or ''} ({req.email}, {req.mobile}) created "
                           f"{org.organization_name} by {how}.", reference_type="organization",
                           reference_id=org.id)
        except Exception:
            pass
    return user, org


def _validate_company_fields(d, errors):
    from app.accounts.models import Organization, User
    if len(d["organization_name"]) < 2 or len(d["organization_name"]) > 200:
        errors["organization_name"] = ["2 to 200 characters."]
    elif Organization.objects.filter(organization_name__iexact=d["organization_name"]).exists():
        errors["organization_name"] = ["A company with this name already exists."]
    if len(d["mobile"]) != 10:
        errors["mobile"] = ["Enter a 10-digit mobile number."]
    elif User.objects.filter(mobile__in=[d["mobile"], f"+91{d['mobile']}"]).exists():
        errors["mobile"] = ["An account with this mobile number already exists."]


def google_signup(data, request):
    """Batch 61: sign up with Google {id_token, organization_name, mobile, first_name?, last_name?, accept_terms}.
    Google has verified the email, so there is no email code. The owner login has no password yet (set one later
    with "Forgot password"); Google and password sign-in both work after that."""
    from app.accounts import google_auth
    from app.accounts.models import PlatformSecuritySettings, User
    _check_open()
    plat = PlatformSecuritySettings.get()
    if not plat.google_login_enabled or not plat.google_signup_enabled:
        raise SubscriptionError("Sign-up with Google is not available. Use the sign-up form.", http_status=403)
    try:
        info = google_auth.verify(data.get("id_token"))
    except google_auth.GoogleError as exc:
        raise SubscriptionError(exc.message, http_status=exc.http_status)
    if User.objects.filter(email__iexact=info["email"]).exists():
        raise SubscriptionError("An account with this email already exists. Sign in with Google instead.",
                                {"email": ["Already registered."]}, http_status=409)
    d = {"organization_name": str(data.get("organization_name") or "").strip(),
         "first_name": (str(data.get("first_name") or "").strip() or info["given_name"] or
                        info["email"].split("@")[0])[:150],
         "last_name": (str(data.get("last_name") or "").strip() or info["family_name"])[:150],
         "mobile": re.sub(r"\D", "", str(data.get("mobile") or ""))}
    if len(d["mobile"]) == 12 and d["mobile"].startswith("91"):
        d["mobile"] = d["mobile"][2:]
    errors = {}
    _validate_company_fields(d, errors)
    if str(data.get("accept_terms") or "").lower() not in ("1", "true", "yes"):
        errors["accept_terms"] = ["Please accept the Terms of Service and Privacy Policy."]
    if errors:
        raise SubscriptionError("Validation failed.", errors)
    docs = current_documents()
    ip, ua = _client(request)
    now = timezone.now()
    with transaction.atomic():
        req = SignupRequest.objects.create(
            token=secrets.token_urlsafe(32), organization_name=d["organization_name"], first_name=d["first_name"],
            last_name=d["last_name"], email=info["email"], mobile=d["mobile"], password_hash="",
            otp_hash="!google", otp_expires_at=now, last_sent_at=now, accepted={k: v.version for k, v in docs.items()},
            ip=ip, user_agent=ua)
        user, org = _complete(req, request, how="sign-up with Google")
        google_auth.link(user, info)
    return user, org


def signup_row(r):
    return {"id": r.id, "organization_name": r.organization_name, "email": r.email, "mobile": r.mobile,
            "name": f"{r.first_name} {r.last_name}".strip(), "status": r.status, "attempts": r.attempts,
            "resends": r.resends, "ip": r.ip or None, "created_at": r.created_at, "finished_at": r.finished_at,
            "organization_id": r.organization_id}



def create_company(organization_name, first_name, last_name, email, mobile, password_hash=None, request=None,
                   actor=None, start_trial=True):
    """Owner login (username = email) + company + membership + access roles + starter data (+ trial).
    password_hash None = no usable password yet (a set-password link is sent separately)."""
    from app.accounts.models import Organization, OrganizationMembership, Role, User
    from app.accounts.serializers import OrganizationSerializer
    from app.accounts.services import seed_organization_defaults
    from common.code_generators import generate_organization_code
    email = (email or "").strip().lower()
    mobile = re.sub(r"\D", "", mobile or "")
    if len(mobile) == 12 and mobile.startswith("91"):
        mobile = mobile[2:]
    if User.objects.filter(email__iexact=email).exists() or \
            User.objects.filter(mobile__in=[mobile, f"+91{mobile}"]).exists():
        raise SubscriptionError("An account with this email or mobile already exists.")
    if Organization.objects.filter(organization_name__iexact=organization_name).exists():
        raise SubscriptionError("A company with this name already exists.")
    admin_role = Role.objects.filter(name__iexact="Admin", is_active=True).first()
    user = User(username=email, email=email, mobile=mobile, first_name=first_name, last_name=last_name or "",
                role=admin_role, is_active=True)
    if password_hash:
        user.password = password_hash
    else:
        user.set_unusable_password()
    user.save()
    ser = OrganizationSerializer(data={"organization_name": organization_name, "email": email})
    if not ser.is_valid():
        raise SubscriptionError("Validation failed.", ser.errors)
    org_code, letters = generate_organization_code(organization_name, None)
    org = ser.save(organization_code=org_code, code_prefix=letters, owner=user, created_by=actor or user,
                   updated_by=actor or user)
    OrganizationMembership.objects.create(organization=org, user=user, is_active=True)
    seed_organization_defaults(org, created_by=actor or user)
    from app.accounts.company_defaults import defaults_for_new_company
    defaults_for_new_company(org, actor or user, start_trial=start_trial)
    return user, org
