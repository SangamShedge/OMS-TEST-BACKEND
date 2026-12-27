"""Batch 65: take a module's access away from every company, with a restore record.

  python manage.py remove_module_access --module social_media              preview (changes nothing)
  python manage.py remove_module_access --module social_media --apply      remove + save a restore record
  python manage.py remove_module_access --module social_media --restore    put back what the last --apply removed

Removes: the module's permission codes from every access role, the module from every plan, active "module added"
grants of companies; for social_media also deactivates connected accounts and moves scheduled posts back to draft.
Nothing is deleted from the module's own data. The module must be switched off for the platform first (super admin
platform settings, disabled_modules), unless --force.

Safe to run again: a second --apply finds nothing left and saves no new record; a second --restore finds the record
already restored and does nothing. The restore record is an activity log entry (object_type ModuleAccessRemoval)
that the audit purge never deletes.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

REMOVAL, RESTORE = "ModuleAccessRemoval", "ModuleAccessRestore"


class Command(BaseCommand):
    help = "Remove a module's access from all companies (preview unless --apply); --restore puts it back."

    def add_arguments(self, parser):
        parser.add_argument("--module", required=True, help="Module code, e.g. social_media")
        g = parser.add_mutually_exclusive_group()
        g.add_argument("--apply", action="store_true", help="Make the changes and save a restore record")
        g.add_argument("--restore", action="store_true", help="Undo the last --apply for this module")
        parser.add_argument("--force", action="store_true", help="Allow --apply while the module is still on")

    # ------------------------------------------------------------ helpers
    def codes(self, module):
        from app.accounts.permission_catalog import ALL_CODES
        from app.subscriptions.modules import module_of_code
        return [c for c in ALL_CODES if module_of_code(c) == module]

    def last_removal(self, module):
        from app.audit.models import ActivityLog
        rec = ActivityLog.objects.filter(object_type=REMOVAL, object_id=module).order_by("-id").first()
        if rec is None:
            return None, False
        restored = ActivityLog.objects.filter(object_type=RESTORE, object_id=module,
                                              new_data__removal_log_id=rec.id).exists()
        return rec, restored

    def found(self, module):
        from app.accounts.models import AccessRolePermission
        from app.subscriptions.models import Plan, SubscriptionOverride
        codes = self.codes(module)
        roles = list(AccessRolePermission.objects.filter(permission__code__in=codes)
                     .values_list("access_role_id", "permission__code"))
        plans = [p.id for p in Plan.objects.all() if module in (p.modules or [])]
        grants = list(SubscriptionOverride.objects.filter(kind="MODULE_GRANT", module=module, is_active=True)
                      .values_list("id", flat=True))
        accounts, posts = [], []
        if module == "social_media":
            from app.social_media.models import SocialAccount, SocialPost
            accounts = list(SocialAccount.objects.filter(is_active=True).values_list("id", flat=True))
            posts = list(SocialPost.objects.filter(status="SCHEDULED").values_list("id", flat=True))
        return {"codes": codes, "role_permissions": [[r, c] for r, c in roles], "plans": plans, "grants": grants,
                "social_accounts": accounts, "scheduled_posts": posts}

    def summary(self, f):
        roles = len({r for r, _c in f["role_permissions"]})
        return (f"{len(f['role_permissions'])} role permission(s) on {roles} role(s), {len(f['plans'])} plan(s), "
                f"{len(f['grants'])} company grant(s), {len(f['social_accounts'])} connected account(s), "
                f"{len(f['scheduled_posts'])} scheduled post(s)")

    # ------------------------------------------------------------ main
    def handle(self, *args, **o):
        from app.subscriptions.modules import MODULE_CODES
        module = o["module"]
        if module not in MODULE_CODES:
            raise CommandError(f"Unknown module {module}. Known: {', '.join(MODULE_CODES)}")
        if o["restore"]:
            return self.restore(module)
        f = self.found(module)
        nothing = not any(f[k] for k in ("role_permissions", "plans", "grants", "social_accounts", "scheduled_posts"))
        self.stdout.write(f"{module}: found {self.summary(f)}.")
        if nothing:
            self.stdout.write(self.style.SUCCESS("Nothing to remove (already done). No record saved."))
            return
        if not o["apply"]:
            self.stdout.write(self.style.WARNING("Preview only. Run again with --apply to remove (a restore record is "
                                                 "saved; --restore puts it back)."))
            return
        from app.subscriptions.services import disabled_modules
        if module not in disabled_modules() and not o["force"]:
            raise CommandError(f"{module} is still switched on for the platform. Switch it off in super admin "
                               "platform settings first (or add --force).")
        self.apply(module, f)

    def apply(self, module, f):
        from app.accounts.models import AccessRolePermission
        from app.audit.models import ActivityLog
        from app.subscriptions.models import Plan, SubscriptionOverride
        now = timezone.now()
        with transaction.atomic():
            AccessRolePermission.objects.filter(permission__code__in=f["codes"]).delete()
            for p in Plan.objects.filter(id__in=f["plans"]):
                p.modules = [m for m in (p.modules or []) if m != module]
                p.save(update_fields=["modules"])
            SubscriptionOverride.objects.filter(id__in=f["grants"]).update(
                is_active=False, removed_at=now, removed_reason=f"remove_module_access {module}")
            if module == "social_media":
                from app.social_media.models import SocialAccount, SocialPost
                SocialAccount.objects.filter(id__in=f["social_accounts"]).update(is_active=False)
                SocialPost.objects.filter(id__in=f["scheduled_posts"], status="SCHEDULED").update(status="DRAFT")
            log = ActivityLog.objects.create(
                action="UPDATE", module="PLATFORM", object_type=REMOVAL, object_id=module,
                description=f"remove_module_access {module}: {self.summary(f)}.", new_data=f)
        self.stdout.write(self.style.SUCCESS(f"Removed. Restore record #{log.id}. Undo with: "
                                             f"python manage.py remove_module_access --module {module} --restore"))

    def restore(self, module):
        from app.accounts.models import AccessRole, AccessRolePermission, Permission
        from app.audit.models import ActivityLog
        from app.subscriptions.models import Plan, SubscriptionOverride
        rec, restored = self.last_removal(module)
        if rec is None:
            self.stdout.write("No removal record for this module. Nothing to restore.")
            return
        if restored:
            self.stdout.write(self.style.SUCCESS(f"Record #{rec.id} was already restored. Nothing to do."))
            return
        f = rec.new_data or {}
        perms = {p.code: p for p in Permission.objects.filter(code__in=f.get("codes") or [])}
        live_roles = set(AccessRole.objects.filter(id__in={r for r, _c in f.get("role_permissions") or []})
                         .values_list("id", flat=True))
        added = 0
        with transaction.atomic():
            for role_id, code in f.get("role_permissions") or []:
                if role_id in live_roles and code in perms:
                    _obj, made = AccessRolePermission.objects.get_or_create(access_role_id=role_id, permission=perms[code])
                    added += made
            for p in Plan.objects.filter(id__in=f.get("plans") or []):
                if module not in (p.modules or []):
                    p.modules = list(p.modules or []) + [module]
                    p.save(update_fields=["modules"])
            SubscriptionOverride.objects.filter(id__in=f.get("grants") or []).update(
                is_active=True, removed_at=None, removed_reason="")
            if module == "social_media":
                from app.social_media.models import SocialAccount
                SocialAccount.objects.filter(id__in=f.get("social_accounts") or []).update(is_active=True)
            ActivityLog.objects.create(action="UPDATE", module="PLATFORM", object_type=RESTORE, object_id=module,
                                       description=f"remove_module_access {module} --restore (record #{rec.id}).",
                                       new_data={"removal_log_id": rec.id, "role_permissions_added": added})
        self.stdout.write(self.style.SUCCESS(
            f"Restored from record #{rec.id}: {added} role permission(s), {len(f.get('plans') or [])} plan(s), "
            f"{len(f.get('grants') or [])} grant(s), {len(f.get('social_accounts') or [])} account(s). Scheduled "
            f"posts stay as drafts. Switch the module back on in super admin platform settings if it is off."))
