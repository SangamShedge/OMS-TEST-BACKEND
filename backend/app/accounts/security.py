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
                     RecoveryCode, TrustedDevice, UserSecurity)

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


# Batch 61: an access role counts as "admin" for the 2-step rule only when it holds one of these
# (money, people records, company settings, security). Other access roles follow the employee rule.
SENSITIVE_PERMS = (
    "settings.manage", "access.manage", "org.manage", "employee.update", "employee.create_user",
    "employee.view_all", "employee.approve_change", "employee.approve_change_final", "salary.assign",
    "payroll.view_all", "payroll.generate", "payroll.finalize", "payment.manage", "disbursement.configure",
    "disbursement.initiate", "disbursement.approve", "reimbursement.pay", "fnf.manage", "fnf.approve",
    "loan.manage", "bonus.manage", "tax.manage", "audit.export",
)


def is_admin_user(user, org):
    """Admin tier for 2-step sign-in: the owner, account role Admin, or an employee whose access role holds a
    sensitive permission (SENSITIVE_PERMS). Batch 61: any other access role follows the employee rule."""
    if org is not None and org.owner_id == user.id:
        return True
    if getattr(user, "role", None) is not None and (user.role.name or "").lower() == "admin":
        return True
    if org is None:
        return False
    from app.employees.models import Employee
    return Employee.objects.filter(user=user, organization=org, access_role__isnull=False,
                                   access_role__is_active=True,
                                   access_role__permissions__code__in=SENSITIVE_PERMS).exists()


# ---------------------------------------------------------------- policy
def policy(user):
    """Rules that apply to this login."""
    plat = PlatformSecuritySettings.get()
    if user.is_superuser:
        return {"scope": "PLATFORM", "tier": "SUPER_ADMIN",
                "two_factor": "REQUIRED" if plat.superadmin_2fa else "OPTIONAL",
                "allow_email": True, "allow_app": True, "allow_google": plat.google_login_enabled,
                "trust_days": plat.superadmin_trust_device_days, "lockout_attempts": plat.lockout_attempts,
                "lockout_minutes": plat.lockout_minutes, "min_length": plat.password_min_length,
                "require_mix": False, "expiry_days": 0, "idle_minutes": 0, "max_devices": 0, "org": None}
    org = user_org(user)
    s = company_settings(org)
    if s is None:
        return {"scope": "NONE", "tier": "EMPLOYEE", "two_factor": "OFF", "allow_email": True, "allow_app": True,
                "allow_google": plat.google_login_enabled, "trust_days": 0, "lockout_attempts": plat.lockout_attempts,
                "lockout_minutes": plat.lockout_minutes, "min_length": plat.password_min_length,
                "require_mix": False, "expiry_days": 0, "idle_minutes": 0, "max_devices": 0, "org": None}
    admin = is_admin_user(user, org)
    mode = s.admin_2fa if admin else s.employee_2fa
    if admin and plat.force_admin_2fa:
        mode = "REQUIRED"
    allow_email, allow_app = bool(s.allow_email_2fa), bool(s.allow_app_2fa)
    if not allow_email and not allow_app:               # never leave nobody able to receive a code
        allow_email = True
    return {"scope": "COMPANY", "tier": "ADMIN" if admin else "EMPLOYEE", "two_factor": mode,
            "allow_email": allow_email, "allow_app": allow_app,
            "allow_google": bool(plat.google_login_enabled and s.allow_google_login),
            "trust_days": s.trust_device_days, "lockout_attempts": s.lockout_attempts,
            "lockout_minutes": s.lockout_minutes, "min_length": max(s.password_min_length, 6),
            "require_mix": s.password_require_mix, "expiry_days": s.password_expiry_days,
            "idle_minutes": s.idle_timeout_minutes, "max_devices": s.max_devices, "org": org}


def needs_two_factor(user, pol=None):
    pol = pol or policy(user)
    if pol["two_factor"] == "REQUIRED":
        return True
    if pol["two_factor"] == "OPTIONAL":
        sec = user_sec(user)
        return sec.two_factor_enabled or (sec.two_factor_method == "APP" and bool(sec.totp_secret))
    return False


def method_for(user, pol=None, sec=None):
    """EMAIL or APP: the app when it is set up and allowed; otherwise email (if the company turned email off and the
    person has no app yet, email is still used so they are never shut out)."""
    pol = pol or policy(user)
    sec = sec or user_sec(user)
    if sec.two_factor_method == "APP" and sec.totp_secret and pol.get("allow_app", True):
        return "APP"
    return "EMAIL"


