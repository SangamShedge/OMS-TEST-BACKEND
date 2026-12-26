"""Batch 64: public links in emails / shared pages.

PUBLIC_BACKEND_URL in .env (e.g. https://connect.yourdomain.com) is used for every public backend page
(set-password, offer letter, pre-onboarding, careers / job links, referral links, OG / JSON-LD).
Empty → the host of the current request (same as before); no request either → a relative path.
"""
from django.conf import settings


def public_base(request=None):
    base = (getattr(settings, "PUBLIC_BACKEND_URL", None) or "").strip().rstrip("/")
    if base:
        return base
    if request is not None:
        return request.build_absolute_uri("/").rstrip("/")
    return ""


def public_url(path, request=None):
    path = path if path.startswith("/") else "/" + path
    return public_base(request) + path
