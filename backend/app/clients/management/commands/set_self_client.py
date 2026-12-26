"""Batch 64: give every company its Self client (one time, after the migration).

  python manage.py set_self_client                         # preview: what would happen per company
  python manage.py set_self_client --apply                 # create a Self client where missing
  python manage.py set_self_client --org 1 --client CLT-0003 --apply   # mark an existing client as Self

Without --client, a company's existing client named "self" (any case) is marked; otherwise a new one is created.
"""
from django.core.management.base import BaseCommand, CommandError

from app.accounts.models import Organization
from app.clients.models import Client
from app.clients.services import ensure_self_client, mark_self_client, self_client


class Command(BaseCommand):
    help = "Create or mark the Self client of each company (preview unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--org", type=int, help="Only this company id")
        parser.add_argument("--client", help="client_code of an existing client to mark as Self (needs --org)")
        parser.add_argument("--apply", action="store_true", help="Save the changes")

    def handle(self, *args, **o):
        if o["client"] and not o["org"]:
            raise CommandError("--client needs --org.")
        orgs = Organization.objects.all().order_by("id")
        if o["org"]:
            orgs = orgs.filter(id=o["org"])
            if not orgs.exists():
                raise CommandError(f"Company {o['org']} not found.")
        for org in orgs:
            cur = self_client(org)
            if o["client"]:
                c = Client.objects.filter(organization=org, client_code=o["client"]).first()
                if c is None:
                    raise CommandError(f"Client {o['client']} not found in company {org.id}.")
                action = f"mark {c.client_code} '{c.client_name}' as Self"
                if o["apply"]:
                    mark_self_client(org, c)
            elif cur is not None:
                action = f"already has Self client {cur.client_code}"
            else:
                named = Client.objects.filter(organization=org, client_name__iexact="self").order_by("id").first()
                if named is not None:
                    action = f"mark existing {named.client_code} '{named.client_name}' as Self"
                    if o["apply"]:
                        mark_self_client(org, named)
                else:
                    action = "create a new Self client"
                    if o["apply"]:
                        c, _ = ensure_self_client(org)
                        action = f"created Self client {c.client_code}"
            self.stdout.write(f"[{org.id}] {org.organization_name}: {action}")
        if not o["apply"]:
            self.stdout.write(self.style.WARNING("Preview only. Run again with --apply to save."))
