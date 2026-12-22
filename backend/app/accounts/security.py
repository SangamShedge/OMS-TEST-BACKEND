"""
Batch 57: sign-in security.
  - lockout after N wrong passwords (company setting; platform setting for logins without a company)
  - 2-step sign-in with an emailed code (company: admins / employees OFF | OPTIONAL | REQUIRED; platform: super
    admins on / off, and "force for every company's admins"); trusted devices skip the code for N days
  - password rules (length, mix, expiry) checked wherever a password is set
  - auto sign-out after N idle minutes; limit on signed-in devices
"""
import hashlib
import logging
import re
import secrets
from datetime import timedelta

from django.contrib.auth.hashers import check_password as check_hash
from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.utils import timezone

from .models import (CompanySecuritySettings, LoginChallenge, OrganizationMembership, PlatformSecuritySettings,
                     TrustedDevice, UserSecurity)

logger = logging.getLogger(__name__)
CODE_MINUTES = 10
MAX_CODE_TRIES = 5
MAX_RESENDS = 5
RESEND_GAP_SECONDS = 60


class SecurityError(Exception):
    def __init__(self, message, http_status=400, data=None):
        super().__init__(message)
        self.message, self.http_status, self.data = message, http_status, data


def client(request):
    ip = (request.META.get("HTTP_X_FORWARDED_FOR") or request.META.get("REMOTE_ADDR") or "").split(",")[0].strip()
    return ip[:45], (request.META.get("HTTP_USER_AGENT") or "")[:300]


def user_sec(user):
    sec, _ = UserSecurity.objects.get_or_create(user=user)
    return sec


def user_org(user):
    rows = list(OrganizationMembership.objects.filter(user=user, is_active=True).select_related("organization")[:2])
    return rows[0].organization if len(rows) == 1 else None


def company_settings(org):
    if org is None:
        return None
    s, _ = CompanySecuritySettings.objects.get_or_create(organization=org)
    return s


def is_admin_user(user, org):
    """Owner, account role Admin, or an employee with an access role = admin tier for 2-step sign-in."""
    if org is not None and org.owner_id == user.id:
        return True
    if getattr(user, "role", None) is not None and (user.role.name or "").lower() == "admin":
        return True
    if org is None:
        return False
    from app.employees.models import Employee
    return Employee.objects.filter(user=user, organization=org, access_role__isnull=False,
                                   access_role__is_active=True).exists()


# ---------------------------------------------------------------- policy
def policy(user):
    """Rules that apply to this login."""
    plat = PlatformSecuritySettings.get()
    if user.is_superuser:
        return {"scope": "PLATFORM", "two_factor": "REQUIRED" if plat.superadmin_2fa else "OPTIONAL",
                "trust_days": plat.superadmin_trust_device_days, "lockout_attempts": plat.lockout_attempts,
                "lockout_minutes": plat.lockout_minutes, "min_length": plat.password_min_length,
                "require_mix": False, "expiry_days": 0, "idle_minutes": 0, "max_devices": 0, "org": None}
    org = user_org(user)
    s = company_settings(org)
    if s is None:
        return {"scope": "NONE", "two_factor": "OFF", "trust_days": 0, "lockout_attempts": plat.lockout_attempts,
                "lockout_minutes": plat.lockout_minutes, "min_length": plat.password_min_length,
                "require_mix": False, "expiry_days": 0, "idle_minutes": 0, "max_devices": 0, "org": None}
    admin = is_admin_user(user, org)
    mode = s.admin_2fa if admin else s.employee_2fa
    if admin and plat.force_admin_2fa:
        mode = "REQUIRED"
    return {"scope": "COMPANY", "tier": "ADMIN" if admin else "EMPLOYEE", "two_factor": mode,
            "trust_days": s.trust_device_days, "lockout_attempts": s.lockout_attempts,
            "lockout_minutes": s.lockout_minutes, "min_length": max(s.password_min_length, 6),
            "require_mix": s.password_require_mix, "expiry_days": s.password_expiry_days,
            "idle_minutes": s.idle_timeout_minutes, "max_devices": s.max_devices, "org": org}


def needs_two_factor(user, pol=None):
    pol = pol or policy(user)
    if pol["two_factor"] == "REQUIRED":
        return True
    if pol["two_factor"] == "OPTIONAL":
        return user_sec(user).two_factor_enabled
    return False


