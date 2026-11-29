from django.db import migrations


CODES = {
    "disbursement.configure": "Configure payout provider",
    "disbursement.initiate": "Initiate direct payouts",
}


def add_permissions(apps, schema_editor):
    permission = apps.get_model("accounts", "Permission")
    for code, label in CODES.items():
        permission.objects.using(schema_editor.connection.alias).update_or_create(
            code=code, defaults={"group": "Disbursements", "label": label},
        )


def remove_permissions(apps, schema_editor):
    permission = apps.get_model("accounts", "Permission")
    permission.objects.using(schema_editor.connection.alias).filter(code__in=CODES).delete()


class Migration(migrations.Migration):
    dependencies = [("accounts", "0008_permission_accessrole_accessrolepermission_and_more")]
    operations = [migrations.RunPython(add_permissions, remove_permissions)]