def methods_for(user, pol=None, sec=None):
    pol = pol or policy(user)
    sec = sec or user_sec(user)
    first = method_for(user, pol, sec)
    out = [first]
    if first == "APP":
        if pol.get("allow_email", True) and user.email:
            out.append("EMAIL")
        if RecoveryCode.objects.filter(user=user, used_at__isnull=True).exists():
            out.append("RECOVERY")
    return out


def use_skip(user):
    """Batch 61: one sign-in without the code after an admin reset (within 24 h). True = skip now (used up)."""
    now = timezone.now()
    return bool(UserSecurity.objects.filter(user=user, skip_2fa_until__gt=now).update(skip_2fa_until=None))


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


def _send(user, code, challenge_id=None, data=None):
    from .services import send_otp_email
    try:
        send_otp_email(user.email, code, purpose="LOGIN", minutes=CODE_MINUTES)
        if data is not None:
            data["email_sent"] = True
    except Exception:
        logger.exception("2-step sign-in code email failed for user %s", user.id)
        if challenge_id:                                   # batch 61: tell the person instead of a silent wait
            LoginChallenge.objects.filter(id=challenge_id).update(email_failed=True)
        if data is not None:
            data["email_sent"] = False


def start_challenge(user, request, pol=None):
    """Batch 61: channel APP (authenticator app; nothing is sent) or EMAIL (code emailed)."""
    pol = pol or policy(user)
    sec = user_sec(user)
    channel = method_for(user, pol, sec)
    if channel == "EMAIL" and not user.email:
        raise SecurityError("2-step sign-in needs an email on your account. Ask your admin.", 403)
    ip, ua = client(request)
    now = timezone.now()
    LoginChallenge.objects.filter(user=user, used_at__isnull=True).update(used_at=now)
    code = f"{secrets.randbelow(1000000):06d}"
    ch = LoginChallenge.objects.create(token=secrets.token_urlsafe(32), user=user,
                                       code_hash=make_password(code) if channel == "EMAIL" else "!",
                                       expires_at=now + timedelta(minutes=CODE_MINUTES), last_sent_at=now,
                                       ip=ip, user_agent=ua, channel=channel)
    data = {"two_factor_required": True, "challenge_token": ch.token, "channel": channel,
            "methods": methods_for(user, pol, sec), "expires_in_minutes": CODE_MINUTES}
    if channel == "EMAIL":
        data["sent_to"] = _mask(user.email)
        transaction.on_commit(lambda: _send(user, code, ch.id, data))
    return ch, data


def _open_challenge(token):
    ch = LoginChallenge.objects.select_for_update().select_related("user").filter(
        token=str(token or ""), used_at__isnull=True).first()
    if ch is None:
        raise SecurityError("This sign-in has expired. Sign in again.", 410)
    return ch


@transaction.atomic
def resend_challenge(token, method=None):
    """New email code. Batch 61: {method: EMAIL} on an APP sign-in switches it to an emailed code (if allowed)."""
    ch = _open_challenge(token)
    now = timezone.now()
    if ch.channel == "APP":
        pol = policy(ch.user)
        if str(method or "").upper() != "EMAIL":
            raise SecurityError("Open your authenticator app for the code, or ask for a code by email.", 400)
        if not pol.get("allow_email", True) or not ch.user.email:
            raise SecurityError("Codes by email are switched off by your company. Use your app or a recovery code.",
                                403)
        switching = True
    else:
        switching = False
        if ch.resends >= MAX_RESENDS:
            raise SecurityError("Too many codes sent. Sign in again later.", 429)
        if (now - ch.last_sent_at).total_seconds() < RESEND_GAP_SECONDS:
            raise SecurityError("Please wait a minute before asking for a new code.", 429)
    code = f"{secrets.randbelow(1000000):06d}"
    ch.code_hash, ch.expires_at, ch.last_sent_at = make_password(code), now + timedelta(minutes=CODE_MINUTES), now
    ch.channel = "EMAIL"
    ch.resends, ch.attempts = ch.resends + (0 if switching else 1), 0
    ch.email_failed = False
    ch.save(update_fields=["code_hash", "expires_at", "last_sent_at", "resends", "attempts", "channel",
                           "email_failed"])
    user = ch.user
    transaction.on_commit(lambda: _send(user, code, ch.id))
    return ch


