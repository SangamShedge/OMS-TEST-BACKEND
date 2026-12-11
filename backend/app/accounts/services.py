from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string


def is_super_admin(user):
    return bool(
        user
        and user.is_authenticated
        and user.is_active
        and user.is_superuser
    )


def send_user_registration_email(user, plain_password):
    """
    Send account credentials to a newly registered user (batch 41: shared email layout).
    plain_password is used only for this email; it is never stored.
    """
    from common.emails import brand_name, send_branded_email

    brand = brand_name()
    site_url = settings.FRONTEND_URL or ""
    context = {"first_name": user.first_name, "last_name": user.last_name, "username": user.username,
               "email": user.email, "password": plain_password, "site_url": site_url}
    text = (f"Hello {user.first_name or user.username},\n\nYour {brand} account has been created.\n\n"
            f"Email: {user.email}\nUsername: {user.username}\nPassword: {plain_password}\n\n"
            + (f"Sign in: {site_url}\n\n" if site_url else "")
            + f"Keep your login details private and change your password after you sign in.\n\n{brand}")
    send_branded_email(to=user.email, subject=f"Your {brand} account", template="user_registration.html",
                       context=context, text=text)


# =========================================================
# OTP EMAIL (batch 41)
# =========================================================
OTP_PURPOSES = {
    "EMAIL_VERIFICATION": ("Verify your email", "Confirm this email address to finish setting up your account."),
    "FORGOT_PASSWORD": ("Reset your password", "We received a request to reset the password for your account."),
    "LOGIN": ("Your sign-in code", "Use this code to sign in to your account."),
    "CHANGE_EMAIL": ("Confirm your new email", "Confirm this address to make it your account email."),
}


def _otp_recipient(email):
    """(display name, organization) of the account behind this email, when there is exactly one."""
    from .models import OrganizationMembership, User
    user = User.objects.filter(email__iexact=email).first()
    if user is None:
        return "", None
    orgs = list(OrganizationMembership.objects.filter(user=user, is_active=True, organization__is_active=True)
                .select_related("organization")[:2])
    return (user.first_name or ""), (orgs[0].organization if len(orgs) == 1 else None)


def send_otp_email(email, otp, purpose=None, minutes=5):
    """One-time code email in the shared layout; raises if sending fails."""
    from common.emails import brand_name, send_branded_email

    title, text_line = OTP_PURPOSES.get(purpose or "", ("Your verification code", "Use this code to continue."))
    name, organization = _otp_recipient(email)
    sender = organization.organization_name if organization else brand_name()
    text = (f"{'Hello ' + name if name else 'Hello'},\n\n{text_line}\n\nYour code: {otp}\n\n"
            f"It expires in {minutes} minutes and can be used once. Never share it with anyone.\n"
            f"Did not ask for this? You can ignore this email.\n\n{sender}")
    return send_branded_email(
        to=email, subject=f"{title} - {sender}", template="email/otp.html", organization=organization, text=text,
        context={"otp": otp, "purpose": purpose or "", "purpose_title": title, "purpose_text": text_line,
                 "minutes": minutes, "name": name})


# =========================================================
# ORGANIZATION DEFAULTS (batch 1)
# =========================================================
def sync_permissions():
    """Make the Permission table match permission_catalog.PERMISSIONS."""
    from .models import Permission
    from .permission_catalog import PERMISSIONS

    for code, group, label in PERMISSIONS:
        Permission.objects.update_or_create(
            code=code, defaults={"group": group, "label": label}
        )


def seed_organization_defaults(organization, created_by=None):
    """
    Create the four default access roles for a new organization.
    Existing roles with the same name are left untouched.
    Returns the list of AccessRole rows created.
    """
    from .models import AccessRole, AccessRolePermission, Permission
    from .permission_catalog import DEFAULT_ACCESS_ROLES

    sync_permissions()
    by_code = {p.code: p for p in Permission.objects.all()}

    created_roles = []
    for name, spec in DEFAULT_ACCESS_ROLES.items():
        role, created = AccessRole.objects.get_or_create(
            organization=organization,
            name=name,
            defaults={
                "description": spec["description"],
                "created_by": created_by,
                "updated_by": created_by,
            },
        )
        if not created:
            continue
        AccessRolePermission.objects.bulk_create(
            [AccessRolePermission(access_role=role, permission=by_code[c]) for c in spec["codes"]]
        )
        created_roles.append(role)
    return created_roles
