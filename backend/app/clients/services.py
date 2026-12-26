"""Batch 64: the default "Self" client (the company itself) for in-house projects."""
from django.db import transaction

from .models import Client


def self_client(organization):
    return Client.objects.filter(organization=organization, is_self=True).order_by("id").first()


def ensure_self_client(organization, user=None):
    """(client, created). Creates the company's Self client when it has none."""
    c = self_client(organization)
    if c is not None:
        if not c.is_active:
            c.is_active = True
            c.save(update_fields=["is_active", "updated_at"])
        return c, False
    with transaction.atomic():
        name = getattr(organization, "organization_name", "") or "Self"
        code = "SELF"                       # fixed code: the company's client numbering series is not used
        if Client.objects.filter(organization=organization, client_code=code).exists():
            from common.code_generators import generate_client_code
            code = generate_client_code(organization)
        c = Client.objects.create(
            organization=organization, client_code=code,
            client_name="Self", company_name=name[:200], is_self=True, is_active=True,
            notes="Your own company. Used for in-house projects.", created_by=user, updated_by=user,
        )
    return c, True


def mark_self_client(organization, client):
    """Make this client the company's Self client (any other loses the mark)."""
    with transaction.atomic():
        Client.objects.filter(organization=organization, is_self=True).exclude(pk=client.pk).update(is_self=False)
        client.is_self, client.is_active = True, True
        client.save(update_fields=["is_self", "is_active", "updated_at"])
    return client