def verify_challenge(token, code, method=None):
    """Right code -> the user (challenge used). Batch 61: APP sign-ins check the authenticator code; method RECOVERY
    takes a one-time recovery code instead."""
    with transaction.atomic():
        ch = _open_challenge(token)
        if timezone.now() > ch.expires_at:
            raise SecurityError("The code has expired. Ask for a new code." if ch.channel == "EMAIL"
                                else "This sign-in has expired. Sign in again.")
        if ch.attempts >= MAX_CODE_TRIES:
            raise SecurityError("Too many wrong codes. Sign in again.", 429)
        code = str(code or "").strip().replace(" ", "")
        if str(method or "").upper() == "RECOVERY":
            ok = use_recovery_code(ch.user, code)
        elif ch.channel == "APP":
            ok = check_app_code(ch.user, code)
        else:
            ok = check_hash(code, ch.code_hash)
        if not ok:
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


# ---------------------------------------------------------------- batch 61: authenticator app (TOTP)
TOTP_ISSUER = "My Office HRMS"
TOTP_SETUP_MINUTES = 15
RECOVERY_COUNT = 10


def _pyotp():
    import pyotp
    return pyotp


def app_setup(user):
    """New pending secret + otpauth link (shown as a QR). Not active until confirmed with a code."""
    pyotp = _pyotp()
    secret = pyotp.random_base32()
    sec = user_sec(user)
    sec.totp_pending_secret, sec.totp_pending_at = secret, timezone.now()
    sec.save(update_fields=["totp_pending_secret", "totp_pending_at"])
    label = user.email or user.username
    uri = pyotp.TOTP(secret).provisioning_uri(name=label, issuer_name=TOTP_ISSUER)
    return {"otpauth_uri": uri, "secret": secret, "issuer": TOTP_ISSUER, "account": label,
            "expires_in_minutes": TOTP_SETUP_MINUTES}


def _step_ok(secret, code, last_step):
    """Matching 30-second step within ±1 step, newer than last_step. Returns the step or None."""
    if not secret or not re.fullmatch(r"\d{6}", code or ""):
        return None
    pyotp = _pyotp()
    totp = pyotp.TOTP(secret)
    now_step = int(timezone.now().timestamp()) // 30
    for step in (now_step, now_step - 1, now_step + 1):
        if last_step is not None and step <= last_step:
            continue
        if secrets.compare_digest(totp.at(step * 30), code):
            return step
    return None


def app_confirm(user, code):
    sec = user_sec(user)
    if not sec.totp_pending_secret or not sec.totp_pending_at or \
            timezone.now() - sec.totp_pending_at > timedelta(minutes=TOTP_SETUP_MINUTES):
        raise SecurityError("Start the setup again: the QR code has expired.")
    step = _step_ok(sec.totp_pending_secret, str(code or "").strip().replace(" ", ""), None)
    if step is None:
        raise SecurityError("Wrong code. Check the time on your phone and try again.")
    sec.totp_secret, sec.totp_pending_secret, sec.totp_pending_at = sec.totp_pending_secret, "", None
    sec.totp_confirmed_at, sec.totp_last_step, sec.two_factor_method = timezone.now(), step, "APP"
    sec.save(update_fields=["totp_secret", "totp_pending_secret", "totp_pending_at", "totp_confirmed_at",
                            "totp_last_step", "two_factor_method"])
    return new_recovery_codes(user)


def check_app_code(user, code):
    with transaction.atomic():
        sec = UserSecurity.objects.select_for_update().get_or_create(user=user)[0]
        step = _step_ok(sec.totp_secret, code, sec.totp_last_step)
        if step is None:
            return False
        sec.totp_last_step = step
        sec.save(update_fields=["totp_last_step"])
        return True


def app_disable(user):
    sec = user_sec(user)
    sec.totp_secret = sec.totp_pending_secret = ""
    sec.totp_pending_at = sec.totp_confirmed_at = sec.totp_last_step = None
    sec.two_factor_method = "EMAIL"
    sec.save(update_fields=["totp_secret", "totp_pending_secret", "totp_pending_at", "totp_confirmed_at",
                            "totp_last_step", "two_factor_method"])
    RecoveryCode.objects.filter(user=user).delete()


