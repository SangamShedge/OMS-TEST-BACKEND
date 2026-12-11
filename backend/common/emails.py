"""
Branded emails (batch 41): one layout for every email the system sends to people.

    send_branded_email(to=..., subject=..., template="email/otp.html", context={...}, organization=org)

The template extends "email/base.html" (app/accounts/templates/email/): header with the company logo
(inline image) or name, white card, footer with the company and product name. A plain-text version is
built from the HTML unless one is given. Product name: settings.EMAIL_BRAND_NAME, else "My Office HRMS".
"""
import html as html_lib
import re
from email.mime.image import MIMEImage

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import strip_tags


def brand_name():
    return getattr(settings, "EMAIL_BRAND_NAME", None) or "My Office HRMS"


def login_url():
    base = (getattr(settings, "FRONTEND_URL", None) or "").rstrip("/")
    return f"{base}/login" if base else ""


def _logo(organization):
    if organization is None:
        return None
    try:
        from common.branding import load_organization_logo
        data, filename, mime = load_organization_logo(organization)
    except Exception:
        return None
    if not data or not mime or mime == "image/svg+xml":       # most mail apps do not show SVG
        return None
    subtype = mime.split("/", 1)[-1]
    return data, filename or f"logo.{subtype}", "jpeg" if subtype == "jpg" else subtype


def base_context(organization=None):
    company = ""
    if organization is not None:
        company = getattr(organization, "organization_name", "") or ""
    return {"brand_name": brand_name(), "company_name": company or brand_name(), "has_company": bool(company),
            "year": timezone.localdate().year, "logo_available": False}


def html_to_text(html):
    html = re.sub(r"<(title|style)[^>]*>.*?</\1>", "", html, flags=re.I | re.S)
    text = html_lib.unescape(strip_tags(re.sub(r"<(br|/p|/tr|/h[1-6]|/div)\s*/?>", "\n", html, flags=re.I)))
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    out, blank = [], False
    for ln in lines:
        if ln:
            out.append(ln)
            blank = False
        elif not blank and out:
            out.append("")
            blank = True
    return "\n".join(out).strip()


def render_branded(template, context, organization=None):
    """(html, text, logo) — useful for previews and tests."""
    ctx = base_context(organization)
    logo = _logo(organization)
    ctx["logo_available"] = bool(logo)
    ctx.update(context or {})
    html = render_to_string(template, ctx)
    return html, html_to_text(html), logo


def send_branded_email(*, to, subject, template, context=None, organization=None, text=None, attachments=(),
                       reply_to=None, fail_silently=False):
    html, auto_text, logo = render_branded(template, context, organization)
    msg = EmailMultiAlternatives(subject=subject, body=text or auto_text, from_email=settings.DEFAULT_FROM_EMAIL,
                                 to=to if isinstance(to, (list, tuple)) else [to],
                                 reply_to=[r for r in (reply_to or []) if r] or None)
    msg.attach_alternative(html, "text/html")
    if logo:
        data, filename, subtype = logo
        img = MIMEImage(data, _subtype=subtype)
        img.add_header("Content-ID", "<company_logo>")
        img.add_header("Content-Disposition", "inline", filename=filename)
        msg.attach(img)
    for a in attachments or ():
        msg.attach(*a)
    return msg.send(fail_silently=fail_silently)