# ---------------------------------------------------------------- passwords
def password_errors(user, password, org=None):
    """Messages for a new password under the rules that apply to this person (empty = fine)."""
    if user is not None and user.pk:
        pol = policy(user)
    else:
        s = company_settings(org)
        plat = PlatformSecuritySettings.get()
        pol = {"min_length": s.password_min_length if s else plat.password_min_length,
               "require_mix": s.password_require_mix if s else False}
    p = password or ""
    out = []
    if len(p) < pol["min_length"]:
        out.append(f"Use at least {pol['min_length']} characters.")
    if pol["require_mix"] and not (re.search(r"[a-z]", p) and re.search(r"[A-Z]", p) and re.search(r"\d", p)
                                   and re.search(r"[^A-Za-z0-9]", p)):
        out.append("Use upper and lower case letters, a number and a symbol.")
    return out


def mark_password_changed(user):
    sec = user_sec(user)
    sec.password_changed_at = timezone.now()
    sec.save(update_fields=["password_changed_at"])


def password_change_required(user, pol=None):
    pol = pol or policy(user)
    if not pol.get("expiry_days"):
        return False
    sec = user_sec(user)
    base = sec.password_changed_at or getattr(user, "date_joined", None)
    return bool(base and timezone.now() - base > timedelta(days=pol["expiry_days"]))


# ---------------------------------------------------------------- lockout
def locked_message(sec):
    when = timezone.localtime(sec.locked_until)
    return (f"Too many wrong passwords. The account is locked until {when:%H:%M} ({when:%d %b}). "
            f"Try again later or reset your password.")


def check_locked(user):
    sec = user_sec(user)
    if sec.locked_until and sec.locked_until > timezone.now():
        raise SecurityError(locked_message(sec), 403, {"reason": "LOCKED", "locked_until": sec.locked_until})


def register_failure(user):
    """Count a wrong password; lock when the limit is reached. Returns the lock message or None."""
    pol = policy(user)
    with transaction.atomic():
        sec = UserSecurity.objects.select_for_update().get_or_create(user=user)[0]
        sec.failed_logins += 1
        msg = None
        if pol["lockout_attempts"] and sec.failed_logins >= pol["lockout_attempts"]:
            sec.locked_until = timezone.now() + timedelta(minutes=pol["lockout_minutes"] or 15)
            sec.failed_logins = 0
            msg = locked_message(sec)
        sec.save(update_fields=["failed_logins", "locked_until"])
    return msg


def register_success(user):
    user_sec(user)
    UserSecurity.objects.filter(user=user).update(failed_logins=0, locked_until=None,
                                                  last_activity_at=timezone.now())


def unlock(user):
    UserSecurity.objects.filter(user=user).update(failed_logins=0, locked_until=None)


# ---------------------------------------------------------------- trusted devices
def _hash(token):
    return hashlib.sha256(str(token).encode()).hexdigest()


def device_trusted(user, token):
    if not token:
        return False
    d = TrustedDevice.objects.filter(user=user, token_hash=_hash(token), revoked=False,
                                     expires_at__gt=timezone.now()).first()
    if d is None:
        return False
    TrustedDevice.objects.filter(id=d.id).update(last_used_at=timezone.now())
    return True


def trust_device(user, days, request):
    token = secrets.token_urlsafe(32)
    ip, ua = client(request)
    TrustedDevice.objects.create(user=user, token_hash=_hash(token), expires_at=timezone.now() + timedelta(days=days),
                                 ip=ip, user_agent=ua)
    return token


def device_row(d):
    return {"id": d.id, "user_agent": d.user_agent or None, "ip": d.ip or None, "created_at": d.created_at,
            "last_used_at": d.last_used_at, "expires_at": d.expires_at}


# ---------------------------------------------------------------- 2-step codes
def _mask(email):
    name, _, domain = (email or "").partition("@")
    return (name[:2] + "***@" + domain) if domain else "your email"


def _send(user, code):
    from .services import send_otp_email
    try:
        send_otp_email(user.email, code, purpose="LOGIN", minutes=CODE_MINUTES)
    except Exception:
        logger.exception("2-step sign-in code email failed for user %s", user.id)


def start_challenge(user, request):
    if not user.email:
        raise SecurityError("2-step sign-in needs an email on your account. Ask your admin.", 403)
    code = f"{secrets.randbelow(1000000):06d}"
    ip, ua = client(request)
    now = timezone.now()
    LoginChallenge.objects.filter(user=user, used_at__isnull=True).update(used_at=now)
    ch = LoginChallenge.objects.create(token=secrets.token_urlsafe(32), user=user, code_hash=make_password(code),
                                       expires_at=now + timedelta(minutes=CODE_MINUTES), last_sent_at=now,
                                       ip=ip, user_agent=ua)
    transaction.on_commit(lambda: _send(user, code))
    return ch, {"two_factor_required": True, "challenge_token": ch.token, "channel": "EMAIL",
                "sent_to": _mask(user.email), "expires_in_minutes": CODE_MINUTES}


