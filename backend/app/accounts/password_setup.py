"""
Batch 51: company-made logins.

The welcome email carries the username (= employee code), a temporary password that keeps working, and a
"Set your password" link (72 hours, single use). User.password_is_temporary stays true until the person sets
their own password (this link, change-password or forgot-password); login / my-profile return it so the app
can show a tip. One reminder notification 7 days after sending if it is still temporary.
"""
import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import PasswordSetupToken

LINK_HOURS = 72
REMIND_AFTER_DAYS = 7
MIN_LENGTH = 8


class SetupError(ValueError):
    pass


def _hash(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def base_url(request=None):
    if request is not None:
        return request.build_absolute_uri("/").rstrip("/")
    return (getattr(settings, "PUBLIC_BACKEND_URL", None) or "").rstrip("/")


def issue(user, base=None):
    """New link for the user (older unused links stop working). Returns the URL ('' when no base URL)."""
    PasswordSetupToken.objects.filter(user=user, used_at__isnull=True).update(used_at=timezone.now())
    raw = secrets.token_urlsafe(32)
    PasswordSetupToken.objects.create(user=user, token_hash=_hash(raw),
                                      expires_at=timezone.now() + timedelta(hours=LINK_HOURS))
    return f"{base.rstrip('/')}/accounts/set-password/{raw}/" if base else ""


def find(raw):
    """(token, state) state OPEN | USED | EXPIRED | MISSING."""
    t = PasswordSetupToken.objects.select_related("user").filter(token_hash=_hash(raw or "")).first()
    if t is None:
        return None, "MISSING"
    if t.used_at:
        return t, "USED"
    if t.expires_at <= timezone.now():
        return t, "EXPIRED"
    return t, "OPEN"


def check_password(password, confirm):
    errors = []
    if len(password or "") < MIN_LENGTH:
        errors.append(f"Use at least {MIN_LENGTH} characters.")
    if password and (password.isdigit() or password.isalpha()):
        errors.append("Use letters and numbers.")
    if password != confirm:
        errors.append("The two passwords do not match.")
    return errors


def use(raw, password, confirm):
    t, state = find(raw)
    if state != "OPEN":
        raise SetupError({"USED": "This link was already used.", "EXPIRED": "This link has expired.",
                          "MISSING": "This link is not valid."}[state])
    errors = check_password(password, confirm)
    from .security import mark_password_changed, password_errors, unlock    # batch 57: company rules
    errors += [e for e in password_errors(t.user, password) if e not in errors]
    if errors:
        raise SetupError(" ".join(errors))
    with transaction.atomic():
        user = t.user
        user.set_password(password)
        user.password_is_temporary = False
        user.save(update_fields=["password", "password_is_temporary", "updated_at"])
        mark_password_changed(user)
        unlock(user)
        t.used_at = timezone.now()
        t.save(update_fields=["used_at"])
        PasswordSetupToken.objects.filter(user=user, used_at__isnull=True).update(used_at=timezone.now())
    try:
        from .views import logout_all_sessions
        logout_all_sessions(user)
    except Exception:
        pass
    return user


def mark_temporary(user):
    user.password_is_temporary = True
    user.temp_password_sent_at = timezone.now()
    user.temp_password_reminded_at = None
    user.save(update_fields=["password_is_temporary", "temp_password_sent_at", "temp_password_reminded_at"])


def send_reminders(now=None):
    """Daily: one reminder to people still on a temporary password 7+ days after it was sent."""
    from django.contrib.auth import get_user_model

    from app.communications.notification_service import notify
    now = now or timezone.now()
    users = list(get_user_model().objects.filter(
        password_is_temporary=True, is_active=True, temp_password_reminded_at__isnull=True,
        temp_password_sent_at__lte=now - timedelta(days=REMIND_AFTER_DAYS)))
    for u in users:
        notify(users=u, event_code="TEMP_PASSWORD_REMINDER", title="Please set your own password",
               body="You are still using the temporary password from your welcome email. Change it in "
                    "Settings > Change password.", reference_type="user", reference_id=u.id)
        u.temp_password_reminded_at = now
        u.save(update_fields=["temp_password_reminded_at"])
    return len(users)
