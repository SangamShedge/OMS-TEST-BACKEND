"""
Batch 61: "Continue with Google".

The app / website gets an ID token from Google (Google Identity Services on the web, google_sign_in in Flutter
with serverClientId = the web client ID) and posts it here. We check it with Google's public keys:
  - signed by Google, not expired, issuer accounts.google.com
  - audience is one of our client IDs (.env GOOGLE_CLIENT_IDS = web,android,ios — comma separated)
  - the email is verified by Google
No client secret is used. Empty GOOGLE_CLIENT_IDS = Google sign-in is off.

One email = one login (User.email is unique). The first Google sign-in links the Google account (its "sub") to the
login with that email; after that only that Google account can use it. Password sign-in keeps working.
"""
import logging

from django.utils import timezone

logger = logging.getLogger(__name__)
ISSUERS = ("accounts.google.com", "https://accounts.google.com")


class GoogleError(Exception):
    def __init__(self, message, http_status=400, reason=None):
        super().__init__(message)
        self.message, self.http_status, self.reason = message, http_status, reason


def client_ids():
    from django.conf import settings
    raw = getattr(settings, "GOOGLE_CLIENT_IDS", None)
    if raw is None:
        try:
            from decouple import config
            raw = config("GOOGLE_CLIENT_IDS", default="")
        except Exception:                                      # noqa: BLE001
            raw = ""
    if isinstance(raw, (list, tuple)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


def configured():
    return bool(client_ids())


def _decode(token):
    """Google's own check (signature, expiry). Kept separate so tests can replace it."""
    from google.auth.transport import requests as g_requests
    from google.oauth2 import id_token
    return id_token.verify_oauth2_token(token, g_requests.Request(), audience=None, clock_skew_in_seconds=10)


def verify(token):
    """-> {sub, email, name, given_name, family_name, picture} or GoogleError."""
    ids = client_ids()
    if not ids:
        raise GoogleError("Sign-in with Google is not set up.", 503, "NOT_CONFIGURED")
    token = str(token or "").strip()
    if not token or len(token) > 5000:
        raise GoogleError("Google sign-in failed. Please try again.", 400, "NO_TOKEN")
    try:
        info = _decode(token)
    except Exception as exc:                                   # noqa: BLE001
        logger.info("Google token refused: %s", exc)
        raise GoogleError("Google sign-in failed or expired. Please try again.", 401, "BAD_TOKEN")
    if info.get("iss") not in ISSUERS or info.get("aud") not in ids:
        raise GoogleError("This Google sign-in is not for this app.", 401, "WRONG_AUDIENCE")
    email = str(info.get("email") or "").strip().lower()
    if not email or info.get("email_verified") not in (True, "true", "True"):
        raise GoogleError("Your Google account email is not verified.", 401, "EMAIL_NOT_VERIFIED")
    if not info.get("sub"):
        raise GoogleError("Google sign-in failed. Please try again.", 401, "BAD_TOKEN")
    return {"sub": str(info["sub"]), "email": email, "name": info.get("name") or "",
            "given_name": info.get("given_name") or "", "family_name": info.get("family_name") or "",
            "picture": info.get("picture") or ""}


def find_user(info):
    """The login for this Google account: linked by sub, else by email (then linked). None = no login."""
    from .models import SocialLogin, User
    link = SocialLogin.objects.select_related("user").filter(provider="GOOGLE", subject=info["sub"]).first()
    if link:
        if link.user.email.strip().lower() != info["email"]:
            # the login's email was changed after linking: the link no longer matches
            link.delete()
        else:
            return link.user, link
    user = User.objects.filter(email__iexact=info["email"]).first()
    if user is None:
        return None, None
    other = SocialLogin.objects.filter(user=user, provider="GOOGLE").first()
    if other and other.subject != info["sub"]:
        raise GoogleError("A different Google account is linked to this login. Sign in with that account or with "
                          "your password.", 403, "OTHER_GOOGLE_ACCOUNT")
    return user, other


def link(user, info, existing=None):
    from .models import SocialLogin
    if existing is None:
        existing, _ = SocialLogin.objects.get_or_create(user=user, provider="GOOGLE",
                                                        defaults={"subject": info["sub"], "email": info["email"]})
    existing.last_used_at = timezone.now()
    existing.email = info["email"]
    existing.save(update_fields=["last_used_at", "email"])
    return existing