def _open_challenge(token):
    ch = LoginChallenge.objects.select_for_update().select_related("user").filter(
        token=str(token or ""), used_at__isnull=True).first()
    if ch is None:
        raise SecurityError("This sign-in has expired. Sign in again.", 410)
    return ch


@transaction.atomic
def resend_challenge(token):
    ch = _open_challenge(token)
    now = timezone.now()
    if ch.resends >= MAX_RESENDS:
        raise SecurityError("Too many codes sent. Sign in again later.", 429)
    if (now - ch.last_sent_at).total_seconds() < RESEND_GAP_SECONDS:
        raise SecurityError("Please wait a minute before asking for a new code.", 429)
    code = f"{secrets.randbelow(1000000):06d}"
    ch.code_hash, ch.expires_at, ch.last_sent_at = make_password(code), now + timedelta(minutes=CODE_MINUTES), now
    ch.resends, ch.attempts = ch.resends + 1, 0
    ch.save(update_fields=["code_hash", "expires_at", "last_sent_at", "resends", "attempts"])
    user = ch.user
    transaction.on_commit(lambda: _send(user, code))
    return ch


def verify_challenge(token, code):
    """Right code -> the user (challenge used)."""
    with transaction.atomic():
        ch = _open_challenge(token)
        if timezone.now() > ch.expires_at:
            raise SecurityError("The code has expired. Ask for a new code.")
        if ch.attempts >= MAX_CODE_TRIES:
            raise SecurityError("Too many wrong codes. Sign in again.", 429)
        if not check_hash(str(code or "").strip(), ch.code_hash):
            ch.attempts += 1
            ch.save(update_fields=["attempts"])
            left = MAX_CODE_TRIES - ch.attempts
            raise SecurityError(f"Wrong code. {left} tries left." if left else "Too many wrong codes. Sign in again.",
                                400 if left else 429)
        ch.used_at = timezone.now()
        ch.save(update_fields=["used_at"])
        return ch.user


# ---------------------------------------------------------------- sessions
def enforce_device_limit(user, pol=None):
    """After a new sign-in: sign out the oldest devices beyond max_devices. Returns how many were signed out."""
    pol = pol or policy(user)
    limit = pol.get("max_devices") or 0
    if not limit:
        return 0
    try:
        from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
    except Exception:
        return 0
    live = list(OutstandingToken.objects.filter(user=user, expires_at__gt=timezone.now())
                .exclude(id__in=BlacklistedToken.objects.values("token_id")).order_by("created_at", "id"))
    extra = live[:-limit] if len(live) > limit else []
    for t in extra:
        BlacklistedToken.objects.get_or_create(token=t)
    return len(extra)


IDLE_EXEMPT = ("accounts/logout", "accounts/refresh-token", "accounts/login")


def check_activity(request, route):
    """Called for every signed-in API call: refuse tokens from before a sign-out; sign out after the company's
    idle time; note the activity (at most once a minute)."""
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False) or user.is_superuser:
        return
    r = (route or "").strip("/")
    if any(r.startswith(p) for p in IDLE_EXEMPT):
        return
    from rest_framework.exceptions import APIException

    def signed_out(message, reason):
        exc = APIException()
        exc.status_code = 401
        exc.detail = {"status": False, "message": message, "data": {"reason": reason}}
        return exc

    now = timezone.now()
    sec = UserSecurity.objects.filter(user=user).only("id", "last_activity_at", "signed_out_at").first()
    iat = (getattr(getattr(request, "auth", None), "payload", None) or {}).get("iat")
    if sec and sec.signed_out_at and iat and iat <= sec.signed_out_at.timestamp():
        raise signed_out("You were signed out. Please sign in again.", "SIGNED_OUT")
    org = user_org(user)
    s = CompanySecuritySettings.objects.filter(organization=org).first() if org else None
    if s and s.idle_timeout_minutes and sec and sec.last_activity_at and \
            now - sec.last_activity_at > timedelta(minutes=s.idle_timeout_minutes):
        from .views import logout_all_sessions
        logout_all_sessions(user)
        UserSecurity.objects.filter(user=user).update(last_activity_at=None, signed_out_at=now)
        raise signed_out(f"Signed out after {s.idle_timeout_minutes} minutes without activity. Please sign in "
                         f"again.", "IDLE_TIMEOUT")
    if sec is None:
        UserSecurity.objects.get_or_create(user=user, defaults={"last_activity_at": now})
    elif not sec.last_activity_at or now - sec.last_activity_at > timedelta(seconds=60):
        UserSecurity.objects.filter(id=sec.id).update(last_activity_at=now)