def new_recovery_codes(user):
    """10 fresh one-time codes (old ones stop working). Shown once; only hashes are kept."""
    RecoveryCode.objects.filter(user=user).delete()
    codes = []
    for _ in range(RECOVERY_COUNT):
        raw = secrets.token_hex(5).upper()                   # 10 characters
        codes.append(f"{raw[:5]}-{raw[5:]}")
    RecoveryCode.objects.bulk_create([RecoveryCode(user=user, code_hash=make_password(c.replace("-", "")))
                                      for c in codes])
    return codes


def use_recovery_code(user, code):
    code = re.sub(r"[^0-9A-Za-z]", "", str(code or "")).upper()
    if len(code) != 10:
        return False
    for rc in RecoveryCode.objects.select_for_update().filter(user=user, used_at__isnull=True):
        if check_hash(code, rc.code_hash):
            rc.used_at = timezone.now()
            rc.save(update_fields=["used_at"])
            return True
    return False


def recovery_left(user):
    return RecoveryCode.objects.filter(user=user, used_at__isnull=True).count()


# ---------------------------------------------------------------- batch 61: admin "reset 2-step"
def has_app(user):
    """Batch 64: the user has a confirmed authenticator app."""
    sec = UserSecurity.objects.filter(user=user).first()
    return bool(sec and sec.totp_secret and sec.totp_confirmed_at)


def reset_switch_on(user):
    """Batch 64b: the company (or, for super admins, the platform) asks the app code on forgot password.
    Off by default."""
    if user.is_superuser:
        return bool(PlatformSecuritySettings.get().superadmin_reset_app_code)
    s = company_settings(user_org(user))
    return bool(s is not None and getattr(s, "reset_requires_app_code", False))


def reset_needs_app(user):
    """Batch 64b: forgot password asks the authenticator code only when the switch is on AND this person's sign-in
    uses the app (2-step applies to them, app allowed and set up). Otherwise email code only."""
    if user is None or not reset_switch_on(user) or not has_app(user):
        return False
    pol = policy(user)
    return needs_two_factor(user, pol) and method_for(user, pol) == "APP"


def reset_second_step(user):
    """Batch 64: what forgot-password needs after the email code."""
    if reset_needs_app(user):
        return {"required": True, "methods": ["APP", "RECOVERY"],
                "message": "Enter the 6-digit code from your authenticator app, or one of your recovery codes."}
    return {"required": False, "methods": []}


def reset_two_factor(user, allow_skip=False):
    """Clear own choice + app setup + recovery codes, forget trusted devices; optional one sign-in without the
    code within 24 hours. Returns what was done."""
    app_disable(user)
    sec = user_sec(user)
    sec.two_factor_enabled = False
    sec.skip_2fa_until = timezone.now() + timedelta(hours=24) if allow_skip else None
    sec.save(update_fields=["two_factor_enabled", "skip_2fa_until"])
    devices = TrustedDevice.objects.filter(user=user, revoked=False).update(revoked=True)
    LoginChallenge.objects.filter(user=user, used_at__isnull=True).update(used_at=timezone.now())
    return {"devices_forgotten": devices, "skip_until": sec.skip_2fa_until}


# ---------------------------------------------------------------- batch 61: email codes (EmailOTP) as hashes
def otp_hash(email, code):
    """Keyed hash of an emailed code (the code itself is never stored)."""
    import hmac
    from django.conf import settings as dj
    msg = f"{(email or '').strip().lower()}|{str(code or '').strip()}".encode()
    return "h1$" + hmac.new(dj.SECRET_KEY.encode(), msg, hashlib.sha256).hexdigest()


def otp_matches(record, code):
    import hmac
    stored = record.otp or ""
    if stored.startswith("h1$"):
        return hmac.compare_digest(stored, otp_hash(record.email, code))
    return bool(stored) and hmac.compare_digest(stored, str(code or "").strip())    # rows made before batch 61


# ---------------------------------------------------------------- batch 61: nightly clean-up
def cleanup_codes(days=7):
    """Delete email codes and sign-in challenges older than `days` days (used or expired)."""
    from .models import EmailOTP
    cut = timezone.now() - timedelta(days=days)
    otps = EmailOTP.objects.filter(created_at__lt=cut).delete()[0]
    chs = LoginChallenge.objects.filter(created_at__lt=cut).delete()[0]
    pending = UserSecurity.objects.filter(totp_pending_at__lt=cut).update(totp_pending_secret="",
                                                                          totp_pending_at=None)
    return {"email_codes": otps, "challenges": chs, "app_setups_dropped": pending}
